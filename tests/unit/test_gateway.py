"""The whole request pipeline in-process: gateway app -> mock provider app."""

from __future__ import annotations

from aegis_common.usage_event import UsageEvent
from aegis_gateway.ratelimit import budget_key
from conftest import Gateway, parse_sse
from mock_provider import main as mock
from mock_provider.main import ModeRequest


async def set_mode(provider: str, mode: str, retry_after_s: int = 0) -> None:
    await mock.set_mode(
        ModeRequest(
            provider=provider,
            mode=mode,  # type: ignore[arg-type]
            retry_after_s=retry_after_s,
        )
    )


async def usage_events(gw: Gateway) -> list[UsageEvent]:
    rows = await gw.redis.xrange("usage_events")
    return [UsageEvent.from_stream_fields(fields) for _id, fields in rows]


# ---------------------------------------------------------------- basics


async def test_non_streaming(gateway: Gateway) -> None:
    r = await gateway.chat()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"].startswith("The quick answer")
    assert r.headers["x-aegis-cache"] == "BYPASS"  # no temperature -> not cacheable
    assert r.headers["x-aegis-provider"] == "mock-primary"
    assert len(r.headers["x-request-id"]) >= 8
    assert r.headers["x-ratelimit-remaining"] == "999"


async def test_streaming(gateway: Gateway) -> None:
    r = await gateway.chat(stream=True)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert events[-1] == "[DONE]"
    text = "".join(
        e["choices"][0]["delta"].get("content") or "" for e in events[:-1] if e["choices"]
    )
    assert text.startswith("The quick answer")
    # client did not ask for include_usage: no usage-only frame forwarded
    assert all(e["choices"] for e in events[:-1])


async def test_streaming_with_usage_requested(gateway: Gateway) -> None:
    r = await gateway.chat(stream=True, stream_options={"include_usage": True})
    events = parse_sse(r.text)
    assert events[-2]["usage"]["completion_tokens"] == 20


async def test_request_id_is_propagated(gateway: Gateway) -> None:
    r = await gateway.chat(headers={"X-Request-Id": "my-trace-id-123"})
    assert r.headers["x-request-id"] == "my-trace-id-123"
    assert (await usage_events(gateway))[0].request_id == "my-trace-id-123"


async def test_models_endpoint(gateway: Gateway) -> None:
    r = await gateway.client.get("/v1/models", headers=gateway.auth())
    ids = [m["id"] for m in r.json()["data"]]
    assert ids == ["aegis-fast", "aegis-smart", "aegis-auto"]


async def test_health_and_metrics(gateway: Gateway) -> None:
    await gateway.chat()
    health = (await gateway.client.get("/actuator/health")).json()
    assert health["status"] == "UP" and health["redis"] == "UP"
    metrics = (await gateway.client.get("/actuator/prometheus")).text
    assert "aegis_request_seconds_bucket" in metrics
    assert "aegis_event_loop_lag_seconds" in metrics
    assert "tenant" not in metrics and gateway.key_id not in metrics  # no per-key labels


# ----------------------------------------------------------- errors / auth


