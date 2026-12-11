"""OpenAI-shaped errors: {"error": {"message", "type", "code", "param"}}.

Using the same shape and status codes means the official SDKs raise their usual
exception classes (RateLimitError, AuthenticationError, ...) unchanged.
"""

from __future__ import annotations

from typing import Any

import orjson
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import Response


class JSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return orjson.dumps(content)


class AegisError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        type_: str = "invalid_request_error",
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.code = code
        self.headers = headers or {}


def error_body(message: str, type_: str, code: str | None = None) -> dict[str, Any]:
    return {"error": {"message": message, "type": type_, "code": code, "param": None}}


def error_frame(message: str, type_: str = "upstream_error", code: str | None = None) -> bytes:
    """SSE frame that ends a stream after the first byte was already sent."""
    return b"data: " + orjson.dumps(error_body(message, type_, code)) + b"\n\n"


async def aegis_error_handler(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, AegisError)
    return JSONResponse(error_body(exc.message, exc.type, exc.code), exc.status, exc.headers)


async def validation_error_handler(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    first = exc.errors()[0] if exc.errors() else {"msg": "invalid request"}
    loc = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    msg = f"{loc}: {first['msg']}" if loc else str(first["msg"])
    return JSONResponse(error_body(msg, "invalid_request_error", "invalid_request"), 400)


async def unhandled_error_handler(_: Request, exc: Exception) -> Response:
    return JSONResponse(error_body("Internal gateway error", "server_error", "internal_error"), 500)
