"""Shared fixtures.

Redis: a real Redis 7 container (Testcontainers) when Docker is available, else
fakeredis with Lua support, so the Lua scripts are exercised either way. CI sets
AEGIS_REQUIRE_DOCKER=1 so "real Redis/Postgres" tests can never silently skip there.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from redis.asyncio import Redis

ROOT = Path(__file__).resolve().parents[1]


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        subprocess.run(["docker", "info"], capture_output=True, timeout=15, check=True)
    except (subprocess.SubprocessError, OSError):
        return False
    return True


DOCKER = _docker_available()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if DOCKER:
        return
    if os.getenv("AEGIS_REQUIRE_DOCKER") == "1":
        raise pytest.UsageError("AEGIS_REQUIRE_DOCKER=1 but Docker is not available")
    skip = pytest.mark.skip(reason="Docker not available (Testcontainers)")
    for item in items:
        if "docker" in item.keywords:
            item.add_marker(skip)


def pytest_report_header(config: pytest.Config) -> str:
    return f"redis backend: {'Testcontainers Redis 7' if DOCKER else 'fakeredis (no Docker)'}"


# ----------------------------------------------------------------------- Redis


@pytest.fixture(scope="session")
def redis_container() -> Any:
    if not DOCKER:
        yield None
        return
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7-alpine") as c:
        yield c


@pytest.fixture
def redis_factory(redis_container: Any) -> Callable[[], Redis]:
    """Makes independent clients on ONE backend (like two gateway replicas)."""
    if redis_container is None:
        import fakeredis

        server = fakeredis.FakeServer()

        def make() -> Redis:
            return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)

        return make

    host = redis_container.get_container_host_ip()
    port = int(redis_container.get_exposed_port(6379))

    def make_real() -> Redis:
        return Redis(host=host, port=port, decode_responses=True)

    return make_real


@pytest.fixture
async def redis(redis_factory: Callable[[], Redis]) -> AsyncIterator[Redis]:
    r = redis_factory()
    await r.flushall()
    yield r
    await r.aclose()


# -------------------------------------------------------------------- Postgres


@pytest.fixture(scope="session")
def pg_url() -> Any:
    if not DOCKER:
        pytest.skip("Docker not available")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg17", driver=None) as pg:
        url = pg.get_connection_url()
        env = {**os.environ, "AEGIS_DATABASE_URL": url}
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True
        )
        yield url


@pytest.fixture
async def pg_pool(pg_url: str) -> AsyncIterator[Any]:
    import asyncpg

    from aegis_gateway.cache.l2_semantic import init_connection

    pool = await asyncpg.create_pool(pg_url, min_size=1, max_size=4, init=init_connection)
    await pool.execute("TRUNCATE api_keys, cache_entries, usage_records")
    yield pool
    await pool.close()


# ------------------------------------------------------------------ embeddings


def fake_encode(texts: list[str]) -> list[np.ndarray]:
    """Deterministic bag-of-words vectors: shared words -> high cosine similarity."""
    out = []
    for t in texts:
        v = np.zeros(384, dtype=np.float32)
        for w in t.lower().split():
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 384] += 1.0
        out.append(v)
    return out


@pytest.fixture
def fake_embedder() -> Any:
    from aegis_gateway.cache.embedder import BoundedEmbedder

    e = BoundedEmbedder(fake_encode, 384, threads=2, wait_ms=500, timeout_ms=2000)
    yield e
    e.close()


# ------------------------------------------------------------- in-process app


MOCK_PROVIDERS = [
    {
        "name": "mock-primary",
        "base_url": "http://mock/primary/v1",
        "api_key_env": "MOCK_API_KEY",
        "models": {"aegis-fast": "mock-small", "aegis-smart": "mock-large"},
    },
    {
        "name": "mock-backup",
        "base_url": "http://mock/backup/v1",
        "api_key_env": "MOCK_API_KEY",
        "models": {"aegis-fast": "mock-small", "aegis-smart": "mock-large"},
    },
]


def mock_gateway_config(base: str = "http://mock") -> Any:
    from aegis_common.settings import GatewayConfig

    providers = [
        {**p, "base_url": p["base_url"].replace("http://mock", base)} for p in MOCK_PROVIDERS
    ]
    return GatewayConfig.model_validate({"providers": providers})


def test_settings(**overrides: Any) -> Any:
    from aegis_common.settings import Settings

    defaults: dict[str, Any] = {
        "admin_token": "admin-test-token",
        "semantic_cache_enabled": False,
        "first_token_timeout_s": 2.0,
        "chunk_gap_timeout_s": 2.0,
        "total_timeout_s": 10.0,
        "config_path": "unused.yaml",
        "_env_file": None,
    }
    return Settings(**{**defaults, **overrides})


test_settings.__test__ = False  # type: ignore[attr-defined]  # not a test function


@dataclass
class Gateway:
    client: httpx.AsyncClient
    key: str
    key_id: str
    store: Any
    app: Any
    redis: Redis

    @property
    def state(self) -> Any:
        return self.app.state.aegis

    def auth(self, key: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {key or self.key}"}

    async def chat(
        self,
        *,
        stream: bool = False,
        key: str | None = None,
        headers: dict[str, str] | None = None,
        **body: Any,
    ) -> httpx.Response:
        payload = {
            "model": "aegis-fast",
            "messages": [{"role": "user", "content": "hello there"}],
            "stream": stream,
            **body,
        }
        r = await self.client.post(
            "/v1/chat/completions", json=payload, headers={**self.auth(key), **(headers or {})}
        )
        await self.state.drain()  # let after-response work finish (deterministic tests)
        return r

    async def new_key(self, tenant: str = "tenant-b", **kw: Any) -> tuple[str, str]:
        from aegis_gateway.keys import NewKey

        new = NewKey(
            tenant_id=tenant,
            name=tenant,
            rpm_limit=kw.get("rpm", 1000),
            daily_token_budget=kw.get("budget", 10_000_000),
            allowed_models=tuple(kw.get("models", ())),
        )
        info, plaintext = await self.store.create(new)
        return plaintext, info.id


@pytest.fixture
async def gateway(redis: Redis) -> AsyncIterator[Gateway]:
    """Gateway app in-process; upstream calls go to the mock provider app in-process."""
    from aegis_gateway.keys import InMemoryKeyStore, NewKey
    from aegis_gateway.main import Overrides, create_app
    from mock_provider import main as mock

    await mock.reset()
    store = InMemoryKeyStore()
    info, plaintext = await store.create(
        NewKey(tenant_id="tenant-a", name="a", rpm_limit=1000, daily_token_budget=10_000_000)
    )
    app = create_app(
        test_settings(),
        Overrides(
            redis=redis,
            key_store=store,
            use_postgres=False,
            gateway_config=mock_gateway_config(),
            env={"MOCK_API_KEY": "mock-key"},
            # raise_app_exceptions=False: a mock that drops a stream looks like a cut
            # connection to the gateway instead of crashing the test
            http_transport=httpx.ASGITransport(app=mock.app, raise_app_exceptions=False),
            configure_logs=False,
        ),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway", timeout=30
        ) as client,
    ):
        yield Gateway(client, plaintext, info.id, store, app, redis)


def parse_sse(body: str) -> list[Any]:
    """SSE body -> list of decoded JSON payloads, with '[DONE]' kept as a string."""
    import json

    out: list[Any] = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block.startswith("data:"):
            continue
        data = block[5:].strip()
        out.append(data if data == "[DONE]" else json.loads(data))
    return out
