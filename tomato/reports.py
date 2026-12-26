"""Read-only queries over the traces. Used by the dashboard, the JSON API and the MCP server."""

from .limits import month_start

# The same formulas everywhere: totals, per team, per model and per A/B arm.
# Latency and rates count answered requests only: a 429 returned in 2 ms would make the numbers look too good.
# Errors are our failures (5xx). Refusals (4xx: limits, budgets, blocked topics) are counted on their own.
METRICS = """count(*) AS requests,
    coalesce(percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200), 0) AS p50_ms,
    coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200), 0) AS p95_ms,
    coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms - provider_ms) FILTER (WHERE status = 200), 0)
        AS overhead_p95_ms,
    coalesce(percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms - provider_ms) FILTER (WHERE status = 200), 0)
        AS overhead_p50_ms,
    coalesce(avg((status >= 500)::int), 0)::float AS error_rate,
    count(*) FILTER (WHERE status BETWEEN 400 AND 498) AS refused,
    count(*) FILTER (WHERE status >= 500) AS failed,
    count(*) FILTER (WHERE status = 200 AND cache_hit) AS from_cache,
    count(*) FILTER (WHERE status = 200 AND fallback AND NOT cache_hit) AS by_fallback,
    count(*) FILTER (WHERE status = 200 AND NOT fallback AND NOT cache_hit) AS served,
    coalesce(avg(cache_hit::int) FILTER (WHERE status = 200), 0)::float AS cache_hit_rate,
    coalesce(avg(fallback::int) FILTER (WHERE status = 200), 0)::float AS fallback_rate,
    coalesce(sum(cost_inr), 0) AS spend_inr,
    coalesce(avg(cost_inr) FILTER (WHERE status = 200), 0) AS avg_cost_inr,
    coalesce(sum(prompt_tokens + completion_tokens), 0) AS tokens"""
RECENT = "FROM traces x JOIN teams t ON t.id = x.team_id WHERE ts > now() - make_interval(hours => $1) "

TRACE_LIST = ("SELECT x.id::text, x.ts, t.name AS team, x.route, x.policy, x.provider, x.model, x.status, x.error, "
              "x.prompt_tokens, x.completion_tokens, x.cost_inr, x.latency_ms, x.provider_ms, x.cache_hit, x.fallback, "
              "x.repaired, x.streamed, x.ab_variant, x.prompt_ref, x.trace_group, x.attempts, x.request_text, x.response_text "
              "FROM traces x JOIN teams t ON t.id = x.team_id ")


async def rows(db, sql, *args):
    return [dict(row) for row in await db.fetch(sql, *args)]


async def stats(db, hours):
    # Eval runs pin one model and never fall back, so a used-up free quota fails them. They are not team traffic.
    totals = await db.fetchrow(f"SELECT {METRICS}, avg((t.name LIKE 'eval-%')::int)::float AS test_requests "
                              f"{RECENT} AND t.name <> 'evals'", hours)
    return {
        "hours": hours, **dict(totals),
        "spend_by_team": await rows(db, f"SELECT t.name AS team, t.name ~ '^(eval|visitor)-' AS test, {METRICS} {RECENT} "
                                        "GROUP BY t.name ORDER BY spend_inr DESC, requests DESC LIMIT 100", hours),
        "by_model": await rows(db, f"SELECT provider, model, {METRICS} {RECENT} AND model IS NOT NULL "
                                   "GROUP BY provider, model ORDER BY requests DESC", hours),
        "ab_tests": await ab_tests(db, hours)}


async def ab_tests(db, hours):
    return await rows(db, f"SELECT t.name AS team, t.ab_model, t.ab_percent, ab_variant AS variant, {METRICS}, "
                          f"string_agg(DISTINCT model, ', ') AS models {RECENT} AND ab_variant IS NOT NULL "
                          "GROUP BY t.id, ab_variant ORDER BY t.id DESC, ab_variant LIMIT 100", hours)


# What the home page proves with real requests: (feature, which traces show it, what happened to them).
PROOFS = (
    ("Fallback", "fallback AND status = 200 AND NOT cache_hit", "answered by another model after the first choice failed"),
    ("Semantic cache", "cache_hit", "answered without calling a provider"),
    ("Personal data", r"request_text ~ '\[(PHONE|EMAIL|AADHAAR|PAN)\]'", "had a phone, email, Aadhaar or PAN number removed"),
    ("Blocked topics", "error = 'blocked_topic'", "refused before an answer was generated"),
    ("Monthly budgets", "error = 'budget_exceeded'", "refused because they did not fit in the budget"),
    ("Rate limits", "error = 'rate_limit_exceeded'", "refused because the team sent too many in a minute"),
    ("Streaming", "streamed AND status = 200", "streamed word by word"),
    ("Checked JSON", "repaired", "had their JSON repaired to match the schema"),
    ("Prompt registry", "prompt_ref IS NOT NULL", "used a named prompt version"),
    ("A/B tests", "ab_variant = 'B'", "went to the test model"))


