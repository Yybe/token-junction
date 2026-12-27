"""Chooses which models to try and in what order, then tries them until one works."""
import asyncio
import random
import time

from . import breaker, limits
from .config import MODELS
from .db import redis
from .providers import ProviderError
from .tracing import in_background

# One retry per model. A stalled call usually works at once when sent again (we see this with Gemini),
# so the first try gives up early. The second is patient, for answers that really take long.
PATIENCE_S = (8, 20)
BACKOFF_S = 0.2
DEFAULT_COOLDOWN_S = 10
SMALL_ANSWER = 200  # below this many tokens, a model that thinks first may have none left for the answer


async def candidates(requested, policy, max_tokens=None):
    """All models, best choice first. A model asked for by name goes first, the rest are its fallbacks."""
    measured = await redis.hgetall("latency_ms") if policy == "fastest" else {}
    rank = {"cheapest": lambda m: m.usd_in + m.usd_out, "best": lambda m: -m.quality,
            # Measured latency, or the catalog's guess for models without traffic yet.
            "fastest": lambda m: float(measured.get(m.name, m.typical_ms))}[policy]
    small = bool(max_tokens) and max_tokens < SMALL_ANSWER
    return sorted(MODELS.values(), key=lambda m: (m.name != requested, m.backup, small and m.thinks, rank(m)))


async def within(seconds, work):
    """The HTTP timeout only notices silence. OpenRouter sends keep-alive bytes while it waits, so a call that hangs
    there never looks silent. This limits the whole wait for an answer, or for the first piece of a stream."""
    try:
        async with asyncio.timeout(seconds):
            return await work
    except TimeoutError:
        raise ProviderError(504, "provider timed out")


async def note_success(scope, model, ms):
    await breaker.record_success(scope)
    # Moving average: one slow call nudges the ranking, it does not flip it.
    old = await redis.hget("latency_ms", model.name)
    await redis.hset("latency_ms", model.name, ms if old is None else 0.8 * float(old) + 0.2 * ms)


async def call(models, send, team_id, chaos_provider, attempts):
    """Runs send(model, patience in seconds) on each model until one succeeds. Returns (model, result).

    attempts is a list we append to, so the trace shows everything that was tried.
    """
    down = set()  # providers that already failed hard during this request
    stalled = set()  # providers that did not answer in time: their other models wait for the second round
    skipped = []
    last_error = ProviderError(503, "no provider available")

    def note(model, **what):
        attempts.append({"model": model.name, "provider": model.provider, **what})

    for last_resort, group in ((False, models), (True, skipped)):
        # Second round: only models we skipped. If nothing else worked, a doubtful one beats giving up.
        # The free quota is checked in both rounds: running over it is never worth it.
        for model in group:
            if model.provider in down:
                continue
            # Test chaos must not open the breaker for real traffic, so it gets its own scope per team.
            chaos = model.provider == chaos_provider
            scope = f"chaos-{team_id}:{model.provider}" if chaos else model.provider
            if not last_resort:
                why = ("provider stalled" if model.provider in stalled
                       else "cooldown" if await redis.exists(f"cooldown:{model.name}")
                       else None if await breaker.allow(scope) else "breaker open")
                if why:
                    note(model, skipped=why)
                    skipped.append(model)
                    continue

            for patience in PATIENCE_S:
                # Simulated failures reach no provider, so they use no quota. Real retries do.
                if not chaos and not await limits.take_model_quota(model):
                    note(model, skipped="free quota used")
                    break
                started = time.perf_counter()
                try:
                    if chaos:
                        raise ProviderError(503, "chaos: simulated outage")
                    result = await within(patience, send(model, patience))
                except ProviderError as error:
                    last_error = error
                    note(model, status=error.status, error=str(error)[:200],
                         ms=round((time.perf_counter() - started) * 1000))
                    if error.rate_limited:
                        # Full, not broken: rest this one model and move on without blaming the provider.
                        wait = min(error.retry_after or DEFAULT_COOLDOWN_S, 3600)
                        await redis.set(f"cooldown:{model.name}", 1, px=max(int(wait * 1000), 1000))
                        break
                    if error.our_request_is_bad:
                        break  # retrying is pointless, but another provider may accept it
                    await breaker.record_failure(scope)
                    if patience != PATIENCE_S[-1]:
                        # Random jitter so that many clients do not retry at the same instant.
                        await asyncio.sleep(BACKOFF_S * random.uniform(0.5, 1.5))
                    else:
                        (stalled if error.status == 504 else down).add(model.provider)
                else:
                    ms = (time.perf_counter() - started) * 1000
                    note(model, status=200, ms=round(ms))
                    in_background(note_success(scope, model, ms))
                    return model, result
    raise last_error
