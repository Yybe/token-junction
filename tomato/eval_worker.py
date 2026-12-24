"""Background job: runs every dataset item through every prompt version and model, via the gateway."""
import asyncio
import logging
import re
import time

import httpx

from . import config, db

PARALLEL = 3
TRIES = 8
# Pinned to one model and without cache. Otherwise a fallback or a cached answer would fake the comparison.
HEADERS = {"Authorization": f"Bearer {config.EVALS_API_KEY}", "X-Tomato-No-Fallback": "1", "X-Tomato-Cache": "off"}


def is_correct(output, expected, labels):
    """Right if the answer names the expected label and no other one from the dataset."""
    named = {label for label in labels if re.search(rf"\b{re.escape(label)}\b", output, re.IGNORECASE)}
    return named == {expected}


async def ask(client, run, version, model, item):
    """Returns (output, latency_ms, cost_inr, error). Waits and retries while the provider is rate limiting us."""
    body = {"model": model, "temperature": 0,
            "prompt": {"name": run["prompt_name"], "version": version, "variables": item.get("variables", {})},
            "messages": [{"role": "user", "content": item["input"]}]}
    error = None
    for _ in range(TRIES):
        started = time.perf_counter()
        try:
            response = await client.post("/chat/completions", json=body)
        except httpx.HTTPError as failure:  # e.g. the gateway is restarting
            error = repr(failure)
            await asyncio.sleep(2)
            continue
        ms = (time.perf_counter() - started) * 1000
        if response.status_code == 200:
            content = response.json()["choices"][0]["message"]["content"] or ""
            return content, ms, float(response.headers["x-tomato-cost-inr"]), None
        try:
            error = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):  # not our error format, e.g. a proxy's error page
            error = f"HTTP {response.status_code}"
        if response.status_code not in (429, 503):
            break
        await asyncio.sleep(min(float(response.headers.get("retry-after", 10)), 30))
    return "", 0.0, 0.0, error


async def execute(pool, client, run):
    items = await pool.fetchval("SELECT items FROM datasets WHERE name = $1", run["dataset"])
    labels = {item["expected"] for item in items}
    slots = asyncio.Semaphore(PARALLEL)

    async def one(version, model, number, item):
        async with slots:
            output, ms, cost, error = await ask(client, run, version, model, item)
        await pool.execute(
            "INSERT INTO eval_results VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING",
            run["id"], version, model, number, output, is_correct(output, item["expected"], labels), ms, cost, error)

    await asyncio.gather(*(one(version, model, number, item) for number, item in enumerate(items)
                           for version in run["versions"] for model in run["models"]))


async def main():
    pool = await db.connect()
    # There is one worker, so a run still marked running was cut off by a restart. Start it again.
    await pool.execute("DELETE FROM eval_results WHERE run_id IN (SELECT id FROM eval_runs WHERE status = 'running')")
    await pool.execute("UPDATE eval_runs SET status = 'queued' WHERE status = 'running'")
    async with httpx.AsyncClient(base_url=config.GATEWAY_URL, headers=HEADERS, timeout=90) as client:
        while True:
            try:
                await take_one(pool, client)
            except Exception:
                # The database went away for a moment (hosted Postgres drops idle connections). Keep the worker alive.
                logging.exception("eval worker could not reach the database, trying again")
                await asyncio.sleep(5)


async def take_one(pool, client):
    """Runs the oldest queued eval run, or waits a second if there is none."""
    run = await pool.fetchrow(
        "UPDATE eval_runs SET status = 'running' WHERE id = "
        "(SELECT id FROM eval_runs WHERE status = 'queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *")
    if run is None:
        await asyncio.sleep(1)
        return
    status, error = "done", None
    try:
        await execute(pool, client, run)
    except Exception as failure:
        logging.exception("eval run %s failed", run["id"])
        status, error = "failed", repr(failure)[:300]
    await pool.execute("UPDATE eval_runs SET status = $2, error = $3, finished_at = now() WHERE id = $1",
                       run["id"], status, error)


if __name__ == "__main__":
    asyncio.run(main())
