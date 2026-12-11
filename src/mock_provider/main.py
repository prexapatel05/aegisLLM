"""Mock LLM provider.

One server hosts any number of independent fake providers under path prefixes:

    POST /{provider}/v1/chat/completions      (stream and non-stream)
    GET  /{provider}/v1/models

Fault modes are switched at runtime per provider:

    POST /admin/mode   {"provider": "primary", "mode": "429", "retry_after_s": 0}
    GET  /admin/stats
    POST /admin/reset

Modes: healthy | slow_first_token | 429 | 503 | drop_mid_stream

Timing (env vars): MOCK_TOKENS tokens per reply, MOCK_TOKEN_DELAY_MS between tokens.
The defaults (20 x 10 ms) give the fixed ~200 ms response used by benchmark 1.

Run: uvicorn mock_provider.main:app --port 9000
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from typing import Any, Literal

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

log = logging.getLogger("mock_provider")

Mode = Literal["healthy", "slow_first_token", "429", "503", "drop_mid_stream"]

TOKENS = int(os.getenv("MOCK_TOKENS", "20"))
TOKEN_DELAY_S = float(os.getenv("MOCK_TOKEN_DELAY_MS", "10")) / 1000
SLOW_FIRST_TOKEN_S = float(os.getenv("MOCK_SLOW_FIRST_TOKEN_S", "12"))
DROP_AFTER_TOKENS = int(os.getenv("MOCK_DROP_AFTER_TOKENS", "5"))

WORDS = [
    "The",
    "quick",
    "answer",
    "is",
    "that",
    "this",
    "reply",
    "comes",
    "from",
    "a",
    "mock",
    "provider",
    "and",
    "every",
    "word",
    "is",
    "streamed",
    "as",
    "its",
    "own",
    "chunk",
    "so",
    "gateways",
    "can",
    "be",
    "tested",
    "end",
    "to",
    "end",
    ".",
]


@dataclass
class ProviderState:
    mode: Mode = "healthy"
    retry_after_s: int = 0


@dataclass
class Stats:
    requests: int = 0
    streams_started: int = 0
    streams_completed: int = 0
    streams_cancelled: int = 0  # client (the gateway) went away mid-stream
    streams_dropped: int = 0  # we dropped it on purpose (drop_mid_stream)
    rejected: int = 0  # 429 / 503 answers


_state: dict[str, ProviderState] = defaultdict(ProviderState)
_stats: dict[str, Stats] = defaultdict(Stats)
# last request body per provider (it is a mock: lets tests check PII masking upstream)
_last_body: dict[str, dict[str, Any]] = {}


class ModeRequest(BaseModel):
    provider: str = "*"
    mode: Mode
    retry_after_s: int = 0


class SimulatedDrop(Exception):
    """Raised inside the stream to make uvicorn cut the connection."""


app = FastAPI(title="AegisLLM mock provider")


def _json(data: Any, status: int = 200, headers: dict[str, str] | None = None) -> Response:
    return Response(orjson.dumps(data), status, headers, media_type="application/json")


def _content(n: int) -> list[str]:
    return [WORDS[i % len(WORDS)] + " " for i in range(n)]


def _chunk(cid: str, model: str, delta: dict[str, Any], finish: str | None = None) -> bytes:
    obj = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + orjson.dumps(obj) + b"\n\n"


def _prompt_tokens(body: dict[str, Any]) -> int:
    chars = sum(len(str(m.get("content", ""))) for m in body.get("messages", []))
    return max(1, chars // 4)


@app.post("/{provider}/v1/chat/completions")
async def chat_completions(provider: str, request: Request) -> Response:
    body = orjson.loads(await request.body())
    st, stats = _state[provider], _stats[provider]
    stats.requests += 1
    _last_body[provider] = body
    model = str(body.get("model", "mock"))
    cap = int(body.get("max_tokens") or body.get("max_completion_tokens") or TOKENS)
    n_tokens = min(TOKENS, cap)
    finish_reason = "length" if cap < TOKENS else "stop"

    if st.mode == "429":
        stats.rejected += 1
        headers = {"Retry-After": str(st.retry_after_s)} if st.retry_after_s else None
        err = {
            "error": {
                "message": "Rate limit reached (mock)",
                "type": "rate_limit_error",
                "code": "rate_limit_exceeded",
            }
        }
        return _json(err, 429, headers)
    if st.mode == "503":
        stats.rejected += 1
        err = {
            "error": {
                "message": "Service unavailable (mock)",
                "type": "server_error",
                "code": "unavailable",
            }
        }
        return _json(err, 503)

    cid = f"chatcmpl-mock-{uuid.uuid4().hex[:12]}"
    words = _content(n_tokens)
    usage = {
        "prompt_tokens": _prompt_tokens(body),
        "completion_tokens": n_tokens,
        "total_tokens": _prompt_tokens(body) + n_tokens,
    }

    if not body.get("stream"):
        if st.mode == "slow_first_token":
            await asyncio.sleep(SLOW_FIRST_TOKEN_S)
        await asyncio.sleep(TOKEN_DELAY_S * n_tokens)
        return _json(
            {
                "id": cid,
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "".join(words)},
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": usage,
            }
        )

    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    mode = st.mode

    async def stream() -> AsyncIterator[bytes]:
        stats.streams_started += 1
        finished = False
        dropped = False
        try:
            if mode == "slow_first_token":
                await asyncio.sleep(SLOW_FIRST_TOKEN_S)
            yield _chunk(cid, model, {"role": "assistant", "content": ""})
            for i, word in enumerate(words):
                if mode == "drop_mid_stream" and i == DROP_AFTER_TOKENS:
                    dropped = True
                    raise SimulatedDrop(f"{provider}: dropping connection after {i} tokens")
                await asyncio.sleep(TOKEN_DELAY_S)
                yield _chunk(cid, model, {"content": word})
            yield _chunk(cid, model, {}, finish=finish_reason)
            if include_usage:
                last = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [],
                    "usage": usage,
                }
                yield b"data: " + orjson.dumps(last) + b"\n\n"
            yield b"data: [DONE]\n\n"
            finished = True
        finally:
            if finished:
                stats.streams_completed += 1
            elif dropped:
                stats.streams_dropped += 1
            else:
                stats.streams_cancelled += 1
                log.warning("stream cancelled by client", extra={"provider": provider})

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/{provider}/v1/models")
async def models(provider: str) -> Response:
    return _json(
        {
            "object": "list",
            "data": [
                {"id": "mock-small", "object": "model", "owned_by": provider},
                {"id": "mock-large", "object": "model", "owned_by": provider},
            ],
        }
    )


@app.post("/admin/mode")
async def set_mode(req: ModeRequest) -> Response:
    targets = list(_state) if req.provider == "*" else [req.provider]
    if req.provider == "*" and not targets:
        targets = ["primary", "backup"]
    for name in targets:
        _state[name] = ProviderState(mode=req.mode, retry_after_s=req.retry_after_s)
    log.info("mode changed", extra={"providers": targets, "mode": req.mode})
    return _json({name: asdict(_state[name]) for name in targets})


@app.get("/admin/stats")
async def get_stats() -> Response:
    return _json(
        {
            "modes": {k: asdict(v) for k, v in _state.items()},
            "stats": {k: asdict(v) for k, v in _stats.items()},
        }
    )


@app.get("/admin/last_request/{provider}")
async def last_request(provider: str) -> Response:
    return _json(_last_body.get(provider, {}))


@app.post("/admin/reset")
async def reset() -> Response:
    _state.clear()
    _stats.clear()
    _last_body.clear()
    return _json({"ok": True})


@app.get("/health")
async def health() -> Response:
    return _json({"status": "UP"})
