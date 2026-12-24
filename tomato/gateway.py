"""The data plane: POST /v1/chat/completions.

Order of the hot path, cheapest checks first:
  key -> requests per minute -> budget -> prompt + PII redaction -> blocked topics -> cache -> provider
Everything after the answer (trace, cache write) happens in the background.
"""
import json
import random
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import jsonschema
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from . import cache, config, db, guardrails, limits, prompts, providers, router, shadow, teams
from .providers import ProviderError
from .request_format import ChatRequest
from .tracing import emit, in_background


@asynccontextmanager
async def lifespan(app):
    app.state.db = await db.connect()
    cache.load_model()
    yield
    await app.state.db.close()


app = FastAPI(title="Tomato gateway", lifespan=lifespan)


class ApiError(Exception):
    """An error in OpenAI's format, so existing clients understand it."""

    def __init__(self, status, code, message, type="invalid_request_error", headers=None):
        self.status, self.code, self.message, self.type, self.headers = status, code, message, type, headers or {}


def error_body(error):
    return {"error": {"message": error.message, "type": error.type, "code": error.code, "param": None}}


class Call:
    """Everything we learn about one request on its way through. Becomes the trace at the end."""

    def __init__(self, database, team, body, headers):
        self.db = database
        self.team = team
        self.started = time.perf_counter()
        self.streamed = body.get("stream") is True
        self.usage_in_stream = bool((body.get("stream_options") or {}).get("include_usage"))
        self.route = str(body.get("model") or "auto")
        # The caller may send one of the team's route names, or a policy name directly.
        # Any other unknown name, like "auto", uses the team's default policy.
        default = self.route if self.route in config.POLICIES else team["policy"]
        self.policy = team["routes"].get(self.route, default)
        self.chaos = None
        if config.EVAL_HOOKS and headers.get("x-tomato-chaos", "").startswith("fail-provider="):
            self.chaos = headers["x-tomato-chaos"].split("=", 1)[1].strip()
        self.pinned = headers.get("x-tomato-no-fallback") == "1"  # evals must measure exactly one model
        self.use_cache = team["cache_enabled"] and headers.get("x-tomato-cache") != "off"
        self.id = str(uuid.uuid4())
        self.group = headers.get("x-tomato-trace-group")
        self.prompt_ref = None
        self.request_text = ""
        self.response_text = ""
        self.attempts = []
        self.model = None
        self.fallback = self.cache_hit = self.repaired = self.finished = False
        self.prompt_tokens = self.completion_tokens = 0
        self.cost = self.provider_ms = 0.0
        self.reserved = None  # (inr, tokens) while the request runs
        self.variant = None  # A/B arm, when the team runs a test
        self.shadow_body = None  # the redacted request, kept for a possible shadow copy

    def add_usage(self, model, usage, prompt_chars, output_chars):
        """Counts what the provider reports. Without a report (stream cut off) we estimate 4 characters per token."""
        prompt = (usage or {}).get("prompt_tokens") or prompt_chars // 4
        # Some providers count thinking only in the total, and bill it as output.
        completion = max((usage or {}).get("completion_tokens") or 0, ((usage or {}).get("total_tokens") or 0) - prompt)
        if not usage:
            completion = output_chars // 4
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.cost += model.cost_inr(prompt, completion)

    def headers(self):
        return {
            "x-tomato-request-id": self.id,
            "x-tomato-cache": "hit" if self.cache_hit else "miss",
            "x-tomato-provider": self.model.provider if self.model else "cache",
            "x-tomato-model": self.model.name if self.model else "cache",
            "x-tomato-fallback": str(self.fallback).lower(),
            "x-tomato-cost-inr": f"{self.cost:.6f}",
        }

    async def finish(self, status=200, error=None):
        """Books the real cost and hands off the trace. Safe to call twice; only the first call counts."""
        if self.finished:
            return
        self.finished = True
        if self.reserved:
            await limits.settle(self.team["id"], *self.reserved, self.cost, self.prompt_tokens + self.completion_tokens)
        latency_ms = (time.perf_counter() - self.started) * 1000
        candidate = shadow.wanted(self.team, self.model, self.pinned) if status == 200 and self.shadow_body else None
        if candidate:  # after the answer, in the background: the caller never waits for it
            in_background(shadow.run(self.db, uuid.UUID(self.id), self.team["id"], self.shadow_body, self.model,
                                     candidate, latency_ms, self.cost, self.prompt_tokens + self.completion_tokens,
                                     self.response_text))
        emit({
            "id": self.id, "ts": datetime.now(timezone.utc).isoformat(), "team_id": self.team["id"],
            "trace_group": self.group, "route": self.route, "policy": self.policy,
            "provider": self.model.provider if self.model else None, "model": self.model.name if self.model else None,
            "prompt_ref": self.prompt_ref, "status": status, "error": error,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens, "cost_inr": self.cost,
            "latency_ms": latency_ms, "provider_ms": self.provider_ms,
            "streamed": self.streamed, "cache_hit": self.cache_hit, "fallback": self.fallback,
            "repaired": self.repaired, "attempts": self.attempts, "ab_variant": self.variant,
            "request_text": guardrails.redact(self.request_text)[:2000],
            "response_text": guardrails.redact(self.response_text)[:2000],
        })


