"""Embeddings off the event loop.

FastEmbed runs BAAI/bge-small-en-v1.5 (ONNX, 384 dims) on a ThreadPoolExecutor
sized to the CPU count. ONNX Runtime releases the GIL while it computes, so the
threads really run in parallel and the event loop stays free.

Admission control: a request waits at most ``wait_ms`` (50 ms) for a free slot and
at most ``timeout_ms`` for the embedding itself. On either timeout it simply skips
the semantic cache. So under load the cache can only stop helping; it can never
make the gateway slower than having no cache at all.

The semaphore is released when the thread finishes, not when the caller gives up,
so abandoned work still counts against capacity and the pool cannot be oversubscribed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

import numpy as np
import numpy.typing as npt

from aegis_gateway import metrics

log = logging.getLogger(__name__)

Vector = npt.NDArray[np.float32]


class Embedder(Protocol):
    dim: int

    async def embed_hot(self, text: str) -> Vector | None:
        """Hot-path embedding with tight admission control; None = skipped."""
        ...

    async def embed_background(self, text: str) -> Vector | None:
        """For after-response cache writes: may wait longer, still bounded."""
        ...

    def embed_sync(self, texts: list[str]) -> list[Vector]: ...

    def close(self) -> None: ...


def _unit(v: Any) -> Vector:
    arr = np.asarray(v, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return (arr / norm).astype(np.float32) if norm > 0 else arr


class BoundedEmbedder:
    """Wraps any sync ``encode(list[str]) -> list[vector]`` function with the pool logic."""

    def __init__(
        self,
        encode: Any,
        dim: int,
        *,
        threads: int = 0,
        wait_ms: int = 50,
        timeout_ms: int = 250,
    ) -> None:
        self.dim = dim
        self._encode = encode
        n = threads or os.cpu_count() or 2
        self._pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="embed")
        self._sem = asyncio.Semaphore(n)
        self._wait_s = wait_ms / 1000
        self._timeout_s = timeout_ms / 1000

    def embed_sync(self, texts: list[str]) -> list[Vector]:
        return [_unit(v) for v in self._encode(texts)]

    def _one(self, text: str) -> Vector:
        return self.embed_sync([text])[0]

    async def _run(self, text: str, wait_s: float, timeout_s: float) -> Vector | None:
        try:
            await asyncio.wait_for(self._sem.acquire(), wait_s)
        except TimeoutError:
            metrics.EMBED_SKIPS.labels("busy").inc()
            return None
        loop = asyncio.get_running_loop()
        try:
            fut = loop.run_in_executor(self._pool, self._one, text)
        except RuntimeError:  # pool shut down
            self._sem.release()
            return None
        fut.add_done_callback(lambda _f: self._sem.release())
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout_s)
        except TimeoutError:
            metrics.EMBED_SKIPS.labels("slow").inc()
            return None
        except Exception:
            metrics.EMBED_SKIPS.labels("error").inc()
            log.exception("embedding failed")
            return None

    async def embed_hot(self, text: str) -> Vector | None:
        return await self._run(text, self._wait_s, self._timeout_s)

    async def embed_background(self, text: str) -> Vector | None:
        return await self._run(text, 5.0, 10.0)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def fastembed_embedder(
    model_name: str,
    *,
    cache_dir: str | None = None,
    threads: int = 0,
    wait_ms: int = 50,
    timeout_ms: int = 250,
) -> BoundedEmbedder:
    from fastembed import TextEmbedding  # heavy import, only when the cache is on

    # one ONNX thread per call; parallelism comes from our own pool
    model = TextEmbedding(model_name=model_name, cache_dir=cache_dir, threads=1)

    def encode(texts: list[str]) -> list[Any]:
        return list(model.embed(texts))

    dim = len(encode(["warmup"])[0])  # also loads the model before the first request
    log.info("embedding model loaded", extra={"model": model_name, "dim": dim})
    return BoundedEmbedder(encode, dim, threads=threads, wait_ms=wait_ms, timeout_ms=timeout_ms)
