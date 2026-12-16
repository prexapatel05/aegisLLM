"""Single-container mode (deploy/render): DSN cleanup, in-process worker, liveness."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from redis.asyncio import Redis

from aegis_common.pg import asyncpg_dsn, sqlalchemy_url
from conftest import mock_gateway_config, test_settings

NEON = (
    "postgresql://alex:p%40ss@ep-cool-1234.ap-southeast-1.aws.neon.tech/neondb"
    "?sslmode=require&channel_binding=require"
)


def test_asyncpg_dsn_drops_channel_binding_keeps_sslmode() -> None:
    assert asyncpg_dsn(NEON) == (
        "postgresql://alex:p%40ss@ep-cool-1234.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    )
    plain = "postgresql://aegis:aegis@postgres:5432/aegis"
    assert asyncpg_dsn(plain) == plain


def test_sqlalchemy_url_moves_sslmode_to_connect_args() -> None:
    url, args = sqlalchemy_url(NEON)
    assert url == (
        "postgresql+asyncpg://alex:p%40ss@ep-cool-1234.ap-southeast-1.aws.neon.tech/neondb"
    )
    assert args == {"ssl": "require"}
    url, args = sqlalchemy_url("postgres://a:b@h:5432/d")
    assert (url, args) == ("postgresql+asyncpg://a:b@h:5432/d", {})


class FakePool:
    """Just what the usage worker uses: acquire().executemany and execute."""

    def __init__(self) -> None:
        self.rows: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakePool]:
        yield self

    async def executemany(self, _sql: str, rows: list[tuple[Any, ...]]) -> None:
        self.rows.extend(rows)

    async def execute(self, _sql: str) -> str:
        return "DELETE 0"


async def test_inprocess_worker_writes_usage_rows(redis: Redis) -> None:
    from aegis_gateway.keys import InMemoryKeyStore, NewKey
    from aegis_gateway.main import Overrides, create_app
    from mock_provider import main as mock

    await mock.reset()
    store = InMemoryKeyStore()
    _info, key = await store.create(
        NewKey(tenant_id="t", name="t", rpm_limit=100, daily_token_budget=1_000_000)
    )
    pool = FakePool()
    app = create_app(
        test_settings(inprocess_worker=True, worker_batch_ms=50),
        Overrides(
            redis=redis,
            key_store=store,
            pg_pool=pool,
            gateway_config=mock_gateway_config(),
            env={"MOCK_API_KEY": "mock-key"},
            http_transport=httpx.ASGITransport(app=mock.app),
            configure_logs=False,
        ),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c,
    ):
        r = await c.post(
            "/v1/chat/completions",
            json={"model": "aegis-fast", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert r.status_code == 200, r.text
        await app.state.aegis.drain()
        for _ in range(100):
            if pool.rows:
                break
            await asyncio.sleep(0.05)
    assert len(pool.rows) == 1
    pending = await redis.xpending("usage_events", "usage-writers")
    assert pending["pending"] == 0  # written, then acked


async def test_liveness_touches_no_dependency(redis: Redis) -> None:
    from aegis_gateway.main import Overrides, create_app

    class Exploding:
        async def fetchval(self, *_a: Any) -> Any:
            raise AssertionError("liveness must not query Postgres")

    app = create_app(
        test_settings(),
        Overrides(
            redis=redis,
            pg_pool=Exploding(),
            key_store=object(),  # type: ignore[arg-type]
            gateway_config=mock_gateway_config(),
            env={"MOCK_API_KEY": "k"},
            configure_logs=False,
        ),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c,
    ):
        r = await c.get("/actuator/health/liveness")
    assert r.status_code == 200
    assert r.json() == {"status": "UP"}
