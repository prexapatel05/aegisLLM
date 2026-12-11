"""Usage events leave the request path through a Redis Stream.

One ``XADD usage_events MAXLEN ~ 100000`` per request. The worker (aegis_worker)
batches them into Postgres. If Redis is down the event is dropped and counted;
billing data is lost for that request, but the request itself is never failed
for the sake of bookkeeping.
"""

from __future__ import annotations

import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

from aegis_common.usage_event import UsageEvent
from aegis_gateway import metrics

log = logging.getLogger(__name__)


class UsageEmitter:
    def __init__(self, redis: Redis, stream: str, maxlen: int) -> None:
        self._redis = redis
        self._stream = stream
        self._maxlen = maxlen

    async def emit(self, event: UsageEvent) -> None:
        try:
            await self._redis.xadd(
                self._stream,
                event.to_stream_fields(),  # type: ignore[arg-type]
                maxlen=self._maxlen,
                approximate=True,
            )
        except RedisError:
            metrics.USAGE_EMIT_FAILURES.inc()
            metrics.REDIS_ERRORS.labels("usage").inc()
            log.warning("usage event lost", extra={"usage_request_id": event.request_id})
