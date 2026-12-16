"""Shared circuit breaker. Two CircuitBreaker objects on separate Redis clients stand
in for two gateway replicas: state set by one must be respected by the other."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from redis.asyncio import Redis

from aegis_gateway.routing.breaker import CircuitBreaker
from conftest import test_settings


def breakers(factory: Callable[[], Redis], **kw: object) -> tuple[CircuitBreaker, CircuitBreaker]:
    s = test_settings(**kw)
    return CircuitBreaker(factory(), s), CircuitBreaker(factory(), s)


async def test_opens_after_threshold_and_is_shared(
    redis: Redis, redis_factory: Callable[[], Redis]
) -> None:
    a, b = breakers(redis_factory)
    for _ in range(4):
        assert await a.record("groq", False) == "closed"
    assert await a.record("groq", False) == "open"  # 5 failures, 100% rate
    # replica B never saw a failure but respects the shared state
    decision = await b.allow("groq")
    assert not decision.allowed and decision.state == "open"
    assert (await b.allow("gemini")).allowed  # other providers unaffected


async def test_needs_failure_rate_not_just_count(
    redis: Redis, redis_factory: Callable[[], Redis]
) -> None:
    a, _ = breakers(redis_factory)
    for _ in range(10):
        await a.record("groq", True)
    for _ in range(5):
        state = await a.record("groq", False)
    assert state == "closed"  # 5 / 15 = 33% < 50%


async def test_half_open_lets_exactly_one_probe(
    redis: Redis, redis_factory: Callable[[], Redis]
) -> None:
    a, b = breakers(redis_factory, breaker_cooldown_ms=200)
    for _ in range(5):
        await a.record("groq", False)
    await asyncio.sleep(0.3)
    decisions = await asyncio.gather(*[(a if i % 2 else b).allow("groq") for i in range(20)])
    probes = [d for d in decisions if d.is_probe]
    assert len(probes) == 1
    assert all(not d.allowed for d in decisions if not d.is_probe)
    # probe succeeds -> closed for everyone
    assert await a.record("groq", True) == "closed"
    assert (await b.allow("groq")).state == "closed"


async def test_failed_probe_reopens(redis: Redis, redis_factory: Callable[[], Redis]) -> None:
    a, b = breakers(redis_factory, breaker_cooldown_ms=200)
    for _ in range(5):
        await a.record("groq", False)
    await asyncio.sleep(0.3)
    assert (await b.allow("groq")).is_probe
    assert await b.record("groq", False) == "open"
    assert not (await a.allow("groq")).allowed


async def test_429_retry_after_opens_for_exactly_that_long(
    redis: Redis, redis_factory: Callable[[], Redis]
) -> None:
    a, _ = breakers(redis_factory, breaker_cooldown_ms=60_000)
    assert await a.record("groq", False, retry_after_ms=300) == "open"
    assert not (await a.allow("groq")).allowed
    await asyncio.sleep(0.4)
    assert (await a.allow("groq")).is_probe  # not the 60 s cooldown


async def test_fails_open_when_redis_is_down() -> None:
    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2, decode_responses=True)
    cb = CircuitBreaker(dead, test_settings())
    assert (await cb.allow("groq")).allowed
    assert await cb.record("groq", False) == "unknown"
    await dead.aclose()
