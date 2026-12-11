"""POST /v1/chat/completions: the request pipeline.

Order: request ID (middleware) -> auth -> rate limit + budget reservation ->
PII masking -> cache -> router -> stream relay.
After the response (background task, the client never waits): settle the budget,
write the cache, emit one usage event, update metrics.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import anyio
import orjson
from fastapi import APIRouter, Request
from pydantic import ValidationError
from starlette.responses import Response

from aegis_common.logging import request_id_var
from aegis_common.models import ChatCompletionRequest, message_text
from aegis_common.usage_event import UsageEvent
from aegis_gateway import metrics
from aegis_gateway.cache import BYPASS, HIT_SEMANTIC, Lookup
from aegis_gateway.cache.l1_exact import CachedAnswer
from aegis_gateway.cache.replay import completion_json, sse_replay
from aegis_gateway.errors import AegisError, JSONResponse
from aegis_gateway.keys import KeyInfo
from aegis_gateway.pii import mask_messages
from aegis_gateway.ratelimit import Reservation, estimate_tokens
from aegis_gateway.routing.providers import AUTO_ALIAS, resolve_auto
from aegis_gateway.routing.relay import OpenStream, StreamCollector, close_response
from aegis_gateway.state import AppState, get_state
from aegis_gateway.streaming import RelayResponse

log = logging.getLogger(__name__)
router = APIRouter()


@dataclass
class RequestRecord:
    """Everything known about one request, for after-response bookkeeping."""

    request_id: str
    key: KeyInfo
    requested_model: str
    model: str
    stream: bool
    estimate: int
    est_prompt_tokens: int
    t_start: float
    reservation: Reservation | None = None
    cache_result: str = BYPASS
    cache_lookup: Lookup | None = None  # set when the answer may be cached
    cache_answer: CachedAnswer | None = None  # set when it should be cached
    pii_masked: int = 0
    provider: str = "none"  # "none" = never reached a provider, "cache" = cache hit
    failovers: int = 0
    status_code: int = 200
    t_upstream_start: float | None = None
    t_first_byte: float | None = None
    t_upstream_end: float | None = None
    t_end: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_known: bool = False


# ------------------------------------------------------------------ endpoint


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    st = get_state(request)
    t_start = time.perf_counter()
    key = await st.auth.authenticate(request.headers.get("authorization"))
    req, raw = _parse(await request.body())

    model = resolve_auto(req.model, req.messages, st.settings.auto_long_prompt_chars)
    if not key.allows_model(req.model, model):
        raise AegisError(
            403,
            f"This API key may not use model '{req.model}'",
            type_="permission_error",
            code="model_not_allowed",
        )
    if not st.router.has_model(model):
        raise AegisError(404, f"The model '{req.model}' does not exist", code="model_not_found")

    estimate = estimate_tokens(req.messages, req.output_cap, st.settings.default_max_tokens)
    rec = RequestRecord(
        request_id=request_id_var.get(),
        key=key,
        requested_model=req.model,
        model=model,
        stream=req.stream,
        estimate=estimate,
        est_prompt_tokens=estimate - (req.output_cap or st.settings.default_max_tokens),
        t_start=t_start,
    )

    reservation = await st.ratelimiter.reserve(key, estimate)
    if not reservation.allowed:
        rec.status_code = 429
        _done(st, rec)
        what = (
            "daily token budget" if reservation.reason == "budget" else "requests per minute limit"
        )
        raise AegisError(
            429,
            f"Rate limit reached: {what} for this API key",
            type_="requests",
            code="rate_limit_exceeded",
            headers=reservation.headers(),
        )
    rec.reservation = reservation

    handed_off = False
    try:
        response = await _serve(st, rec, req, raw, request)
        handed_off = True
        return response
    except AegisError as e:
        rec.status_code = e.status
        raise
    except asyncio.CancelledError:
        rec.status_code = 499  # client went away before we answered
        raise
    except Exception:
        rec.status_code = 500
        raise
    finally:
        if not handed_off:
            _done(st, rec)


def _parse(body: bytes) -> tuple[ChatCompletionRequest, dict[str, Any]]:
    try:
        raw = orjson.loads(body)
    except orjson.JSONDecodeError as e:
        raise AegisError(400, "Request body is not valid JSON", code="invalid_json") from e
    if not isinstance(raw, dict):
        raise AegisError(400, "Request body must be a JSON object", code="invalid_request")
    try:
        return ChatCompletionRequest.model_validate(raw), raw
    except ValidationError as e:
        err = e.errors()[0]
        loc = ".".join(str(p) for p in err["loc"])
        raise AegisError(
            400, f"{loc}: {err['msg']}" if loc else err["msg"], code="invalid_request"
        ) from e


async def _serve(
    st: AppState,
    rec: RequestRecord,
    req: ChatCompletionRequest,
    raw: dict[str, Any],
    request: Request,
) -> Response:
    assert rec.reservation is not None
    # --- PII masking: before the cache key and before anything goes upstream
    masked, counts = mask_messages(req.messages)
    for kind, n in counts.items():
        metrics.PII_MASKS.labels(kind).inc(n)
    rec.pii_masked = sum(counts.values())
    body = {**raw, "messages": masked}

    # --- cache
    elig = st.cache.eligibility(req, masked, request.headers.get("x-aegis-cache"))
    lookup = await st.cache.lookup(rec.key.tenant_id, rec.model, elig)
    rec.cache_result = lookup.result
    headers = {"X-Aegis-Cache": lookup.result, **rec.reservation.headers()}

    if lookup.answer is not None:
        answer = lookup.answer
        rec.provider = "cache"
        rec.prompt_tokens, rec.completion_tokens = answer.prompt_tokens, answer.completion_tokens
        rec.usage_known = True
        if lookup.result == HIT_SEMANTIC:
            st.spawn(st.cache.after_semantic_hit(rec.key.tenant_id, rec.model, lookup))
        if req.stream:
            replay = sse_replay(
                answer,
                req.model,
                chunk_chars=st.settings.replay_chunk_chars,
                include_usage=req.wants_usage_in_stream,
            )

            async def replay_cleanup() -> None:
                if rec.t_end is None:  # response never started
                    rec.status_code = 499
                    _done(st, rec)

            return RelayResponse(
                _finish_after(st, rec, replay), headers=headers, on_close=replay_cleanup
            )
        _done(st, rec)
        return JSONResponse(completion_json(answer, req.model), headers=headers)

    if elig.eligible:
        rec.cache_lookup = lookup

    # --- upstream
    rec.t_upstream_start = time.perf_counter()
    if req.stream:
        opened = await st.router.open_stream(body, rec.model)
        rec.provider, rec.failovers = opened.provider.name, opened.failovers
        rec.t_first_byte = opened.first_byte_at
        headers["X-Aegis-Provider"] = opened.provider.name
        collector = StreamCollector(
            collect_text=rec.cache_lookup is not None,
            forward_usage_frame=req.wants_usage_in_stream,
        )

        async def relay_cleanup() -> None:
            await close_response(opened.response)  # idempotent
            if rec.t_end is None:  # response never started
                rec.status_code = 499
                rec.t_upstream_end = time.perf_counter()
                _done(st, rec)

        return RelayResponse(
            _relay(st, rec, opened, collector), headers=headers, on_close=relay_cleanup
        )

    result = await st.router.complete(body, rec.model)
    rec.provider, rec.failovers = result.provider.name, result.failovers
    rec.t_first_byte = rec.t_upstream_end = result.finished_at
    usage = result.data.get("usage")
    if isinstance(usage, dict) and "prompt_tokens" in usage:
        rec.prompt_tokens = int(usage.get("prompt_tokens") or 0)
        rec.completion_tokens = int(usage.get("completion_tokens") or 0)
        rec.usage_known = True
    choice = (result.data.get("choices") or [{}])[0]
    if rec.cache_lookup is not None and choice.get("finish_reason") == "stop":
        text = message_text(choice.get("message") or {})
        if text:
            rec.cache_answer = CachedAnswer(text, rec.prompt_tokens, rec.completion_tokens)
    headers["X-Aegis-Provider"] = result.provider.name
    _done(st, rec)
    return Response(result.raw, media_type="application/json", headers=headers)


async def _relay(
    st: AppState, rec: RequestRecord, opened: OpenStream, collector: StreamCollector
) -> AsyncIterator[bytes]:
    agen = st.router.relay(opened, collector)
    try:
        async for chunk in agen:
            yield chunk
    finally:
        with anyio.CancelScope(shield=True):
            await agen.aclose()  # closes the upstream stream right away
        rec.t_upstream_end = collector.upstream_end or time.perf_counter()
        if collector.has_usage:
            rec.prompt_tokens = collector.prompt_tokens or 0
            rec.completion_tokens = collector.completion_tokens or 0
            rec.usage_known = True
        if collector.failure is not None:
            rec.status_code = 502  # HTTP status was already 200; the record keeps the truth
        elif not collector.done:
            rec.status_code = 499  # client disconnected mid-stream
        elif rec.cache_lookup is not None and collector.finish_reason == "stop":
            # only complete, cleanly finished answers are ever cached
            rec.cache_answer = CachedAnswer(
                collector.text, rec.prompt_tokens, rec.completion_tokens
            )
        _done(st, rec)


async def _finish_after(
    st: AppState, rec: RequestRecord, gen: AsyncIterator[bytes]
) -> AsyncIterator[bytes]:
    completed = False
    try:
        async for chunk in gen:
            yield chunk
        completed = True
    finally:
        if not completed:
            rec.status_code = 499
        _done(st, rec)


# ------------------------------------------------------- after the response


def _done(st: AppState, rec: RequestRecord) -> None:
    if rec.t_end is None:
        rec.t_end = time.perf_counter()
        st.spawn(finalize(st, rec))


async def finalize(st: AppState, rec: RequestRecord) -> None:
    end = rec.t_end or time.perf_counter()
    total_s = end - rec.t_start
    upstream_s = 0.0
    if rec.t_upstream_start is not None and rec.t_upstream_end is not None:
        upstream_s = max(0.0, rec.t_upstream_end - rec.t_upstream_start)
    overhead_s = max(0.0, total_s - upstream_s)
    ttft_s = rec.t_first_byte - rec.t_start if rec.t_first_byte is not None else None

    used_upstream = rec.provider not in ("none", "cache")
    estimated = False
    if not used_upstream:
        charge = 0
    elif rec.usage_known:
        charge = rec.prompt_tokens + rec.completion_tokens
    else:
        # provider sent no usage (or the stream broke): charge the estimate, flag it
        estimated = True
        rec.prompt_tokens = rec.est_prompt_tokens
        rec.completion_tokens = rec.estimate - rec.est_prompt_tokens
        charge = rec.estimate

    try:
        await st.ratelimiter.settle(rec.reservation, charge)
        if rec.cache_answer is not None and rec.cache_lookup is not None:
            await st.cache.store(rec.key.tenant_id, rec.model, rec.cache_lookup, rec.cache_answer)
        await st.usage.emit(
            UsageEvent(
                request_id=rec.request_id,
                key_id=rec.key.id,
                tenant_id=rec.key.tenant_id,
                provider=rec.provider,
                model_alias=rec.requested_model,
                cache_result=rec.cache_result,
                status_code=rec.status_code,
                ttft_ms=round(ttft_s * 1000) if ttft_s is not None else None,
                total_ms=round(total_s * 1000),
                overhead_ms=round(overhead_s * 1000),
                prompt_tokens=rec.prompt_tokens,
                completion_tokens=rec.completion_tokens,
                usage_estimated=estimated,
                failover_count=rec.failovers,
                pii_masked=rec.pii_masked,
            )
        )
    finally:
        status = str(rec.status_code)
        metrics.REQUEST_SECONDS.labels(rec.provider, rec.model, rec.cache_result, status).observe(
            total_s
        )
        metrics.OVERHEAD_SECONDS.labels(rec.provider, rec.model, rec.cache_result).observe(
            overhead_s
        )
        if ttft_s is not None and used_upstream:
            metrics.TTFT_SECONDS.labels(rec.provider, rec.model).observe(ttft_s)
        log.info(
            "request",
            extra={
                "key_id": rec.key.id,
                "model": rec.requested_model,
                "provider": rec.provider,
                "cache": rec.cache_result,
                "status": rec.status_code,
                "total_ms": round(total_s * 1000),
                "overhead_ms": round(overhead_s * 1000, 2),
                "ttft_ms": round(ttft_s * 1000) if ttft_s is not None else None,
                "tokens": rec.prompt_tokens + rec.completion_tokens,
                "failovers": rec.failovers,
                "pii_masked": rec.pii_masked,
            },
        )


# ------------------------------------------------------------------ /v1/models


@router.get("/v1/models")
async def list_models(request: Request) -> Response:
    st = get_state(request)
    aliases: dict[str, None] = {}
    for p in st.router.providers:
        for alias in p.models:
            aliases.setdefault(alias, None)
    if {"aegis-fast", "aegis-smart"} <= aliases.keys():
        aliases.setdefault(AUTO_ALIAS, None)
    created = math.floor(time.time())
    return JSONResponse(
        {
            "object": "list",
            "data": [
                {"id": a, "object": "model", "created": created, "owned_by": "aegis"}
                for a in aliases
            ],
        }
    )
