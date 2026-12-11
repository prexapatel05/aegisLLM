"""Prometheus metrics.

Rule: never use the API key or tenant as a label. Label values must come from a
small fixed set, or every new key creates new time series without bound and
Prometheus memory grows with the customer count. Per-key views come from the
usage_records table in Postgres instead.

One uvicorn worker per container means the default in-process registry is
correct (no prometheus multiprocess mode needed).
"""

from __future__ import annotations

import asyncio
import contextlib

from prometheus_client import Counter, Gauge, Histogram

_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)
_OVERHEAD_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5)

REQUEST_SECONDS = Histogram(
    "aegis_request_seconds",
    "End-to-end request time as seen by the gateway",
    ["provider", "model", "cache", "status"],
    buckets=_LATENCY_BUCKETS,
)
TTFT_SECONDS = Histogram(
    "aegis_ttft_seconds",
    "Time from request arrival to first upstream byte",
    ["provider", "model"],
    buckets=_LATENCY_BUCKETS,
)
OVERHEAD_SECONDS = Histogram(
    "aegis_overhead_seconds",
    "Gateway time not spent waiting on the upstream provider",
    ["provider", "model", "cache"],
    buckets=_OVERHEAD_BUCKETS,
)
CACHE_RESULTS = Counter("aegis_cache_results_total", "Cache lookups by result", ["result"])
BREAKER_STATE = Gauge(
    "aegis_breaker_state", "Circuit breaker state (0 closed, 1 half-open, 2 open)", ["provider"]
)
RATELIMIT_REJECTIONS = Counter(
    "aegis_ratelimit_rejections_total", "Requests rejected by rate limit or budget", ["reason"]
)
PII_MASKS = Counter("aegis_pii_masks_total", "PII matches masked, by type", ["type"])
FAILOVERS = Counter("aegis_failovers_total", "Requests that moved to a backup provider", ["to"])
UPSTREAM_FAILURES = Counter(
    "aegis_upstream_failures_total", "Upstream failures by provider and kind", ["provider", "kind"]
)
CACHE_RECHECK_REJECTIONS = Counter(
    "aegis_cache_recheck_rejections_total",
    "Semantic candidates rejected by the lexical re-check",
    ["reason"],
)
EMBED_SKIPS = Counter(
    "aegis_embed_skips_total", "Semantic lookups skipped to protect latency", ["reason"]
)
INFLIGHT_STREAMS = Gauge("aegis_inflight_streams", "Streams currently being relayed")
EVENT_LOOP_LAG = Gauge(
    "aegis_event_loop_lag_seconds", "How late a 250 ms timer fires; near 0 = loop is free"
)
REDIS_ERRORS = Counter("aegis_redis_errors_total", "Redis errors by component", ["component"])
USAGE_EMIT_FAILURES = Counter("aegis_usage_emit_failures_total", "Usage events that were lost")
BACKGROUND_TASKS = Gauge("aegis_background_tasks", "After-response tasks still running")

BREAKER_STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}


async def event_loop_lag_monitor(interval: float = 0.25) -> None:
    """If anything blocks the loop (CPU work, sync I/O), this timer fires late."""
    loop = asyncio.get_running_loop()
    with contextlib.suppress(asyncio.CancelledError):
        while True:
            start = loop.time()
            await asyncio.sleep(interval)
            EVENT_LOOP_LAG.set(max(0.0, loop.time() - start - interval))
