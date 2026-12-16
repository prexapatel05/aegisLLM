"""Postgres-backed pieces: key store, L2 semantic cache (pgvector), usage worker.

Needs Docker (Testcontainers: pgvector/pgvector:pg17 + redis:7). Skipped locally
without Docker; CI runs them with AEGIS_REQUIRE_DOCKER=1.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from redis.asyncio import Redis

from aegis_common.usage_event import UsageEvent
from aegis_gateway.cache import HIT_SEMANTIC, MISS, CacheService
from aegis_gateway.cache.eligibility import Eligibility
from aegis_gateway.cache.l1_exact import CachedAnswer
from aegis_gateway.cache.l2_semantic import L2SemanticCache
from aegis_gateway.keys import NewKey, PostgresKeyStore, hash_key
from aegis_worker.consumer import UsageConsumer
from conftest import test_settings

pytestmark = pytest.mark.docker


# ------------------------------------------------------------------ key store


async def test_key_store_lifecycle(pg_pool: Any) -> None:
    store = PostgresKeyStore(pg_pool)
    info, plaintext = await store.create(NewKey("t1", "k", 60, 1000, ("aegis-fast",)))
    stored = await pg_pool.fetchrow("SELECT key_hash, key_prefix FROM api_keys")
    assert stored["key_hash"] == hash_key(plaintext)  # only the hash is stored
    assert plaintext.startswith(stored["key_prefix"])
    assert (await store.get_by_hash(hash_key(plaintext))) == info
    assert await store.revoke(info.id) == hash_key(plaintext)
    assert await store.revoke(info.id) is None
    assert await store.revoke("not-a-uuid") is None
    revoked = await store.get_by_hash(hash_key(plaintext))
    assert revoked is not None and not revoked.is_active


# --------------------------------------------------------------- L2 semantic


def elig(prompt: str, system_hash: str = "s0") -> Eligibility:
    return Eligibility(True, "ok", system_hash=system_hash, prompt=prompt)


async def test_semantic_hit_and_isolation(pg_pool: Any, redis: Redis, fake_embedder: Any) -> None:
    l2 = L2SemanticCache(pg_pool, threshold=0.8, ttl_s=3600)
    svc = CacheService(redis, test_settings(semantic_cache_enabled=True), l2, fake_embedder)
    stored = elig("how do i reset my password on the website")
    miss = await svc.lookup("tenant-a", "aegis-fast", stored)
    assert miss.result == MISS and miss.vector is not None
    await svc.store("tenant-a", "aegis-fast", miss, CachedAnswer("Click 'Forgot password'.", 9, 5))

    near = elig("how do i reset my password on the website please")
    hit = await svc.lookup("tenant-a", "aegis-fast", near)
    assert hit.result == HIT_SEMANTIC and hit.answer is not None
    assert hit.answer.text == "Click 'Forgot password'." and hit.similarity >= 0.8

    assert (await svc.lookup("tenant-b", "aegis-fast", near)).result == MISS  # other tenant
    assert (await svc.lookup("tenant-a", "aegis-smart", near)).result == MISS  # other model
    other_sys = elig(near.prompt, system_hash="s1")
    assert (await svc.lookup("tenant-a", "aegis-fast", other_sys)).result == MISS
    unrelated = elig("what is the capital of france")
    assert (await svc.lookup("tenant-a", "aegis-fast", unrelated)).result == MISS

    # raw prompts are never stored, only hashes
    row = dict(await pg_pool.fetchrow("SELECT * FROM cache_entries"))
    assert not any("password" in str(v) for k, v in row.items() if k != "response_text")


async def test_expired_entries_are_ignored(pg_pool: Any, redis: Redis, fake_embedder: Any) -> None:
    l2 = L2SemanticCache(pg_pool, threshold=0.5, ttl_s=3600)
    vec = await fake_embedder.embed_background("old question")
    await l2.store(vec, "t", "m", "s0", "h1", CachedAnswer("old", 1, 1))
    assert await l2.nearest(vec, "t", "m", "s0") is not None
    await pg_pool.execute("UPDATE cache_entries SET expires_at = now() - interval '1 second'")
    assert await l2.nearest(vec, "t", "m", "s0") is None


async def test_upsert_same_prompt(pg_pool: Any, fake_embedder: Any) -> None:
    l2 = L2SemanticCache(pg_pool, threshold=0.5, ttl_s=3600)
    vec = await fake_embedder.embed_background("q")
    await l2.store(vec, "t", "m", "s0", "h1", CachedAnswer("v1", 1, 1))
    await l2.store(vec, "t", "m", "s0", "h1", CachedAnswer("v2", 1, 1))
    assert await pg_pool.fetchval("SELECT count(*) FROM cache_entries") == 1
    hit = await l2.nearest(vec, "t", "m", "s0")
    assert hit is not None and hit.answer.text == "v2"


# ---------------------------------------------------------------- usage worker

KEY_ID = "00000000-0000-0000-0000-0000000000aa"


def event(rid: str, **kw: Any) -> UsageEvent:
    base: dict[str, Any] = dict(
        request_id=rid,
        key_id=KEY_ID,
        tenant_id="t",
        provider="mock-primary",
        model_alias="aegis-fast",
        cache_result="MISS",
        status_code=200,
        ttft_ms=12,
        total_ms=200,
        overhead_ms=2,
        prompt_tokens=10,
        completion_tokens=20,
        created_at=datetime.now(UTC),
    )
    return UsageEvent(**{**base, **kw})


def consumer(redis: Redis, pg_pool: Any, **kw: Any) -> UsageConsumer:
    s = test_settings(worker_batch_ms=100, worker_claim_idle_ms=0, **kw)
    return UsageConsumer(redis, pg_pool, s, consumer="test-1")


async def read_batch(c: UsageConsumer) -> list[Any]:
    resp = await c.redis.xreadgroup(c.group, c.consumer, {c.stream: ">"}, count=1000, block=100)
    return [m for _s, msgs in resp or [] for m in msgs]


async def test_worker_inserts_and_is_idempotent(redis: Redis, pg_pool: Any) -> None:
    c = consumer(redis, pg_pool)
    await c.ensure_group()
    for i in range(10):
        await redis.xadd(c.stream, event(f"r{i}").to_stream_fields())
    # the same event delivered twice (at-least-once): must land once
    await redis.xadd(c.stream, event("r0").to_stream_fields())
    assert await c.flush(await read_batch(c))
    assert await pg_pool.fetchval("SELECT count(*) FROM usage_records") == 10
    pending = await redis.xpending(c.stream, c.group)
    assert pending["pending"] == 0  # everything acked


async def test_worker_dead_letters_bad_messages(redis: Redis, pg_pool: Any) -> None:
    c = consumer(redis, pg_pool)
    await c.ensure_group()
    await redis.xadd(c.stream, {"garbage": "1"})
    await redis.xadd(c.stream, event("ok").to_stream_fields())
    assert await c.flush(await read_batch(c))
    assert await pg_pool.fetchval("SELECT count(*) FROM usage_records") == 1
    dlq = await redis.xrange(c.dlq)
    assert len(dlq) == 1 and dlq[0][1]["_reason"] == "unparseable"


async def test_worker_recovers_pending_and_dlqs_poison(redis: Redis, pg_pool: Any) -> None:
    c = consumer(redis, pg_pool, worker_max_deliveries=3)
    await c.ensure_group()
    await redis.xadd(c.stream, event("crashed").to_stream_fields())
    await read_batch(c)  # delivered once, never acked: a crashed worker
    assert await c.recover_pending() == 1  # XAUTOCLAIM takes it over and writes it
    assert await pg_pool.fetchval("SELECT count(*) FROM usage_records") == 1

    # a message that keeps failing is dead-lettered after max deliveries
    await redis.xadd(c.stream, event("poison").to_stream_fields())
    await read_batch(c)  # delivery 1
    for _ in range(2):  # deliveries 2 and 3
        await redis.xautoclaim(c.stream, c.group, "other", min_idle_time=0, start_id="0-0")
    await c.recover_pending()
    dlq = await redis.xrange(c.dlq)
    assert [f["_reason"] for _id, f in dlq] == ["max_deliveries"]


async def test_usage_endpoint_aggregates(pg_pool: Any) -> None:
    store = PostgresKeyStore(pg_pool)
    rows = [
        event(f"u{i}", cache_result="HIT-EXACT" if i % 2 else "MISS").as_row() for i in range(6)
    ]
    from aegis_common.usage_event import USAGE_INSERT_SQL

    await pg_pool.executemany(USAGE_INSERT_SQL, rows)
    today = datetime.now(UTC).date()
    usage = await store.usage(KEY_ID, date(2000, 1, 1), today)
    day = usage["days"][0]
    assert day["requests"] == 6 and day["cache_hits"] == 3
    assert day["prompt_tokens"] == 60


async def test_list_keys_and_summary_match_in_memory_store(pg_pool: Any) -> None:
    """The dashboard queries: Postgres and the in-memory store must agree."""
    from aegis_common.usage_event import USAGE_INSERT_SQL
    from aegis_gateway.keys import InMemoryKeyStore

    store = PostgresKeyStore(pg_pool)
    a, _ = await store.create(NewKey("t1", "a", 60, 1000))
    b, _ = await store.create(NewKey("t1", "b", 60, 1000))
    await store.revoke(b.id)
    active = await store.list_keys(include_revoked=False)
    assert [k["id"] for k in active] == [a.id]
    assert set(active[0]) >= {"key_prefix", "created_at", "allowed_models", "is_active"}
    assert not any("hash" in f for f in active[0])
    assert len(await store.list_keys(include_revoked=True)) == 2

    events = [
        event(
            f"s{i}",
            provider="p1" if i < 4 else "p2",
            status_code=200 if i else 502,
            ttft_ms=10 * (i + 1),
            failover_count=i % 2,
        )
        for i in range(6)
    ]
    await pg_pool.executemany(USAGE_INSERT_SQL, [e.as_row() for e in events])
    mem = InMemoryKeyStore()
    for e in events:
        mem.record(e)

    today = datetime.now(UTC).date()
    pg, im = await store.usage_summary(today, today), await mem.usage_summary(today, today)
    assert pg["days"] == im["days"]
    assert pg["top_keys"] == im["top_keys"]
    assert pg["providers"] == im["providers"]  # same p95 definition on both sides
