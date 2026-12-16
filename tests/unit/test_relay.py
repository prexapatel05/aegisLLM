"""Relay: failover before the first byte; error frame after it; client disconnect
closes the upstream. Provider faults are injected with respx."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import orjson
import pytest
import respx
from redis.asyncio import Redis

from aegis_gateway.errors import AegisError
from aegis_gateway.routing.breaker import CircuitBreaker
from aegis_gateway.routing.providers import Provider
from aegis_gateway.routing.relay import Router, StreamCollector, parse_retry_after
from conftest import parse_sse, test_settings

P1 = Provider("p1", "https://p1.test/v1", "k1", {"aegis-fast": "small-1"})
P2 = Provider("p2", "https://p2.test/v1", "k2", {"aegis-fast": "small-2"})
BODY: dict[str, Any] = {"messages": [{"role": "user", "content": "hi"}]}


def frame(content: str | None = None, finish: str | None = None, usage: bool = False) -> bytes:
    obj: dict[str, Any] = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": [],
    }
    if usage:
        obj["usage"] = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    else:
        delta = {"content": content} if content is not None else {}
        obj["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish}]
    return b"data: " + orjson.dumps(obj) + b"\n\n"


def healthy_sse(words: tuple[str, ...] = ("Hello", " world")) -> bytes:
    return (
        b"".join(frame(w) for w in words)
        + frame(finish="stop")
        + frame(usage=True)
        + b"data: [DONE]\n\n"
    )


class ScriptedStream(httpx.AsyncByteStream):
    """Upstream body we control: delays, mid-stream breaks, and close tracking."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        delay: float = 0.0,
        first_delay: float = 0.0,
        then_fail: bool = False,
        forever: bool = False,
        stall_after: int | None = None,
        stall_s: float = 0.0,
    ) -> None:
        self.chunks = chunks
        self.delay = delay
        self.first_delay = first_delay
        self.then_fail = then_fail
        self.forever = forever
        self.stall_after = stall_after
        self.stall_s = stall_s
        self.closed = False
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.first_delay:
            await asyncio.sleep(self.first_delay)
        i = 0
        while True:
            if i == self.stall_after:
                await asyncio.sleep(self.stall_s)
            if i < len(self.chunks):
                chunk = self.chunks[i]
            elif self.forever:
                chunk = frame("tick")
            else:
                break
            if self.delay:
                await asyncio.sleep(self.delay)
            self.sent += 1
            yield chunk
            i += 1
        if self.then_fail:
            raise httpx.ReadError("connection reset by peer")

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
async def router(redis: Redis) -> AsyncIterator[Router]:
    s = test_settings(first_token_timeout_s=0.3, chunk_gap_timeout_s=0.5)
    async with httpx.AsyncClient() as client:
        yield Router(client, [P1, P2], CircuitBreaker(redis, s), s)


async def collect(router: Router, stream: Any, collector: StreamCollector | None = None) -> list:
    c = collector or StreamCollector(collect_text=True)
    out = [chunk async for chunk in router.relay(stream, c)]
    return parse_sse(b"".join(out).decode())


@respx.mock
async def test_happy_path_forwards_frames_and_reads_usage(router: Router) -> None:
    route = respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    opened = await router.open_stream(BODY, "aegis-fast")
    c = StreamCollector(collect_text=True)
    events = await collect(router, opened, c)
    sent = orjson.loads(route.calls[0].request.content)
    assert sent["model"] == "small-1" and sent["stream_options"]["include_usage"] is True
    assert events[-1] == "[DONE]"
    assert c.text == "Hello world" and c.finish_reason == "stop" and c.done
    assert (c.prompt_tokens, c.completion_tokens) == (3, 4)
    assert opened.failovers == 0


