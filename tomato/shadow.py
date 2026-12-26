"""Shadow traffic (G3): a copy of some live requests goes to a candidate model, after the caller has its answer.

The caller never sees or waits for the shadow answer. We store both answers side by side, so the report can say
whether the candidate is faster, cheaper and gives the same answers, before anyone routes real traffic to it.
"""
import asyncio
import random
import re
import time

from . import cache, config, guardrails, limits, providers
from .providers import ProviderError

PATIENCE_S = 20
_slots = asyncio.Semaphore(2)  # an experiment must not pile up work: when two copies are running, skip new ones


def wanted(call):
    """The candidate model for this answered request, or None."""
    model, percent = config.MODELS.get(call.team["shadow_model"]), call.team["shadow_percent"]
    if model is None or model is call.model or call.pinned or _slots.locked() or random.random() * 100 >= percent:
        return None
    return model


def words(text):
    return re.findall(r"\w+", text.lower())


async def run(db, trace, body, model):
    """Sends the (already redacted) request to the candidate and stores the comparison with the live trace."""
    async with _slots:
        status, error, text, ms, cost, tokens = 200, None, "", None, 0.0, 0
        started = time.perf_counter()
        try:
            if not await limits.take_model_quota(model):
                raise ProviderError(429, "free quota used")
            response = await providers.complete(model, {**body, "stream": False}, PATIENCE_S)
            ms = (time.perf_counter() - started) * 1000
            message, usage = response["choices"][0]["message"], response.get("usage") or {}
            text = guardrails.redact(message.get("content") or str(message.get("tool_calls") or ""))[:2000]
            prompt, completion = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
            cost, tokens = model.cost_inr(prompt, completion), prompt + completion
        except ProviderError as failure:
            status, error = failure.status, str(failure)[:300]
        live = trace["response_text"]
        await db.execute(
            "INSERT INTO shadow_runs (trace_id, team_id, live_model, shadow_model, status, error, live_ms, shadow_ms, "
            "live_cost_inr, shadow_cost_inr, live_tokens, shadow_tokens, similarity, same_answer, live_text, shadow_text) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16) ON CONFLICT DO NOTHING",
            trace["id"], trace["team_id"], trace["model"], model.name, status, error, trace["latency_ms"], ms,
            trace["cost_inr"], cost, trace["prompt_tokens"] + trace["completion_tokens"], tokens,
            await cache.similarity(live, text) if live and text else None,
            status == 200 and words(live) == words(text), live, text)
