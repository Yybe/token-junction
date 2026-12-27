"""The control plane: teams, keys, prompts, evals, dashboard, and the graders' test hooks.

Reading is open (traces are redacted). Every change goes through a JSON endpoint that needs a login; the pages
call the same endpoints with a few lines of JavaScript (static/app.js), so there is one way to change anything.
"""
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Path as InPath, Request
from fastapi.responses import JSONResponse
from fastapi.exception_handlers import http_exception_handler
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as AnyHTTPException

from . import breaker, config, db, mcp_server, prompts, reports, seed, teams
from .db import redis
from .pages import templates

HERE = Path(__file__).parent
NAME = r"^[\w-]{1,60}$"
INT = 2**31 - 1  # the largest number an int column in Postgres holds
Count = Annotated[int, Field(ge=0, le=INT)]
Rupees = Annotated[float, Field(ge=0, le=1e12)]
Id = Annotated[int, InPath(ge=1, le=INT)]


@asynccontextmanager
async def lifespan(app):
    app.state.db = await db.connect()
    await app.state.db.execute((HERE / "schema.sql").read_text(encoding="utf8"))
    await seed.run(app.state.db)
    async with mcp.session_manager.run():
        yield
    await app.state.db.close()


app = FastAPI(title="Control plane", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"))


@app.exception_handler(prompts.PromptError)
async def on_prompt_error(request, error):
    return JSONResponse({"detail": str(error)}, 404)


@app.exception_handler(AnyHTTPException)
async def on_http_error(request, error):
    """People get a page, programs get JSON."""
    if "text/html" not in request.headers.get("accept", ""):
        return await http_exception_handler(request, error)
    title = {401: "This page needs a login", 404: "There is nothing here"}.get(error.status_code, "That did not work")
    return templates.TemplateResponse(request, "error.html", {"title": title, "detail": error.detail},
                                      status_code=error.status_code, headers=error.headers)


def database(request: Request):
    return request.app.state.db


def login(request: Request, given: HTTPBasicCredentials = Depends(HTTPBasic())):
    # compare_digest takes the same time for every wrong password, so timing gives nothing away.
    password = config.LOGINS.get(given.username, "")
    if not password or not secrets.compare_digest(given.password.encode(), password.encode()):
        raise HTTPException(401, "wrong login", {"WWW-Authenticate": "Basic"})
    # Browsers resend the login automatically, so another website could call us on the user's behalf. Refuse that.
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "cross-site request")
    return given.username


ADMIN = [Depends(login)]


async def may_change_team(id: Id, user=Depends(login), db=Depends(database)):
    """The judge password is public, so that login must not be able to break the refund agent or the evals."""
    name = await db.fetchval("SELECT name FROM teams WHERE id = $1", id)
    if name is None:
        raise HTTPException(404, "no such team")
    if user == "judge" and name in ("refund-agent", "evals"):
        raise HTTPException(403, "the judge login cannot change this team, please create your own")


def last_hours(hours: int = 168):
    return min(max(hours, 1), 720)


def page(request, name, **data):
    return templates.TemplateResponse(request, name, data)


@app.head("/healthz")  # uptime monitors ask with HEAD
@app.get("/healthz")
async def healthz():
    await redis.ping()  # on the free host Redis lives in our container, so a restart brings it back
    return {"ok": True}


# --- Test hooks for the graders ------------------------------------------------------------------

def known_model(name):
    if name and name not in config.MODELS:
        raise HTTPException(400, f"unknown model: {name}")
    return name or None


class Settings(BaseModel):
    """What the graders' hook and the Teams page have in common. An A/B test sends ab_percent of the traffic to ab_model. A shadow test copies shadow_percent to shadow_model."""
    blocked_topics: list[str] = []
    ab_model: str | None = None
    ab_percent: int = Field(0, ge=0, le=100)
    shadow_model: str | None = None
    shadow_percent: int = Field(0, ge=0, le=100)

    _known = field_validator("ab_model", "shadow_model")(known_model)

    @field_validator("blocked_topics")
    @classmethod
    def no_blanks(cls, topics):
        return [topic.strip() for topic in topics if topic.strip()]


