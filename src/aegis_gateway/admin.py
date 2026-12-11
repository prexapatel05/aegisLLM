"""Admin API: create / revoke keys, per-key usage. Protected by AEGIS_ADMIN_TOKEN."""

from __future__ import annotations

import secrets
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from starlette.responses import Response

from aegis_gateway.errors import AegisError, JSONResponse
from aegis_gateway.keys import NewKey, utc_today
from aegis_gateway.state import get_state

router = APIRouter(prefix="/admin")


def require_admin(request: Request) -> None:
    expected = get_state(request).settings.admin_token
    if not expected:
        raise AegisError(
            403,
            "Admin API disabled: AEGIS_ADMIN_TOKEN is not set",
            type_="permission_error",
            code="admin_disabled",
        )
    header = request.headers.get("authorization", "")
    token = (
        header[7:]
        if header.lower().startswith("bearer ")
        else request.headers.get("x-admin-token", "")
    )
    if not secrets.compare_digest(token.encode(), expected.encode()):
        raise AegisError(401, "Invalid admin token", code="invalid_admin_token")


Admin = Annotated[None, Depends(require_admin)]


class CreateKeyRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=128)
    name: str = Field(default="", max_length=200)
    rpm_limit: int = Field(default=60, ge=1, le=100_000)
    daily_token_budget: int = Field(default=200_000, ge=1)
    allowed_models: list[str] = Field(default_factory=list)


@router.post("/keys", status_code=201)
async def create_key(body: CreateKeyRequest, request: Request, _: Admin) -> Response:
    st = get_state(request)
    info, plaintext = await st.key_store.create(
        NewKey(
            tenant_id=body.tenant_id,
            name=body.name,
            rpm_limit=body.rpm_limit,
            daily_token_budget=body.daily_token_budget,
            allowed_models=tuple(body.allowed_models),
        )
    )
    return JSONResponse(
        {
            "id": info.id,
            "key": plaintext,  # shown once; only its SHA-256 hash is stored
            "tenant_id": info.tenant_id,
            "name": info.name,
            "rpm_limit": info.rpm_limit,
            "daily_token_budget": info.daily_token_budget,
            "allowed_models": list(info.allowed_models),
        },
        status_code=201,
    )


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: str, request: Request, _: Admin) -> Response:
    st = get_state(request)
    key_hash = await st.key_store.revoke(key_id)
    if key_hash is None:
        raise AegisError(404, "Key not found or already revoked", code="key_not_found")
    await st.auth.forget(key_hash)  # revocation is immediate, not "within 60 s"
    return JSONResponse({"id": key_id, "revoked": True})


MAX_RANGE_DAYS = 92


def _range(start: date | None, end: date | None, default_days: int) -> tuple[date, date]:
    end = end or utc_today()
    start = start or end - timedelta(days=default_days - 1)
    if start > end:
        raise AegisError(400, "'from' must not be after 'to'", code="invalid_range")
    if (end - start).days >= MAX_RANGE_DAYS:
        raise AegisError(400, f"Range is limited to {MAX_RANGE_DAYS} days", code="invalid_range")
    return start, end


@router.get("/keys")
async def list_keys(
    request: Request, _: Admin, include_revoked: Annotated[bool, Query()] = False
) -> Response:
    keys = await get_state(request).key_store.list_keys(include_revoked)
    return JSONResponse({"keys": keys})


@router.get("/usage")
async def usage_summary(
    request: Request,
    _: Admin,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: Annotated[date | None, Query()] = None,
) -> Response:
    start, end = _range(from_, to, default_days=14)
    summary = await get_state(request).key_store.usage_summary(start, end)
    days = summary.get("days", [])
    totals = {
        f: sum(int(d.get(f, 0)) for d in days)
        for f in ("requests", "prompt_tokens", "completion_tokens", "cache_hits", "errors")
    }
    return JSONResponse(
        {"from": start.isoformat(), "to": end.isoformat(), "totals": totals, **summary}
    )


@router.get("/keys/{key_id}/usage")
async def key_usage(
    key_id: str,
    request: Request,
    _: Admin,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: Annotated[date | None, Query()] = None,
) -> Response:
    st = get_state(request)
    start, end = _range(from_, to, default_days=7)
    usage = await st.key_store.usage(key_id, start, end)
    days = usage.get("days", [])
    totals = {
        "requests": sum(int(d.get("requests", 0)) for d in days),
        "prompt_tokens": sum(int(d.get("prompt_tokens", 0)) for d in days),
        "completion_tokens": sum(int(d.get("completion_tokens", 0)) for d in days),
        "cache_hits": sum(int(d.get("cache_hits", 0)) for d in days),
        "errors": sum(int(d.get("errors", 0)) for d in days),
    }
    return JSONResponse(
        {
            "key_id": key_id,
            "from": start.isoformat(),
            "to": end.isoformat(),
            "totals": totals,
            **usage,
        }
    )
