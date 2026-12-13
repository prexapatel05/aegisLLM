"""Two-tier response cache: L1 exact (Redis) then L2 semantic (pgvector).

Failure policy: the cache fails open. If Redis or Postgres errors, the lookup is a
MISS and the request goes upstream; a broken cache never breaks requests.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegis_common.models import ChatCompletionRequest
from aegis_common.settings import Settings
from aegis_gateway import metrics
from aegis_gateway.cache import eligibility
from aegis_gateway.cache.eligibility import Eligibility
from aegis_gateway.cache.embedder import Embedder, Vector
from aegis_gateway.cache.l1_exact import CachedAnswer, L1ExactCache
from aegis_gateway.cache.l2_semantic import L2SemanticCache, SemanticHit
from aegis_gateway.cache.recheck import HitVerifier

log = logging.getLogger(__name__)

HIT_EXACT = "HIT-EXACT"
HIT_SEMANTIC = "HIT-SEMANTIC"
MISS = "MISS"
BYPASS = "BYPASS"


@dataclass(slots=True)
class Lookup:
    result: str  # HIT-EXACT | HIT-SEMANTIC | MISS | BYPASS
    eligibility: Eligibility
    answer: CachedAnswer | None = None
    vector: Vector | None = None  # reused for the cache write on a miss
    similarity: float | None = None

    @property
    def hit(self) -> bool:
        return self.answer is not None


class CacheService:
    def __init__(
        self,
        redis: Redis,
        settings: Settings,
        l2: L2SemanticCache | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self._s = settings
        self._l1 = L1ExactCache(redis, settings.cache_ttl_s)
        self._l2 = l2 if embedder is not None else None
        self._embedder = embedder
        if not settings.cache_sig_key and l2 is not None:
            log.warning(
                "AEGIS_CACHE_SIG_KEY is empty: prompt signatures use a public default key "
                "and could be reversed with a dictionary attack"
            )
        self._verifier = HitVerifier(settings.cache_sig_key or "aegis-default-signature-key")

    @property
    def semantic_enabled(self) -> bool:
        return self._l2 is not None

    def eligibility(
        self, req: ChatCompletionRequest, masked: list[dict[str, Any]], header: str | None
    ) -> Eligibility:
        if not self._s.cache_enabled:
            return Eligibility(False, "disabled")
        return eligibility.check(req, masked, header, self._s.cache_max_temperature)

    async def lookup(self, tenant_id: str, model: str, e: Eligibility) -> Lookup:
        if not e.eligible:
            metrics.CACHE_RESULTS.labels(BYPASS).inc()
            return Lookup(BYPASS, e)

        key = eligibility.l1_key(tenant_id, model, e)
        try:
            answer = await self._l1.get(key)
        except RedisError:
            metrics.REDIS_ERRORS.labels("cache").inc()
            answer = None
        if answer is not None:
            metrics.CACHE_RESULTS.labels(HIT_EXACT).inc()
            return Lookup(HIT_EXACT, e, answer)

        vector: Vector | None = None
        if self._l2 is not None and self._embedder is not None:
            vector = await self._embedder.embed_hot(e.prompt)
            if vector is not None:
                hit = await self._semantic_hit(vector, tenant_id, model, e)
                if hit is not None:
                    metrics.CACHE_RESULTS.labels(HIT_SEMANTIC).inc()
                    return Lookup(HIT_SEMANTIC, e, hit.answer, vector, hit.similarity)

        metrics.CACHE_RESULTS.labels(MISS).inc()
        return Lookup(MISS, e, vector=vector)

    async def _semantic_hit(
        self, vector: Vector, tenant_id: str, model: str, e: Eligibility
    ) -> SemanticHit | None:
        """Nearest candidates above the threshold; the first that passes the re-check wins."""
        assert self._l2 is not None
        try:
            found = await self._l2.candidates(
                vector, tenant_id, model, e.system_hash, self._s.cache_candidates
            )
        except Exception:
            log.warning("semantic cache lookup failed", exc_info=True)
            return None
        if not self._s.cache_recheck_enabled:
            return found[0] if found else None
        query_sig = self._verifier.signature(e.prompt)
        for hit in found:
            reason = self._verifier.reject_reason(hit.signature, query_sig)
            if reason is None:
                return hit
            metrics.CACHE_RECHECK_REJECTIONS.labels(reason).inc()
        return None

    async def after_semantic_hit(self, tenant_id: str, model: str, lookup: Lookup) -> None:
        """Promote a semantic hit into L1 so the exact same prompt is cheaper next time."""
        if lookup.answer is None:
            return
        try:
            await self._l1.set(
                eligibility.l1_key(tenant_id, model, lookup.eligibility), lookup.answer
            )
        except RedisError:
            metrics.REDIS_ERRORS.labels("cache").inc()

    async def store(self, tenant_id: str, model: str, lookup: Lookup, answer: CachedAnswer) -> None:
        """Runs after the response is complete (never on the client's time)."""
        e = lookup.eligibility
        if not e.eligible or not answer.text:
            return
        try:
            await self._l1.set(eligibility.l1_key(tenant_id, model, e), answer)
        except RedisError:
            metrics.REDIS_ERRORS.labels("cache").inc()
        if self._l2 is None or self._embedder is None:
            return
        vector = lookup.vector
        if vector is None:
            vector = await self._embedder.embed_background(e.prompt)
        if vector is None:
            return
        try:
            await self._l2.store(
                vector,
                tenant_id,
                model,
                e.system_hash,
                e.prompt_hash,
                answer,
                self._verifier.signature(e.prompt),
            )
        except Exception:
            log.warning("semantic cache write failed", exc_info=True)
