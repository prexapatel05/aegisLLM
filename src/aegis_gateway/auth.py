"""Bearer-key authentication.

Hot path: SHA-256 the key, read ``key:{hash}`` from Redis (60 s TTL). On a miss,
read Postgres once and cache the result, so Postgres sees about one lookup per key
per minute, not one per request. Unknown keys are negatively cached
for 10 s so a flood of bad keys cannot hammer Postgres.

If Redis is down we go straight to the store (auth keeps working, just slower).
"""

from __future__ import annotations

import logging
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegis_gateway import metrics
from aegis_gateway.errors import AegisError
from aegis_gateway.keys import KeyInfo, KeyStore, hash_key, looks_like_key

log = logging.getLogger(__name__)


def redis_key(key_hash: str) -> str:
    return f"key:{key_hash}"


class Authenticator:
    def __init__(
        self, redis: Redis, store: KeyStore, ttl_s: int = 60, negative_ttl_s: int = 10
    ) -> None:
        self._redis = redis
        self._store = store
        self._ttl = ttl_s
        self._neg_ttl = negative_ttl_s

    async def authenticate(self, authorization: str | None) -> KeyInfo:
        token = _bearer(authorization)
        if token is None or not looks_like_key(token):
            raise _unauthorized(
                "Missing or malformed API key. Use 'Authorization: Bearer ak_live_...'"
            )
        info = await self._lookup(hash_key(token))
        if info is None or not info.is_active:
            raise _unauthorized("Invalid or revoked API key")
        return info

    async def _lookup(self, key_hash: str) -> KeyInfo | None:
        rkey = redis_key(key_hash)
        try:
            cached = cast(dict[str, str], await self._redis.hgetall(rkey))
            if cached:
                if cached.get("missing") == "1":
                    return None
                return KeyInfo.from_redis(cached)
        except RedisError:
            metrics.REDIS_ERRORS.labels("auth").inc()
            log.warning("redis unavailable for key lookup; using store")
            return await self._store.get_by_hash(key_hash)

        info = await self._store.get_by_hash(key_hash)
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                if info is None:
                    pipe.hset(rkey, mapping={"missing": "1"})
                    pipe.expire(rkey, self._neg_ttl)
                else:
                    pipe.hset(rkey, mapping=cast(Any, info.to_redis()))
                    pipe.expire(rkey, self._ttl)
                await pipe.execute()
        except RedisError:
            metrics.REDIS_ERRORS.labels("auth").inc()
        return info

    async def forget(self, key_hash: str) -> None:
        """Called on revoke so revocation is effectively immediate."""
        try:
            await self._redis.delete(redis_key(key_hash))
        except RedisError:
            metrics.REDIS_ERRORS.labels("auth").inc()


def _bearer(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value:
        return None
    return value.strip()


def _unauthorized(message: str) -> AegisError:
    return AegisError(401, message, type_="invalid_request_error", code="invalid_api_key")
