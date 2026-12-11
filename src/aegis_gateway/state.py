"""Process-wide objects, created once in the FastAPI lifespan."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import Request
from redis.asyncio import Redis

from aegis_common.settings import Settings
from aegis_gateway import metrics
from aegis_gateway.auth import Authenticator
from aegis_gateway.cache import CacheService
from aegis_gateway.cache.embedder import Embedder
from aegis_gateway.keys import KeyStore
from aegis_gateway.ratelimit import RateLimiter
from aegis_gateway.routing.breaker import CircuitBreaker
from aegis_gateway.routing.relay import Router
from aegis_gateway.usage import UsageEmitter

log = logging.getLogger(__name__)


@dataclass
class AppState:
    settings: Settings
    redis: Redis
    http: httpx.AsyncClient
    key_store: KeyStore
    auth: Authenticator
    ratelimiter: RateLimiter
    breaker: CircuitBreaker
    router: Router
    cache: CacheService
    usage: UsageEmitter
    pg_pool: Any | None = None
    embedder: Embedder | None = None
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Fire-and-forget after-response work, with a strong reference kept.

        (asyncio only keeps weak references to tasks; an unreferenced task can be
        garbage-collected mid-flight.)
        """
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        metrics.BACKGROUND_TASKS.set(len(self._tasks))
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        metrics.BACKGROUND_TASKS.set(len(self._tasks))
        if not task.cancelled() and task.exception() is not None:
            log.error("background task failed", exc_info=task.exception())

    async def drain(self, wait_s: float = 10.0) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=wait_s)


def get_state(request: Request) -> AppState:
    state: AppState = request.app.state.aegis
    return state
