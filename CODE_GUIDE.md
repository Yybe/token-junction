# Code guide: the whole project in plain words

Read this first if you want to understand every file. `WALKTHROUGH.md` answers the hard "why" questions;
this guide answers "what is where, and what happens in what order".

## 1. The idea in one paragraph

40 product teams want to use LLMs. Instead of each team calling Groq or Gemini directly, they all call **our gateway**
with their own API key. The gateway decides which model answers, stops teams that send too much or spend too much,
removes personal data, refuses blocked topics, reuses answers from a cache, and writes a **trace** (a log line) for
every request. A small web app (the **control plane**) lets an admin manage teams and prompts and shows a dashboard.
A **refund agent** is a demo app that uses the gateway like any other team.

## 2. The five services

| Service | File | Started by | What it does |
|---|---|---|---|
| gateway | `tomato/gateway.py` | `uvicorn tomato.gateway:app` | answers `POST /v1/chat/completions` |
| control plane | `tomato/control.py` | `uvicorn tomato.control:app` | web pages, admin forms, test hooks, MCP |
| trace worker | `tomato/trace_worker.py` | `python -m tomato.trace_worker` | copies traces from Redis into Postgres |
| eval worker | `tomato/eval_worker.py` | `python -m tomato.eval_worker` | runs prompt tests (evals) in the background |
| refund agent | `tomato/agent.py` | `uvicorn tomato.agent:app` | demo customer-support bot |

Locally, `docker-compose.yml` starts each one in its own container, and Caddy (`Caddyfile`) sends each URL to the
right one. On Render (free plan) we get only one small container, so `tomato/all_in_one.py` starts all five inside one
process and does Caddy's job itself (`service_for` picks the service from the URL path).

Two databases:
- **Postgres** keeps what must survive: teams, keys, prompts, traces, cache entries. Tables are in `tomato/schema.sql`.
- **Redis** keeps fast, short-lived counters: requests per minute, money spent, breaker state, the trace queue.

## 3. One request, step by step

Follow this with `tomato/gateway.py` open. The function names are the ones in the file.

1. **`chat_completions`**: reads the `Authorization: Bearer <key>` header. `teams.find_by_key` hashes the key and
   finds the team (kept in memory for 5 seconds). Unknown key: 401.
2. **`read_body`**: checks the JSON against `request_format.py` (a Pydantic model). Bad body: 400.
3. **`Call(...)`**: one object that collects everything about this request (team, model, cost, attempts).
   At the end it becomes the trace.
4. **`handle`** runs the checks, cheapest first:
   1. **Requests per minute**: `limits.take_request_slot` (a Lua script in Redis, so it is atomic). Over: 429.
   2. **Model list**: `router.candidates` sorts all models by the team's policy (`cheapest`, `fastest`, `best`).
      `choose_ab_arm` may move the A/B test model to the front.
   3. **Budget**: `limits.reserve` adds the estimated cost to a "reserved" counter, only if spent + reserved is still
      under the budget. Over: 429 `budget_exceeded`.
   4. **Prompt registry**: `prompts.apply` turns `"prompt": {"name": ...}` into a system message from Postgres.
   5. **Personal data**: `guardrails.redact_messages` replaces phone, email, Aadhaar and PAN with `[PHONE]` etc.
      From here on, nobody (provider, cache, trace) sees the real values.
   6. **Blocked topics**: `check_topics` first looks for the word, then asks a small LLM "is this about X?". Yes: 400.
   7. **Cache**: `cache.lookup` searches earlier answers of the same team with similar meaning. Hit: answer at once.
   8. **Provider**: `complete` (normal), `relay` (streaming) or `complete_with_schema` (JSON output).
5. **`router.call`** tries models in order. For each model: skip it if it is resting (`cooldown`) or its breaker is
   open, or its free quota is used up. Otherwise send. On 429: rest that model, try the next. On 5xx or timeout: retry
   once, then the next model. The first success wins.
6. **`Call.finish`**: `limits.settle` swaps the estimated cost for the real cost. `tracing.emit` puts the trace on a
   Redis stream. The trace worker writes it to Postgres a moment later. If the team runs a shadow test,
   `shadow.wanted` may pick this request, and `shadow.run` sends a copy to the shadow model in the background.

If every model fails, the caller gets 503 `all_providers_failed`, in OpenAI's error format.

