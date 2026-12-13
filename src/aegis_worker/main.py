"""Usage worker entry point: ``python -m aegis_worker`` (or the ``aegis-worker`` script)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket

import asyncpg
from prometheus_client import start_http_server
from redis.asyncio import Redis

from aegis_common.logging import configure_logging
from aegis_common.pg import asyncpg_dsn
from aegis_common.settings import get_settings
from aegis_worker.consumer import UsageConsumer, cleanup_expired_cache

log = logging.getLogger("aegis_worker")


async def run() -> None:
    s = get_settings()
    configure_logging(s.log_level)
    start_http_server(s.worker_metrics_port)

    redis = Redis.from_url(s.redis_url, decode_responses=True, socket_timeout=5.0)
    pool = None
    for attempt in range(1, 16):
        try:
            pool = await asyncpg.create_pool(
                asyncpg_dsn(s.database_url),
                min_size=min(s.pg_pool_min_size, 1),
                max_size=4,
                max_inactive_connection_lifetime=s.pg_idle_timeout_s,
            )
            break
        except (OSError, asyncpg.PostgresError):
            log.warning("postgres not ready", extra={"attempt": attempt})
            await asyncio.sleep(2)
    if pool is None:
        raise SystemExit("could not connect to Postgres")

    consumer = UsageConsumer(redis, pool, s, consumer=f"{socket.gethostname()}")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows
            loop.add_signal_handler(sig, consumer.stop)

    stop_cleanup = asyncio.Event()
    cleanup = asyncio.create_task(
        cleanup_expired_cache(pool, s.worker_cache_cleanup_every_s, stop_cleanup)
    )
    log.info("usage worker started", extra={"stream": s.usage_stream, "group": s.worker_group})
    try:
        await consumer.run()
    finally:
        stop_cleanup.set()
        await cleanup
        await pool.close()
        await redis.aclose()
        log.info("usage worker stopped")


def main() -> None:
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    asyncio.run(run())


if __name__ == "__main__":
    main()
