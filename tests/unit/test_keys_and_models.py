from __future__ import annotations

from datetime import UTC, datetime

from aegis_common.models import ChatCompletionRequest, message_text
from aegis_common.usage_event import UsageEvent
from aegis_gateway.keys import (
    InMemoryKeyStore,
    KeyInfo,
    NewKey,
    generate_key,
    hash_key,
    looks_like_key,
)
from aegis_gateway.ratelimit import estimate_tokens
from aegis_gateway.routing.providers import resolve_auto


def test_key_format_and_hash() -> None:
    k = generate_key()
    assert k.startswith("ak_live_") and len(k) == 40
    assert looks_like_key(k)
    assert not looks_like_key("ak_live_short")
    assert not looks_like_key("sk-" + "a" * 37)
    assert len(hash_key(k)) == 64
    assert hash_key(k) == hash_key(k)
    assert len({generate_key() for _ in range(1000)}) == 1000


def test_keyinfo_redis_roundtrip() -> None:
    info = KeyInfo("id1", "t1", "n", 60, 1000, ("aegis-fast", "aegis-smart"), True)
    assert KeyInfo.from_redis(info.to_redis()) == info
    empty = KeyInfo("id2", "t1", "n", 60, 1000, (), False)
    assert KeyInfo.from_redis(empty.to_redis()) == empty


def test_allows_model() -> None:
    assert KeyInfo("i", "t", "n", 1, 1).allows_model("anything")
    restricted = KeyInfo("i", "t", "n", 1, 1, ("aegis-fast",))
    assert restricted.allows_model("aegis-fast")
    assert restricted.allows_model("aegis-auto", "aegis-fast")
    assert not restricted.allows_model("aegis-smart")


async def test_in_memory_store_revoke() -> None:
    store = InMemoryKeyStore()
    info, plaintext = await store.create(NewKey("t", "n", 10, 100))
    assert (await store.get_by_hash(hash_key(plaintext))) == info
    assert await store.revoke(info.id) == hash_key(plaintext)
    revoked = await store.get_by_hash(hash_key(plaintext))
    assert revoked is not None and not revoked.is_active
    assert await store.revoke("nope") is None


def test_estimate_tokens() -> None:
    msgs = [{"role": "user", "content": "x" * 400}]
    assert estimate_tokens(msgs, None, 1024) == 100 + 1024
    assert estimate_tokens(msgs, 50, 1024) == 150


def test_request_model_keeps_unknown_fields() -> None:
    req = ChatCompletionRequest.model_validate(
        {
            "model": "aegis-fast",
            "messages": [{"role": "user", "content": "hi"}],
            "top_p": 0.5,
            "seed": 7,
        }
    )
    assert req.model_extra == {"top_p": 0.5, "seed": 7}
    assert (
        message_text({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]})
        == "a\nb"
    )


def test_aegis_auto() -> None:
    short = [{"role": "user", "content": "hi"}]
    long = [{"role": "user", "content": "x" * 3000}]
    assert resolve_auto("aegis-auto", short, 2000) == "aegis-fast"
    assert resolve_auto("aegis-auto", long, 2000) == "aegis-smart"
    assert resolve_auto("aegis-smart", short, 2000) == "aegis-smart"


def test_usage_event_stream_roundtrip() -> None:
    ev = UsageEvent(
        request_id="r1",
        key_id="00000000-0000-0000-0000-000000000001",
        tenant_id="t",
        provider="groq",
        model_alias="aegis-fast",
        cache_result="MISS",
        status_code=200,
        ttft_ms=None,
        total_ms=120,
        overhead_ms=3,
        prompt_tokens=10,
        completion_tokens=20,
        usage_estimated=True,
        failover_count=1,
        pii_masked=2,
        created_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
    )
    fields = ev.to_stream_fields()
    assert all(isinstance(v, str) for v in fields.values())
    assert UsageEvent.from_stream_fields(fields) == ev


def test_provider_params_are_defaults_the_client_can_override() -> None:
    from aegis_common.settings import GatewayConfig
    from aegis_gateway.routing.providers import load_providers

    cfg = GatewayConfig.model_validate(
        {
            "providers": [
                {
                    "name": "groq",
                    "base_url": "http://x/v1",
                    "api_key_env": "K",
                    "models": {"aegis-fast": "gpt-oss-20b"},
                    "params": {"reasoning_effort": "low", "include_reasoning": False},
                },
                {"name": "other", "base_url": "http://y/v1", "api_key_env": "K", "models": {}},
            ]
        }
    )
    groq, other = load_providers(cfg, {"K": "k"})
    body = {"messages": [], "model": "aegis-fast", "reasoning_effort": "high"}
    payload = groq.payload(body, model="gpt-oss-20b", stream=False)
    assert payload["reasoning_effort"] == "high"  # the client's own value wins
    assert payload["include_reasoning"] is False  # provider default fills the gap
    assert payload["model"] == "gpt-oss-20b"  # gateway fields win over both
    # params are per provider: a failover target does not get Groq's fields
    assert "include_reasoning" not in other.payload(body, model="m", stream=False)