class EvalTeam(Settings):
    rpm: Count = 600
    # The hook is public, so a team without an explicit budget still gets a cap that protects our provider credit.
    budget_inr: Rupees = 100
    label: Literal["eval", "visitor"] = "eval"  # "visitor" marks people trying the home page, not automated tests

    @model_validator(mode="before")
    @classmethod
    def null_means_default(cls, data):
        return {k: v for k, v in data.items() if v is not None} if isinstance(data, dict) else data


def hooks_enabled():
    if not config.EVAL_HOOKS:
        raise HTTPException(404)


@app.post("/api/eval/team", dependencies=[Depends(hooks_enabled)])
async def create_eval_team(team: EvalTeam | None = None, db=Depends(database)):
    team = team or EvalTeam()
    id = await db.fetchval("INSERT INTO teams (name) VALUES ($1) RETURNING id", f"{team.label}-{uuid.uuid4().hex[:8]}")
    await save_team(db, id, team.model_dump(exclude={"rpm", "label"}))
    return {"api_key": await teams.create_key(db, id, team.rpm)}


@app.get("/api/eval/providers", dependencies=[Depends(hooks_enabled)])
async def eval_providers():
    return {"providers": list(config.PROVIDERS)}


# --- Dashboard and traces ------------------------------------------------------------------------

@app.head("/")
@app.get("/")
async def home(request: Request, db=Depends(database)):
    cheapest = min(config.MODELS.values(), key=lambda m: m.usd_in + m.usd_out, default=None)
    return page(request, "home.html", hooks=config.EVAL_HOOKS, providers=list(config.PROVIDERS),
                first=cheapest and cheapest.provider,
                latest=next(iter(await reports.traces(db, limit=1, hide_tests=True)), None),
                proofs=await reports.proofs(db, 168))


@app.get("/dashboard")
async def dashboard(request: Request, hours: int = Depends(last_hours), db=Depends(database)):
    return page(request, "dashboard.html", stats=await reports.stats(db, hours), hours=hours,
                budgets=[t for t in await near_budget(db) if not t["team"].startswith(("eval-", "visitor-"))], timeline=await reports.latency_over_time(db, hours),
                breakers={name: await breaker.state(name) for name in config.PROVIDERS})


async def near_budget(db, share=0.8):
    """Teams that used at least this share of a monthly budget, fullest first."""
    rows = await db.fetch("SELECT id, name AS team, budget_inr, budget_tokens FROM teams "
                          "WHERE budget_inr > 0 OR budget_tokens > 0")
    spent = await reports.spent_this_month(db)
    found = []
    for row in rows:
        inr, tokens = spent.get(row["id"], (0, 0))
        used = max(inr / (row["budget_inr"] or float("inf")), tokens / (row["budget_tokens"] or float("inf")))
        if used >= share:
            found.append({**dict(row), "used": used, "inr": inr, "tokens": tokens})
    return sorted(found, key=lambda t: -t["used"])


@app.get("/api/stats")
async def api_stats(hours: int = Depends(last_hours), db=Depends(database)):
    return {**await reports.stats(db, hours), "near_budget": await near_budget(db)}


@app.get("/traces")
async def traces_page(request: Request, group: str | None = None, team: str | None = None, tests: bool = False,
                      show: Literal[tuple(reports.SHOW)] = "all", db=Depends(database)):
    hide_tests = not (tests or group or team)
    return page(request, "traces.html", group=group, team=team, tests=tests, show=show,
                traces=await reports.traces(db, group, team, 50, hide_tests, show))


@app.get("/api/traces")
async def api_traces(group: str | None = None, team: str | None = None, limit: int = 100, db=Depends(database)):
    return {"traces": await reports.traces(db, group, team, min(max(limit, 1), 500))}


@app.get("/api/traces/{id}")
async def api_trace(id: uuid.UUID, db=Depends(database)):
    if trace := await reports.trace(db, id):
        return trace
    raise HTTPException(404, "No such trace yet. Traces are stored about a second after the request.")


@app.get("/traces/{id}")
async def trace_page(request: Request, id: uuid.UUID, db=Depends(database)):
    return page(request, "trace.html", trace=await api_trace(id, db))


@app.get("/traces/{id}/result")
async def trace_result(request: Request, id: uuid.UUID, db=Depends(database)):
    """The drawn route of one request, as a piece of HTML for the home page."""
    return page(request, "_result.html", trace=await api_trace(id, db), providers=list(config.PROVIDERS))


