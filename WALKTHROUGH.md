# Walkthrough notes

Read `tomato/gateway.py` top to bottom first: `chat_completions` → `handle` → `answer` or `relay`.

## Where does the hot path end?

At the last byte to the caller. In order: key → requests per minute → budget → prompt + redaction → blocked topics
→ cache → provider. (`handle` in `gateway.py`)

- Before the answer is complete we do one more thing: `limits.settle` books the real cost in Redis (about 0.2 ms).
  It stays on the hot path on purpose, so the next request already sees the new spend.
- The trace and the cache write run as background tasks (`tracing.in_background`). The trace goes to a Redis Stream,
  `trace_worker.py` writes it to Postgres. If Postgres is slow, traces wait in Redis and callers notice nothing.
- The worker acknowledges a message only after the insert. A crash means "read again", and the trace id as primary key
  makes the second insert a no-op.
- Honest weak spot: a trace is lost if the gateway process dies between the answer and the Redis write.

## How does the circuit breaker open and close?

`breaker.py`, one per provider, state in Redis so all gateway workers agree.

- **Closed → open:** 5 failures (5xx, timeout, connection error, bad provider key) with no success in between.
  The counter expires 60 s after the last failure.
- **Open:** the provider is skipped for 30 s. Callers go straight to the next one instead of waiting for a dead one.
- **Half-open:** after 30 s, `SET NX` on the probe key lets exactly one request through.
  It works: closed. It fails: open for another 30 s.
- **429 does not count.** The provider is healthy, we are just over its limit. That one *model* rests for `Retry-After`
  (`cooldown:` key), while other models of the provider stay in use.
- **Chaos header:** uses the same code path but its own breaker per team (`chaos-<team>:<provider>`).
  Otherwise one team's test header would switch off a healthy provider for everyone.
- If every model is skipped, `router.call` tries the skipped ones anyway. A doubtful provider beats a sure error.

Retries: one extra try after about 0.2 s with random jitter, then fallback. The first try accepts 8 s of silence, the
second 20 s. Real Gemini calls sometimes hang and work at once when repeated, so giving up early is faster.

Free-tier caps (`limits.take_model_quota`) are checked before every real call, also in the last-resort round.

## How do you stop the cache from serving a wrong answer?

`cache.py`. Similarity alone is not enough: "Is Python fast?" and "Is Python slow?" score 0.93. So there are four gates:

1. **Same team, same scope.** The scope is a hash of everything except the last question: system prompt, history,
   model, temperature, response format, prompt version. Any difference is a different cache.
2. **Similarity** above the team's threshold (default 0.85).
3. **`same_question` compares the words.** A swapped word (fast/slow, Austria/Australia, 2018/2022) is a miss.
   An added number or "not" is a miss. Other added words need 0.92 (tea and green tea score 0.90).
   With words like "to" or "before", the order must match (INR to USD).
4. **Never cached:** requests with tools, with images, with personal data, and answers that were cut off.
   Personal data matters most: after redaction, "status for 98765…" and "status for 91234…" are the same text.

The price is a lower hit rate: "money back" and "refund" is a miss. We chose that, a miss costs a rupee fraction,
a wrong answer costs trust. Entries also expire (TTL per team, default 1 hour).

## What breaks first at 10x traffic?

1. **Provider quotas.** Groq's free tier gives 10 requests per minute and 100 per day per model. This breaks long before
   our code does. Fix: paid tiers.
2. **Gateway CPU.** The embedding costs about 9 ms of CPU per uncached request, by far our biggest cost. More workers and
   machines work right away, because all shared state is in Redis. Next step: move embeddings to their own service.
3. **Postgres cache search.** It compares every row in one team + scope. Fine for thousands of rows; a team with
   100,000 cached questions under one system prompt would need an HNSW index.
4. **The single trace worker.** Traces queue up in Redis, capped at about 100,000, then the oldest are dropped.
   Fix: more workers in the same consumer group, each with its own name.
5. **Redis is a single point of failure.** Without it we cannot check limits, so requests fail. We prefer that to
   unlimited spend. Fix: a replica with failover.

## Other likely questions

- **Budgets with parallel requests?** `limits.py` reserves an estimate in Redis in one Lua script, then `settle`
  replaces it with the provider's token count. Without the reservation, 100 parallel calls could all pass the check.
- **Why a sliding window for requests per minute?** A counter per clock minute allows double the limit around :00.
- **What if Redis loses its data?** The spend counter is rebuilt from the traces table (`limits.reserve`).
- **Where is personal data removed?** Once, before anything else sees the text, so provider, cache and traces all get
  the clean version. It is not put back into the answer. Names and addresses are not detected, only the four patterns.
- **How are blocked topics found?** First a keyword check, then a small LLM call, because "who should I vote for"
  never says "politics". That call is paid by the team and only happens for teams that block topics.
- **Why check JSON ourselves?** Providers support different schema subsets. One check in the gateway behaves the same
  everywhere, and the repair call shows the model its exact mistake.
- **How does promotion work without a deploy?** The gateway reads the live version from Postgres on each use.
  Promoting updates one row in `live_prompts`.
- **Can the refund agent be tricked?** It can be talked into *asking* for a refund. `issue_refund` checks age, amount and
  status in code and takes the amount from the database. The primary key on `refunds` blocks a second refund.
- **How does A/B routing work?** `choose_ab_arm` in `gateway.py`, before the budget check. With the team's share it
  moves the test model to the front of the candidate list (arm B); otherwise the policy order stands (arm A). Only the
  first choice changes, so arm B keeps every fallback and the chaos tests still pass. The arm goes into the trace, and
  `reports.ab_tests` groups live traces by arm. Online metrics = measured on real traffic, not on a dataset like evals.
  It costs no extra provider calls, unlike shadow traffic, which doubles them for the share it copies.
- **How does shadow traffic work (G3)?** `Call.finish` in `gateway.py`, after the answer is complete. `shadow.wanted`
  decides: the team has a shadow model, the share matches, the request was answered by a provider (not the cache, not an
  eval), and fewer than two shadow calls are running (else skip, never queue). `shadow.run` then sends the already
  redacted request to the shadow model, outside the hot path, and writes a row to `shadow_runs`: both latencies, both
  costs, identical-answer flag and the cosine similarity of the two answers' embeddings. Shadow calls take our free-quota
  cap but no team budget, and never touch the breaker, so a bad candidate cannot hurt live traffic. `reports.shadow_report`
  groups it per team; `/shadow` shows the verdict (faster, cheaper, answers agree) and the answer pairs side by side.
  Difference from A/B: A/B changes who answers real users; shadow only watches.
- **Why do evals skip cache and fallback?** Otherwise a run for model A might measure model B or an old answer.
