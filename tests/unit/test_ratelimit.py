"""Lua rate limiter + budget. Runs on real Redis when Docker is available."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from redis.asyncio import Redis

from aegis_gateway.keys import KeyInfo
from aegis_gateway.ratelimit import RateLimiter, budget_key


def key(rpm: int = 50, budget: int = 10_000_000, kid: str = "k1") -> KeyInfo:
    return KeyInfo(kid, "tenant", "test", rpm, budget)


async def test_200_concurrent_requests_against_limit_50(
    redis_factory: Callable[[], Redis],
) -> None:
    """Exactly 50 allowed, from 4 independent clients (as if 4 replicas)."""
    clients = [redis_factory() for _ in range(4)]
    await clients[0].flushall()
    limiters = [RateLimiter(c) for c in clients]
    k = key(rpm=50)
    results = await asyncio.gather(*(limiters[i % 4].reserve(k, 10) for i in range(200)))
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 50
    rejected = [r for r in results if not r.allowed]
    assert all(r.reason == "rpm" and r.retry_after_ms > 0 for r in rejected)
    # only allowed requests were charged
    day = allowed[0].day
    assert int(await clients[0].get(budget_key("k1", day))) == 50 * 10
    for c in clients:
        await c.aclose()


async def test_budget_rejection_charges_nothing(redis: Redis) -> None:
    rl = RateLimiter(redis)
    k = key(rpm=1000, budget=1000)
    first = await rl.reserve(k, 600)
    assert first.allowed and first.remaining_tokens == 400
    second = await rl.reserve(k, 600)
    assert not second.allowed and second.reason == "budget"
    assert second.retry_after_ms > 0
    assert int(await redis.get(budget_key("k1", first.day))) == 600


async def test_settlement_refunds_and_charges(redis: Redis) -> None:
    rl = RateLimiter(redis)
    k = key(rpm=1000, budget=100_000)
    r1 = await rl.reserve(k, 1124)
    await rl.settle(r1, 300)  # real usage was lower: refund 824
    assert int(await redis.get(budget_key("k1", r1.day))) == 300
    r2 = await rl.reserve(k, 100)
    await rl.settle(r2, 250)  # real usage was higher: charge 150 more
    assert int(await redis.get(budget_key("k1", r1.day))) == 550
    await rl.settle(r2, 999)  # settling twice is a no-op
    assert int(await redis.get(budget_key("k1", r1.day))) == 550


async def test_budget_key_ttl_is_kept_after_settlement(redis: Redis) -> None:
    rl = RateLimiter(redis)
    r = await rl.reserve(key(rpm=10), 500)
    await rl.settle(r, 100)
    ttl = await redis.ttl(budget_key("k1", r.day))
    assert 0 < ttl <= 172800


async def test_429_headers() -> None:
    from aegis_gateway.ratelimit import Reservation

    h = Reservation(False, 0, 10, 1500, "rpm").headers()
    assert h["Retry-After"] == "2" and h["retry-after-ms"] == "1500"
    assert h["X-RateLimit-Remaining"] == "0"


async def test_fails_closed_when_redis_is_down() -> None:
    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2, decode_responses=True)
    r = await RateLimiter(dead).reserve(key(), 10)
    assert not r.allowed and r.reason == "redis_down_closed"
    r = await RateLimiter(dead, fail_open=True).reserve(key(), 10)
    assert r.allowed and r.reason == "redis_down_open"
    await dead.aclose()
