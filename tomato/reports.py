"""Read-only queries over the traces. Used by the dashboard, the JSON API and the MCP server."""

TRACE_LIST = ("SELECT x.id::text, x.ts, t.name AS team, x.route, x.policy, x.provider, x.model, x.status, x.error, "
              "x.prompt_tokens, x.completion_tokens, x.cost_inr, x.latency_ms, x.provider_ms, x.cache_hit, x.fallback, "
              "x.repaired, x.streamed, x.ab_variant, x.prompt_ref, x.trace_group, x.attempts, x.request_text, x.response_text "
              "FROM traces x JOIN teams t ON t.id = x.team_id ")


async def stats(db, hours=24):
    # Latency only counts answered requests: a 429 returned in 2 ms would make the numbers look too good.
    # Errors are our failures (5xx). Refusals (4xx: limits, budgets, blocked topics) are counted on their own.
    totals = await db.fetchrow("""
        SELECT count(*) AS requests,
               coalesce(percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200), 0) AS p50_ms,
               coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200), 0) AS p95_ms,
               coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms - provider_ms)
                        FILTER (WHERE status = 200), 0) AS overhead_p95_ms,
               coalesce(avg((status >= 500)::int), 0)::float AS error_rate,
               count(*) FILTER (WHERE status BETWEEN 400 AND 498) AS refused,
               count(*) FILTER (WHERE status >= 500) AS failed,
               count(*) FILTER (WHERE status = 200 AND cache_hit) AS from_cache,
               count(*) FILTER (WHERE status = 200 AND fallback AND NOT cache_hit) AS by_fallback,
               count(*) FILTER (WHERE status = 200 AND NOT fallback AND NOT cache_hit) AS served,
               coalesce(avg(cache_hit::int) FILTER (WHERE status = 200), 0)::float AS cache_hit_rate,
               coalesce(avg(fallback::int) FILTER (WHERE status = 200), 0)::float AS fallback_rate,
               coalesce(sum(cost_inr), 0) AS spend_inr,
               coalesce(sum(prompt_tokens + completion_tokens), 0) AS tokens
        FROM traces WHERE ts > now() - make_interval(hours => $1)""", hours)
    return {"hours": hours, **dict(totals), "spend_by_team": await spend_by_team(db, hours),
            "by_model": await by_model(db, hours), "ab_tests": await ab_tests(db, hours)}


async def spend_by_team(db, hours=24):
    rows = await db.fetch("""
        SELECT t.name AS team, t.name LIKE 'eval-%' AS test, count(*) AS requests, sum(x.cost_inr) AS spend_inr,
               sum(x.prompt_tokens + x.completion_tokens) AS tokens,
               coalesce(avg(x.cache_hit::int) FILTER (WHERE x.status = 200), 0)::float AS cache_hit_rate,
               avg((x.status >= 500)::int)::float AS error_rate
        FROM traces x JOIN teams t ON t.id = x.team_id
        WHERE x.ts > now() - make_interval(hours => $1)
        GROUP BY t.name ORDER BY spend_inr DESC, requests DESC LIMIT 100""", hours)
    return [dict(r) for r in rows]


async def by_model(db, hours=24):
    rows = await db.fetch("""
        SELECT provider, model, count(*) AS requests, sum(cost_inr) AS spend_inr,
               percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms
        FROM traces WHERE model IS NOT NULL AND ts > now() - make_interval(hours => $1)
        GROUP BY provider, model ORDER BY requests DESC""", hours)
    return [dict(r) for r in rows]


async def ab_tests(db, hours=24):
    """Online metrics per A/B arm, from live traffic. Same formulas as the dashboard totals."""
    rows = await db.fetch("""
        SELECT t.name AS team, t.ab_model, t.ab_percent, x.ab_variant AS variant, count(*) AS requests,
               coalesce(percentile_cont(0.50) WITHIN GROUP (ORDER BY x.latency_ms) FILTER (WHERE x.status = 200), 0) AS p50_ms,
               coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY x.latency_ms) FILTER (WHERE x.status = 200), 0) AS p95_ms,
               avg((x.status >= 500)::int)::float AS error_rate,
               coalesce(avg(x.cost_inr) FILTER (WHERE x.status = 200), 0) AS avg_cost_inr,
               coalesce(avg(x.cache_hit::int) FILTER (WHERE x.status = 200), 0)::float AS cache_hit_rate,
               coalesce(avg(x.fallback::int) FILTER (WHERE x.status = 200), 0)::float AS fallback_rate,
               string_agg(DISTINCT x.model, ', ') AS models
        FROM traces x JOIN teams t ON t.id = x.team_id
        WHERE x.ab_variant IS NOT NULL AND x.ts > now() - make_interval(hours => $1)
        GROUP BY t.name, t.ab_model, t.ab_percent, x.ab_variant ORDER BY t.name, x.ab_variant""", hours)
    return [dict(r) for r in rows]


