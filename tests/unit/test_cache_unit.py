"""Cache eligibility, keys, SSE replay and the L1 path of CacheService."""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis

from aegis_common.models import ChatCompletionRequest
from aegis_gateway.cache import BYPASS, HIT_EXACT, MISS, CacheService
from aegis_gateway.cache.eligibility import check, l1_key, normalize
from aegis_gateway.cache.l1_exact import CachedAnswer
from aegis_gateway.cache.replay import completion_json, sse_replay
from conftest import parse_sse, test_settings


def req(**kw: Any) -> ChatCompletionRequest:
    base: dict[str, Any] = {
        "model": "aegis-fast",
        "messages": [{"role": "user", "content": "What is Redis?"}],
        "temperature": 0,
    }
    return ChatCompletionRequest.model_validate({**base, **kw})


def elig(r: ChatCompletionRequest, header: str | None = None) -> Any:
    return check(r, r.messages, header, 0.2)


def test_eligible_basic() -> None:
    e = elig(req())
    assert e.eligible and e.prompt == "what is redis?"


def test_ineligible_cases() -> None:
    assert elig(req(temperature=None)).reason == "temperature"  # default temp is ~1.0
    assert elig(req(temperature=0.7)).reason == "temperature"
    assert elig(req(tools=[{"type": "function", "function": {"name": "f"}}])).reason == "tools"
    assert elig(req(tool_choice="auto")).reason == "tools"
    assert elig(req(n=2)).reason == "n"
    multi = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
    ]
    assert elig(req(messages=multi)).reason == "multi_turn"
    assert elig(req(), header="off").reason == "header_off"


def test_system_prompt_allowed_and_part_of_key() -> None:
    a = elig(
        req(
            messages=[
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "What is Redis?"},
            ]
        )
    )
    b = elig(
        req(
            messages=[
                {"role": "system", "content": "Be verbose."},
                {"role": "user", "content": "What is Redis?"},
            ]
        )
    )
    c = elig(req())
    assert a.eligible and b.eligible
    assert len({l1_key("t", "m", a), l1_key("t", "m", b), l1_key("t", "m", c)}) == 3


def test_key_scoped_by_tenant_and_model_and_normalized() -> None:
    e1 = elig(req(messages=[{"role": "user", "content": "  What   is\nREDIS? "}]))
    e2 = elig(req())
    assert normalize("  What   is\nREDIS? ") == "what is redis?"
    assert l1_key("t1", "aegis-fast", e1) == l1_key("t1", "aegis-fast", e2)
    assert l1_key("t1", "aegis-fast", e1) != l1_key("t2", "aegis-fast", e1)
    assert l1_key("t1", "aegis-fast", e1) != l1_key("t1", "aegis-smart", e1)


async def test_sse_replay_is_valid_stream() -> None:
    answer = CachedAnswer("Redis is an in-memory data store used as a cache.", 7, 12)
    frames = [f async for f in sse_replay(answer, "aegis-fast", chunk_chars=20, include_usage=True)]
    events = parse_sse(b"".join(frames).decode())
    assert events[-1] == "[DONE]"
    chunks = events[:-1]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert text == answer.text
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert len({c["id"] for c in chunks}) == 1
    assert chunks[-1]["usage"]["total_tokens"] == 19 and chunks[-1]["choices"] == []
    assert any(c["choices"] and c["choices"][0]["finish_reason"] == "stop" for c in chunks)


def test_completion_json() -> None:
    body = completion_json(CachedAnswer("hi", 1, 2), "aegis-fast")
    assert body["choices"][0]["message"]["content"] == "hi"
    assert body["usage"]["total_tokens"] == 3


async def test_cache_service_l1_tenant_isolation(redis: Redis) -> None:
    svc = CacheService(redis, test_settings())
    e = elig(req())
    first = await svc.lookup("tenant-a", "aegis-fast", e)
    assert first.result == MISS
    await svc.store("tenant-a", "aegis-fast", first, CachedAnswer("Redis is fast.", 5, 4))
    assert (await svc.lookup("tenant-a", "aegis-fast", e)).result == HIT_EXACT
    assert (await svc.lookup("tenant-b", "aegis-fast", e)).result == MISS
    assert (await svc.lookup("tenant-a", "aegis-smart", e)).result == MISS


async def test_cache_service_bypass_and_empty_answers(redis: Redis) -> None:
    svc = CacheService(redis, test_settings())
    bypass = await svc.lookup("t", "m", elig(req(temperature=1)))
    assert bypass.result == BYPASS
    e = elig(req())
    miss = await svc.lookup("t", "m", e)
    await svc.store("t", "m", miss, CachedAnswer("", 1, 0))  # empty answers are never stored
    assert (await svc.lookup("t", "m", e)).result == MISS
