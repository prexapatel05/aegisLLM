"""Per-key RPM limit + daily token budget, with post-stream settlement.

1. ``reserve``: one EVALSHA (ratelimit.lua) checks the token bucket and charges the
   *estimated* tokens to today's budget atomically.
2. ``settle``: after the response, INCRBY the difference between real and estimated
   tokens (negative = refund). Cache hits and failed requests settle to 0.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegis_common.models import message_text
from aegis_gateway import lua, metrics
from aegis_gateway.keys import KeyInfo

log = logging.getLogger(__name__)


def estimate_tokens(
    messages: list[dict[str, Any]], max_tokens: int | None, default_cap: int
) -> int:
    """Prompt characters / 4 + output cap. Deliberately pessimistic."""
    chars = sum(len(message_text(m)) for m in messages)
    return math.ceil(chars / 4) + (max_tokens or default_cap)


def budget_key(key_id: str, day: str) -> str:
    return f"budget:{{{key_id}}}:{day}"


def bucket_key(key_id: str) -> str:
    return f"rl:{{{key_id}}}"


@dataclass(slots=True)
class Reservation:
    allowed: bool
    remaining_requests: int
    remaining_tokens: int
    retry_after_ms: int
    reason: str
    key_id: str = ""
    day: str = ""
    reserved_tokens: int = 0  # what was charged up front; 0 if nothing was
    settled: bool = False

    def headers(self) -> dict[str, str]:
        h = {
            "X-RateLimit-Remaining": str(max(self.remaining_requests, 0)),
            "X-RateLimit-Remaining-Tokens": str(max(self.remaining_tokens, 0)),
        }
        if not self.allowed:
            h["Retry-After"] = str(max(1, math.ceil(self.retry_after_ms / 1000)))
            # the official OpenAI SDKs prefer this precise header when present
            h["retry-after-ms"] = str(self.retry_after_ms)
        return h


class RateLimiter:
    def __init__(self, redis: Redis, *, fail_open: bool = False) -> None:
        self._redis = redis
        self._fail_open = fail_open
        self._script = redis.register_script(lua.load("ratelimit.lua"))

    async def reserve(self, key: KeyInfo, estimated_tokens: int) -> Reservation:
        day = datetime.now(UTC).strftime("%Y%m%d")
        try:
            res = await self._script(
                keys=[bucket_key(key.id), budget_key(key.id, day)],
                args=[key.rpm_limit, estimated_tokens, key.daily_token_budget],
            )
        except RedisError:
            metrics.REDIS_ERRORS.labels("ratelimit").inc()
            if self._fail_open:
                log.warning("redis down: rate limit failing OPEN")
                return Reservation(True, -1, -1, 0, "redis_down_open", key.id, day, 0)
            log.warning("redis down: rate limit failing CLOSED")
            return Reservation(False, 0, 0, 1000, "redis_down_closed", key.id, day, 0)

        allowed, rem_req, rem_tok, retry_ms, reason = res
        reason = reason.decode() if isinstance(reason, bytes) else str(reason)
        ok = int(allowed) == 1
        if not ok:
            metrics.RATELIMIT_REJECTIONS.labels(reason).inc()
        return Reservation(
            allowed=ok,
            remaining_requests=int(rem_req),
            remaining_tokens=int(rem_tok),
            retry_after_ms=int(retry_ms),
            reason=reason,
            key_id=key.id,
            day=day,
            reserved_tokens=estimated_tokens if ok else 0,
        )

    async def settle(self, reservation: Reservation | None, actual_tokens: int) -> None:
        """Charge (or refund) the difference between real and reserved tokens."""
        if reservation is None or reservation.settled or reservation.reserved_tokens == 0:
            return
        reservation.settled = True
        delta = actual_tokens - reservation.reserved_tokens
        if delta == 0:
            return
        try:
            # INCRBY keeps the key's existing TTL
            await self._redis.incrby(budget_key(reservation.key_id, reservation.day), delta)
        except RedisError:
            metrics.REDIS_ERRORS.labels("ratelimit").inc()
            log.warning("budget settlement lost (redis down)", extra={"delta": delta})
