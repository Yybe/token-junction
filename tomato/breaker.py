"""Circuit breaker, one per provider. State lives in Redis so all gateway replicas share it.

closed     normal. 5 failures within 60 s open it.
open       skip this provider for 30 s, so callers do not wait for a dead provider.
half-open  after 30 s exactly one request is let through as a probe.
           Probe works: closed. Probe fails: open for another 30 s.
"""
from .db import redis

FAILURES_TO_OPEN = 5
FAILURE_WINDOW_S = 60
OPEN_S = 30
PROBE_S = 30  # a little longer than the provider timeout, so only one probe runs at a time


def keys(scope):
    # failures: counter. open: exists while open. tripped: exists until a probe succeeds. probe: lock.
    return [f"breaker:{scope}:{name}" for name in ("failures", "open", "tripped", "probe")]


async def state(scope):
    _, is_open, tripped, _ = await redis.mget(keys(scope))
    return "open" if is_open else "half-open" if tripped else "closed"


async def allow(scope):
    now = await state(scope)
    if now == "half-open":
        # SET NX succeeds for one caller only: that caller is the probe.
        return bool(await redis.set(keys(scope)[3], 1, nx=True, ex=PROBE_S))
    return now == "closed"


async def record_success(scope):
    await redis.delete(*keys(scope))


async def record_failure(scope):
    failures, open_, tripped, probe = keys(scope)
    async with redis.pipeline() as pipe:
        count, _, was_tripped = await pipe.incr(failures).expire(failures, FAILURE_WINDOW_S).exists(tripped).execute()
        if was_tripped or count >= FAILURES_TO_OPEN:
            await pipe.set(open_, 1, ex=OPEN_S).set(tripped, 1, ex=3600).delete(failures, probe).execute()
