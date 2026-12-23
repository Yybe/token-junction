"""Hands traces to the Redis stream. trace_worker.py moves them into Postgres."""
import asyncio
import json
import logging

from .db import redis

STREAM = "traces"
MAX_WAITING = 100_000  # if the worker is down for long, drop the oldest traces instead of filling Redis
_running = set()


def in_background(coroutine):
    """Runs work after the response without blocking it. asyncio only keeps weak references to tasks,
    so we hold on to them until they finish."""
    task = asyncio.create_task(coroutine)
    _running.add(task)
    task.add_done_callback(_finished)


def _finished(task):
    _running.discard(task)
    if not task.cancelled() and task.exception():
        logging.error("background task failed: %r", task.exception())


def emit(trace):
    in_background(redis.xadd(STREAM, {"trace": json.dumps(trace)}, maxlen=MAX_WAITING, approximate=True))
