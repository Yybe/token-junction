"""The data plane: POST /v1/chat/completions. Start reading at chat_completions(), then handle().

Order of the hot path, cheapest checks first:
  key -> requests per minute -> budget -> prompt + PII redaction -> blocked words -> cache -> topic check -> provider
Everything after the answer (trace, cache write, shadow copy) happens in the background.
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

from . import breaker, cache, config, db, guardrails, limits, prompts, providers, router, shadow, teams
from .providers import ProviderError
from .request_format import ChatRequest
from .tracing import emit, in_background


MAX_BODY_BYTES = 5_000_000  # as in the Caddyfile and all_in_one.py, which guard the other services


@asynccontextmanager
async def lifespan(app):
    app.state.db = await db.connect()
    cache.load_model()
    yield
    await app.state.db.close()


app = FastAPI(title="LLM gateway", lifespan=lifespan)


class ApiError(Exception):
    """An error in OpenAI's format, so existing clients understand it."""

    def __init__(self, status, code, message, type="invalid_request_error", headers=None):
        self.status, self.code, self.headers = status, code, headers or {}
        self.body = {"error": {"message": message, "type": type, "code": code, "param": None}}


@app.exception_handler(ApiError)
async def on_api_error(request, error):
    return JSONResponse(error.body, error.status, headers=error.headers)


@app.exception_handler(Exception)
async def on_bug(request, error):  # FastAPI logs the stack trace; the caller gets a clean error
    return await on_api_error(request, ApiError(500, "internal_error", "Unexpected gateway error.", "api_error"))


class Call:
    """Everything we learn about one request on its way through. Becomes the trace at the end."""

    def __init__(self, database, team, body, headers):
        self.db, self.team = database, team
        self.id = str(uuid.uuid4())
        self.started = time.perf_counter()
        self.created = int(time.time())
        self.streamed = body.get("stream") is True
        self.usage_in_stream = bool((body.get("stream_options") or {}).get("include_usage"))
        self.max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")
        # "model" may be one of the team's route names or a policy name. Any other unknown name, like "auto",
        # uses the team's default policy.
        self.route = str(body.get("model") or "auto")
        self.policy = team["routes"].get(self.route, self.route if self.route in config.POLICIES else team["policy"])
        self.chaos = None  # the provider that must look broken for this request
        if config.EVAL_HOOKS and headers.get("x-tomato-chaos", "").startswith("fail-provider="):
            self.chaos = headers["x-tomato-chaos"].split("=", 1)[1].strip().lower()
        self.pinned = headers.get("x-tomato-no-fallback") == "1"  # evals must measure exactly one model
        self.use_cache = team["cache_enabled"] and headers.get("x-tomato-cache") != "off"
        self.group = headers.get("x-tomato-trace-group")
        self.model = self.prompt_ref = self.variant = self.reserved = self.shadow_body = None
        self.request_text = self.response_text = ""
        self.attempts = []
        self.fallback = self.cache_hit = self.repaired = self.finished = False
        self.prompt_tokens = self.completion_tokens = 0
        self.cost = self.provider_ms = 0.0

    @property
    def usage(self):
        return {"prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "total_tokens": self.prompt_tokens + self.completion_tokens}

    def add_usage(self, usage, prompt_chars, output_chars):
        """Counts what the provider reports. Without a report (stream cut off) we estimate 4 characters per token."""
        usage = usage or {"prompt_tokens": prompt_chars // 4, "completion_tokens": output_chars // 4}
        prompt, completion = providers.count_tokens(usage)
        prompt = prompt or prompt_chars // 4
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.cost += self.model.cost_inr(prompt, completion)

    def response(self, message, finish_reason):
        """A complete answer in OpenAI's format."""
        return {"id": f"chatcmpl-{self.id}", "object": "chat.completion", "created": self.created,
                "model": self.model.name, "usage": self.usage,
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason, "logprobs": None}]}

    def chunk(self, model, choices, **extra):
        """One streamed piece in OpenAI's format."""
        return sse({"id": f"chatcmpl-{self.id}", "object": "chat.completion.chunk", "created": self.created,
                    "model": model, "choices": choices, **extra})

    def headers(self):
        known = {"x-tomato-cost-inr": f"{self.cost:.6f}"} if self.finished else {}  # a stream has only started here
        return {**known, "x-tomato-request-id": self.id, "x-tomato-cache": "hit" if self.cache_hit else "miss",
                "x-tomato-provider": self.model.provider if self.model else "cache",
                "x-tomato-model": self.model.name if self.model else "cache",
                "x-tomato-fallback": str(self.fallback).lower()}

    async def finish(self, status=200, error=None):
        """Books the real cost and hands off the trace. Safe to call twice; only the first call counts."""
        if self.finished:
            return
        self.finished = True
        if self.reserved:
            await limits.settle(self.team["id"], *self.reserved, self.cost, self.usage["total_tokens"])
        trace = {
            "id": self.id, "ts": datetime.now(timezone.utc).isoformat(), "team_id": self.team["id"],
            "trace_group": self.group and guardrails.redact(self.group)[:100], "route": guardrails.redact(self.route)[:100], "policy": self.policy,
            "provider": self.model and self.model.provider, "model": self.model and self.model.name,
            "prompt_ref": self.prompt_ref, "status": status, "error": error,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens, "cost_inr": self.cost,
            "latency_ms": (time.perf_counter() - self.started) * 1000, "provider_ms": self.provider_ms,
            "streamed": self.streamed, "cache_hit": self.cache_hit, "fallback": self.fallback,
            "repaired": self.repaired, "attempts": self.attempts, "ab_variant": self.variant,
            "request_text": guardrails.redact(self.request_text)[:2000],
            "response_text": guardrails.redact(self.response_text)[:2000],
        }
        emit(trace)
        if status == 200 and self.shadow_body and (candidate := shadow.wanted(self)):
            in_background(shadow.run(self.db, trace, self.shadow_body, candidate))


