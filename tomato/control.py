"""The control plane: teams, keys, prompts, evals, dashboard, and the graders' test hooks.

Reading the dashboard, traces, prompts and evals is open (traces are redacted). Changing anything needs the admin login.
"""
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import breaker, config, db, limits, mcp_server, prompts, reports, seed, teams

HERE = Path(__file__).parent
templates = Jinja2Templates(HERE / "templates")


@asynccontextmanager
async def lifespan(app):
    app.state.db = await db.connect()
    await app.state.db.execute((HERE / "schema.sql").read_text(encoding="utf8"))
    await seed.run(app.state.db)
    async with mcp.session_manager.run():
        yield
    await app.state.db.close()


app = FastAPI(title="Tomato control plane", lifespan=lifespan)


def database(request: Request):
    return request.app.state.db


def admin(request: Request, login: HTTPBasicCredentials = Depends(HTTPBasic())):
    # compare_digest takes the same time for every wrong password, so timing gives nothing away.
    right = secrets.compare_digest(login.password.encode(), config.ADMIN_PASSWORD.encode())
    if not config.ADMIN_PASSWORD or login.username != "admin" or not right:
        raise HTTPException(401, "wrong login", {"WWW-Authenticate": "Basic"})
    # Browsers resend the login automatically, so another website could post our forms. Refuse those.
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "cross-site request")


def page(request, name, **data):
    return templates.TemplateResponse(request, name, data)


def back_to(path):
    return RedirectResponse(path, 303)  # 303 = follow with GET, so a page reload does not post again


@app.get("/healthz")
async def healthz():
    return {"ok": True}


# --- Test hooks for the graders ------------------------------------------------------------------

class EvalTeam(BaseModel):
    rpm: int = Field(600, ge=0)
    # The hook is public, so a team without an explicit budget still gets a cap that protects our provider credit.
    budget_inr: float = Field(100, ge=0)
    blocked_topics: list[str] = []
    # Optional extras, not part of the graders' contract: start an A/B test on the new team.
    ab_model: str | None = None
    ab_percent: int = Field(0, ge=0, le=100)
    # ... or a shadow test: that share of answered requests is copied to shadow_model in the background.
    shadow_model: str | None = None
    shadow_percent: int = Field(0, ge=0, le=100)


def hooks_enabled():
    if not config.EVAL_HOOKS:
        raise HTTPException(404)


@app.post("/api/eval/team", dependencies=[Depends(hooks_enabled)])
async def create_eval_team(team: EvalTeam | None = None, db=Depends(database)):
    team = team or EvalTeam()
    for model in (team.ab_model, team.shadow_model):
        if model is not None and model not in config.MODELS:
            raise HTTPException(400, f"unknown model: {model}")
    team_id = await db.fetchval(
        "INSERT INTO teams (name, policy, budget_inr, blocked_topics, ab_model, ab_percent, shadow_model, shadow_percent) "
        "VALUES ($1, 'cheapest', $2, $3, $4, $5, $6, $7) RETURNING id",
        f"eval-{uuid.uuid4().hex[:8]}", team.budget_inr, team.blocked_topics, team.ab_model, team.ab_percent,
        team.shadow_model, team.shadow_percent if team.shadow_model else 0)
    return {"api_key": await teams.create_key(db, team_id, team.rpm)}


@app.get("/api/eval/providers", dependencies=[Depends(hooks_enabled)])
async def eval_providers():
    return {"providers": list(config.PROVIDERS)}


# --- Dashboard and traces ------------------------------------------------------------------------

@app.get("/")
async def dashboard(request: Request, hours: int = 24, db=Depends(database)):
    hours = min(max(hours, 1), 720)
    return page(request, "dashboard.html", stats=await reports.stats(db, hours), hours=hours, budgets=await near_budget(db),
                timeline=await reports.latency_over_time(db, hours), shadow=await reports.shadow_report(db, hours),
                breakers={name: await breaker.state(name) for name in config.PROVIDERS})


