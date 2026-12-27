"""Talks to the LLM providers. All of them speak the OpenAI chat format, with small differences."""
import asyncio
import copy
import json
import re
import time

import httpx

from .config import PROVIDERS

WHOLE_ANSWER_S = 180  # the longest a non-streamed answer may take once it has started
DAY_USED_UP_S = 3600  # how long a model rests when the provider says that today's quota is gone

client = httpx.AsyncClient(limits=httpx.Limits(max_connections=500, max_keepalive_connections=100))

# Only fields every provider understands. Unknown fields make some providers return 400.
FORWARDED = ("messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p",
             "max_tokens", "stop", "seed", "response_format")


class ProviderError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message.replace("\0", ""))  # ends up in the trace, and Postgres refuses NUL characters
        self.status = status
        self.retry_after = retry_after

    @property
    def rate_limited(self):
        return self.status == 429

    @property
    def our_request_is_bad(self):
        # 401/403 means our provider key is broken: that is the provider being unusable, not a bad request.
        return self.status in (400, 404, 413, 422)


def build_payload(model, body):
    payload = {k: body[k] for k in FORWARDED if body.get(k) is not None}
    if "max_tokens" not in payload and body.get("max_completion_tokens"):
        payload["max_tokens"] = body["max_completion_tokens"]
    payload["messages"] = [clean_message(m, model.provider) for m in payload["messages"]]
    return {**payload, **model.extra, "model": model.name}


def clean_message(message, provider):
    """History may come from another provider after a fallback, so drop provider-specific extras."""
    message = {k: v for k, v in message.items() if k in ("role", "content", "name", "tool_calls", "tool_call_id")}
    if message.get("tool_calls"):
        calls = copy.deepcopy(message["tool_calls"])
        for call in calls:
            if provider != "gemini":
                call.pop("extra_content", None)
        if provider == "gemini" and "extra_content" not in calls[0]:
            # Gemini insists on its own signature for past tool calls. This documented value skips the
            # check, which we need when the tool call was made by a different provider.
            calls[0]["extra_content"] = {"google": {"thought_signature": "skip_thought_signature_validator"}}
        message["tool_calls"] = calls
    return message


def request_for(model, payload, silence_s):
    """silence_s: the longest wait we accept for the next piece of the response."""
    provider = PROVIDERS[model.provider]
    return client.build_request("POST", f"{provider.base_url}/chat/completions", json=payload,
                                headers={"Authorization": f"Bearer {provider.api_key}"},
                                timeout=httpx.Timeout(silence_s, connect=3))


def raise_for_status(response):
    if response.status_code != 200:
        try:
            retry_after = float(response.headers.get("retry-after", ""))
        except ValueError:
            retry_after = None
        if response.status_code == 429 and retry_after is None and re.search(r"per.?day", response.text, re.IGNORECASE):
            retry_after = DAY_USED_UP_S  # OpenRouter does not say how long to wait
        raise ProviderError(response.status_code, response.text[:300], retry_after)


async def within(seconds, work):
    """The HTTP timeout only notices silence. OpenRouter sends keep-alive bytes while it waits, so a call that hangs
    there never looks silent. This limits the whole wait."""
    try:
        async with asyncio.timeout(seconds):
            return await work
    except TimeoutError:
        raise ProviderError(504, "provider timed out")


async def first_chunk(chunks, patience):
    """Waits for the first chunk, so that a provider failing at the start can still fall back."""
    try:
        first = await within(patience, anext(chunks))
    except StopAsyncIteration:
        raise ProviderError(502, "provider sent an empty stream")

    async def everything():
        yield first
        async for chunk in chunks:
            yield chunk
    return everything()


async def complete(model, body, patience):
    """One whole answer, as a dict. Asked for as a stream all the same: a stalled provider is noticed when the first
    piece does not come, while a long answer may take its time."""
    started = time.perf_counter()
    chunks = await first_chunk(stream(model, body, patience), patience)
    first_ms = (time.perf_counter() - started) * 1000
    return {**await within(WHOLE_ANSWER_S, collect(chunks)), "first_ms": first_ms}


async def collect(chunks):
    """Puts the pieces of a stream together again."""
    text, calls, usage, finish_reason = [], {}, None, None
    async for chunk in chunks:
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            delta, finish_reason = choice.get("delta") or {}, choice.get("finish_reason") or finish_reason
            text.append(delta.get("content") or "")
            for piece in delta.get("tool_calls") or []:
                call = calls.setdefault(piece["index"], {"type": "function", "function": {"name": "", "arguments": ""}})
                call |= {k: v for k, v in piece.items() if k in ("id", "extra_content") and v}
                for part in ("name", "arguments"):
                    call["function"][part] += (piece.get("function") or {}).get(part) or ""
    message = {"role": "assistant", "content": "".join(text) or (None if calls else "")}
    if calls:
        message["tool_calls"] = list(calls.values())
    return {"choices": [{"message": message, "finish_reason": finish_reason or "stop"}], "usage": usage}


def count_tokens(usage):
    """(prompt, completion). Some providers count thinking only in the total, and bill it as output."""
    prompt = usage.get("prompt_tokens") or 0
    return prompt, max(usage.get("completion_tokens") or 0, (usage.get("total_tokens") or 0) - prompt)


def tidy_tool_calls(choice, count):
    """OpenAI clients put streamed tool calls together by "index" and look for the finish reason "tool_calls".
    Gemini sends whole calls without an index and finishes with "stop". Returns how many calls there are so far."""
    for piece in (choice.get("delta") or {}).get("tool_calls") or []:
        if piece.get("index") is None:
            piece["index"] = count
        count = max(count, piece["index"] + 1)
    if count and choice.get("finish_reason") == "stop":
        choice["finish_reason"] = "tool_calls"
    return count


async def stream(model, body, silence_s):
    """One streaming call. Yields chunks as dicts; the last one carries token usage."""
    payload = {**build_payload(model, body), "stream": True, "stream_options": {"include_usage": True}}
    response, tool_calls, finished = None, 0, False
    try:
        response = await client.send(request_for(model, payload, silence_s), stream=True)
        if response.status_code != 200:
            await response.aread()
        raise_for_status(response)
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                chunk = json.loads(data)
                if "error" in chunk:
                    raise ProviderError(502, str(chunk["error"])[:300])
                for choice in chunk.get("choices") or []:
                    tool_calls = tidy_tool_calls(choice, tool_calls)
                    finished = finished or bool(choice.get("finish_reason"))
                yield chunk
        if not finished:
            raise ProviderError(502, "provider closed the connection in the middle of the answer")
    except httpx.TimeoutException:
        raise ProviderError(504, "provider timed out")
    except (httpx.HTTPError, json.JSONDecodeError) as error:
        raise ProviderError(502, f"provider connection failed: {type(error).__name__}")
    finally:
        if response:
            await response.aclose()
