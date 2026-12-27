# Architecture

One Python package (`tomato/`), five small services, Postgres for what must survive, Redis for what is hot.

```mermaid
flowchart LR
  client([Team's app]) -->|/v1/*| gateway
  agent[refund agent] -->|same API as any team| gateway
  gateway -->|HTTP| providers([Groq, Gemini, OpenRouter])
  gateway <-->|limits, budgets, breaker| redis[(Redis)]
  gateway <-->|keys, prompts, cache| postgres[(Postgres)]
  gateway -.->|trace, after the answer| redis
  redis -.-> traceworker[trace worker] --> postgres
  admin([Browser or MCP client]) --> control[control plane] <--> postgres
  postgres -.->|queued runs| evalworker[eval worker] --> gateway
```

Dotted lines run in the background: no caller waits for them.

| Service | File | Job |
|---|---|---|
| gateway | `gateway.py` | the hot path: answers `POST /v1/chat/completions` |
| control plane | `control.py` | web pages, teams, keys, prompts, graders' hooks, MCP |
| trace worker | `trace_worker.py` | copies traces from a Redis Stream to Postgres in batches |
| eval worker | `eval_worker.py` | runs a dataset through prompt versions and models |
| refund agent | `agent.py` | the reference app; knows only the gateway's URL and its own key |

Locally each service has its own container behind Caddy. The free host gives us one small container, so
`all_in_one.py` runs the same five services in one process.

## Read the code in this order

1. `gateway.py`: `chat_completions`, then `handle`. This is the whole story of a request.
2. `router.py` and `breaker.py`: which model answers, and what happens when it fails.
3. `limits.py`: requests per minute, budgets, and our own caps that keep us on the free tiers.
4. `cache.py` and `guardrails.py`: when an answer may be reused, what is removed, what is refused.
5. `control.py`, `reports.py` and `pages.py`: the endpoints, the SQL, and how a trace becomes a drawn route.

The rest is small: `providers.py` (HTTP to the LLM providers), `prompts.py`, `teams.py`, `tracing.py`, `shadow.py`,
`config.py` (settings and model catalog), `request_format.py`, `seed.py` (demo data), `mcp_server.py`, `db.py`.

## One request

`key → requests per minute → budget → prompt and redaction → blocked words → cache → topic check → provider`

1. **Key.** Only a hash of each key is stored. The team is kept in memory for 5 seconds.
2. **Requests per minute.** A sliding window in Redis. A counter per clock minute would allow double around :00.
3. **Budget.** The estimated cost is reserved, then replaced by the real cost. Without the reservation, 100 parallel
   calls could all pass the check.
4. **Prompt and redaction.** The prompt registry fills in the live version. Then phone, email, Aadhaar and PAN are
   removed, so the provider, the cache and the traces only ever see the clean text.
5. **Blocked topics.** First the word itself, later a small LLM call, because "who should I vote for" never says "politics".
   Both read all user messages and the prompt variables, so the question cannot hide in an earlier message.
   Models marked `can_check_topics=False` in `config.py` never do the LLM check, because they get it wrong too often.
   If the answer is neither yes nor no, a second model is asked. If that is unclear too, the caller gets a 503, not a guess.
6. **Cache**, then **provider** with retry and fallback.

### Where does the hot path end?

At the last byte to the caller. One thing happens just before it: the real cost is booked in Redis, so the next request
already sees the new spend. The trace, the cache write and the shadow copy run after it. If Postgres is slow, traces
wait in Redis. Weak spot: a trace is lost if the gateway dies between the answer and the Redis write.

### How does the breaker open and close?

One breaker per provider, stored in Redis so all gateway processes agree.

- **Closed to open:** 5 failures (5xx, timeout, broken connection) without a success in between, each within 60 s of the last.
- **Open:** the provider is skipped for 30 s, so callers do not wait for a dead one.
- **Half-open:** then exactly one request goes through as a probe. It works: closed. It fails: open for 30 s more.
- **Streams count when they end.** One that breaks in the middle is a failure, although its start looked fine.
- **A 429 does not count.** The provider is healthy, only full. That one model rests for `Retry-After`, or for an hour if
  the provider says that the day's quota is used up.