def sse(event):
    return f"data: {json.dumps(event)}\n\n"


# --- The request ------------------------------------------------------------------------------------

@app.head("/healthz")
@app.get("/healthz")
async def healthz():
    await db.redis.ping()
    return {"ok": True}


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": m.name, "object": "model", "created": 0, "owned_by": m.provider}
                                       for m in config.MODELS.values()]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    database = request.app.state.db
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    key = key.strip() if scheme.lower() == "bearer" else ""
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
    except (ApiError, jsonschema.SchemaError) as error:
        if isinstance(error, jsonschema.SchemaError):
            error = ApiError(400, "invalid_json_schema", error.message)
        await call.finish(error.status, error.code)
        error.headers["x-tomato-request-id"] = call.id
        raise error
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
    raw, size = bytearray(), 0
    async for part in request.stream():  # to the end even if it is too much, or the caller never sees our answer
        size += len(part)
        if size <= MAX_BODY_BYTES:
            raw += part
    if size > MAX_BODY_BYTES:
        raise ApiError(413, "request_too_large", f"The request body may have {MAX_BODY_BYTES // 1_000_000} MB.")
    try:
        body = json.loads(raw)
        ChatRequest.model_validate(body)  # only a check; we keep working with the plain dict
        # Half an emoji and NaN cannot be sent on. They fail here, and not later as a bug.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    except ValidationError as error:
        problem = error.errors()[0]
        raise ApiError(400, "invalid_request", f"{'.'.join(map(str, problem['loc'])) or 'body'}: {problem['msg']}")
    except (ValueError, RecursionError):
        raise ApiError(400, "invalid_json", "The request body is not valid JSON.")
    messages = [{**m, "role": "system"} if m["role"] == "developer" else m for m in body["messages"]]
    return {**body, "messages": messages}


