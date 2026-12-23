"""Talks to the LLM providers. All of them speak the OpenAI chat format, with small differences."""
import copy
import json

import httpx

from .config import PROVIDERS

# connect fast or give up; read = longest silence we accept between two pieces of a response
TIMEOUT = httpx.Timeout(15, connect=3)
# A stream sends its first piece early. Gemini sometimes stalls (we saw over 15 s), so give up on it sooner.
STREAM_TIMEOUT = httpx.Timeout(10, connect=3)
client = httpx.AsyncClient(timeout=TIMEOUT, limits=httpx.Limits(max_connections=500, max_keepalive_connections=100))

# Only fields every provider understands. Unknown fields make some providers return 400.
FORWARDED = ("messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p",
             "max_tokens", "stop", "seed", "response_format")


class ProviderError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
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


def request_for(model, payload, timeout=TIMEOUT):
    provider = PROVIDERS[model.provider]
    return client.build_request("POST", f"{provider.base_url}/chat/completions", json=payload, timeout=timeout,
                                headers={"Authorization": f"Bearer {provider.api_key}"})


def raise_for_status(response):
    if response.status_code != 200:
        try:
            retry_after = float(response.headers.get("retry-after", ""))
        except ValueError:
            retry_after = None
        raise ProviderError(response.status_code, response.text[:300], retry_after)


async def complete(model, body):
    """One non-streaming call. Returns the response as a dict."""
    try:
        response = await client.send(request_for(model, build_payload(model, body)))
        raise_for_status(response)
        return response.json()
    except httpx.TimeoutException:
        raise ProviderError(504, "provider timed out")
    except (httpx.HTTPError, json.JSONDecodeError) as error:
        raise ProviderError(502, f"provider connection failed: {type(error).__name__}")


async def stream(model, body):
    """One streaming call. Yields chunks as dicts; the last one carries token usage."""
    payload = {**build_payload(model, body), "stream": True, "stream_options": {"include_usage": True}}
    response = None
    try:
        response = await client.send(request_for(model, payload, STREAM_TIMEOUT), stream=True)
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
                yield chunk
    except httpx.TimeoutException:
        raise ProviderError(504, "provider timed out")
    except (httpx.HTTPError, json.JSONDecodeError) as error:
        raise ProviderError(502, f"provider connection failed: {type(error).__name__}")
    finally:
        if response:
            await response.aclose()