## 4. Every file in `tomato/`

| File | Lines | In one sentence |
|---|---|---|
| `gateway.py` | ~420 | the hot path described above |
| `router.py` | ~100 | picks the model order and tries models with retry, fallback, cooldown and breaker |
| `providers.py` | ~110 | sends the HTTP request to Groq or Gemini, normal or streaming, and turns failures into `ProviderError` |
| `breaker.py` | ~50 | circuit breaker per provider: 5 failures = stop using it for 30 s, then one test request |
| `limits.py` | ~100 | requests per minute, monthly ₹/token budgets, our own free-quota caps per model |
| `cache.py` | ~100 | semantic cache: embeddings (fastembed, local, free) + word checks so "Austria" never matches "Australia" |
| `guardrails.py` | ~130 | PII redaction, blocked-topic checks, JSON-schema checking and the one repair call |
| `prompts.py` | ~50 | prompt versions with `{{variables}}`; "promote" changes which version is live |
| `teams.py` | ~35 | API keys (only the hash is stored) and the team lookup |
| `config.py` | ~80 | settings from environment variables, and the model catalog with prices and free caps |
| `request_format.py` | ~55 | the allowed shape of a chat request |
| `db.py` | ~20 | opens the Postgres pool and the Redis client |
| `tracing.py` | ~30 | puts traces on the Redis stream; `in_background` runs work after the answer is sent |
| `trace_worker.py` | ~75 | reads the stream in batches of 200 and inserts into Postgres; a bad trace is dropped, not retried forever |
| `reports.py` | ~140 | SQL for the dashboard: p50/p95, error rate, spend per team, A/B arms, eval results, shadow comparison |
| `shadow.py` | ~85 | shadow traffic (G3): copies a share of answered requests to a candidate model after the answer, stores both |
| `control.py` | ~345 | all web pages and admin actions, plus the graders' hooks `/api/eval/team` and `/api/eval/providers` |
| `eval_worker.py` | ~100 | takes queued eval runs from Postgres and asks every dataset question to every version × model |
| `agent.py` | ~130 | refund agent: the LLM picks tools, but the refund rules are checked in Python (`issue_refund`) |
| `mcp_server.py` | ~60 | four read-only tools so Claude can ask "which team spent the most yesterday?" |
| `seed.py` | ~50 | starting data: two internal teams, prompts, eval dataset, five mock orders |
| `all_in_one.py` | ~65 | all services in one process, for the free Render container |
| `schema.sql` | ~140 | every table; safe to run on every start |
| `templates/*.html` | | the web pages (Jinja2) |

## 5. Tests

| Folder | Talks to | How to run | Count |
|---|---|---|---|
| `tests/` | a local stack with **fake** providers (`tests/mock_provider.py`) | `./dev.sh up` then `./dev.sh test` | 104 |
| `tests/test_contract.py` | any URL, also the live link | `BASE_URL=<url> .venv/Scripts/python -m pytest tests/test_contract.py -n 2` | 34 (part of the 104) |
| `tests_real/` | **real** Groq and Gemini (uses free quota) | `./dev.sh real-up && ./dev.sh real` | 22 |

The fake provider reacts to magic words in the question, for example `STALL` (hangs once) or `GOOD:{...}` (bad JSON
first). Read the top of `tests/mock_provider.py` for the full list.

## 6. Words used in the code

| Word | Meaning |
|---|---|
| policy | how models are ordered: `cheapest`, `fastest` or `best` |
| route | a name a team made up (like `support-chat`) that maps to a policy |
| fallback | the first model failed, a later one answered |
| cooldown | one model got 429 from the provider and rests for a few seconds |
| breaker | stops sending to a provider that keeps failing |
| chaos | test header `X-Tomato-Chaos: fail-provider=groq` that fakes an outage for one request |
| reserve / settle | book an estimated cost before the call, replace it with the real cost after |
| scope (cache) | hash of everything except the last question; only answers with the same scope can be reused |
| trace | one row in `traces` per request: who, which model, cost, time, every attempt |
| trace group | ties together the several calls of one agent run |
| eval | a test of prompt versions × models on a dataset with known right answers |
| arm A / B | in an A/B test, A is the normal choice and B is the test model |
| shadow model | a candidate model that gets a copy of some live requests after the answer; its answer is only compared, never returned |
| hot path | the steps between receiving a request and sending the last byte back |