async def test_auth_errors_are_openai_shaped(gateway: Gateway) -> None:
    r = await gateway.client.post(
        "/v1/chat/completions", json={"model": "aegis-fast", "messages": []}
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    r = await gateway.chat(key="ak_live_" + "x" * 32)
    assert r.status_code == 401


async def test_validation_errors(gateway: Gateway) -> None:
    r = await gateway.client.post(
        "/v1/chat/completions", content=b"{not json", headers=gateway.auth()
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_json"
    r = await gateway.chat(messages=[])
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"


async def test_unknown_and_forbidden_models(gateway: Gateway) -> None:
    assert (await gateway.chat(model="gpt-17")).status_code == 404
    key, _ = await gateway.new_key(models=["aegis-fast"])
    assert (await gateway.chat(key=key, model="aegis-smart")).status_code == 403
    assert (await gateway.chat(key=key, model="aegis-fast")).status_code == 200


async def test_admin_create_revoke(gateway: Gateway) -> None:
    c = gateway.client
    r = await c.post("/admin/keys", json={"tenant_id": "t9"})
    assert r.status_code == 401
    admin = {"Authorization": "Bearer admin-test-token"}
    r = await c.post("/admin/keys", json={"tenant_id": "t9", "rpm_limit": 5}, headers=admin)
    assert r.status_code == 201
    created = r.json()
    assert (await gateway.chat(key=created["key"])).status_code == 200  # now cached in Redis
    r = await c.delete(f"/admin/keys/{created['id']}", headers=admin)
    assert r.status_code == 200
    # revocation is immediate even though the key metadata was cached
    assert (await gateway.chat(key=created["key"])).status_code == 401
    assert (await c.delete(f"/admin/keys/{created['id']}", headers=admin)).status_code == 404
    usage = await c.get(f"/admin/keys/{created['id']}/usage", headers=admin)
    assert usage.status_code == 200 and "totals" in usage.json()


async def test_admin_list_keys_and_usage_summary(gateway: Gateway) -> None:
    c = gateway.client
    admin = {"Authorization": "Bearer admin-test-token"}
    assert (await c.get("/admin/keys")).status_code == 401
    assert (await c.get("/admin/usage")).status_code == 401

    created = (await c.post("/admin/keys", json={"tenant_id": "t7"}, headers=admin)).json()
    keys = (await c.get("/admin/keys", headers=admin)).json()["keys"]
    assert {k["id"] for k in keys} == {gateway.key_id, created["id"]}
    row = next(k for k in keys if k["id"] == created["id"])
    assert row["key_prefix"] == created["key"][:12] and row["is_active"]
    assert not any("hash" in f or f == "key" for f in row)  # never the secret or its hash

    await c.delete(f"/admin/keys/{created['id']}", headers=admin)
    assert len((await c.get("/admin/keys", headers=admin)).json()["keys"]) == 1
    all_keys = await c.get("/admin/keys?include_revoked=true", headers=admin)
    assert len(all_keys.json()["keys"]) == 2

    # usage: replay the stream into the in-memory store, as the worker would
    for _ in range(3):
        assert (await gateway.chat(temperature=0)).status_code == 200
    for event in await usage_events(gateway):
        gateway.store.record(event)
    summary = (await c.get("/admin/usage", headers=admin)).json()
    assert summary["totals"]["requests"] == 3
    assert summary["totals"]["cache_hits"] == 2  # same prompt: 1 miss, then exact hits
    assert summary["top_keys"][0]["key_id"] == gateway.key_id
    assert sum(p["requests"] for p in summary["providers"]) == 3
    per_key = (await c.get(f"/admin/keys/{gateway.key_id}/usage", headers=admin)).json()
    assert per_key["totals"]["requests"] == 3 and per_key["days"][0]["p95_ms"] is not None

    bad = await c.get("/admin/usage?from=2026-01-01&to=2026-12-01", headers=admin)
    assert bad.status_code == 400


# --------------------------------------------------------- limits / budget


async def test_rate_limit_429_with_headers(gateway: Gateway) -> None:
    key, _ = await gateway.new_key(rpm=2)
    assert (await gateway.chat(key=key)).status_code == 200
    assert (await gateway.chat(key=key)).status_code == 200
    r = await gateway.chat(key=key)
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1
    assert r.headers["x-ratelimit-remaining"] == "0"
    assert r.json()["error"]["code"] == "rate_limit_exceeded"


async def test_budget_is_settled_to_real_usage(gateway: Gateway) -> None:
    key, key_id = await gateway.new_key(budget=1_000_000)
    r = await gateway.chat(key=key, max_tokens=100)
    usage = r.json()["usage"]
    reservation_day = (await usage_events(gateway))[0].created_at.strftime("%Y%m%d")
    charged = int(await gateway.redis.get(budget_key(key_id, reservation_day)))
    assert charged == usage["prompt_tokens"] + usage["completion_tokens"]  # not the estimate


async def test_budget_exhaustion(gateway: Gateway) -> None:
    key, _ = await gateway.new_key(budget=1500)
    assert (await gateway.chat(key=key, max_tokens=1000)).status_code == 200  # settles to ~25
    r = await gateway.chat(key=key, max_tokens=1490)
    assert r.status_code == 429 and "budget" in r.json()["error"]["message"]


# ---------------------------------------------------------------- failover


async def test_failover_to_backup(gateway: Gateway) -> None:
    await set_mode("primary", "503")
    r = await gateway.chat()
    assert r.status_code == 200
    assert r.headers["x-aegis-provider"] == "mock-backup"
    ev = (await usage_events(gateway))[0]
    assert ev.provider == "mock-backup" and ev.failover_count == 1
    r = await gateway.chat(stream=True)
    assert r.headers["x-aegis-provider"] == "mock-backup"
    assert parse_sse(r.text)[-1] == "[DONE]"


async def test_429_from_provider_opens_breaker(gateway: Gateway) -> None:
    await set_mode("primary", "429", retry_after_s=30)
    assert (await gateway.chat()).headers["x-aegis-provider"] == "mock-backup"
    before = mock._stats["primary"].requests
    assert (await gateway.chat()).headers["x-aegis-provider"] == "mock-backup"
    assert mock._stats["primary"].requests == before  # breaker open: primary not even tried
    assert await gateway.state.breaker.state("mock-primary") == "open"


async def test_all_providers_down(gateway: Gateway) -> None:
    await set_mode("*", "503")
    await set_mode("primary", "503")
    await set_mode("backup", "503")
    r = await gateway.chat()
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    r = await gateway.chat(stream=True)
    assert r.status_code == 502  # failed before the first byte: a real status, not a 200


async def test_mid_stream_failure_sends_error_frame(gateway: Gateway) -> None:
    await set_mode("primary", "drop_mid_stream")
    r = await gateway.chat(stream=True)
    assert r.status_code == 200  # headers were already sent
    events = parse_sse(r.text)
    assert "error" in events[-1]
    assert mock._stats["backup"].requests == 0  # no failover after the first byte
    assert (await usage_events(gateway))[0].status_code == 502


# ------------------------------------------------------------- cache / PII


async def test_exact_cache_hit_and_replay(gateway: Gateway) -> None:
    body = {"temperature": 0, "messages": [{"role": "user", "content": "What is Redis?"}]}
    first = await gateway.chat(**body)
    assert first.headers["x-aegis-cache"] == "MISS"
    second = await gateway.chat(**body)
    assert second.headers["x-aegis-cache"] == "HIT-EXACT"
    assert (
        second.json()["choices"][0]["message"]["content"]
        == first.json()["choices"][0]["message"]["content"]
    )
    streamed = await gateway.chat(stream=True, **body)
    assert streamed.headers["x-aegis-cache"] == "HIT-EXACT"
    events = parse_sse(streamed.text)
    text = "".join(e["choices"][0]["delta"].get("content") or "" for e in events[:-1])
    assert text == first.json()["choices"][0]["message"]["content"]
    assert mock._stats["primary"].requests == 1
    events_ = await usage_events(gateway)
    assert [e.cache_result for e in events_] == ["MISS", "HIT-EXACT", "HIT-EXACT"]
    assert events_[1].provider == "cache"


async def test_streamed_miss_is_cached(gateway: Gateway) -> None:
    body = {"temperature": 0.1, "messages": [{"role": "user", "content": "Explain SSE"}]}
    assert (await gateway.chat(stream=True, **body)).headers["x-aegis-cache"] == "MISS"
    assert (await gateway.chat(**body)).headers["x-aegis-cache"] == "HIT-EXACT"


async def test_cache_tenant_isolation(gateway: Gateway) -> None:
    body = {"temperature": 0, "messages": [{"role": "user", "content": "tenant secret?"}]}
    await gateway.chat(**body)
    assert (await gateway.chat(**body)).headers["x-aegis-cache"] == "HIT-EXACT"
    other, _ = await gateway.new_key(tenant="tenant-b")
    assert (await gateway.chat(key=other, **body)).headers["x-aegis-cache"] == "MISS"


async def test_truncated_responses_are_never_cached(gateway: Gateway) -> None:
    body = {
        "temperature": 0,
        "max_tokens": 3,
        "messages": [{"role": "user", "content": "long answer please"}],
    }
    assert (await gateway.chat(**body)).json()["choices"][0]["finish_reason"] == "length"
    assert (await gateway.chat(**body)).headers["x-aegis-cache"] == "MISS"
    assert (await gateway.chat(stream=True, **body)).headers["x-aegis-cache"] == "MISS"


async def test_cache_opt_out_header(gateway: Gateway) -> None:
    body = {"temperature": 0, "messages": [{"role": "user", "content": "no cache"}]}
    await gateway.chat(**body)
    r = await gateway.chat(headers={"X-Aegis-Cache": "off"}, **body)
    assert r.headers["x-aegis-cache"] == "BYPASS"


async def test_pii_is_masked_before_upstream(gateway: Gateway) -> None:
    content = "I am jane@corp.com, call 9876543210, card 4111 1111 1111 1111"
    await gateway.chat(messages=[{"role": "user", "content": content}])
    sent = mock._last_body["primary"]["messages"][0]["content"]
    assert sent == "I am [EMAIL], call [PHONE], card [CARD]"
    assert (await usage_events(gateway))[0].pii_masked == 3
