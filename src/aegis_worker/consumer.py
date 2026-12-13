"""Consumer-group reader for ``usage_events``.

Delivery is at-least-once: a message is XACKed only after its row is committed. A
crash between insert and ack means redelivery, and ``ON CONFLICT (request_id) DO
NOTHING`` makes the duplicate a no-op, so the end result is effectively-once.

* batches up to 500 events or 1 s, inserted with one ``executemany``
* every 15 s: XPENDING finds messages idle > 60 s (a crashed consumer's, or our own
  failed batch). Ones delivered >= 5 times go to ``usage_events_dlq``; the rest are
  taken over with XAUTOCLAIM and processed again.
* messages that cannot be parsed go to the DLQ at once (retrying cannot fix them)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from prometheus_client import Counter, Gauge, Histogram
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from aegis_common.settings import Settings
from aegis_common.usage_event import USAGE_INSERT_SQL, UsageEvent

log = logging.getLogger(__name__)

EVENTS_WRITTEN = Counter("aegis_worker_events_written_total", "Usage events inserted")
EVENTS_DLQ = Counter("aegis_worker_events_dlq_total", "Usage events moved to the DLQ", ["reason"])
EVENTS_CLAIMED = Counter("aegis_worker_events_claimed_total", "Events taken over via XAUTOCLAIM")
BATCH_SECONDS = Histogram("aegis_worker_batch_seconds", "Time to insert one batch")
BATCH_FAILURES = Counter("aegis_worker_batch_failures_total", "Batches that failed to insert")
STREAM_PENDING = Gauge("aegis_worker_pending_events", "Events delivered but not yet acked")
STREAM_LAG = Gauge("aegis_worker_stream_lag", "Events in the stream not yet delivered")

Message = tuple[str, dict[str, str]]


class UsageConsumer:
    def __init__(self, redis: Redis, pool: Any, settings: Settings, consumer: str) -> None:
        self.redis = redis
        self.pool = pool
        self.s = settings
        self.stream = settings.usage_stream
        self.dlq = settings.usage_dlq_stream
        self.group = settings.worker_group
        self.consumer = consumer
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
            log.info("consumer group created", extra={"group": self.group})
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    # ------------------------------------------------------------------ main loop

    async def run(self) -> None:
        await self.ensure_group()
        batch: list[Message] = []
        batch_started = 0.0
        last_claim = 0.0
        batch_window = self.s.worker_batch_ms / 1000
        while not self._stop.is_set():
            try:
                if batch:
                    remaining = batch_window - (time.monotonic() - batch_started)
                    block_ms = max(1, int(remaining * 1000))
                else:
                    block_ms = self.s.worker_batch_ms
                resp = await self.redis.xreadgroup(
                    self.group,
                    self.consumer,
                    {self.stream: ">"},
                    count=self.s.worker_batch_size - len(batch),
                    block=block_ms,
                )
                for _stream, messages in resp or []:
                    if messages and not batch:
                        batch_started = time.monotonic()
                    batch.extend(messages)

                full = len(batch) >= self.s.worker_batch_size
                expired = batch and time.monotonic() - batch_started >= batch_window
                if full or expired:
                    await self.flush(batch)
                    batch = []

                if time.monotonic() - last_claim >= self.s.worker_claim_every_s:
                    last_claim = time.monotonic()
                    await self.recover_pending()
                    await self.update_gauges()
            except RedisError:
                log.exception("redis error in worker loop; backing off")
                await asyncio.sleep(1)
        if batch:
            await self.flush(batch)

    # ------------------------------------------------------------------- batches

    async def flush(self, batch: list[Message]) -> bool:
        """Insert + ack. Returns False if the insert failed (messages stay pending)."""
        events: list[UsageEvent] = []
        good_ids: list[str] = []
        for msg_id, fields in batch:
            try:
                events.append(UsageEvent.from_stream_fields(fields))
                good_ids.append(msg_id)
            except (ValidationError, ValueError, KeyError):
                await self.to_dlq(msg_id, fields, "unparseable")
        if not events:
            return True
        start = time.perf_counter()
        try:
            async with self.pool.acquire() as conn:
                await conn.executemany(USAGE_INSERT_SQL, [e.as_row() for e in events])
        except Exception:
            BATCH_FAILURES.inc()
            log.exception(
                "batch insert failed; events stay pending for retry", extra={"events": len(events)}
            )
            return False
        BATCH_SECONDS.observe(time.perf_counter() - start)
        await self.redis.xack(self.stream, self.group, *good_ids)
        EVENTS_WRITTEN.inc(len(events))
        log.info("batch written", extra={"events": len(events)})
        return True

    async def to_dlq(self, msg_id: str, fields: dict[str, str], reason: str) -> None:
        payload = {**fields, "_source_id": msg_id, "_reason": reason}
        await self.redis.xadd(self.dlq, payload, maxlen=100_000, approximate=True)  # type: ignore[arg-type]
        await self.redis.xack(self.stream, self.group, msg_id)
        EVENTS_DLQ.labels(reason).inc()
        log.warning("event moved to DLQ", extra={"source_id": msg_id, "reason": reason})

    # --------------------------------------------------------------- recovery

    async def recover_pending(self) -> int:
        """Dead-letter poison messages, then take over the remaining stuck ones."""
        idle = self.s.worker_claim_idle_ms
        pending = await self.redis.xpending_range(
            self.stream, self.group, min="-", max="+", count=1000, idle=idle
        )
        for p in pending:
            if int(p["times_delivered"]) >= self.s.worker_max_deliveries:
                msg_id = p["message_id"]
                rows = await self.redis.xrange(self.stream, min=msg_id, max=msg_id)
                fields = rows[0][1] if rows else {}
                await self.to_dlq(msg_id, fields, "max_deliveries")

        recovered = 0
        start_id = "0-0"
        while True:
            res = await self.redis.xautoclaim(
                self.stream,
                self.group,
                self.consumer,
                min_idle_time=idle,
                start_id=start_id,
                count=self.s.worker_batch_size,
            )
            start_id, messages = res[0], res[1]
            messages = [(mid, f) for mid, f in messages if f]  # skip deleted entries
            if messages:
                EVENTS_CLAIMED.inc(len(messages))
                recovered += len(messages)
                if not await self.flush(messages):
                    break
            if start_id in ("0-0", b"0-0"):
                break
        if recovered:
            log.info("recovered pending events", extra={"events": recovered})
        return recovered

    async def update_gauges(self) -> None:
        try:
            groups = await self.redis.xinfo_groups(self.stream)
        except ResponseError:
            return
        for g in groups:
            if g.get("name") == self.group:
                STREAM_PENDING.set(int(g.get("pending") or 0))
                lag = g.get("lag")
                if lag is not None:
                    STREAM_LAG.set(int(lag))


async def cleanup_expired_cache(pool: Any, every_s: float, stop: asyncio.Event) -> None:
    """The L2 lookup already ignores expired rows; this keeps the table small."""
    while not stop.is_set():
        try:
            deleted = await pool.execute("DELETE FROM cache_entries WHERE expires_at < now()")
            log.info("expired cache entries removed", extra={"result": deleted})
        except Exception:
            log.exception("cache cleanup failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), every_s)