@app.exception_handler(ApiError)
async def on_api_error(request, error):
    return JSONResponse(error_body(error), error.status, headers=error.headers)


@app.exception_handler(Exception)
async def on_bug(request, error):
    # The stack trace goes to our log (FastAPI does that); the caller gets a clean error.
    return JSONResponse(error_body(ApiError(500, "internal_error", "Unexpected gateway error.", "api_error")), 500)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": m.name, "object": "model", "created": 0, "owned_by": m.provider}
                                       for m in config.MODELS.values()]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    database = request.app.state.db
    key = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    team = await teams.find_by_key(database, key) if key else None
    if team is None:
        raise ApiError(401, "invalid_api_key", "Missing or unknown API key. Send Authorization: Bearer <key>.",
                       "authentication_error")
    body = await read_body(request)
    call = Call(database, team, body, request.headers)
    try:
        response = await handle(call, body)
        response.headers.update(call.headers())
        return response
    except ApiError as error:
        await call.finish(error.status, error.code)
        error.headers["x-tomato-request-id"] = call.id
        raise
    except ProviderError as error:
        await call.finish(error.status, str(error)[:300])
        if error.our_request_is_bad:  # every provider rejected it, so pass the reason on
            raise ApiError(400, "provider_rejected_request", str(error))
        raise ApiError(503, "all_providers_failed", "No LLM provider could answer. Please retry shortly.",
                       "service_unavailable", {"retry-after": "10"})
    except BaseException:
        await call.finish(500, "internal error")
        raise


async def read_body(request):
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "invalid_json", "The request body is not valid JSON.")
    try:
        ChatRequest.model_validate(body)  # only a check; we keep working with the plain dict
    except ValidationError as error:
        problem = error.errors()[0]
        raise ApiError(400, "invalid_request", f"{'.'.join(map(str, problem['loc'])) or 'body'}: {problem['msg']}")
    return {**body, "messages": [{**m, "role": "system"} if m["role"] == "developer" else m
                                 for m in body["messages"]]}


