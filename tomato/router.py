"""Chooses which models to try and in what order, then tries them until one works."""
import asyncio
import random
import time

from . import breaker, limits
from .config import MODELS
from .db import redis
from .providers import ProviderError

# One retry per model. A stalled call usually works at once when sent again (we see this with Gemini),
# so the first try gives up early. The second is patient, for answers that really take long.
PATIENCE_S = (8, 20)
BACKOFF_S = 0.2
DEFAULT_COOLDOWN_S = 10
SMALL_ANSWER = 200  # below this many tokens, a model that thinks first may have none left for the answer


async def candidates(requested, policy, max_tokens=None):
    """All models, best choice first. A model asked for by name goes first, the rest are its fallbacks."""
    if policy == "cheapest":
        ordered = sorted(MODELS.values(), key=lambda m: m.usd_in + m.usd_out)
    elif policy == "best":
        ordered = sorted(MODELS.values(), key=lambda m: -m.quality)
    else:  # fastest: measured latency, or the catalog guess for models without traffic yet
        measured = await redis.hgetall("latency_ms")
        ordered = sorted(MODELS.values(), key=lambda m: float(measured.get(m.name, m.typical_ms)))
    if max_tokens and max_tokens < SMALL_ANSWER:
        ordered.sort(key=lambda m: m.thinks)
    if requested in MODELS:
        ordered.sort(key=lambda m: m.name != requested)  # stable sort keeps the policy order for the rest
    return ordered


async def remember_latency(model, ms):
    """Moving average: one slow call nudges the ranking, it does not flip it."""
    old = await redis.hget("latency_ms", model.name)
    await redis.hset("latency_ms", model.name, ms if old is None else 0.8 * float(old) + 0.2 * ms)


async def call(models, send, team_id, chaos_provider, attempts):
    """Runs send(model, patience in seconds) on each model until one succeeds. Returns (model, result).

    attempts is a list we append to, so the trace shows everything that was tried.
    """
    down = set()  # providers that already failed hard during this request
    skipped = []
    last_error = ProviderError(503, "no provider available")

    for forced, group in ((False, models), (True, skipped)):
        # Second round: only models we skipped. If nothing else worked, a doubtful one beats giving up.
        # The free quota is checked in both rounds: running over it is never worth it.
        for model in group:
            if model.provider in down:
                continue
            # Test chaos must not open the breaker for real traffic, so it gets its own scope per team.
            chaos = model.provider == chaos_provider
            scope = f"chaos-{team_id}:{model.provider}" if chaos else model.provider
            if not forced:
                reason = None
                if await redis.exists(f"cooldown:{model.name}"):
                    reason = "cooldown"
                elif not await breaker.allow(scope):
                    reason = "breaker open"
                if reason:
                    attempts.append({"model": model.name, "provider": model.provider, "skipped": reason})
                    skipped.append(model)
                    continue

            for patience in PATIENCE_S:
                # Simulated failures reach no provider, so they use no quota. Real retries do.
                if not chaos and not await limits.take_model_quota(model):
                    attempts.append({"model": model.name, "provider": model.provider, "skipped": "free quota used"})
                    break
                started = time.perf_counter()
                try:
                    if chaos:
                        raise ProviderError(503, "chaos: simulated outage")
                    result = await send(model, patience)
                except ProviderError as error:
                    last_error = error
                    attempts.append({"model": model.name, "provider": model.provider, "status": error.status,
                                     "error": str(error)[:200], "ms": round((time.perf_counter() - started) * 1000)})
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
                    elif error.status != 504:
                        down.add(model.provider)  # after stalls only, another model of this provider may still work
                else:
                    ms = (time.perf_counter() - started) * 1000
                    attempts.append({"model": model.name, "provider": model.provider, "status": 200, "ms": round(ms)})
                    await breaker.record_success(scope)
                    await remember_latency(model, ms)
                    return model, result
    raise last_error