async def proofs(db, hours):
    """[{name, count, what, id}]: how often each feature acted, and the latest trace that shows it."""
    columns = ", ".join(f"count(*) FILTER (WHERE {test}) AS n{i}, "
                        f"(array_agg(x.id::text ORDER BY ts DESC) FILTER (WHERE {test}))[1] AS id{i}"
                        for i, (_, test, _) in enumerate(PROOFS))
    found = await db.fetchrow(f"SELECT {columns} {RECENT}", hours)
    return [{"name": name, "count": found[f"n{i}"], "what": what, "id": found[f"id{i}"]}
            for i, (name, _, what) in enumerate(PROOFS)]


async def spent_this_month(db):
    """{team_id: (inr, tokens)}. Read from the traces, so it is right even after Redis lost its counters."""
    found = await db.fetch("SELECT team_id, sum(cost_inr) AS inr, sum(prompt_tokens + completion_tokens) AS tokens "
                           "FROM traces WHERE ts >= $1 GROUP BY team_id", month_start())
    return {row["team_id"]: (row["inr"], row["tokens"]) for row in found}


async def latency_over_time(db, hours, buckets=24):
    found = {r["age"]: r for r in await rows(
        db, f"SELECT floor(extract(epoch FROM now() - ts) / $2)::int AS age, {METRICS} {RECENT} AND status = 200 "
            "GROUP BY age", hours, hours * 3600 / buckets)}
    return [found.get(age, {"requests": 0}) for age in range(buckets - 1, -1, -1)]  # oldest first


# The filters above the trace list.
SHOW = {"all": "true", "fallback": "x.fallback AND x.status = 200 AND NOT x.cache_hit", "cache": "x.cache_hit",
        "refused": "x.status BETWEEN 400 AND 498", "failed": "x.status >= 500"}


async def traces(db, group=None, team=None, limit=100, hide_tests=False, show="all"):
    # hide_tests leaves out the eval-... teams made by POST /api/eval/team, and the calls of eval runs (team evals).
    return await rows(db, TRACE_LIST + "WHERE ($1::text IS NULL OR x.trace_group = $1) "
                      "AND ($2::text IS NULL OR t.name = $2) AND NOT ($4 AND t.name ~ '^eval(-|s$)') "
                      f"AND {SHOW[show]} "
                      "ORDER BY x.ts DESC LIMIT $3", group, team, limit, hide_tests)


async def trace(db, id):
    return next(iter(await rows(db, TRACE_LIST + "WHERE x.id = $1", id)), None)


async def eval_report(db, run_id):
    run = await db.fetchrow("SELECT * FROM eval_runs WHERE id = $1", run_id)
    if run is None:
        return None
    # A failed call is not a wrong answer, so it counts in "errors" and not in the accuracy.
    summary = await rows(db, """
        SELECT version, model, count(*) AS items, avg(correct::int) FILTER (WHERE error IS NULL)::float AS accuracy,
               avg(latency_ms) FILTER (WHERE error IS NULL) AS avg_latency_ms, sum(cost_inr) AS cost_inr,
               count(error) AS errors
        FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY model, version""", run_id)
    results = await rows(db, "SELECT version, model, item, output, correct, error FROM eval_results "
                             "WHERE run_id = $1 ORDER BY item, model, version", run_id)
    return {**dict(run), "summary": summary, "results": results}


async def prompt_scores(db):
    """{(prompt, version): (share of right answers, answers)} over all eval runs."""
    found = await db.fetch("SELECT prompt_name, version, avg(correct::int)::float AS accuracy, count(*) AS answers "
                           "FROM eval_results r JOIN eval_runs e ON e.id = r.run_id WHERE r.error IS NULL "
                           "GROUP BY prompt_name, version")
    return {(row["prompt_name"], row["version"]): (row["accuracy"], row["answers"]) for row in found}


async def shadow_report(db, hours):
    """Live model versus candidate, per team. Speed and cost compare only the copies that were answered."""
    return await rows(db, """
        SELECT t.name AS team, live_model, s.shadow_model, count(*) AS requests, count(*) FILTER (WHERE status = 200) AS answered,
               avg(live_ms) FILTER (WHERE status = 200) AS live_avg_ms, avg(shadow_ms) FILTER (WHERE status = 200) AS shadow_avg_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY live_ms) FILTER (WHERE status = 200) AS live_p95_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY shadow_ms) FILTER (WHERE status = 200) AS shadow_p95_ms,
               coalesce(avg(live_cost_inr) FILTER (WHERE status = 200), 0) AS live_avg_cost_inr,
               coalesce(avg(shadow_cost_inr) FILTER (WHERE status = 200), 0) AS shadow_avg_cost_inr,
               avg(similarity) AS avg_similarity, avg(same_answer::int) FILTER (WHERE status = 200)::float AS same_answer_rate
        FROM shadow_runs s JOIN teams t ON t.id = s.team_id WHERE ts > now() - make_interval(hours => $1)
        GROUP BY t.name, live_model, s.shadow_model ORDER BY requests DESC LIMIT 50""", hours)


async def shadow_runs(db, team=None, limit=30):
    return await rows(db, "SELECT s.*, t.name AS team FROM shadow_runs s JOIN teams t ON t.id = s.team_id "
                          "WHERE ($1::text IS NULL OR t.name = $1) ORDER BY ts DESC LIMIT $2", team, limit)