async def handle(call, body):
    team = call.team

    # 1. Requests per minute
    allowed, remaining, retry_after = await limits.take_request_slot(team["key_id"], team["rpm"], call.id)
    if not allowed:
        raise ApiError(429, "rate_limit_exceeded", f"This key may send {team['rpm']} requests per minute. "
                       f"Retry in {retry_after} s.", "rate_limit_error",
                       {"retry-after": str(retry_after), "x-ratelimit-limit-requests": str(team["rpm"]),
                        "x-ratelimit-remaining-requests": "0"})

    # 2. Budget. Before the cache on purpose: an exhausted team is blocked, whatever it asks.
    models = await router.candidates(call.route, call.policy,
                                     body.get("max_tokens") or body.get("max_completion_tokens"))
    if not models:  # no provider key is configured
        raise ApiError(503, "all_providers_failed", "No LLM provider is configured.", "service_unavailable")
    choose_ab_arm(call, models)
    if call.pinned:
        models = models[:1]
    size = len(json.dumps(body["messages"]))
    estimate = size // 4 + (body.get("max_tokens") or body.get("max_completion_tokens") or 256)
    reserved = (models[0].cost_inr(size // 4, estimate - size // 4), estimate)
    exhausted = await limits.reserve(call.db, team, *reserved)
    if exhausted:
        limit = f"₹{team['budget_inr']:g}" if exhausted == "inr" else f"{team['budget_tokens']} token"
        raise ApiError(429, "budget_exceeded", f"Team '{team['name']}' has used its {limit} budget for this month.",
                       "insufficient_quota")
    call.reserved = reserved

    # 3. Prompt registry, then redaction, so personal data inside prompt variables is caught as well
    try:
        body, call.prompt_ref = await prompts.apply(call.db, body)
        schema = guardrails.wanted_schema(body)
    except prompts.PromptError as error:
        raise ApiError(400, "invalid_prompt", str(error))
    except jsonschema.SchemaError as error:
        raise ApiError(400, "invalid_json_schema", error.message)
    messages, had_pii = guardrails.redact_messages(body["messages"])
    body = {**body, "messages": messages}
    question = guardrails.last_user_text(messages)
    call.request_text = question

    # 4. Blocked topics
    if team["blocked_topics"] and question:
        await check_topics(call, models, question)

    # 5. Semantic cache
    remember = None
    if call.use_cache and cache.can_cache(body, had_pii):
        scope = cache.scope_of(body, call.prompt_ref)
        vector = await cache.embed(question)
        cached = await cache.lookup(call.db, team, scope, question, vector)
        if cached:
            call.cache_hit = True
            call.model, call.fallback = None, False  # a topic check may have used a model; the answer did not
            return await answer(call, cached)

        def remember(response):
            in_background(cache.store(call.db, team, scope, question, vector, response))

    # 6. Provider
    call.shadow_body = body
    if schema is not None:
        response = await complete_with_schema(call, models, body, schema)
        if remember:
            remember(response)
        return await answer(call, response)
    if call.streamed:
        chunks = await run(call, models, lambda model, patience: first_chunk(providers.stream(model, body, patience)))
        return StreamingResponse(relay(call, chunks, size, remember), media_type="text/event-stream")
    response = await complete(call, models, body)
    if remember and response["choices"][0]["finish_reason"] == "stop":  # never cache a cut-off answer
        remember(response)
    return await answer(call, response)


def choose_ab_arm(call, models):
    """A/B routing. Only for requests the policy routes ("auto", a route or policy name): a caller that names a
    model gets that model. Arm B puts the test model first; its fallbacks stay the same, so B is as safe as A."""
    team = call.team
    if not team["ab_model"] or not team["ab_percent"] or call.pinned or call.route in config.MODELS:
        return
    if team["ab_model"] not in [m.name for m in models]:
        return  # the test model left the catalog: run everything as A, without a label
    call.variant = "B" if random.random() * 100 < team["ab_percent"] else "A"
    if call.variant == "B":
        models.sort(key=lambda m: m.name != team["ab_model"])  # stable: the rest keep the policy order


async def run(call, models, send):
    """Routes one provider call and notes who answered and how long it took."""
    started = time.perf_counter()
    try:
        model, result = await router.call(models, send, call.team["id"], call.chaos, call.attempts)
    finally:
        call.provider_ms += (time.perf_counter() - started) * 1000
    call.model = model
    call.fallback = call.fallback or model is not models[0]
    return result


async def complete(call, models, body):
    response = await run(call, models, lambda model, patience: providers.complete(model, body, patience))
    message = response["choices"][0]["message"]
    call.add_usage(call.model, response.get("usage"), len(str(body["messages"])), len(str(message)))
    return {
        "id": f"chatcmpl-{call.id}", "object": "chat.completion", "created": int(time.time()), "model": call.model.name,
        "choices": [{
            "index": 0, "finish_reason": response["choices"][0].get("finish_reason") or "stop", "logprobs": None,
            "message": {"role": "assistant", "content": message.get("content"),
                        **({"tool_calls": message["tool_calls"]} if message.get("tool_calls") else {})}}],
        "usage": {"prompt_tokens": call.prompt_tokens, "completion_tokens": call.completion_tokens,
                  "total_tokens": call.prompt_tokens + call.completion_tokens},
    }


async def check_topics(call, models, question):
    topics = call.team["blocked_topics"]
    topic = guardrails.mentions_topic(question, topics)
    if topic is None:
        verdict = await complete(call, models, guardrails.topic_check_request(question, topics))
        if "yes" not in (verdict["choices"][0]["message"]["content"] or "").lower():
            return
        topic = ", ".join(topics)
    raise ApiError(400, "blocked_topic", f"This team may not use the assistant for: {topic}.", "policy_violation")


async def complete_with_schema(call, models, body, schema):
    body = guardrails.with_schema_instruction(body, schema)
    response = await complete(call, models, body)
    message = response["choices"][0]["message"]
    if message.get("tool_calls"):
        return response  # the model wants a tool first; the final answer comes in a later request
    clean, problem = guardrails.check_json(message["content"], schema)
    if problem:
        call.repaired = True
        response = await complete(call, models, guardrails.repair_request(body, message["content"], problem))
        message = response["choices"][0]["message"]
        clean, problem = guardrails.check_json(message["content"], schema)
        if problem:
            raise ApiError(502, "schema_validation_failed",
                           f"The model's output does not match the schema, even after one repair: {problem}", "api_error")
    message["content"] = clean
    return response


async def answer(call, response):
    """Sends a complete response, as JSON or, if the caller asked for a stream, as a short stream."""
    message = response["choices"][0]["message"]
    call.response_text = message.get("content") or json.dumps(message.get("tool_calls"))
    await call.finish()
    response = {**response, "id": f"chatcmpl-{call.id}"}
    if not call.streamed:
        return JSONResponse(response)
    base = {"id": response["id"], "object": "chat.completion.chunk", "created": response["created"],
            "model": response["model"]}
    delta = dict(message)
    if delta.get("tool_calls"):
        delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
    events = [
        {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": response["choices"][0]["finish_reason"]}]},
    ]
    if call.usage_in_stream:
        events.append({**base, "choices": [], "usage": response["usage"]})
    return StreamingResponse(iter([sse(e) for e in events] + ["data: [DONE]\n\n"]), media_type="text/event-stream")


def sse(event):
    return f"data: {json.dumps(event)}\n\n"


async def first_chunk(chunks):
    """Waits for the first chunk, so that a provider failing at the start can still fall back."""
    try:
        first = await anext(chunks)
    except StopAsyncIteration:
        raise ProviderError(502, "provider sent an empty stream")

    async def everything():
        yield first
        async for chunk in chunks:
            yield chunk
    return everything()


async def relay(call, chunks, prompt_chars, remember):
    """Passes chunks on as they arrive while collecting text and usage for the trace."""
    text, usage, finish_reason, saw_tools, error = [], None, None, False, None
    created = int(time.time())
    waiting_since = time.perf_counter()

    async def close(status=200):
        if not call.finished:
            call.response_text = "".join(text) or ("(tool call)" if saw_tools else "")
            call.add_usage(call.model, usage, prompt_chars, len(call.response_text))
            await call.finish(status, error)

    try:
        async for chunk in chunks:
            call.provider_ms += (time.perf_counter() - waiting_since) * 1000
            usage = chunk.get("usage") or usage
            choices = []
            for choice in chunk.get("choices") or []:
                delta = {k: v for k, v in (choice.get("delta") or {}).items() if k in ("role", "content", "tool_calls")}
                text.append(delta.get("content") or "")
                saw_tools = saw_tools or bool(delta.get("tool_calls"))
                finish_reason = choice.get("finish_reason") or finish_reason
                choices.append({"index": 0, "delta": delta, "finish_reason": choice.get("finish_reason")})
            if choices:
                yield sse({"id": f"chatcmpl-{call.id}", "object": "chat.completion.chunk", "created": created,
                           "model": call.model.name, "choices": choices})
            waiting_since = time.perf_counter()
        await close()
        if call.usage_in_stream:
            yield sse({"id": f"chatcmpl-{call.id}", "object": "chat.completion.chunk", "created": created,
                       "model": call.model.name, "choices": [],
                       "usage": {"prompt_tokens": call.prompt_tokens, "completion_tokens": call.completion_tokens,
                                 "total_tokens": call.prompt_tokens + call.completion_tokens}})
        if remember and finish_reason == "stop" and not saw_tools:
            remember({"object": "chat.completion", "created": created, "model": call.model.name,
                      "choices": [{"index": 0, "finish_reason": "stop", "logprobs": None,
                                   "message": {"role": "assistant", "content": "".join(text)}}],
                      "usage": {"prompt_tokens": call.prompt_tokens, "completion_tokens": call.completion_tokens,
                                "total_tokens": call.prompt_tokens + call.completion_tokens}})
        yield "data: [DONE]\n\n"
    except ProviderError as failure:
        # Bytes are already with the caller, so switching provider now would garble the answer. Say so and stop.
        error = str(failure)
        await close(502)
        yield sse({"error": {"message": "The provider stopped mid-answer. Please retry.", "type": "api_error",
                             "code": "stream_interrupted", "param": None}})
    finally:
        # Still open here means the caller hung up. The tokens so far were used, so they are booked.
        if not call.finished:
            error = "client disconnected"
            in_background(close(499))