async def handle(call, body):
    team = call.team

    # 1. Requests per minute
    allowed, retry_after = await limits.take_request_slot(team["key_id"], team["rpm"], call.id)
    if not allowed:
        raise ApiError(429, "rate_limit_exceeded", f"This key may send {team['rpm']} requests per minute. "
                       f"Retry in {retry_after} s.", "rate_limit_error",
                       {"retry-after": str(retry_after), "x-ratelimit-limit-requests": str(team["rpm"]),
                        "x-ratelimit-remaining-requests": "0"})

    # 2. Budget. Before the cache on purpose: an exhausted team is blocked, whatever it asks.
    models = await router.candidates(call.route, call.policy, call.max_tokens)
    if not models:  # no provider key is configured
        raise ProviderError(503, "no LLM provider is configured")
    choose_ab_arm(call, models)
    judges = [m for m in models if m.can_check_topics]
    if call.pinned:
        models = models[:1]
    prompt_guess, output_guess = guardrails.estimate_tokens(body["messages"]), call.max_tokens or 256
    reserved = (models[0].cost_inr(prompt_guess, output_guess), prompt_guess + output_guess)
    exhausted = await limits.reserve(call.db, team, *reserved)
    if exhausted:
        limit = f"₹{team['budget_inr']:g}" if exhausted == "inr" else f"{team['budget_tokens']} token"
        raise ApiError(429, "budget_exceeded", f"This request does not fit in the {limit} budget that team "
                       f"'{team['name']}' has for this month.", "insufficient_quota")
    call.reserved = reserved

    # 3. Prompt registry, then redaction, so personal data inside prompt variables is caught as well
    topics = team["blocked_topics"]
    user_text = guardrails.text_to_check(body) if topics else ""  # before the prompt's variables become part of it
    try:
        body, call.prompt_ref = await prompts.apply(call.db, body)
    except prompts.PromptError as error:
        raise ApiError(400, "invalid_prompt", str(error))
    schema = guardrails.wanted_schema(body)
    messages, had_pii = guardrails.redact_messages(body["messages"])
    body = {**body, "messages": messages}
    question = call.request_text = guardrails.last_user_text(messages)

    # 4. Blocked topics, the cheap half: does the user name a topic?
    if topic := guardrails.mentions_topic(user_text, topics):
        raise blocked(topic)

    # 5. Semantic cache. The topics are part of the scope, so a cached question already passed today's topic check.
    remember = None
    if call.use_cache and cache.can_cache(body, had_pii):
        scope = cache.scope_of(body, call.prompt_ref, topics, call.variant)
        if cached := await cache.lookup(call.db, team, scope, question):
            call.cache_hit = True
            return await answer(call, cached)

        def remember(response):
            in_background(cache.store(call.db, team, scope, question, response))

    # 6. Blocked topics, the expensive half: "who should I vote for" is politics without saying so.
    if user_text:
        if await is_blocked(call, judges, guardrails.topic_check_request(user_text, topics)):
            raise blocked(", ".join(topics))

    # 7. Provider
    call.shadow_body = body
    if schema is not None:
        response = await complete_with_schema(call, models, body, schema)
    elif call.streamed:
        chunks = await run(call, models, lambda model, patience: providers.first_chunk(
            providers.stream(model, body, patience), patience))
        return StreamingResponse(relay(call, chunks, remember), media_type="text/event-stream")
    else:
        response = await complete(call, models, body)
    if remember and response["choices"][0]["finish_reason"] == "stop":  # never cache a cut-off answer
        remember(response)
    return await answer(call, response)


async def is_blocked(call, judges, question):
    """Asks a second model if the first says neither yes nor no, for example because it only thought. Never guesses:
    an unclear answer must not open the guardrail."""
    try:
        for _ in range(2):
            response = await complete(call, judges, question)
            if verdict := guardrails.verdict(response["choices"][0]["message"]["content"]):
                return verdict == "yes"
            judges = [m for m in judges if m is not call.model] or judges
        raise ProviderError(502, "no model gave a clear answer to the topic check")
    finally:
        for attempt in call.attempts:
            attempt["purpose"] = "topic check"
        call.fallback = False  # the trace says who gave the answer, not who did the check


def blocked(topic):
    return ApiError(400, "blocked_topic", f"This team may not use the assistant for: {topic}.", "policy_violation")


def choose_ab_arm(call, models):
    """A/B routing. Only for requests the policy routes ("auto", a route or policy name): a caller that names a
    model gets that model. Arm B puts the test model first; its fallbacks stay the same, so B is as safe as A."""
    test_model = config.MODELS.get(call.team["ab_model"])
    if test_model is None or not call.team["ab_percent"] or call.pinned or call.route in config.MODELS:
        return
    call.variant = "B" if random.random() * 100 < call.team["ab_percent"] else "A"
    if call.variant == "B":
        models.sort(key=lambda m: m is not test_model)  # stable: the rest keep the policy order


# --- Calling a provider -----------------------------------------------------------------------------

