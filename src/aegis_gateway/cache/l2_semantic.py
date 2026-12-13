"""L2 semantic cache in Postgres + pgvector (HNSW, cosine).

Lookup = the nearest few neighbours filtered on tenant, model, system-prompt hash
and expiry, keeping those with similarity >= threshold (picked by benchmark 4).
The caller then re-checks each candidate (cache/recheck.py) and serves the first
one that passes.

pgvector caveat: with selective WHERE clauses a plain HNSW scan can return fewer
rows than asked for (it filters *after* walking ef_search candidates). Each pool
connection turns on ``hnsw.iterative_scan`` (pgvector >= 0.8), which keeps scanning
until enough rows pass the filter. Fine for v1 with few tenants; at scale you would
partition by tenant or use a partial index per large tenant.

The raw prompt is never stored: only its hash and a keyed-HMAC word signature.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from aegis_gateway.cache.embedder import Vector
from aegis_gateway.cache.l1_exact import CachedAnswer

log = logging.getLogger(__name__)

LOOKUP_SQL = """
SELECT id, response_text, prompt_tokens, completion_tokens, prompt_sig,
       1 - (embedding <=> $1) AS similarity
FROM cache_entries
WHERE tenant_id = $2 AND model = $3 AND system_hash = $4 AND expires_at > now()
ORDER BY embedding <=> $1
LIMIT $5
"""

UPSERT_SQL = """
INSERT INTO cache_entries (tenant_id, model, system_hash, prompt_hash, embedding,
                           response_text, prompt_tokens, completion_tokens, prompt_sig,
                           expires_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, now() + make_interval(secs => $10))
ON CONFLICT (tenant_id, model, system_hash, prompt_hash) DO UPDATE
SET embedding = EXCLUDED.embedding,
    response_text = EXCLUDED.response_text,
    prompt_tokens = EXCLUDED.prompt_tokens,
    completion_tokens = EXCLUDED.completion_tokens,
    prompt_sig = EXCLUDED.prompt_sig,
    expires_at = EXCLUDED.expires_at
"""


async def init_connection(conn: Any) -> None:
    """asyncpg pool ``init`` hook: pgvector codec + iterative index scans."""
    from pgvector.asyncpg import register_vector

    await register_vector(conn)
    try:
        await conn.execute("SET hnsw.iterative_scan = strict_order")
    except Exception:  # pgvector < 0.8
        log.warning("hnsw.iterative_scan not supported; filtered lookups may miss rows")


@dataclass(frozen=True, slots=True)
class SemanticHit:
    entry_id: int
    answer: CachedAnswer
    similarity: float
    signature: tuple[str, ...] = ()


class L2SemanticCache:
    def __init__(self, pool: Any, threshold: float, ttl_s: int) -> None:
        self._pool = pool
        self._threshold = threshold
        self._ttl = ttl_s

    async def candidates(
        self, vector: Vector, tenant_id: str, model: str, system_hash: str, limit: int = 3
    ) -> list[SemanticHit]:
        """Nearest entries above the threshold, best first."""
        rows = await self._pool.fetch(LOOKUP_SQL, vector, tenant_id, model, system_hash, limit)
        return [
            SemanticHit(
                entry_id=row["id"],
                answer=CachedAnswer(
                    row["response_text"], row["prompt_tokens"], row["completion_tokens"]
                ),
                similarity=float(row["similarity"]),
                signature=tuple(row["prompt_sig"] or ()),
            )
            for row in rows
            if float(row["similarity"]) >= self._threshold
        ]

    async def nearest(
        self, vector: Vector, tenant_id: str, model: str, system_hash: str
    ) -> SemanticHit | None:
        found = await self.candidates(vector, tenant_id, model, system_hash, limit=1)
        return found[0] if found else None

    async def store(
        self,
        vector: Vector,
        tenant_id: str,
        model: str,
        system_hash: str,
        prompt_hash: str,
        answer: CachedAnswer,
        signature: Sequence[str] = (),
    ) -> None:
        await self._pool.execute(
            UPSERT_SQL,
            tenant_id,
            model,
            system_hash,
            prompt_hash,
            vector,
            answer.text,
            answer.prompt_tokens,
            answer.completion_tokens,
            list(signature),
            float(self._ttl),
        )

    async def bump_hit(self, entry_id: int) -> None:
        await self._pool.execute(
            "UPDATE cache_entries SET hit_count = hit_count + 1 WHERE id = $1", entry_id
        )