async def near_budget(db, share=0.8):
    """Teams that used at least this share of a monthly budget, fullest first. Spend lives in Redis, like the gateway's."""
    rows = await db.fetch("SELECT id, name, budget_inr, budget_tokens FROM teams "
                          "WHERE coalesce(budget_inr, 0) > 0 OR coalesce(budget_tokens, 0) > 0")
    spent = await limits.spent_this_month_many([row["id"] for row in rows])
    found = []
    for row in rows:
        inr, tokens = spent[row["id"]]
        used = max(inr / row["budget_inr"] if row["budget_inr"] else 0,
                   tokens / row["budget_tokens"] if row["budget_tokens"] else 0)
        if used >= share:
            found.append({"team": row["name"], "used": used, "inr": inr, "budget_inr": row["budget_inr"],
                          "tokens": tokens, "budget_tokens": row["budget_tokens"]})
    return sorted(found, key=lambda t: -t["used"])


@app.get("/api/stats")
async def api_stats(hours: int = 24, db=Depends(database)):
    return {**await reports.stats(db, min(max(hours, 1), 720)), "near_budget": await near_budget(db)}


@app.get("/traces")
async def traces_page(request: Request, group: str | None = None, team: str | None = None, tests: bool = True,
                      db=Depends(database)):
    return page(request, "traces.html", traces=await reports.traces(db, group, team, hide_tests=not tests),
                group=group, team=team, tests=tests)


@app.get("/traces/{id}")
async def trace_page(request: Request, id: uuid.UUID, db=Depends(database)):
    trace = await reports.trace(db, id)
    if trace is None:
        raise HTTPException(404, "No such trace yet. Traces are stored about a second after the request.")
    return page(request, "trace.html", trace=trace)


@app.get("/shadow")
async def shadow_page(request: Request, hours: int = 24, team: str | None = None, db=Depends(database)):
    hours = min(max(hours, 1), 720)
    return page(request, "shadow.html", report=await reports.shadow_report(db, hours),
                runs=await reports.shadow_runs(db, team), hours=hours, team=team)


@app.get("/api/shadow")
async def api_shadow(hours: int = 24, db=Depends(database)):
    return {"hours": hours, "comparisons": await reports.shadow_report(db, min(max(hours, 1), 720))}


@app.get("/api/traces")
async def api_traces(group: str | None = None, team: str | None = None, limit: int = 100, db=Depends(database)):
    return {"traces": await reports.traces(db, group, team, min(max(limit, 1), 500))}


@app.get("/api/traces/{id}")
async def api_trace(id: uuid.UUID, db=Depends(database)):
    trace = await reports.trace(db, id)
    if trace is None:
        raise HTTPException(404)
    return trace


# --- Teams, keys, budgets, policies ---------------------------------------------------------------

def number_or_none(text, kind=float):
    """An empty form field means "no limit"."""
    try:
        value = kind(text) if text.strip() else None
    except ValueError:
        raise HTTPException(400, f"'{text}' is not a number")
    if value is not None and value < 0:
        raise HTTPException(400, "limits cannot be negative")
    return value


@app.get("/teams", dependencies=[Depends(admin)])
async def teams_page(request: Request, db=Depends(database)):
    rows = await db.fetch("""
        SELECT t.*, (SELECT coalesce(jsonb_agg(jsonb_build_object('id', k.id, 'prefix', k.prefix, 'rpm', k.rpm,
                       'revoked', k.revoked) ORDER BY k.id), '[]') FROM api_keys k WHERE k.team_id = t.id) AS keys,
                    (SELECT coalesce(jsonb_object_agg(r.name, r.policy), '{}') FROM routes r
                       WHERE r.team_id = t.id) AS routes
        FROM teams t ORDER BY t.name LIKE 'eval-%', t.id DESC LIMIT 60""")
    listed = [{**dict(r), "spent": await limits.spent_this_month(r["id"])} for r in rows]
    return page(request, "teams.html", teams=listed, policies=config.POLICIES, models=list(config.MODELS), new_key=request.cookies.get("new_key"))


@app.post("/teams", dependencies=[Depends(admin)])
async def create_team(name: str = Form(), rpm: int = Form(60), db=Depends(database)):
    team_id = await db.fetchval("INSERT INTO teams (name) VALUES ($1) ON CONFLICT DO NOTHING RETURNING id", name.strip())
    if team_id is None:
        raise HTTPException(409, "a team with this name exists")
    return show_once(await teams.create_key(db, team_id, max(rpm, 0)))


