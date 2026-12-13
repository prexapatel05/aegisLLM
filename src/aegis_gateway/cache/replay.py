"""Turn a cached answer back into a normal OpenAI response.

Streaming hits are replayed as valid ``chat.completion.chunk`` SSE frames (about 20
characters each, ending with ``[DONE]``), so SDKs cannot tell a hit from a miss.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import orjson

from aegis_gateway.cache.l1_exact import CachedAnswer


def _usage(a: CachedAnswer) -> dict[str, int]:
    return {
        "prompt_tokens": a.prompt_tokens,
        "completion_tokens": a.completion_tokens,
        "total_tokens": a.prompt_tokens + a.completion_tokens,
    }


def completion_json(answer: CachedAnswer, model: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-aegis-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer.text},
                "finish_reason": "stop",
            }
        ],
        "usage": _usage(answer),
    }


def split_text(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


async def sse_replay(
    answer: CachedAnswer, model: str, *, chunk_chars: int = 20, include_usage: bool = False
) -> AsyncIterator[bytes]:
    cid = f"chatcmpl-aegis-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    def frame(choices: list[dict[str, Any]], **extra: Any) -> bytes:
        obj = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": choices,
            **extra,
        }
        return b"data: " + orjson.dumps(obj) + b"\n\n"

    yield frame(
        [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]
    )
    for piece in split_text(answer.text, chunk_chars):
        if piece:
            yield frame([{"index": 0, "delta": {"content": piece}, "finish_reason": None}])
    yield frame([{"index": 0, "delta": {}, "finish_reason": "stop"}])
    if include_usage:
        yield frame([], usage=_usage(answer))
    yield b"data: [DONE]\n\n"