- **Chaos tests** use the same code but a separate breaker per team, so a test header cannot hurt real traffic.
- If every model is skipped, the skipped ones are tried anyway, without asking the breaker. A doubtful provider beats a
  certain error.
- **A provider that hangs** gets 8 s for the first piece of its answer, then 20 s on a second try. We ask for every answer as
  a stream, even if the caller did not, so a long answer is not mistaken for a hanging provider. After that the other provider is next, and the hanging
  one's other models are only the last resort. The clock covers the whole wait, because OpenRouter sends keep-alive bytes
  that would hide a hang from an ordinary HTTP timeout.

### How does the cache avoid wrong answers?

Similarity alone is not safe: "capital of Korea" and "capital of South Korea" score 0.94, as high as an honest rewording.

1. **Same team and same scope.** The scope is a hash of everything except the last question: system prompt, history,
   model, temperature, format, prompt version, blocked topics, A/B arm.
2. **Same important words.** Filler and word endings are ignored, everything else must match: "who was" is not
   "who is", "size S" is not "size M", and "can I cancel" (yes or no) is not "how do I cancel". One extra or swapped word is a miss. The order must match too, except when only two words are left ("reset my password").
3. **Similar meaning.** The embeddings must reach the team's threshold (0.85 by default).
4. **Never cached:** tools, images, personal data, and answers that were cut off. After redaction, "status for 98765…"
   and "status for 91234…" are the same text, so those must never share an answer.

The price is a lower hit rate: "money back" and "refund" is a miss. A miss costs a fraction of a rupee, a wrong answer
costs trust. Gates 1 and 2 are one hash and one indexed query, so a miss computes no embedding at all.

## Data model

| Table | Holds |
|---|---|
| `teams`, `api_keys`, `routes` | settings, hashed keys, a team's own route names |
| `cache_entries` | question, its important words, the answer, expiry |
| `traces` | one row per request: who, which model, tokens, ₹, time, every attempt |
| `prompts`, `live_prompts` | every version of a prompt, and which one is live; promoting updates one row |
| `datasets`, `eval_runs`, `eval_results` | test cases, the job queue, one row per answer |
| `shadow_runs` | live answer and candidate answer side by side |
| `orders`, `refunds`, `escalations` | mock data of the refund agent, and the cases it handed to a human |

Redis: `rpm:*`, `spent:*`, `reserved:*`, `quota:*`, `cooldown:*`, `breaker:*`, `latency:*`, and the trace stream.
If Redis loses its data, the spend is rebuilt from `traces`.

## Trade-offs

| We chose | Instead of | Because |
|---|---|---|
| word match plus embeddings in process | a vector database | the words leave a handful of rows, so there is nothing to search |
| Postgres table and Redis Stream as queues | Kafka or Celery | both databases are there already |
| validating JSON ourselves, one repair call | each provider's schema mode | it behaves the same on every provider |
| failing requests when Redis is down | answering without limits | unlimited spend is worse than an outage |
| no provider switch after the first streamed byte | restarting the answer | a second answer glued to half of the first is garbage |
| server-rendered pages, one small script | a JavaScript framework | no build step, and less to read |
| refund rules in Python | refund rules in the prompt | nobody can talk code into a refund |

**A/B and shadow tests.** A/B changes who answers real users: the test model moves to the front of the list for a share
of requests. A shadow test only watches: the candidate gets a copy after the answer was sent.

## What breaks first at 10x traffic?

1. **Provider quotas.** Groq's free tier allows 100 requests per day per model. Fix: paid tiers.
2. **Gateway CPU.** Python uses one core per process, and every streamed chunk passes through it. More processes or
   machines work at once, because all shared state is in Redis.
3. **The single trace worker.** Traces queue in Redis, capped at about 100,000 (less on the free host, where Redis has
   40 MB). Fix: more workers in the same group, each with its own name instead of the fixed `worker-1`.
4. **Redis and Postgres are single points of failure.** Every request needs Redis for its limits. If it is down,
   callers get a 500. Without Postgres, teams seen before keep working for 15 minutes, without cache and named prompts, and
   their traces wait in Redis. New teams get a 500. Fix: replicas with failover.
