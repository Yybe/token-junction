"""Moves traces from the Redis stream into Postgres, in batches.

A message is acknowledged only after Postgres has it. If this worker crashes in between, it reads the same
messages again on restart, and ON CONFLICT DO NOTHING keeps them from being stored twice.
"""
import asyncio
import json
import logging
from datetime import datetime

from redis.exceptions import ResponseError

from . import db
from .db import redis
from .tracing import STREAM

GROUP, NAME = "trace-writers", "worker-1"
COLUMNS = ("id", "ts", "team_id", "trace_group", "route", "policy", "provider", "model", "prompt_ref", "status", "error",
           "prompt_tokens", "completion_tokens", "cost_inr", "latency_ms", "provider_ms", "streamed", "cache_hit",
           "fallback", "repaired", "attempts", "request_text", "response_text", "ab_variant")
INSERT = (f"INSERT INTO traces ({', '.join(COLUMNS)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(COLUMNS)))}) "
          "ON CONFLICT (id) DO NOTHING")


def to_row(fields):
    trace = json.loads(fields["trace"])
    trace["ts"] = datetime.fromisoformat(trace["ts"])
    return [trace.get(c) for c in COLUMNS]  # get: traces queued by an older version lack new fields


async def main():
    pool = await db.connect()
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError:
        pass  # the group already exists

    position = "0"  # "0" = messages we got before a crash but never acknowledged; ">" = new messages
    while True:
        try:
            batch = await redis.xreadgroup(GROUP, NAME, {STREAM: position}, count=200, block=2000)
            messages = batch[0][1] if batch else []
            if not messages:
                position = ">"
                continue
            async with pool.acquire() as connection:
                await connection.executemany(INSERT, [to_row(fields) for _, fields in messages])
            ids = [id for id, _ in messages]
            await redis.xack(STREAM, GROUP, *ids)
            await redis.xdel(STREAM, *ids)
        except Exception:
            logging.exception("could not store traces, trying again")
            position = "0"
            await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
