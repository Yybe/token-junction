# Tomato AI Platform

An OpenAI-compatible LLM gateway for 40 product teams: routing with fallback, budgets, a semantic cache,
guardrails, a prompt registry with evals, tracing, and a refund agent that runs on top of it.

**Live link:** https://tomato-ai-gateway-wgti.onrender.com (dashboard at `/`, refund agent at `/agent`,
MCP server at `/mcp`, admin pages need the `admin` login). Test hooks are on (`EVAL_HOOKS=1`).

```bash
URL=https://tomato-ai-gateway-wgti.onrender.com
KEY=$(curl -s -X POST $URL/api/eval/team -H "Content-Type: application/json" -d '{}' | jq -r .api_key)
curl $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

**Status:** live on free tiers (Render web service, Supabase Postgres, Groq and Gemini). Not production ready:
free quotas are small (Groq allows 100 requests per model per day).

**Checked on the live link (24 Dec 2026):** 34/34 contract tests, 20/20 real-provider tests (two Gemini stalls on
the first run, both passed on a rerun), and 41/41 grader-style probes: chaos on each provider for plain, streamed
and tool calls; the breaker opening under repeated chaos; RPM and ₹ budget 429s; usage matching the trace;
cache paraphrase hit, Austria/Australia miss, negation miss, per-team isolation; phone, email, Aadhaar and PAN
redaction (also Hindi digits) before the provider and in traces; blocked topics without the keyword; JSON-schema
output; the refund agent end to end; all MCP tools; A/B routing splitting traffic and reporting both arms.
Shadow traffic checked live the same day: a Groq answer copied to Gemini, stored and compared on `/shadow`.

## How it fits together

New to the code? Read `CODE_GUIDE.md` (what is where, one request step by step), then `WALKTHROUGH.md` (why).

```
client ── Caddy ──┬─ /v1/*     gateway        (hot path) ── Groq, Gemini
                  ├─ /agent*   refund-agent   ── calls the gateway like any other team
                  └─ /*        control-plane  (admin UI, prompts, dashboard, /api/eval/*, /mcp)
gateway ── Redis Stream ── trace-worker ── Postgres
control-plane ── eval_runs table ── eval-worker ── gateway
```

| Service | File | Job |
|---|---|---|
| gateway | `tomato/gateway.py` | the hot path, start reading here |
| control-plane | `tomato/control.py` | teams, keys, budgets, prompts, dashboard, test hooks, MCP |
| trace-worker | `tomato/trace_worker.py` | Redis Stream to Postgres, in batches; drops a trace Postgres refuses |
| eval-worker | `tomato/eval_worker.py` | runs datasets through prompt versions and models |
| refund-agent | `tomato/agent.py` | the reference app |

Postgres keeps what must survive (teams, prompts, traces, cache with pgvector).
Redis keeps what is hot (request counters, spend, breaker state, trace queue).

## Using the gateway

| You send | You get |
|---|---|
| `"model": "auto"` or any unknown name | the team's default policy |
| `"model": "cheapest"`, `"fastest"`, `"best"` | that policy |
| `"model": "support-chat"` | the policy of the team's own route with that name |
| a real model name (`GET /v1/models`) | that model, with the others as fallback |
| `"prompt": {"name": "refund-agent", "variables": {"brand": "Tomato"}}` | the live version of a registered prompt |
| `response_format` with a JSON schema | output that is checked, and repaired once if wrong |
| header `X-Tomato-Chaos: fail-provider=groq` | that provider fails for this request (needs `EVAL_HOOKS=1`) |
| header `X-Tomato-Cache: off` | no cache for this request |

Every answer carries `x-tomato-provider`, `-model`, `-cache`, `-fallback`, `-cost-inr` and `-request-id`.
For streams the cost is only known at the end, so look it up in the trace: `/traces/<request-id>`.

Errors use OpenAI's format. The codes: `invalid_api_key` 401, `rate_limit_exceeded` 429, `budget_exceeded` 429,
`blocked_topic` 400, `schema_validation_failed` 502, `all_providers_failed` 503.

Pages: `/` dashboard, `/traces`, `/prompts`, `/evals`, `/shadow`, `/teams` (admin login), `/agent`.
Reading is open because traces are redacted. Every change needs the admin login.

MCP: `claude mcp add --transport http tomato $URL/mcp`, then ask "which team spent the most yesterday?"

A/B routing: on a team in `/teams`, pick a test model and a share of traffic. Requests that the policy routes
(`"auto"`, a route or a policy name) go to the test model at that rate; a caller that names a model always gets it.
Each trace records its arm, and the dashboard compares the arms on p50, p95, average cost, errors, cache hits and
fallback. The test hook accepts it too: `POST /api/eval/team {"ab_model": "gemini-3.1-flash-lite", "ab_percent": 50}`.

Shadow traffic (G3): on a team in `/teams`, pick a shadow model and the share of requests to copy. After the caller has
its answer, the gateway sends the same redacted request to the shadow model in the background and stores both answers.
The caller never waits for the copy and never sees it. `/shadow` (and `GET /api/shadow`, and the MCP tool
`shadow_comparison`) compares the two models on the same real questions: latency, cost per request, how often the
answers are identical, and their meaning similarity (the cache's embeddings). Shadow calls respect the free-quota caps,
run at most two at a time (more are skipped, not queued), skip cache hits and evals, and are not charged to the team's
budget. Hook: `POST /api/eval/team {"shadow_model": "gemini-3.1-flash-lite", "shadow_percent": 100}`.

Budget warnings: the dashboard lists teams that used 80% or more of a monthly budget (also `near_budget` in `/api/stats`).

## Run it

```bash
cp .env.example .env      # fill in the Groq and Gemini keys, change the passwords
docker compose up -d --build --wait
```

**Free hosting (Render + Supabase):** `tomato/all_in_one.py` runs all services in one process and `docker build .` packs it
with Redis. `render.yaml` describes the Render web service. Needed settings: `DATABASE_URL` (Supabase session pooler,
port 5432, ending in `?sslmode=require`), `DB_POOL_MAX=3`, `GROQ_API_KEY`, `GEMINI_API_KEY`, `ADMIN_PASSWORD`,
`AGENT_API_KEY`, `EVALS_API_KEY`, `EVAL_HOOKS=1`. The database uses its own login role `tomato` and pgvector in the
`extensions` schema. Run locally with a free host's limits (512 MB, 0.1 CPU) against Supabase, it passed all 34 contract
tests with real Groq and Gemini.

## Staying free

`config.py` caps every model per minute and per day, at or below the free tier. Over the cap, the model is skipped and
never called, not even as a last resort. Groq allows 100 requests per day per model. When all quotas are used up,
callers get `all_providers_failed`. Keep billing off in both provider accounts: that is the real guarantee.

## Tests

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv -r requirements-dev.txt
./dev.sh up      # the full stack with fake providers, on port 8090
./dev.sh test    # all mock tests, about 25 s
./dev.sh real-up && ./dev.sh real   # real Groq and Gemini, about 30 calls
BASE_URL=https://live.link .venv/Scripts/python -m pytest tests/test_contract.py -n 2   # against the live link
```

## Load test

50 concurrent streams of about 1.6 s each, against the mock provider. No question repeats, so the cache never helps
and every request pays for an embedding and a cache search. Overhead = time to first token through the gateway,
minus the same call sent straight to the mock.

| Run (laptop, i9-11900H, Docker Desktop, 2 gateway workers) | Requests | Errors | Overhead p50 | Overhead p95 |
|---|---|---|---|---|
| 1 | 464 | 0 | 15.2 ms | 20.8 ms |
| 2 | 465 | 0 | 17.6 ms | 48.1 ms |

The target is a p95 under 50 ms. Run 2 shows the margin is thin on a busy laptop: other containers were running,
and before a switch to a faster embedding model, runs on battery power missed the target.
Repeat it with `./dev.sh exec mock-provider python -m tests.loadtest`.

## Eval result on real models

`refund-decision`, 10 cases per cell. Small dataset, so read it as a direction, not a proof.

| Model | v1 accuracy | v2 accuracy | v1 latency | v2 latency | v1 cost | v2 cost |
|---|---|---|---|---|---|---|
| gemini-3.1-flash-lite | 70% | 100% | 1982 ms | 823 ms | ₹0.012 | ₹0.028 |
| openai/gpt-oss-20b | 50% (one call failed) | 100% | 447 ms | 474 ms | ₹0.024 | ₹0.046 |

v2 writes the refund rules into the prompt. It costs about twice as much, because the prompt is longer.

## Known limits

- Budgets are per calendar month in UTC. A request that starts just inside the budget may end slightly over it.
- A stream cannot switch provider after its first bytes. It ends with a `stream_interrupted` event.
- The cache compares words, so it can confuse two questions with the same words in another order.
- Gemini sometimes stalls for over 15 s. We give up after 8 s and try again, so a few answers take about 10 s.
- On the live 0.1 CPU container the gateway adds far more than on a laptop: the dashboard showed an overhead p95 of
  about 580 ms. The 50 ms target is met only on the laptop numbers above.
- Free quotas: Groq allows 100 requests per model per day, so heavy testing moves traffic to the other models
  and to Gemini. Each model has a per-minute and per-day cap in `config.py`; past it, the model is skipped.
- Render's free plan sleeps after 15 idle minutes. `.github/workflows/keep-awake.yml` pings it every 10 minutes.
- Shadow traffic doubles the provider calls of the share it copies, so keep the share small on free quotas.
