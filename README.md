# Token Junction

An LLM gateway for 40 product teams (Scale Round 2, project TOMATO). Teams call one OpenAI-compatible URL. The gateway
picks the model, falls back when a provider fails, enforces budgets, removes personal data, reuses answers and records
every request. The website draws the route of each request like a metro line: six checks, then the provider that answered.

**Live:** https://tomato-ai-gateway-wgti.onrender.com

```bash
URL=https://tomato-ai-gateway-wgti.onrender.com
KEY=$(curl -s -X POST $URL/api/eval/team -H "Content-Type: application/json" -d '{}' | jq -r .api_key)
curl $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

How it works inside, with diagram, data model and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md).

## Test logins

| Page | Login |
|---|---|
| `/` try it, `/dashboard`, `/traces`, `/agent`, `/prompts`, `/evals`, `/shadow` | none, reading is open because traces are redacted |
| `/teams`, and every change (save, promote, start a run) | user `judge`, password `all-aboard-2026` |
| API | make a team and key with `POST /api/eval/team`, as above |

The judge login is public on purpose. It can do everything except break the demo itself: it cannot change the teams
`refund-agent` and `evals`, add a version to the agent's prompt, or overwrite the dataset `refund-decisions`.

## Feature status

| | Feature | Status | Where to look |
|---|---|---|---|
| M1 | OpenAI-compatible API, streaming, tools | done | `gateway.py` |
| M2 | Routing (cheapest, fastest, best), retry, fallback, breaker, chaos header | done | `router.py`, `breaker.py` |
| M3 | Requests per minute, ₹ and token budgets | done | `limits.py`, `/teams` |
| M4 | Semantic cache | done | `cache.py` |
| M5 | Redaction, blocked topics, JSON schema with one repair | done; names and addresses are not detected | `guardrails.py` |
| M6 | Prompt registry, evals, promotion without a deploy | done | `/prompts`, `/evals` |
| M7 | Traces and dashboard | done | `/dashboard`, `/traces` |
| M8 | Refund agent on top of the gateway | done | `/agent` |
| G1 | Admin website | done | all pages |
| G2 | Load test, p95 overhead under 50 ms | done on a laptop, not on the small free host | below |
| G3 | Shadow traffic | done | `/shadow` |
| Bonus | MCP server, A/B routing, Hindi digits in redaction | done | `/mcp`, `/shadow`, `/` |

It runs on free tiers, so it is a demo and not production ready: Groq allows 100 requests per day per model.
OpenRouter is a third, optional provider with two models that compete with the others under every policy. Its free tier allows
only 50 calls per day in total. After that, requests go to Groq and Gemini.

## Setup

```bash
cp .env.example .env                    # fill in the Groq and Gemini keys (OpenRouter is optional), change the passwords
docker compose up -d --build --wait     # then open http://localhost
```

**Tests** use fake providers, so they cost nothing:

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv -r requirements-dev.txt
npm install && npx playwright install chromium
./dev.sh up       # the whole stack on port 8090
./dev.sh test     # API tests
./dev.sh e2e      # the website in a real browser
./dev.sh load     # load test
BASE_URL=<url> ./dev.sh real   # the real providers, about 25 calls
```

**Free hosting:** `render.yaml` creates the Render service, Supabase holds the database. Set `DATABASE_URL` (session pooler,
port 5432, ending in `?sslmode=require`) and the values marked `sync: false`. Keep billing off at every LLM provider:
that is the real guarantee of staying free. `config.py` also caps every model below its free quota.

## Using the gateway

| You send | You get |
|---|---|
| `"model": "auto"` or any unknown name | the team's default policy |
| `"model": "cheapest"`, `"fastest"`, `"best"`, or a team's own route name | that policy |
| a real model name (`GET /v1/models`) | that model, the others are fallbacks |
| `"prompt": {"name": "refund-agent", "variables": {"brand": "Tomato"}}` | the live version of a registered prompt |
| `response_format` with a JSON schema | checked JSON, repaired once if wrong |
| header `X-Tomato-Chaos: fail-provider=groq` | that provider fails for this request |
| header `X-Tomato-Cache: off` | no cache for this request |

Answers carry `x-tomato-provider`, `-model`, `-cache`, `-fallback`, `-cost-inr` and `-request-id`. Errors use OpenAI's format:
`invalid_api_key` 401, `rate_limit_exceeded` and `budget_exceeded` 429, `blocked_topic` 400, `schema_validation_failed` 502,
`all_providers_failed` 503.

MCP: `claude mcp add --transport http tomato $URL/mcp`, then ask "which team spent the most yesterday?"