@app.get("/api/shadow")
async def api_shadow(hours: int = Depends(last_hours), db=Depends(database)):
    return {"hours": hours, "comparisons": await reports.shadow_report(db, hours)}


@app.get("/shadow")
async def shadow_page(request: Request, hours: int = Depends(last_hours), team: str | None = None, db=Depends(database)):
    return page(request, "shadow.html", report=await reports.shadow_report(db, hours),
                ab_tests=await reports.ab_tests(db, hours), runs=await reports.shadow_runs(db, team), hours=hours, team=team)


# --- Teams, keys, budgets, policies ---------------------------------------------------------------

class NewKey(BaseModel):
    rpm: Count = 60


class NewTeam(NewKey):
    name: str = Field(min_length=1, max_length=60)


class TeamSettings(Settings):
    policy: Literal[config.POLICIES]
    budget_inr: Rupees | None = None  # None = no limit
    budget_tokens: int | None = Field(None, ge=0, le=10**15)
    cache_enabled: bool = True
    cache_threshold: float = Field(0.85, ge=0, le=1)
    cache_ttl_s: Count = 3600


class Route(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    policy: Literal[(*config.POLICIES, "")]  # "" deletes the route


async def save_team(db, id, fields):
    # The column names come from our own models above, never from the caller.
    columns = ", ".join(f"{name} = ${i}" for i, name in enumerate(fields, 2))
    await db.execute(f"UPDATE teams SET {columns} WHERE id = $1", id, *fields.values())


@app.get("/teams", dependencies=ADMIN)
async def teams_page(request: Request, db=Depends(database)):
    rows = await reports.rows(db, """
        SELECT t.*, (SELECT coalesce(jsonb_agg(jsonb_build_object('id', k.id, 'prefix', k.prefix, 'rpm', k.rpm,
                       'revoked', k.revoked) ORDER BY k.id), '[]') FROM api_keys k WHERE k.team_id = t.id) AS keys,
                    (SELECT coalesce(jsonb_object_agg(r.name, r.policy), '{}') FROM routes r
                       WHERE r.team_id = t.id) AS routes
        FROM teams t WHERE t.name !~ '^(eval|visitor)-' ORDER BY t.name IN ('refund-agent', 'evals') DESC, t.id DESC
        LIMIT 60""")
    hidden = await db.fetchval("SELECT count(*) FROM teams WHERE name ~ '^(eval|visitor)-'")
    return page(request, "teams.html", teams=rows, hidden=hidden, spent=await reports.spent_this_month(db),
                policies=config.POLICIES, models=list(config.MODELS))


@app.post("/api/teams", dependencies=ADMIN)
async def create_team(team: NewTeam, db=Depends(database)):
    id = await db.fetchval("INSERT INTO teams (name) VALUES ($1) ON CONFLICT DO NOTHING RETURNING id", team.name.strip())
    if id is None:
        raise HTTPException(409, "a team with this name exists")
    return {"id": id, "api_key": await teams.create_key(db, id, team.rpm)}


@app.post("/api/teams/{id}", dependencies=[Depends(may_change_team)])
async def update_team(id: Id, settings: TeamSettings, db=Depends(database)):
    """Changes only the fields that were sent. A new policy must not silently remove the budget."""
    await save_team(db, id, settings.model_dump(exclude_unset=True))
    return {"ok": True}


@app.post("/api/teams/{id}/routes", dependencies=[Depends(may_change_team)])
async def set_route(id: Id, route: Route, db=Depends(database)):
    await db.execute("DELETE FROM routes WHERE team_id = $1 AND name = $2", id, route.name.strip())
    if route.policy:
        await db.execute("INSERT INTO routes VALUES ($1, $2, $3)", id, route.name.strip(), route.policy)
    return {"ok": True}


@app.post("/api/teams/{id}/keys", dependencies=[Depends(may_change_team)])
async def add_key(id: Id, key: NewKey, db=Depends(database)):
    return {"api_key": await teams.create_key(db, id, key.rpm)}


@app.post("/api/keys/{id}/revoke")
async def revoke_key(id: Id, user=Depends(login), db=Depends(database)):
    team_id = await db.fetchval("SELECT team_id FROM api_keys WHERE id = $1", id)
    if team_id is None:
        raise HTTPException(404, "no such key")
    await may_change_team(team_id, user, db)
    await db.execute("UPDATE api_keys SET revoked = true WHERE id = $1", id)
    return {"ok": True}


# --- Prompt registry ------------------------------------------------------------------------------

class NewPrompt(BaseModel):
    name: str = Field(pattern=NAME)
    template: str = Field(min_length=1)


class Promotion(BaseModel):
    version: Count


@app.get("/api/prompts")
async def api_prompts(db=Depends(database)):
    grouped = {}
    for row in await reports.rows(db, "SELECT p.*, p.version = l.version AS live FROM prompts p "
                                      "JOIN live_prompts l USING (name) ORDER BY p.name, p.version DESC"):
        grouped.setdefault(row["name"], []).append(row)
    return grouped


@app.get("/prompts")
async def prompts_page(request: Request, db=Depends(database)):
    return page(request, "prompts.html", prompts=await api_prompts(db), scores=await reports.prompt_scores(db))


@app.post("/api/prompts")
async def add_prompt(prompt: NewPrompt, user=Depends(login), db=Depends(database)):
    # Promoting the versions that exist is fine. A new text could break the agent for everyone.
    if user == "judge" and prompt.name == "refund-agent":
        raise HTTPException(403, "the judge login cannot change the agent's prompt, please use another name")
    return {"name": prompt.name, "version": await prompts.add_version(db, prompt.name, prompt.template)}


@app.post("/api/prompts/{name}/promote", dependencies=ADMIN)
async def promote_prompt(name: str, promotion: Promotion, db=Depends(database)):
    await prompts.promote(db, name, promotion.version)
    return {"name": name, "live": promotion.version}


# --- Evals ----------------------------------------------------------------------------------------

class NewEval(BaseModel):
    prompt_name: str
    versions: list[Count] = Field(min_length=1, max_length=4)
    models: list[str] = Field(min_length=1, max_length=4)
    dataset: str


class DatasetItem(BaseModel):
    input: str
    expected: str
    variables: dict = {}


class Dataset(BaseModel):
    name: str = Field(pattern=NAME)
    items: list[DatasetItem] = Field(min_length=1, max_length=200)


@app.post("/api/evals", dependencies=ADMIN)
async def start_eval(run: NewEval, db=Depends(database)):
    for model in run.models:
        if not known_model(model):
            raise HTTPException(400, "empty model name")
    if not await db.fetchval("SELECT 1 FROM datasets WHERE name = $1", run.dataset):
        raise HTTPException(400, "unknown dataset")
    for version in run.versions:
        await prompts.load(db, run.prompt_name, version)
    # The table is the job queue: eval_worker.py picks up rows with status 'queued'.
    id = await db.fetchval("INSERT INTO eval_runs (prompt_name, versions, models, dataset) VALUES ($1, $2, $3, $4) "
                           "RETURNING id", run.prompt_name, sorted(set(run.versions)), list(dict.fromkeys(run.models)), run.dataset)
    return {"id": id, "status": "queued"}


@app.get("/api/evals/{id}")
async def api_eval(id: Id, db=Depends(database)):
    if report := await reports.eval_report(db, id):
        return report
    raise HTTPException(404)


@app.post("/api/datasets")
async def save_dataset(dataset: Dataset, user=Depends(login), db=Depends(database)):
    if user == "judge" and dataset.name == "refund-decisions":
        raise HTTPException(403, "the judge login cannot change this dataset, please use another name")
    await db.execute("INSERT INTO datasets VALUES ($1, $2) ON CONFLICT (name) DO UPDATE SET items = excluded.items",
                     dataset.name, [item.model_dump() for item in dataset.items])
    return {"name": dataset.name, "items": len(dataset.items)}


@app.get("/evals")
async def evals_page(request: Request, db=Depends(database)):
    ids = await db.fetch("SELECT id FROM eval_runs ORDER BY id DESC LIMIT 10")
    first_of = {m.provider: m.name for m in reversed(config.MODELS.values())}  # compare two providers by default
    return page(request, "evals.html", runs=[await reports.eval_report(db, r["id"]) for r in ids],
                prompts=await api_prompts(db), models=list(config.MODELS), default_models=list(first_of.values())[-2:],
                datasets=[r["name"] for r in await db.fetch("SELECT name FROM datasets ORDER BY name")])


# --- MCP ------------------------------------------------------------------------------------------
mcp = mcp_server.build(lambda: app.state.db)
app.router.routes.extend(mcp.streamable_http_app().routes)  # only /mcp
