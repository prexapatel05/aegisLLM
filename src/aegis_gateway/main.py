"""FastAPI app and lifespan: pools and clients are created once per process.

Run (one worker per container; scale by running more containers):
    uvicorn aegis_gateway.main:app --host 0.0.0.0 --port 8080 --loop uvloop --http httptools
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from prometheus_client import generate_latest
from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4
from redis.asyncio import Redis
from starlette.responses import Response

from aegis_common.logging import configure_logging
from aegis_common.pg import asyncpg_dsn
from aegis_common.settings import GatewayConfig, Settings, get_settings, load_gateway_config
from aegis_gateway import admin, chat, metrics
from aegis_gateway.auth import Authenticator
from aegis_gateway.cache import CacheService
from aegis_gateway.cache.embedder import Embedder, fastembed_embedder
from aegis_gateway.cache.l2_semantic import L2SemanticCache, init_connection
from aegis_gateway.errors import (
    AegisError,
    JSONResponse,
    aegis_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from aegis_gateway.keys import KeyStore, PostgresKeyStore
from aegis_gateway.middleware import RequestIdMiddleware
from aegis_gateway.ratelimit import RateLimiter
from aegis_gateway.routing.breaker import CircuitBreaker
from aegis_gateway.routing.providers import load_providers
from aegis_gateway.routing.relay import Router
from aegis_gateway.state import AppState, get_state
from aegis_gateway.usage import UsageEmitter

log = logging.getLogger(__name__)


@dataclass
class Overrides:
    """Dependency overrides for tests and local runs without Postgres."""

    redis: Redis | None = None
    key_store: KeyStore | None = None
    pg_pool: Any | None = None
    use_postgres: bool = True
    embedder: Embedder | None = None
    gateway_config: GatewayConfig | None = None
    env: dict[str, str] | None = None  # where provider API keys are read from
    http_transport: httpx.AsyncBaseTransport | None = None
    configure_logs: bool = True


async def _create_pg_pool(settings: Settings, attempts: int = 15) -> Any:
    import asyncpg

    for i in range(1, attempts + 1):
        try:
            pool = await asyncpg.create_pool(
                asyncpg_dsn(settings.database_url),
                min_size=settings.pg_pool_min_size,
                max_size=settings.pg_pool_max_size,
                max_inactive_connection_lifetime=settings.pg_idle_timeout_s,
                init=init_connection,
                # a scaled-to-zero serverless database needs a moment to wake up
                command_timeout=15 if settings.pg_pool_min_size == 0 else 5,
            )
            # min size 0 opens nothing; check the database is reachable now
            try:
                async with pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")
            except BaseException:
                await pool.close()
                raise
            return pool
        except (OSError, asyncpg.PostgresError) as e:
            if i == attempts:
                raise
            log.warning("postgres not ready, retrying", extra={"attempt": i, "err": str(e)})
            await asyncio.sleep(2)
    raise RuntimeError("unreachable")


async def _breaker_gauge_loop(state: AppState, every_s: float = 5.0) -> None:
    """Keeps aegis_breaker_state fresh even when a provider gets no traffic."""
    with contextlib.suppress(asyncio.CancelledError):
        while True:
            for p in state.router.providers:
                s = await state.breaker.state(p.name)
                if s in metrics.BREAKER_STATE_VALUES:
                    metrics.BREAKER_STATE.labels(p.name).set(metrics.BREAKER_STATE_VALUES[s])
            await asyncio.sleep(every_s)


class _InprocessWorker:
    """The usage worker as background tasks of the gateway (AEGIS_INPROCESS_WORKER).

    For single-container hosting. It gets its own Redis client: the gateway's has a
    1 s socket timeout, too short for the worker's blocking XREADGROUP.
    """

    def __init__(self, settings: Settings, pool: Any, redis: Redis | None) -> None:
        from aegis_worker.consumer import UsageConsumer

        self._owns_redis = redis is None
        self.redis = redis or Redis.from_url(
            settings.redis_url, decode_responses=True, socket_timeout=5.0
        )
        self.settings = settings
        self.pool = pool
        self.consumer = UsageConsumer(
            self.redis, pool, settings, consumer=f"{settings.instance_id}-inproc"
        )
        self._stop_cleanup = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        from aegis_worker.consumer import cleanup_expired_cache

        self._tasks = [
            asyncio.create_task(self._run_consumer()),
            asyncio.create_task(
                cleanup_expired_cache(
                    self.pool, self.settings.worker_cache_cleanup_every_s, self._stop_cleanup
                )
            ),
        ]
        log.info("in-process usage worker started")

    async def _run_consumer(self) -> None:
        while True:
            try:
                await self.consumer.run()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("in-process usage worker crashed; restarting in 5 s")
                await asyncio.sleep(5)

    async def stop(self) -> None:
        self.consumer.stop()
        self._stop_cleanup.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*self._tasks, return_exceptions=True), 10)
        for t in self._tasks:
            t.cancel()
        if self._owns_redis:
            await self.redis.aclose()


def create_app(settings: Settings | None = None, overrides: Overrides | None = None) -> FastAPI:
    settings = settings or get_settings()
    ov = overrides or Overrides()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if ov.configure_logs:
            configure_logging(settings.log_level)
        owns_redis = ov.redis is None
        redis = ov.redis or Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            health_check_interval=30,
        )

        pg_pool = ov.pg_pool
        owns_pool = False
        if pg_pool is None and ov.use_postgres:
            pg_pool = await _create_pg_pool(settings)
            owns_pool = True
        key_store = ov.key_store or PostgresKeyStore(pg_pool)

        embedder = ov.embedder
        if embedder is None and settings.semantic_cache_enabled and pg_pool is not None:
            embedder = await asyncio.to_thread(
                fastembed_embedder,
                settings.embed_model,
                cache_dir=settings.embed_cache_dir,
                threads=settings.embed_threads,
                wait_ms=settings.embed_wait_ms,
                timeout_ms=settings.embed_timeout_ms,
            )
        l2 = None
        if embedder is not None and pg_pool is not None and settings.semantic_cache_enabled:
            l2 = L2SemanticCache(pg_pool, settings.cache_threshold, settings.cache_ttl_s)

        http = httpx.AsyncClient(
            http2=settings.http2,
            timeout=httpx.Timeout(
                connect=settings.connect_timeout_s,
                read=settings.chunk_gap_timeout_s,
                write=10.0,
                pool=settings.connect_timeout_s,
            ),
            limits=httpx.Limits(
                max_connections=settings.max_connections,
                max_keepalive_connections=settings.max_keepalive_connections,
            ),
            transport=ov.http_transport,
        )
        cfg = ov.gateway_config or load_gateway_config(settings.config_path)
        providers = load_providers(cfg, ov.env)
        breaker = CircuitBreaker(redis, settings)

        state = AppState(
            settings=settings,
            redis=redis,
            http=http,
            key_store=key_store,
            auth=Authenticator(
                redis, key_store, settings.key_cache_ttl_s, settings.key_negative_cache_ttl_s
            ),
            ratelimiter=RateLimiter(redis, fail_open=settings.ratelimit_fail_open),
            breaker=breaker,
            router=Router(http, providers, breaker, settings),
            cache=CacheService(redis, settings, l2, embedder),
            usage=UsageEmitter(redis, settings.usage_stream, settings.usage_stream_maxlen),
            pg_pool=pg_pool,
            embedder=embedder,
        )
        app.state.aegis = state
        loops = [
            asyncio.create_task(metrics.event_loop_lag_monitor()),
            asyncio.create_task(_breaker_gauge_loop(state)),
        ]
        worker = None
        if settings.inprocess_worker and pg_pool is not None:
            worker = _InprocessWorker(settings, pg_pool, ov.redis)
            worker.start()
        log.info(
            "gateway started",
            extra={
                "instance": settings.instance_id,
                "providers": [p.name for p in providers],
                "semantic_cache": l2 is not None,
            },
        )
        try:
            yield
        finally:
            for t in loops:
                t.cancel()
            await state.drain()
            if worker is not None:
                await worker.stop()  # after drain: the last usage events get written
            await http.aclose()
            if embedder is not None:
                embedder.close()
            if owns_pool and pg_pool is not None:
                await pg_pool.close()
            if owns_redis:
                await redis.aclose()

    app = FastAPI(
        title="AegisLLM gateway",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(AegisError, aegis_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
    app.include_router(chat.router)
    app.include_router(admin.router)

    @app.get("/actuator/health")
    async def health(request: Request) -> Response:
        st = get_state(request)
        checks: dict[str, str] = {}
        try:
            await asyncio.wait_for(st.redis.ping(), 0.5)
            checks["redis"] = "UP"
        except Exception:
            checks["redis"] = "DOWN"
        if st.pg_pool is not None:
            # with no idle connections kept (serverless Postgres), the check may have
            # to open a TLS connection or wake the database first: allow for that
            pg_timeout = 5.0 if st.settings.pg_pool_min_size == 0 else 0.5
            try:
                await asyncio.wait_for(st.pg_pool.fetchval("SELECT 1"), pg_timeout)
                checks["postgres"] = "UP"
            except Exception:
                checks["postgres"] = "DOWN"
        status = "UP" if all(v == "UP" for v in checks.values()) else "DEGRADED"
        # always 200: the gateway still serves (degraded) without Redis/Postgres
        return JSONResponse({"status": status, "instance": st.settings.instance_id, **checks})

    @app.get("/actuator/health/liveness")
    async def liveness() -> Response:
        # no Redis/Postgres calls: platform health checks run every few seconds and
        # must not keep a scale-to-zero database awake
        return JSONResponse({"status": "UP"})

    # HEAD too (some scrapers probe with it), and the classic 0.0.4 text format,
    # which every scraper parses
    @app.api_route("/actuator/prometheus", methods=["GET", "HEAD"])
    async def prometheus() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_PLAIN_0_0_4)

    return app


app = create_app()
