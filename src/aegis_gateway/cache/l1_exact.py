"""L1 exact-match cache in Redis.

Key: ``c1:sha256(tenant | model | system-prompt hash | normalized prompt)``, TTL 24 h.
The tenant is part of the hashed key, so tenants can never read each other's entries.
"""

from __future__ import annotations

from dataclasses import dataclass

import orjson
from redis.asyncio import Redis


@dataclass(frozen=True, slots=True)
class CachedAnswer:
    text: str
    prompt_tokens: int
    completion_tokens: int

    def dumps(self) -> bytes:
        return orjson.dumps({"t": self.text, "p": self.prompt_tokens, "c": self.completion_tokens})

    @classmethod
    def loads(cls, raw: str | bytes) -> CachedAnswer:
        d = orjson.loads(raw)
        return cls(text=d["t"], prompt_tokens=int(d["p"]), completion_tokens=int(d["c"]))


class L1ExactCache:
    def __init__(self, redis: Redis, ttl_s: int) -> None:
        self._redis = redis
        self._ttl = ttl_s

    async def get(self, key: str) -> CachedAnswer | None:
        raw = await self._redis.get(key)
        return CachedAnswer.loads(raw) if raw else None

    async def set(self, key: str, answer: CachedAnswer) -> None:
        await self._redis.set(key, answer.dumps(), ex=self._ttl)