async def run(call, models, send):
    """Routes one provider call and notes who answered and how long it took."""
    started = time.perf_counter()
    try:
        call.model, result = await router.call(models, send, call.team["id"], call.chaos, call.attempts)
    finally:
        call.provider_ms += (time.perf_counter() - started) * 1000
    call.fallback = call.fallback or call.model is not models[0]
    return result


async def complete(call, models, body):
    response = await run(call, models, lambda model, patience: providers.complete(model, body, patience))
    choice = response["choices"][0]
    message = {"role": "assistant", "content": choice["message"].get("content")}
    if choice["message"].get("tool_calls"):
        message["tool_calls"] = choice["message"]["tool_calls"]
    call.add_usage(response.get("usage"), len(str(body["messages"])), len(str(message)))
    return call.response(message, choice.get("finish_reason") or "stop")


async def complete_with_schema(call, models, body, schema):
    call.shadow_body = body = guardrails.with_schema_instruction(body, schema)
    for attempt in ("first", "repair"):
        response = await complete(call, models, body)
        message = response["choices"][0]["message"]
        if message.get("tool_calls"):
            return response  # the model wants a tool first; the final answer comes in a later request
        clean, problem = guardrails.check_json(message["content"], schema)
        if not problem:
            message["content"] = clean
            return response
        if attempt == "first":
            call.repaired = True
            body = guardrails.repair_request(body, message["content"], problem)
    raise ApiError(502, "schema_validation_failed",
                   f"The model's output does not match the schema, even after one repair: {problem}", "api_error")


# --- Sending the answer -----------------------------------------------------------------------------

async def answer(call, response):
    """Sends a complete response, as JSON or, if the caller asked for a stream, as a short stream."""
    message, model = response["choices"][0]["message"], response["model"]
    call.response_text = message.get("content") or json.dumps(message.get("tool_calls"))
    await call.finish()
    if not call.streamed:
        return JSONResponse({**response, "id": f"chatcmpl-{call.id}"})
    delta = dict(message)
    if delta.get("tool_calls"):
        delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
    events = [call.chunk(model, [{"index": 0, "delta": delta, "finish_reason": None}]),
              call.chunk(model, [{"index": 0, "delta": {}, "finish_reason": response["choices"][0]["finish_reason"]}])]
    if call.usage_in_stream:
        events.append(call.chunk(model, [], usage=response["usage"]))
    return StreamingResponse(iter([*events, "data: [DONE]\n\n"]), media_type="text/event-stream")


async def relay(call, chunks, remember):
    """Passes chunks on as they arrive while collecting text and usage for the trace."""
    text, usage, finish_reason, saw_tools = [], None, None, False
    waiting_since = time.perf_counter()

    async def close(status=200, error=None):
        if not call.finished:
            call.response_text = "".join(text) or ("(tool call)" if saw_tools else "")
            call.add_usage(usage, len(str(call.shadow_body["messages"])), len(call.response_text))
            await call.finish(status, error)

    try:
        async for chunk in chunks:
            call.provider_ms += (time.perf_counter() - waiting_since) * 1000
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = {k: v for k, v in (choice.get("delta") or {}).items() if k in ("role", "content", "tool_calls")}
                text.append(delta.get("content") or "")
                saw_tools = saw_tools or bool(delta.get("tool_calls"))
                finish_reason = choice.get("finish_reason") or finish_reason
                yield call.chunk(call.model.name, [{"index": 0, "delta": delta,
                                                    "finish_reason": choice.get("finish_reason")}])
            waiting_since = time.perf_counter()
        in_background(breaker.record_success(call.model.provider))
        await close()
        if call.usage_in_stream:
            yield call.chunk(call.model.name, [], usage=call.usage)
        if remember and finish_reason == "stop" and not saw_tools:
            remember(call.response({"role": "assistant", "content": "".join(text)}, "stop"))
        yield "data: [DONE]\n\n"
    except ProviderError as failure:
        # Bytes are already with the caller, so switching provider now would garble the answer. Say so and stop.
        in_background(breaker.record_failure(call.model.provider))
        await close(502, str(failure))
        yield sse({"error": {"message": "The provider stopped mid-answer. Please retry.", "type": "api_error",
                             "code": "stream_interrupted", "param": None}})
    finally:
        # Still open here means the caller hung up. The tokens so far were used, so they are booked.
        if not call.finished:
            in_background(close(499, "client disconnected"))
