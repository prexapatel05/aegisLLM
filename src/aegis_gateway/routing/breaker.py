"""Redis-backed circuit breaker shared by all gateway replicas.

States: CLOSED -> (>= 5 failures and >= 50% failure rate in a rolling 60 s window)
-> OPEN for 30 s -> HALF_OPEN, where ``SET cb:{p}:probe NX PX 10000`` lets exactly
one replica send one probe. Probe success closes it; failure re-opens it.

A 429 carrying Retry-After opens the breaker for exactly that long.

If Redis is down the breaker fails open (allows everything): losing failover
protection is better than rejecting all traffic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegis_common.settings import Settings
from aegis_gateway import lua, metrics

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    state: str

    @property
    def is_probe(self) -> bool:
        return self.allowed and self.state == "half_open"


def _keys(provider: str) -> list[str]:
    return [f"cb:{{{provider}}}", f"cb:{{{provider}}}:probe"]


def _s(v: object) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


class CircuitBreaker:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self._script = redis.register_script(lua.load("breaker.lua"))
        s = settings
        self._max_retry_after = s.breaker_max_retry_after_ms
        self._params = [
            s.breaker_bucket_ms,
            s.breaker_buckets,
            s.breaker_min_failures,
            s.breaker_failure_rate,
            s.breaker_cooldown_ms,
            s.breaker_probe_ttl_ms,
        ]

    async def allow(self, provider: str) -> Decision:
        try:
            res = await self._script(keys=_keys(provider), args=["allow", 0, 0, *self._params])
        except RedisError:
            metrics.REDIS_ERRORS.labels("breaker").inc()
            return Decision(True, "closed")  # fail open
        decision = Decision(int(res[0]) == 1, _s(res[1]))
        metrics.BREAKER_STATE.labels(provider).set(metrics.BREAKER_STATE_VALUES[decision.state])
        return decision

    async def record(self, provider: str, success: bool, retry_after_ms: int = 0) -> str:
        retry_after_ms = min(max(retry_after_ms, 0), self._max_retry_after)
        try:
            res = await self._script(
                keys=_keys(provider),
                args=["record", 1 if success else 0, retry_after_ms, *self._params],
            )
        except RedisError:
            metrics.REDIS_ERRORS.labels("breaker").inc()
            return "unknown"
        state = _s(res)
        metrics.BREAKER_STATE.labels(provider).set(metrics.BREAKER_STATE_VALUES[state])
        if state == "open" and not success:
            log.warning("circuit breaker open", extra={"provider": provider})
        return state

    async def state(self, provider: str) -> str:
        try:
            res = await self._script(keys=_keys(provider), args=["state", 0, 0, *self._params])
        except RedisError:
            metrics.REDIS_ERRORS.labels("breaker").inc()
            return "unknown"
        return _s(res[0])
