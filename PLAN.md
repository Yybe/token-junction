# Tomato AI Platform: implementation plan

**Goal:** one public URL that passes the Round 2 contract tests, with code small enough to explain line by line.

**Architecture:** one Python package (`tomato/`), one Docker image, five processes started with different commands.
Caddy puts them behind one URL. Postgres holds everything durable; Redis holds everything hot and short-lived.

```
client ── Caddy ──┬─ /v1/*     gateway        (hot path) ── LLM providers
                  ├─ /agent*   refund-agent   ── calls gateway like any other team
                  └─ /*        control-plane  (admin UI, prompt registry, dashboard, /api/eval/*)
gateway ── Redis Stream ── trace-worker ── Postgres
control-plane ── eval_runs table ── eval-worker ── gateway
```

**Stack:** Python 3.12, FastAPI, httpx, asyncpg, redis-py, fastembed (local embeddings), Postgres 16 + pgvector, Redis 7, Caddy.

## Constraints from the brief

- `POST /v1/chat/completions`, `Authorization: Bearer`, `stream: true`, tools.
- `X-Tomato-Chaos: fail-provider=<name>` makes that provider fail for that request only.
- `POST /api/eval/team {rpm?, budget_inr?, blocked_topics?}` returns `{"api_key"}`. `GET /api/eval/providers` returns `{"providers": [...]}`.
- Unknown model names (`auto`) route by team policy.
- At least 2 real providers. Public repo.

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Hot path | auth, RPM, budget, redact, blocked topics, cache, provider | cheap checks first; nothing after the last byte blocks the caller |
| 429 vs 5xx | 429 puts one model on cooldown; 5xx/timeout retries once, then counts toward the provider's breaker | "full" is not "broken" |
| Breaker | in Redis, per provider: 5 failures in 60 s opens for 30 s, then one probe | shared by all gateway replicas, visible in the UI |
| Chaos | goes through the real failure path, but its breaker is scoped to the calling team | a test header must not hurt other teams |
| Budget | in-flight cost is reserved, real cost from provider usage replaces it | concurrent calls cannot blow through the budget |
| Cache | exact scope match (system prompt, history, params) + cosine on the last question + number/negation/name guard; PII requests never cached | a wrong answer is worse than a miss |
| JSON schema | gateway validates, one repair call, buffered when streaming | same behaviour on every provider |
| Prompt registry | request sends `prompt: {name, variables}`; gateway reads the live version from Postgres | promote is one UPDATE, no deploy |

## Tasks (each ends with a passing check and a commit)

- [x] 1. Compose stack, schema, mock provider, contract tests (failing)
- [x] 2. Gateway: keys, non-stream, stream, tools (M1)
- [x] 3. Routing, retry, fallback, breaker, chaos (M2)
- [x] 4. RPM, ₹ and token budgets, usage accounting (M3)
- [x] 5. PII, blocked topics, schema repair (M5)
- [x] 6. Semantic cache (M4)
- [x] 7. Trace stream, worker, dashboard (M7)
- [x] 8. Prompt registry, datasets, eval worker, promote (M6)
- [x] 9. Refund agent (M8)
- [x] 10. Admin UI (G1), load test (G2, laptop numbers; repeat on the server), README, WALKTHROUGH
- [x] 11a. Real Groq and Gemini locally, free-tier caps, one-container build for a free host
- [x] 11b. Deploy (Render free + Supabase), contract tests against the live URL
- [x] 12. MCP server and Hindi PII done
- [x] 13. Shadow traffic (G3): copy after the answer, compare on /shadow; budget warnings; UI redesign

## Things the brief implies but does not say

- Provider dies mid-stream: cannot fall back after bytes are sent, so end with an SSE error event.
- Client disconnects mid-stream: tokens used so far are still charged.
- Two users ask the same thing with different phone numbers: after redaction the text is identical, so it must not be cached.
- `rpm: 0` or `budget_inr: 0` means "blocked", not "unlimited".
- All providers down: return a clean OpenAI-shaped 503, not a stack trace.
