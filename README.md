# Tomato AI Platform

An OpenAI-compatible LLM gateway for 40 product teams: routing with fallback, budgets, a semantic cache,
guardrails, a prompt registry with evals, tracing, and a refund agent that runs on top of it.

**Live link:** not deployed yet

```bash
curl $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

## How it fits together

```
client ── Caddy ──┬─ /v1/*     gateway        (hot path) ── Cerebras, Gemini, Groq
                  ├─ /agent*   refund-agent   ── calls the gateway like any other team
                  └─ /*        control-plane  (admin UI, prompts, dashboard, /api/eval/*, /mcp)
gateway ── Redis Stream ── trace-worker ── Postgres
control-plane ── eval_runs table ── eval-worker ── gateway
```

| Service | File | Job |
|---|---|---|
| gateway | `tomato/gateway.py` | the hot path, start reading here |
| control-plane | `tomato/control.py` | teams, keys, budgets, prompts, dashboard, test hooks, MCP |
| trace-worker | `tomato/trace_worker.py` | Redis Stream to Postgres, in batches |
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

Pages: `/` dashboard, `/traces`, `/prompts`, `/evals`, `/teams` (admin login), `/agent`.
Reading is open because traces are redacted. Every change needs the admin login.

MCP: `claude mcp add --transport http tomato $URL/mcp`, then ask "which team spent the most yesterday?"

## Run it

```bash
cp .env.example .env      # fill in at least two provider keys and change the passwords
docker compose up -d --build --wait
```

On a server: `./deploy.sh ubuntu@1.2.3.4`. With `SITE_ADDRESS=1-2-3-4.sslip.io` in `.env`, Caddy gets HTTPS by itself.

## Tests

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv -r requirements-dev.txt
./dev.sh up      # the full stack with fake providers, on port 8090
./dev.sh test    # all tests, about 25 s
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

## Known limits

- Budgets are per calendar month in UTC. A request that starts just inside the budget may end slightly over it.
- A stream cannot switch provider after its first bytes. It ends with a `stream_interrupted` event.
- The cache compares words, so it can confuse two questions with the same words in another order.
- Shadow traffic (G3) is not built.