@respx.mock
async def test_usage_only_frame_dropped_unless_requested(router: Router) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(
        side_effect=lambda req: httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    c = StreamCollector(forward_usage_frame=False)
    events = await collect(router, await router.open_stream(BODY, "aegis-fast"), c)
    assert all(e == "[DONE]" or e["choices"] for e in events)
    assert c.prompt_tokens == 3  # still read for billing
    events = await collect(
        router,
        await router.open_stream(BODY, "aegis-fast"),
        StreamCollector(forward_usage_frame=True),
    )
    assert any(e != "[DONE]" and not e["choices"] for e in events)


@respx.mock
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_failover_before_first_byte(router: Router, status: int) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(status, json={"error": {"message": "nope"}})
    )
    respx.post("https://p2.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    opened = await router.open_stream(BODY, "aegis-fast")
    assert opened.provider.name == "p2" and opened.failovers == 1
    events = await collect(router, opened)
    assert events[-1] == "[DONE]"


@respx.mock
async def test_failover_on_connect_error(router: Router) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(side_effect=httpx.ConnectError("x"))
    respx.post("https://p2.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    assert (await router.open_stream(BODY, "aegis-fast")).provider.name == "p2"


@respx.mock
async def test_failover_on_slow_first_token(router: Router) -> None:
    slow = ScriptedStream([healthy_sse()], first_delay=2.0)
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=slow)
    )
    respx.post("https://p2.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    opened = await router.open_stream(BODY, "aegis-fast")
    assert opened.provider.name == "p2"
    assert slow.closed  # the slow upstream was closed, not left hanging


@respx.mock
async def test_client_error_is_passed_through_without_failover(router: Router) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(400, json={"error": {"message": "bad messages"}})
    )
    p2 = respx.post("https://p2.test/v1/chat/completions")
    with pytest.raises(AegisError) as ei:
        await router.open_stream(BODY, "aegis-fast")
    assert ei.value.status == 400 and "bad messages" in ei.value.message
    assert not p2.called


@respx.mock
async def test_error_frame_after_first_byte_and_no_failover(router: Router) -> None:
    breaking = ScriptedStream([frame("Hel"), frame("lo")], then_fail=True)
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=breaking)
    )
    p2 = respx.post("https://p2.test/v1/chat/completions")
    opened = await router.open_stream(BODY, "aegis-fast")
    c = StreamCollector(collect_text=True)
    events = await collect(router, opened, c)
    assert events[0]["choices"][0]["delta"]["content"] == "Hel"
    assert "error" in events[-1] and "[DONE]" not in events
    assert c.failure == "stream_broken" and not c.done
    assert not p2.called  # never splice a second provider onto a half-sent answer
    assert breaking.closed


@respx.mock
async def test_chunk_gap_timeout_ends_stream_with_error(router: Router) -> None:
    # second chunk arrives after 5 s: longer than chunk_gap_timeout_s (0.5)
    stalled = ScriptedStream([frame("a"), frame("b")], stall_after=1, stall_s=5.0)
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=stalled)
    )
    c = StreamCollector()
    events = await collect(router, await router.open_stream(BODY, "aegis-fast"), c)
    assert c.failure == "chunk_gap_timeout" and "error" in events[-1]


@respx.mock
async def test_client_disconnect_closes_upstream(router: Router) -> None:
    endless = ScriptedStream([], delay=0.02, forever=True)
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=endless)
    )
    opened = await router.open_stream(BODY, "aegis-fast")
    agen = router.relay(opened, StreamCollector())
    await anext(agen)
    await anext(agen)
    await agen.aclose()  # what Starlette does when the client goes away
    assert endless.closed
    sent = endless.sent
    await asyncio.sleep(0.1)
    assert endless.sent == sent  # no more upstream reads after the disconnect


@respx.mock
async def test_all_providers_fail_gives_502(router: Router) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(return_value=httpx.Response(503))
    respx.post("https://p2.test/v1/chat/completions").mock(return_value=httpx.Response(500))
    with pytest.raises(AegisError) as ei:
        await router.open_stream(BODY, "aegis-fast")
    assert ei.value.status == 502


@respx.mock
async def test_open_breaker_skips_provider(router: Router, redis: Redis) -> None:
    breaker = CircuitBreaker(redis, test_settings())
    await breaker.record("p1", False, retry_after_ms=60_000)
    p1 = respx.post("https://p1.test/v1/chat/completions")
    respx.post("https://p2.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, stream=ScriptedStream([healthy_sse()]))
    )
    opened = await router.open_stream(BODY, "aegis-fast")
    assert opened.provider.name == "p2" and not p1.called
    await collect(router, opened)
    await breaker.record("p2", False, retry_after_ms=60_000)
    with pytest.raises(AegisError) as ei:
        await router.open_stream(BODY, "aegis-fast")
    assert ei.value.status == 503 and "Retry-After" in ei.value.headers


@respx.mock
async def test_non_streaming_failover(router: Router) -> None:
    respx.post("https://p1.test/v1/chat/completions").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "7"})
    )
    respx.post("https://p2.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )
    )
    result = await router.complete(BODY, "aegis-fast")
    assert result.provider.name == "p2" and result.failovers == 1
    assert result.data["choices"][0]["message"]["content"] == "ok"


async def test_unknown_model_is_404(router: Router) -> None:
    with pytest.raises(AegisError) as ei:
        await router.open_stream(BODY, "gpt-17")
    assert ei.value.status == 404


def test_parse_retry_after() -> None:
    assert parse_retry_after("7") == 7000
    assert parse_retry_after("0.5") == 500
    assert parse_retry_after(None) == 0
    assert parse_retry_after("garbage") == 0
