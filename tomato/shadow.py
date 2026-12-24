"""Shadow traffic (G3): a copy of some live requests goes to a candidate model, after the caller has its answer.

The caller never sees or waits for the shadow answer. We store both answers side by side, so the report can say
whether the candidate is faster, cheaper and gives the same answers, before anyone routes real traffic to it.
"""
import asyncio
import logging
import random
import re
import time

import numpy

from . import cache, config, guardrails, limits, providers
from .providers import ProviderError

MAX_RUNNING = 2  # shadow calls are an experiment: when two are running, skip new ones instead of queueing them
PATIENCE_S = 20
_slots = asyncio.Semaphore(MAX_RUNNING)

INSERT = """INSERT INTO shadow_runs (trace_id, team_id, live_model, shadow_model, status, error, live_ms, shadow_ms,
    live_cost_inr, shadow_cost_inr, live_tokens, shadow_tokens, similarity, same_answer, live_text, shadow_text)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16) ON CONFLICT DO NOTHING"""


def wanted(team, live_model, pinned):
    """The shadow model for this request, or None. Decided after the live answer, so it costs the caller nothing."""
    model = config.MODELS.get(team.get("shadow_model") or "")
    if model is None or pinned or not team.get("shadow_percent") or live_model is None or model is live_model:
        return None
    if _slots.locked() or random.random() * 100 >= team["shadow_percent"]:
        return None
    return model


def normalised(text):
    return " ".join(re.findall(r"\w+", (text or "").lower()))


async def similarity(a, b):
    """Cosine similarity of the two answers' embeddings, from -1 to 1 (1 = same meaning)."""
    if not a or not b:
        return None
    x, y = (numpy.array(v) for v in await asyncio.gather(cache.vector(a), cache.vector(b)))
    return float(x @ y / (numpy.linalg.norm(x) * numpy.linalg.norm(y)))


def text_of(response):
    message = response["choices"][0]["message"]
    return message.get("content") or str(message.get("tool_calls") or "")


async def run(db, call_id, team_id, body, live_model, shadow_model, live_ms, live_cost, live_tokens, live_text):
    """Sends the (already redacted) request to the shadow model and stores the comparison. Never raises."""
    async with _slots:
        status, error, text, ms, cost, tokens = 200, None, "", None, 0.0, 0
        if not await limits.take_model_quota(shadow_model):
            status, error = 429, "free quota used"
        else:
            started = time.perf_counter()
            try:
                response = await providers.complete(shadow_model, {**body, "stream": False}, PATIENCE_S)
                ms = (time.perf_counter() - started) * 1000
                text = text_of(response)
                usage = response.get("usage") or {}
                prompt, completion = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
                cost, tokens = shadow_model.cost_inr(prompt, completion), prompt + completion
            except ProviderError as failure:
                status, error = failure.status, str(failure)[:300]
            except Exception as failure:  # a shadow must never take anything down
                status, error = 500, type(failure).__name__
        try:
            score = await similarity(live_text, text) if status == 200 else None
            await db.execute(INSERT, call_id, team_id, live_model.name, shadow_model.name, status, error, live_ms, ms,
                             live_cost, cost, live_tokens, tokens, score,
                             status == 200 and normalised(live_text) == normalised(text),
                             guardrails.redact(live_text)[:2000], guardrails.redact(text)[:2000])
        except Exception:
            logging.exception("could not store shadow run %s", call_id)