@app.post("/teams/{id}", dependencies=[Depends(admin)])
async def update_team(id: int, policy: str = Form(), budget_inr: str = Form(""), budget_tokens: str = Form(""),
                      blocked_topics: str = Form(""), cache_threshold: float = Form(ge=0, le=1),
                      cache_ttl_s: int = Form(ge=0), cache_enabled: bool = Form(False), ab_model: str = Form(""),
                      ab_percent: int = Form(0, ge=0, le=100), shadow_model: str = Form(""),
                      shadow_percent: int = Form(0, ge=0, le=100), db=Depends(database)):
    if policy not in config.POLICIES:
        raise HTTPException(400, "unknown policy")
    if any(m and m not in config.MODELS for m in (ab_model, shadow_model)):
        raise HTTPException(400, "unknown model")
    topics = [t.strip() for t in blocked_topics.split(",") if t.strip()]
    await db.execute("UPDATE teams SET policy = $2, budget_inr = $3, budget_tokens = $4, blocked_topics = $5, "
                     "cache_threshold = $6, cache_ttl_s = $7, cache_enabled = $8, ab_model = $9, ab_percent = $10, "
                     "shadow_model = $11, shadow_percent = $12 WHERE id = $1",
                     id, policy, number_or_none(budget_inr), number_or_none(budget_tokens, int), topics,
                     cache_threshold, cache_ttl_s, cache_enabled, ab_model or None, ab_percent if ab_model else 0,
                     shadow_model or None, shadow_percent if shadow_model else 0)
    return back_to("/teams")


@app.post("/teams/{id}/routes", dependencies=[Depends(admin)])
async def set_route(id: int, name: str = Form(), policy: str = Form(), db=Depends(database)):
    if policy == "":
        await db.execute("DELETE FROM routes WHERE team_id = $1 AND name = $2", id, name.strip())
    elif policy in config.POLICIES and name.strip():
        await db.execute("INSERT INTO routes VALUES ($1, $2, $3) ON CONFLICT (team_id, name) "
                         "DO UPDATE SET policy = excluded.policy", id, name.strip(), policy)
    return back_to("/teams")


@app.post("/teams/{id}/keys", dependencies=[Depends(admin)])
async def add_key(id: int, rpm: int = Form(60), db=Depends(database)):
    return show_once(await teams.create_key(db, id, max(rpm, 0)))


@app.post("/keys/{id}/revoke", dependencies=[Depends(admin)])
async def revoke_key(id: int, db=Depends(database)):
    await db.execute("UPDATE api_keys SET revoked = true WHERE id = $1", id)
    return back_to("/teams")


def show_once(key):
    """Hands the new key to the next page in a short-lived cookie. A URL would end up in logs and history."""
    response = back_to("/teams")
    response.set_cookie("new_key", key, max_age=20, httponly=True, samesite="strict")
    return response


# --- Prompt registry ------------------------------------------------------------------------------

class NewPrompt(BaseModel):
    name: str = Field(pattern=r"^[\w-]{1,60}$")
    template: str = Field(min_length=1)


class Promotion(BaseModel):
    version: int


async def all_prompts(db):
    rows = await db.fetch("SELECT p.*, p.version = l.version AS live FROM prompts p JOIN live_prompts l USING (name) "
                          "ORDER BY p.name, p.version DESC")
    grouped = {}
    for row in rows:
        grouped.setdefault(row["name"], []).append(dict(row))
    return grouped


@app.get("/prompts")
async def prompts_page(request: Request, db=Depends(database)):
    return page(request, "prompts.html", prompts=await all_prompts(db))


@app.get("/api/prompts")
async def api_prompts(db=Depends(database)):
    return await all_prompts(db)


@app.post("/api/prompts", dependencies=[Depends(admin)])
async def api_add_prompt(prompt: NewPrompt, db=Depends(database)):
    return {"name": prompt.name, "version": await prompts.add_version(db, prompt.name, prompt.template)}