async def latency_over_time(db, hours=24, buckets=24):
    rows = await db.fetch("""
        SELECT floor(extract(epoch FROM now() - ts) / $2)::int AS age,
               percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95, count(*) AS requests
        FROM traces WHERE status = 200 AND ts > now() - make_interval(hours => $1) GROUP BY age""",
                          hours, hours * 3600 / buckets)
    found = {r["age"]: r for r in rows}
    return [dict(found[age]) if age in found else {"age": age, "p50": None, "p95": None, "requests": 0}
            for age in range(buckets - 1, -1, -1)]  # oldest first


async def traces(db, group=None, team=None, limit=100, hide_tests=False):
    # Teams made by POST /api/eval/team are named eval-...; hide_tests leaves them out.
    rows = await db.fetch(TRACE_LIST + "WHERE ($1::text IS NULL OR x.trace_group = $1) "
                          "AND ($2::text IS NULL OR t.name = $2) AND NOT ($4 AND t.name LIKE 'eval-%') "
                          "ORDER BY x.ts DESC LIMIT $3", group, team, limit, hide_tests)
    return [dict(r) for r in rows]


async def trace(db, id):
    row = await db.fetchrow(TRACE_LIST + "WHERE x.id = $1", id)
    return dict(row) if row else None


async def eval_report(db, run_id):
    run = await db.fetchrow("SELECT * FROM eval_runs WHERE id = $1", run_id)
    if run is None:
        return None
    summary = await db.fetch("""
        SELECT version, model, count(*) AS items, avg(correct::int) FILTER (WHERE error IS NULL)::float AS accuracy,  -- failed calls are not wrong answers
               avg(latency_ms) FILTER (WHERE error IS NULL) AS avg_latency_ms, sum(cost_inr) AS cost_inr, count(error) AS errors
        FROM eval_results WHERE run_id = $1 GROUP BY version, model ORDER BY model, version""", run_id)
    results = await db.fetch("SELECT version, model, item, output, correct, error FROM eval_results "
                             "WHERE run_id = $1 ORDER BY item, model, version", run_id)
    return {**dict(run), "summary": [dict(r) for r in summary], "results": [dict(r) for r in results]}


async def shadow_report(db, hours=24):
    """Live model versus shadow model, per team, over the last hours. Speed and cost compare only shadow calls
    that answered; agreement compares the answers themselves."""
    rows = await db.fetch("""
        SELECT t.name AS team, s.live_model, s.shadow_model, count(*) AS requests,
               count(*) FILTER (WHERE s.status = 200) AS answered,
               avg(s.live_ms) FILTER (WHERE s.status = 200) AS live_avg_ms,
               avg(s.shadow_ms) FILTER (WHERE s.status = 200) AS shadow_avg_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY s.live_ms) FILTER (WHERE s.status = 200) AS live_p95_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY s.shadow_ms) FILTER (WHERE s.status = 200) AS shadow_p95_ms,
               coalesce(avg(s.live_cost_inr) FILTER (WHERE s.status = 200), 0) AS live_avg_cost_inr,
               coalesce(avg(s.shadow_cost_inr) FILTER (WHERE s.status = 200), 0) AS shadow_avg_cost_inr,
               avg(s.similarity) AS avg_similarity,
               avg(s.same_answer::int) FILTER (WHERE s.status = 200)::float AS same_answer_rate
        FROM shadow_runs s JOIN teams t ON t.id = s.team_id
        WHERE s.ts > now() - make_interval(hours => $1)
        GROUP BY t.name, s.live_model, s.shadow_model ORDER BY requests DESC LIMIT 50""", hours)
    return [dict(r) for r in rows]


async def shadow_runs(db, team=None, limit=30):
    rows = await db.fetch("""
        SELECT s.trace_id::text, s.ts, t.name AS team, s.live_model, s.shadow_model, s.status, s.error, s.live_ms,
               s.shadow_ms, s.live_cost_inr, s.shadow_cost_inr, s.similarity, s.same_answer, s.live_text, s.shadow_text
        FROM shadow_runs s JOIN teams t ON t.id = s.team_id WHERE ($1::text IS NULL OR t.name = $1)
        ORDER BY s.ts DESC LIMIT $2""", team, limit)
    return [dict(r) for r in rows]