## Results

Measured on 26 and 27 Dec 2026 on a laptop (i9-11900H, Docker Desktop). In the load test, overhead is the time the gateway adds to the first token.
On the dashboard it is the total time minus the time spent on providers.

| Check | Result |
|---|---|
| Load test, 27 Dec, 50 streams at once, fake providers, two runs | 939 requests, 0 errors, overhead p50 6 ms, p95 15 to 16 ms |
| Limited to 0.1 CPU and 512 MB like the free host, fake providers | one at a time p95 3 ms; five at once p95 456 ms |
| Real Groq and Gemini, one container, 26 Dec | 34 of 34 contract tests, 10 of 10 real-provider tests, overhead p95 7 ms |
| Real Groq, Gemini and OpenRouter, local stack, 27 Dec | 15 of 15 real-provider tests; with the Groq and Gemini keys broken, OpenRouter answered |
| Live link, 26 Dec, real Groq and Gemini | 34 of 34 contract tests; overhead p95 26 ms over 30 requests, 62 ms over a whole day on the dashboard |

Evals on real models (run 2 on the live `/evals` page, 27 Dec, 10 cases per cell, so a direction and not a proof). Version 2 writes the refund rules into
the prompt, which makes it longer and about twice as expensive.

| Model | v1 accuracy | v2 accuracy | v1 cost | v2 cost |
|---|---|---|---|---|
| gemini-3.1-flash-lite | 70% | 100% | ₹0.012 | ₹0.028 |
| openai/gpt-oss-20b | 60% | 90% | ₹0.029 | ₹0.047 |

## Known limits

- A stream cannot switch provider after its first bytes. It ends with a `stream_interrupted` event.
- The cache prefers a miss to a wrong answer, so "money back" does not find "refund". It still treats "for me" and "for you"
  as the same.
- Gemini sometimes stalls. We give up after 8 s and try again, so a few answers take about 10 s. If a provider hangs
  completely, the first request waits up to 28 s before the other provider gets it. The limit is for the first piece of an
  answer, so long answers are fine.
- Nemotron 3.5 Lightning is the cheapest model, so "cheapest" starts with it, but it is a small one. Both Nemotrons missed 3 of 4
  political questions as topic judges, so the topic check never uses them. Three Groq models and Gemini 3.1 Flash Lite got 6 of 6 test questions right.
- We tried three more free OpenRouter models and left them out: INTELLECT-4 (2 of 8 calls got through), Nemotron 3 Ultra
  (0 of 7) and Perplexity Decider (not a chat model).
- OpenRouter's free models may log prompts or use them for training. Redaction runs first, but it does not detect names and addresses.
- The free host has a tenth of a CPU: bursts wait in line, as the table shows.
- Render sleeps after 15 idle minutes, and waking takes about a minute. UptimeRobot asks `/healthz` every 5 minutes to
  prevent that. A GitHub Action is only the spare, because GitHub runs its schedule every few hours, not every 10 minutes.
- The free quotas add up to about 86 provider calls a minute. Above that, callers get a clear 503. A team with blocked
  topics uses two calls per request.
- The topic check reads every user message in the chat, so a chat that once asked about a blocked topic stays blocked.
- A slow regular expression in a caller's JSON schema (`^(a+)+$`) is stopped after one second, but that second is lost for
  everybody in the same process.
- Shadow traffic doubles the provider calls of the share it copies.

## AI usage log

The code, tests and docs were written with Claude Code (Anthropic), directed by me. Commits name the model that helped.

| When | Tool | Used for |
|---|---|---|
| 23 Dec | Claude Code (Opus 5.6, Sonnet 5.6) | plan, gateway, control plane, refund agent, tests, one-container build |
| 24 Dec | Claude Code (Opus 5.5) | deployment, A/B routing, shadow traffic, checks on the live link |
| 26 Dec | Claude Code (Opus 5.6) | rewrite for speed and size, new website design, browser tests, docs |
| 26 Dec | CodeRabbit | review of that rewrite: 9 findings, all fixed |
| 26 Dec | Claude Code (Opus 5.6), two agents | critique of every page and a style study, then the current minimal design |
| 26 Dec | Claude Code (Opus 5.6), one agent | audit of the whole project against the brief, then fixes for its main findings |
| 27 Dec | Claude Code (Opus 5.6) | OpenRouter as a third provider, with a check of five of its free models |
| 27 Dec | Claude Code (Opus 5.6) | second audit by attacking the running system, then fixes, each with a test |

At runtime the platform itself calls Groq, Gemini and OpenRouter, and runs the MiniLM embedding model locally.