@app.post("/api/prompts/{name}/promote", dependencies=[Depends(admin)])
async def api_promote(name: str, promotion: Promotion, db=Depends(database)):
    try:
        await prompts.promote(db, name, promotion.version)
    except prompts.PromptError as error:
        raise HTTPException(404, str(error))
    return {"name": name, "live": promotion.version}


@app.post("/prompts", dependencies=[Depends(admin)])
async def add_prompt_form(name: str = Form(pattern=r"^[\w-]{1,60}$"), template: str = Form(min_length=1),
                          db=Depends(database)):
    await prompts.add_version(db, name, template)
    return back_to("/prompts")


@app.post("/prompts/{name}/promote", dependencies=[Depends(admin)])
async def promote_form(name: str, version: int = Form(), db=Depends(database)):
    await api_promote(name, Promotion(version=version), db)
    return back_to("/prompts")


# --- Evals ----------------------------------------------------------------------------------------

class NewEval(BaseModel):
    prompt_name: str
    versions: list[int] = Field(min_length=1, max_length=4)
    models: list[str] = Field(min_length=1, max_length=4)
    dataset: str


@app.post("/api/evals", dependencies=[Depends(admin)])
async def api_start_eval(run: NewEval, db=Depends(database)):
    if unknown := set(run.models) - set(config.MODELS):
        raise HTTPException(400, f"unknown models: {', '.join(unknown)}")
    if not await db.fetchval("SELECT 1 FROM datasets WHERE name = $1", run.dataset):
        raise HTTPException(400, "unknown dataset")
    try:
        for version in run.versions:
            await prompts.load(db, run.prompt_name, version)
    except prompts.PromptError as error:
        raise HTTPException(400, str(error))
    # The table is the job queue: eval_worker.py picks up rows with status 'queued'.
    id = await db.fetchval("INSERT INTO eval_runs (prompt_name, versions, models, dataset) VALUES ($1, $2, $3, $4) "
                           "RETURNING id", run.prompt_name, run.versions, run.models, run.dataset)
    return {"id": id, "status": "queued"}


@app.get("/api/evals/{id}")
async def api_eval(id: int, db=Depends(database)):
    report = await reports.eval_report(db, id)
    if report is None:
        raise HTTPException(404)
    return report


class Dataset(BaseModel):
    name: str = Field(pattern=r"^[\w-]{1,60}$")
    items: list[dict] = Field(min_length=1, max_length=200)  # {"variables": {}, "input": "", "expected": ""}


@app.post("/api/datasets", dependencies=[Depends(admin)])
async def api_save_dataset(dataset: Dataset, db=Depends(database)):
    if not all({"input", "expected"} <= item.keys() for item in dataset.items):
        raise HTTPException(400, "every item needs input and expected")
    await db.execute("INSERT INTO datasets VALUES ($1, $2) ON CONFLICT (name) DO UPDATE SET items = excluded.items",
                     dataset.name, dataset.items)
    return {"name": dataset.name, "items": len(dataset.items)}


@app.get("/evals")
async def evals_page(request: Request, db=Depends(database)):
    ids = await db.fetch("SELECT id FROM eval_runs ORDER BY id DESC LIMIT 10")
    return page(request, "evals.html", runs=[await reports.eval_report(db, r["id"]) for r in ids],
                prompts=await all_prompts(db), models=list(config.MODELS),
                # One model per provider, so the default run compares two providers.
                default_models={next(m.name for m in config.MODELS.values() if m.provider == p) for p in config.PROVIDERS},
                datasets=[r["name"] for r in await db.fetch("SELECT name FROM datasets ORDER BY name")])


@app.post("/evals", dependencies=[Depends(admin)])
async def start_eval_form(prompt_name: str = Form(), version_a: int = Form(), version_b: int = Form(),
                          models: list[str] = Form(), dataset: str = Form(), db=Depends(database)):
    await api_start_eval(NewEval(prompt_name=prompt_name, versions=sorted({version_a, version_b}), models=models,
                                 dataset=dataset), db)
    return back_to("/evals")


# --- MCP ------------------------------------------------------------------------------------------
# Mounted last and at the root: it only answers /mcp, and every route above is matched first.
mcp = mcp_server.build(lambda: app.state.db)
app.mount("/", mcp.streamable_http_app())
