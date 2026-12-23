"""50 concurrent streams of about 1.6 s each, like real chat answers. Gateway overhead = time to first token via the gateway minus the same call sent
straight to the mock provider. Every question is different, so nothing is served from the cache.

Run: ./dev.sh exec mock-provider python -m tests.loadtest
"""
import asyncio
import json
import random
import statistics
import time
import uuid

import httpx

CONCURRENT, SECONDS = 50, 15


async def first_token_times(url, headers):
    times, errors = [], 0
    stop_at = time.perf_counter() + SECONDS

    async def user():
        nonlocal errors
        # Real users do not all press enter in the same millisecond: spread the starts over one stream length.
        await asyncio.sleep(random.uniform(0, 1.6))
        while time.perf_counter() < stop_at:
            body = {"model": "mock-cheap", "stream": True, "messages": [
                {"role": "user", "content": f"LONGSTREAM Tell me about order {uuid.uuid4().hex[:8]} and why it is late, "
                                            "what the policy says and what you suggest as the next step"}]}
            started, first = time.perf_counter(), None
            async with client.stream("POST", url, json=body, headers=headers) as response:
                async for line in response.aiter_lines():
                    if first is None and line.startswith("data:"):
                        first = (time.perf_counter() - started) * 1000
            if response.status_code == 200 and line == "" and first:
                times.append(first)
            else:
                errors += 1

    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=CONCURRENT)) as client:
        await asyncio.gather(*(user() for _ in range(CONCURRENT)))
    return sorted(times), errors


def at(times, share):
    return times[int(len(times) * share)]


async def main():
    team = httpx.post("http://control-plane:8000/api/eval/team", json={"rpm": 1_000_000}).json()
    direct, _ = await first_token_times("http://localhost:8000/mock-a/chat/completions", {})
    gateway, errors = await first_token_times("http://gateway:8000/v1/chat/completions",
                                              {"Authorization": f"Bearer {team['api_key']}"})
    print(json.dumps({
        "concurrent_streams": CONCURRENT, "requests": len(gateway), "errors": errors,
        "requests_per_s": round(len(gateway) / SECONDS),
        "direct_ms": {"p50": round(at(direct, .5), 1), "p95": round(at(direct, .95), 1)},
        "gateway_ms": {"p50": round(at(gateway, .5), 1), "p95": round(at(gateway, .95), 1)},
        "overhead_ms": {"p50": round(at(gateway, .5) - statistics.median(direct), 1),
                        "p95": round(at(gateway, .95) - statistics.median(direct), 1)},
    }, indent=2))


asyncio.run(main())
