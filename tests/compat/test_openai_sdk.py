"""Official openai SDK against real servers on local ports.

The mock provider and the gateway each run under uvicorn in a background thread,
so this goes through real sockets and real SSE streaming, including a real client
disconnect. Redis is fakeredis (or a container when Docker exists); keys are
in-memory, so no Postgres is needed.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import openai
import pytest
from openai import OpenAI
from redis.asyncio import Redis

from conftest import mock_gateway_config, test_settings

pytestmark = pytest.mark.compat


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ServerThread:
    def __init__(self, app: Any, port: int) -> None:
        import uvicorn

        self.port = port
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> ServerThread:
        self.thread.start()
        deadline = time.time() + 30
        while not self.server.started:
            if time.time() > deadline or not self.thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture(scope="module")
def stack(redis_container: Any) -> Iterator[dict[str, Any]]:
    from aegis_gateway.keys import InMemoryKeyStore, NewKey
    from aegis_gateway.main import Overrides, create_app
    from mock_provider import main as mock

    # slower, longer streams so a disconnect lands mid-stream
    saved = (mock.TOKENS, mock.TOKEN_DELAY_S)
    mock.TOKENS, mock.TOKEN_DELAY_S = 40, 0.05

    if redis_container is None:
        import fakeredis

        redis: Redis = fakeredis.FakeAsyncRedis(
            server=fakeredis.FakeServer(), decode_responses=True
        )
    else:
        redis = Redis(
            host=redis_container.get_container_host_ip(),
            port=int(redis_container.get_exposed_port(6379)),
            decode_responses=True,
        )

    store = InMemoryKeyStore()
    _, key = asyncio.run(store.create(NewKey("compat", "compat", 10_000, 100_000_000)))
    _, tiny_key = asyncio.run(store.create(NewKey("compat", "tiny", 1, 100_000_000)))

    mock_port, gw_port = free_port(), free_port()
    gateway = create_app(
        test_settings(first_token_timeout_s=3.0),
        Overrides(
            redis=redis,
            key_store=store,
            use_postgres=False,
            gateway_config=mock_gateway_config(f"http://127.0.0.1:{mock_port}"),
            env={"MOCK_API_KEY": "mock-key"},
            configure_logs=False,
        ),
    )
    with ServerThread(mock.app, mock_port), ServerThread(gateway, gw_port):
        yield {
            "base_url": f"http://127.0.0.1:{gw_port}/v1",
            "mock_url": f"http://127.0.0.1:{mock_port}",
            "key": key,
            "tiny_key": tiny_key,
        }
    mock.TOKENS, mock.TOKEN_DELAY_S = saved


@pytest.fixture
def client(stack: dict[str, Any]) -> OpenAI:
    httpx.post(f"{stack['mock_url']}/admin/reset")
    return OpenAI(base_url=stack["base_url"], api_key=stack["key"], max_retries=0)


def wait_for(cond: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_sdk_non_streaming(client: OpenAI) -> None:
    resp = client.chat.completions.create(
        model="aegis-fast", messages=[{"role": "user", "content": "hello"}], temperature=0.7
    )
    assert resp.choices[0].message.content
    assert resp.choices[0].finish_reason == "stop"
    assert resp.usage is not None and resp.usage.completion_tokens == 40


def test_sdk_streaming_with_usage(client: OpenAI) -> None:
    stream = client.chat.completions.create(
        model="aegis-fast",
        messages=[{"role": "user", "content": "hello"}],
        temperature=0.7,
        stream=True,
        stream_options={"include_usage": True},
    )
    text, usage = [], None
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            text.append(chunk.choices[0].delta.content)
        if chunk.usage:
            usage = chunk.usage
    assert "".join(text).startswith("The quick answer")
    assert usage is not None and usage.completion_tokens == 40


def test_sdk_models(client: OpenAI) -> None:
    assert {m.id for m in client.models.list()} >= {"aegis-fast", "aegis-smart"}


def test_sdk_error_classes(client: OpenAI, stack: dict[str, Any]) -> None:
    with pytest.raises(openai.NotFoundError):
        client.chat.completions.create(model="nope", messages=[{"role": "user", "content": "x"}])
    bad = OpenAI(base_url=stack["base_url"], api_key="ak_live_" + "z" * 32, max_retries=0)
    with pytest.raises(openai.AuthenticationError):
        bad.chat.completions.create(model="aegis-fast", messages=[{"role": "user", "content": "x"}])
    tiny = OpenAI(base_url=stack["base_url"], api_key=stack["tiny_key"], max_retries=0)
    tiny.chat.completions.create(model="aegis-fast", messages=[{"role": "user", "content": "x"}])
    with pytest.raises(openai.RateLimitError) as ei:
        tiny.chat.completions.create(
            model="aegis-fast", messages=[{"role": "user", "content": "x"}]
        )
    assert ei.value.response.headers["retry-after"]


def test_sdk_cache_hit_is_indistinguishable(client: OpenAI) -> None:
    msgs = [{"role": "user", "content": "What is a circuit breaker?"}]

    def run() -> tuple[str, str]:
        raw = client.chat.completions.with_raw_response.create(
            model="aegis-fast", messages=msgs, temperature=0, stream=True
        )
        text = "".join(c.choices[0].delta.content or "" for c in raw.parse() if c.choices)
        return raw.headers["x-aegis-cache"], text

    first = run()
    assert first[0] == "MISS"
    assert wait_for(lambda: run()[0] == "HIT-EXACT")  # cache write is async
    assert run() == ("HIT-EXACT", first[1])


def test_failover_through_sdk(client: OpenAI, stack: dict[str, Any]) -> None:
    httpx.post(f"{stack['mock_url']}/admin/mode", json={"provider": "primary", "mode": "503"})
    raw = client.chat.completions.with_raw_response.create(
        model="aegis-smart", messages=[{"role": "user", "content": "x"}], temperature=0.7
    )
    assert raw.headers["x-aegis-provider"] == "mock-backup"
    assert raw.parse().choices[0].message.content


def test_client_disconnect_cancels_upstream(stack: dict[str, Any]) -> None:
    httpx.post(f"{stack['mock_url']}/admin/reset")
    body = {
        "model": "aegis-fast",
        "stream": True,
        "temperature": 0.7,
        "messages": [{"role": "user", "content": "tell me a long story"}],
    }
    with (
        httpx.Client(timeout=10) as c,
        c.stream(
            "POST",
            f"{stack['base_url']}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {stack['key']}"},
        ) as r,
    ):
        assert r.status_code == 200
        lines = r.iter_lines()
        got = 0
        for line in lines:
            if line.startswith("data:"):
                got += 1
                if got == 3:
                    break  # leaving the with-block closes the connection mid-stream

    def stats() -> dict[str, Any]:
        s: dict[str, Any] = httpx.get(f"{stack['mock_url']}/admin/stats").json()["stats"]
        return s.get("primary", {})

    # the gateway must close its upstream stream promptly, not finish reading it
    assert wait_for(lambda: stats().get("streams_cancelled") == 1, timeout=3.0), stats()
    assert stats().get("streams_completed", 0) == 0
