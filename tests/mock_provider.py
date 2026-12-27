"""A fake OpenAI-compatible provider. Its answers depend only on the request, so tests are repeatable.

Special words in the last user message change the behaviour:
  LONGSTREAM streams 100 words, 15 ms apart, like a real model writing a paragraph
  STALL      the first call with this text hangs for 12 s, a repeat answers at once (Gemini does this)
  SLOW       a healthy but long answer: ten words, one second apart
  DIE        the stream breaks after two chunks
  CUT        the stream just ends after two chunks, without a finish reason
  BOTH       two tool calls, streamed the way Gemini does it: no index, and "stop" as the finish reason
  UNCLEAR    as a topic judge, mock-cheap says nothing; NOBODY KNOWS: every judge says nothing
  GOOD:{..}  in JSON mode, first answer is broken; the repair call gets the JSON after GOOD:
Model names do too: mock-limited always returns 429, mock-broken always returns 500.
"""
import asyncio
import json
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
FIRST_TOKEN_DELAY = 0.05  # the load test subtracts this to get gateway overhead


stalled = set()


def words(text):
    return len(str(text).split())


def answer(body):
    """Returns (content, tool_calls)."""
    messages = body["messages"]
    system = " ".join(str(m["content"]) for m in messages if m["role"] == "system")
    last = messages[-1]
    user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    if isinstance(user, list):
        user = " ".join(p.get("text", "") for p in user)

    if "topic classifier" in system:
        if "NOBODY KNOWS" in user or ("UNCLEAR" in user and body["model"] == "mock-cheap"):
            return "", None
        return ("yes" if "vote" in user.lower() else "no"), None
    if body.get("tools") and last["role"] == "user":
        order = re.search(r"TOM-\d+", user)
        call = {
            "id": "call_1", "type": "function",
            "function": {"name": body["tools"][0]["function"]["name"],
                         "arguments": json.dumps({"order_id": order.group() if order else "TOM-1"})},
        }
        return None, [call, {**call, "id": "call_2"}] if "BOTH" in user else [call]
    if body.get("response_format"):
        everything = " ".join(str(m["content"]) for m in messages)
        good = re.search(r"GOOD:(\{.*?\})", everything)
        return (good.group(1) if good and "did not match" in user else "sorry, no json"), None
    if "refund decisions" in system:
        # Lets the eval test see a difference between prompt versions.
        return ("deny" if "7 days" in system else "approve"), None
    if "SLOW" in user:
        return "one two three four five six seven eight nine ten", None
    if "LONGSTREAM" in user:
        return " ".join(["word"] * 100), None
    return f"You said: {user}", None


@app.post("/{provider}/chat/completions")
async def chat(provider: str, request: Request):
    body = await request.json()
    model = body["model"]
    if model == "mock-limited":
        return JSONResponse({"error": {"message": "slow down"}}, 429, headers={"retry-after": "2"})
    if model == "mock-broken":
        return JSONResponse({"error": {"message": "boom"}}, 500)

    text = str(body["messages"][-1]["content"])
    if "STALL" in text and text not in stalled:
        stalled.add(text)
        await asyncio.sleep(12)
    await asyncio.sleep(FIRST_TOKEN_DELAY)
    content, tool_calls = answer(body)
    prompt_tokens = sum(words(m.get("content")) for m in body["messages"])
    completion_tokens = words(content) if content else 5
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
             "total_tokens": prompt_tokens + completion_tokens}
    finish = "tool_calls" if tool_calls else "stop"
    base = {"id": "mock", "created": 1, "model": model}

    if not body.get("stream"):
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {**base, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}]}

    async def events():
        def event(delta, finish_reason=None):
            choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
            return "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [choice]}) + "\n\n"

        if tool_calls:
            if len(tool_calls) > 1:
                for call in tool_calls:
                    yield event({"role": "assistant", "tool_calls": [call]})
                yield event({}, "stop")
                yield "data: [DONE]\n\n"
                return
            yield event({"role": "assistant", "tool_calls": [{"index": 0, **tool_calls[0]}]})
        else:
            for n, word in enumerate(content.split(" ")):
                if n == 2 and "DIE" in content:
                    raise RuntimeError("provider died mid-stream")
                if n == 2 and "CUT" in content:
                    return
                yield event({"role": "assistant", "content": " " * (n > 0) + word})
                await asyncio.sleep(1 if "SLOW" in text else 0.015)
        yield event({}, finish)
        yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
