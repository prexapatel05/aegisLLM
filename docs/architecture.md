# Architecture

```
                 ┌────────────── client (any OpenAI SDK, base_url changed) ──────────────┐
                 ▼
              Nginx (least_conn, proxy_buffering off)
             ┌──┴───────────────┐
             ▼                  ▼
        gateway-1           gateway-2          one uvicorn worker each; all state in Redis
             │
   1 request ID ─ 2 auth ─ 3 rate limit + budget (Lua) ─ 4 PII mask ─ 5 cache ─ 6 router/relay
                    │              │                                    │   │        │
                    ▼              ▼                                    ▼   ▼        ▼
                 Redis key     Redis bucket,                      Redis L1  pgvector  Groq → Gemini
                 cache 60 s    budget counter                     (exact)   (L2)     (breaker in Redis)
                    │
                    └─ miss → Postgres api_keys

   after the response (background task): settle budget · write cache · XADD usage_events · metrics
                                                                    │
                                                                    ▼
                                                     usage worker (XREADGROUP, batch 500 / 1 s)
                                                                    │
                                                                    ▼
                                                     Postgres usage_records (ON CONFLICT DO NOTHING)
```

## Request path, step by step

| # | Step | Module | Notes |
| --- | --- | --- | --- |
| 1 | Request ID | `middleware.py` | pure ASGI; echoes `X-Request-Id`; tags every log line |
| 2 | Auth | `auth.py`, `keys.py` | SHA-256 of the key → `key:{hash}` in Redis (60 s), Postgres on miss, 10 s negative cache |
| 3 | Limits | `ratelimit.py`, `lua/ratelimit.lua` | token bucket + daily budget in one `EVALSHA`; reserves the *estimate* |
| 4 | PII | `pii.py` | one-way masking before the cache key and before upstream |
| 5 | Cache | `cache/` | eligibility → L1 exact (Redis) → L2 semantic (pgvector, embeddings on a bounded thread pool) |
| 6 | Route + relay | `routing/relay.py`, `routing/breaker.py` | failover only before the first byte; error frame after it |

After the response, `chat.finalize` settles the budget with the real token count,
writes the cache (only for `finish_reason = stop`), emits one usage event and
records metrics. The client never waits for any of it.

## Key decisions and tradeoffs

**Failover only before the first byte.** `open_stream` waits for the first `data:`
line before the HTTP response starts, so a failed provider can still become a
clean failover or a real 502/503 status. After that a failure ends the stream with
an OpenAI-style error frame. Splicing a second model's answer onto a half-sent one
would produce a wrong answer that looks right.

**Lua for limits and the breaker.** Check-then-act across two round trips is a race
between replicas. A Lua script runs atomically on the Redis server and uses Redis's
own clock (`TIME`), so replicas never disagree about time. All keys of one script
share a `{hash tag}`, so the scripts stay valid on Redis Cluster.

**Reserve, then settle.** The budget is charged with a pessimistic estimate
(prompt chars / 4 + `max_tokens`) up front, and corrected with the real usage from
the last stream frame (`stream_options.include_usage`). Cache hits and failed
requests settle to zero.

**Embeddings never block the loop.** ONNX runs on a `ThreadPoolExecutor` (it
releases the GIL). A semaphore with a 50 ms wait plus a 250 ms timeout means an
overloaded embedder skips the semantic cache instead of slowing requests.
`aegis_event_loop_lag_seconds` shows the loop stays free.

**Cache safety over hit rate.** Only single-turn, tool-free requests with
temperature <= 0.2 are cached, keyed by tenant, model and system-prompt hash. The
eval set includes hand-written near-miss pairs to measure *wrong* hits, not just hits.

**Re-check on semantic hits.** Sentence embeddings barely see word order:
"Celsius to Fahrenheit" vs "Fahrenheit to Celsius" scores 0.997, so no threshold
alone keeps wrong hits under 1 %. L2 returns the 3 nearest candidates above the
threshold, and each must pass cheap lexical rules on the content words
(`cache/recheck.py`): not the same words reordered, not exactly one word swapped,
no different numbers, no antonym pair. The rules can only turn a hit into a miss,
so their cost is a lost hit, never a wrong answer. Each entry stores the ordered
content words as keyed HMACs (`AEGIS_CACHE_SIG_KEY`), not the prompt text; the rules
only need equality, so they compare hashes. Rejections are counted in
`aegis_cache_recheck_rejections_total{reason}`.

**Usage off the request path.** `XADD` is O(1). The worker gives at-least-once
delivery (ack after commit); `ON CONFLICT (request_id) DO NOTHING` makes duplicates
no-ops; `XAUTOCLAIM` recovers a crashed worker's messages; poison messages go to a DLQ.

**Metrics without per-key labels.** Key or tenant as a Prometheus label means
unbounded series. Per-key views come from `usage_records` in Postgres.

## Failure behavior

| Dependency down | Behavior |
| --- | --- |
| Redis | auth falls back to Postgres; cache and breaker fail **open** (skipped); rate limit fails **closed** by default (`AEGIS_RATELIMIT_FAIL_OPEN`); usage events are dropped and counted |
| Postgres | keys already cached in Redis keep working for up to 60 s; semantic cache misses; worker leaves events pending and retries |
| A provider | breaker opens after >= 5 failures at >= 50 % in 60 s (or at once on 429 + Retry-After); traffic moves to the next provider |
| All providers | 503 with Retry-After if all breakers are open, else 502 |
| Embedder overloaded | semantic lookup skipped (`aegis_embed_skips_total`) |

## pgvector filtered search

HNSW with selective `WHERE` filters can return fewer rows than `LIMIT`. Each pool
connection sets `hnsw.iterative_scan = strict_order` (pgvector >= 0.8). Fine for v1
with few tenants; at scale, partition `cache_entries` by tenant.

## Scaling to 10x

Gateways are stateless: add replicas. Redis becomes a Cluster (scripts are already
hash-tagged). Postgres gets a read replica for L2 lookups, and `usage_records` gets
monthly partitions. Workers scale out in the same consumer group.
