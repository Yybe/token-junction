"""Opening and closing of the circuit breaker, with the 30 s wait shortened to 1 s."""
import asyncio

import fakeredis
import pytest

from tomato import breaker


@pytest.fixture(autouse=True)
def quick_breaker(monkeypatch):
    monkeypatch.setattr(breaker, "redis", fakeredis.FakeAsyncRedis(decode_responses=True))
    monkeypatch.setattr(breaker, "OPEN_S", 1)


async def fail(times):
    for _ in range(times):
        await breaker.record_failure("p")


def test_opens_after_five_failures():
    async def story():
        await fail(4)
        assert await breaker.allow("p")
        await fail(1)
        assert not await breaker.allow("p")
        assert await breaker.state("p") == "open"
    asyncio.run(story())


def test_success_resets_the_count():
    async def story():
        await fail(4)
        await breaker.record_success("p")
        await fail(4)
        assert await breaker.allow("p")
    asyncio.run(story())


def test_half_open_lets_one_probe_through_and_its_result_decides():
    async def story():
        await fail(5)
        await asyncio.sleep(1.1)
        assert await breaker.state("p") == "half-open"
        assert await breaker.allow("p"), "first caller is the probe"
        assert not await breaker.allow("p"), "everyone else waits"
        await fail(1)  # the probe fails
        assert await breaker.state("p") == "open"
        await asyncio.sleep(1.1)
        assert await breaker.allow("p")
        await breaker.record_success("p")  # the probe works
        assert await breaker.state("p") == "closed"
    asyncio.run(story())
