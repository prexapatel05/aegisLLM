"""Router + streaming relay.

Failover rule: the next provider is tried ONLY while nothing has been sent to the
client. ``open_stream`` connects and waits for the first ``data:`` line before the
HTTP response to the client even starts, so a failure there can still move to the
next provider (or become a clean 502/503). After the first byte, a failure ends the
stream with an OpenAI-style error frame: you cannot un-send tokens, and splicing a
second model's answer onto the first one's half-sentence would be wrong.

Timeouts: connect 2 s, first token 8 s, gap between chunks 15 s, total 120 s.

Backpressure is free: every ``yield`` waits until the client has taken the chunk,
so a slow client slows only its own upstream read.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx
import orjson

from aegis_common.settings import Settings
from aegis_gateway import metrics
from aegis_gateway.errors import AegisError, error_frame
from aegis_gateway.routing.breaker import CircuitBreaker
from aegis_gateway.routing.providers import Provider

log = logging.getLogger(__name__)

# Upstream 4xx codes that mean "the client's request is bad": pass them through,
# do not fail over and do not count them against the provider.
CLIENT_ERROR_STATUSES = {400, 413, 422}


class UpstreamFailure(Exception):
    def __init__(
        self, kind: str, *, status: int | None = None, retry_after_ms: int = 0, detail: str = ""
    ) -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.status = status
        self.retry_after_ms = retry_after_ms
        self.detail = detail


@dataclass
class OpenStream:
    """An upstream stream whose first data line has already arrived."""

    provider: Provider
    response: httpx.Response
    lines: AsyncIterator[str]
    first_line: str
    started_at: float  # perf_counter when the upstream request was sent
    first_byte_at: float
    failovers: int


@dataclass
class StreamCollector:
    """What the relay learned from the frames it forwarded (for after-response work)."""

    collect_text: bool = False
    # The gateway always asks upstream for include_usage. If the client did not ask
    # for it, the extra usage-only frame (empty "choices") is not forwarded, since
    # client code that does chunk.choices[0] would crash on it.
    forward_usage_frame: bool = True
    last_was_usage_only: bool = False
    text_parts: list[str] = field(default_factory=list)
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    done: bool = False  # saw [DONE]
    failure: str | None = None  # set if the stream ended with an error
    upstream_end: float | None = None

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def has_usage(self) -> bool:
        return self.prompt_tokens is not None and self.completion_tokens is not None

    def observe(self, data: str) -> str | None:
        """Inspect one SSE data payload. Returns an error message if it is an error frame.

        Only frames that can matter are parsed (orjson): all of them when the answer
        may be cached, otherwise only ones that mention usage or error.
        """
        self.last_was_usage_only = False
        if not (self.collect_text or "usage" in data or '"error"' in data):
            return None
        try:
            obj = orjson.loads(data)
        except orjson.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None
        if "error" in obj and not obj.get("choices"):
            err = obj["error"]
            return str(err.get("message", err)) if isinstance(err, dict) else str(err)
        usage = obj.get("usage") or (obj.get("x_groq") or {}).get("usage")
        if isinstance(usage, dict) and "prompt_tokens" in usage:
            self.prompt_tokens = int(usage.get("prompt_tokens") or 0)
            self.completion_tokens = int(usage.get("completion_tokens") or 0)
            self.last_was_usage_only = not obj.get("choices")
        for choice in obj.get("choices") or ():
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                self.finish_reason = str(choice["finish_reason"])
            if self.collect_text:
                content = (choice.get("delta") or {}).get("content")
                if isinstance(content, str):
                    self.text_parts.append(content)
        return None


@dataclass
class CompletionResult:
    provider: Provider
    raw: bytes
    data: dict[str, Any]
    failovers: int
    started_at: float
    finished_at: float


def parse_retry_after(value: str | None) -> int:
    """Retry-After header (seconds or HTTP date) -> milliseconds."""
    if not value:
        return 0
    value = value.strip()
    try:
        return max(0, int(float(value) * 1000))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0
    return max(0, int((when.timestamp() - time.time()) * 1000))


def _upstream_message(raw: bytes) -> str:
    try:
        obj = orjson.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            return str(obj["error"].get("message", ""))[:500]
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):  # Gemini wraps in a list
            return str((obj[0].get("error") or {}).get("message", ""))[:500]
    except orjson.JSONDecodeError:
        pass
    return raw[:200].decode(errors="replace")


async def close_response(response: httpx.Response) -> None:
    """Close the upstream response even if our task is being cancelled."""
    with anyio.CancelScope(shield=True):
        try:
            await response.aclose()
        except Exception:  # pragma: no cover - best effort
            log.debug("error closing upstream response", exc_info=True)


async def _first_data_line(lines: AsyncIterator[str]) -> str:
    async for line in lines:
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload.startswith('{"error"'):
                raise UpstreamFailure("error_frame", detail=payload[:200])
            return line
    raise UpstreamFailure("empty_stream")


class Router:
    def __init__(
        self,
        client: httpx.AsyncClient,
        providers: list[Provider],
        breaker: CircuitBreaker,
        settings: Settings,
    ) -> None:
        self._client = client
        self._providers = providers
        self._breaker = breaker
        self._s = settings

    @property
    def providers(self) -> list[Provider]:
        return self._providers

    def has_model(self, model: str) -> bool:
        return any(p.real_model(model) for p in self._providers)

    def chain(self, model: str) -> list[tuple[Provider, str]]:
        out = []
        for p in self._providers:
            real = p.real_model(model)
            if real is not None:
                out.append((p, real))
        return out

    # ------------------------------------------------------------------ helpers

    async def _try_each(
        self,
        model: str,
        attempt: Callable[[Provider, str], Any],
    ) -> tuple[Any, int]:
        """Runs ``attempt`` along the provider chain until one succeeds.

        Returns (result, failovers). Raises AegisError if every provider failed.
        """
        chain = self.chain(model)
        if not chain:
            raise AegisError(404, f"The model '{model}' does not exist", code="model_not_found")
        failures: list[UpstreamFailure] = []
        attempted = 0
        for provider, real in chain:
            decision = await self._breaker.allow(provider.name)
            if not decision.allowed:
                continue
            if attempted:
                metrics.FAILOVERS.labels(provider.name).inc()
            attempted += 1
            try:
                result = await attempt(provider, real)
            except UpstreamFailure as f:
                failures.append(f)
                metrics.UPSTREAM_FAILURES.labels(provider.name, f.kind).inc()
                log.warning(
                    "upstream failure",
                    extra={"provider": provider.name, "kind": f.kind, "status": f.status},
                )
                await self._breaker.record(provider.name, False, f.retry_after_ms)
                continue
            except AegisError:
                # client-side error passed through: provider is healthy
                await self._breaker.record(provider.name, True)
                raise
            await self._breaker.record(provider.name, True)
            return result, attempted - 1

        if attempted == 0:
            raise AegisError(
                503,
                "All upstream providers are temporarily unavailable (circuit open)",
                type_="server_error",
                code="upstream_unavailable",
                headers={"Retry-After": str(self._s.breaker_cooldown_ms // 1000)},
            )
        kinds = ", ".join(f.kind for f in failures)
        raise AegisError(
            502,
            f"All upstream providers failed ({kinds})",
            type_="server_error",
            code="upstream_error",
        )

    def _classify_status(self, status: int, headers: httpx.Headers, raw: bytes) -> Exception:
        if status in CLIENT_ERROR_STATUSES:
            return AegisError(
                status,
                _upstream_message(raw) or "Upstream rejected the request",
                code="upstream_bad_request",
            )
        retry = parse_retry_after(headers.get("retry-after")) if status == 429 else 0
        return UpstreamFailure(
            f"http_{status}", status=status, retry_after_ms=retry, detail=_upstream_message(raw)
        )

    # ---------------------------------------------------------------- streaming

    async def open_stream(self, body: dict[str, Any], model: str) -> OpenStream:
        async def attempt(provider: Provider, real: str) -> OpenStream:
            payload = provider.payload(
                body,
                model=real,
                stream=True,
                # ask for the real token counts in the last frame
                stream_options={**(body.get("stream_options") or {}), "include_usage": True},
            )
            request = self._client.build_request(
                "POST", provider.chat_url, content=orjson.dumps(payload), headers=provider.headers()
            )
            started = time.perf_counter()
            response: httpx.Response | None = None
            try:
                async with asyncio.timeout(self._s.first_token_timeout_s):
                    response = await self._client.send(request, stream=True)
                    if response.status_code != 200:
                        raw = await response.aread()
                        raise self._classify_status(response.status_code, response.headers, raw)
                    lines = response.aiter_lines()
                    first = await _first_data_line(lines)
            except TimeoutError as e:
                if response is not None:
                    await close_response(response)
                raise UpstreamFailure("first_token_timeout") from e
            except httpx.TimeoutException as e:
                if response is not None:
                    await close_response(response)
                raise UpstreamFailure("timeout", detail=type(e).__name__) from e
            except httpx.HTTPError as e:
                if response is not None:
                    await close_response(response)
                raise UpstreamFailure(
                    "connect" if isinstance(e, httpx.ConnectError) else "transport",
                    detail=type(e).__name__,
                ) from e
            except BaseException:
                if response is not None:
                    await close_response(response)
                raise
            return OpenStream(
                provider, response, lines, first, started, time.perf_counter(), failovers=0
            )

        opened, failovers = await self._try_each(model, attempt)
        assert isinstance(opened, OpenStream)
        opened.failovers = failovers
        return opened

    async def relay(self, s: OpenStream, collector: StreamCollector) -> AsyncGenerator[bytes, None]:
        """Forward upstream SSE frames to the client unchanged.

        If the client disconnects, Starlette cancels/closes this generator and the
        ``finally`` closes the upstream response at once, so no more tokens are spent.
        """
        deadline = s.started_at + self._s.total_timeout_s
        line: str | None = s.first_line
        metrics.INFLIGHT_STREAMS.inc()
        try:
            while line is not None:
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        collector.done = True
                        yield b"data: [DONE]\n\n"
                        break
                    err = collector.observe(data)
                    if collector.forward_usage_frame or not collector.last_was_usage_only:
                        yield (line + "\n\n").encode()
                    if err is not None:
                        collector.failure = "error_frame"
                        break
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise UpstreamFailure("total_timeout")
                async with asyncio.timeout(min(self._s.chunk_gap_timeout_s, remaining)):
                    line = await anext(s.lines, None)
            else:
                # upstream closed the stream without [DONE]
                if collector.finish_reason is not None:
                    collector.done = True
                    yield b"data: [DONE]\n\n"
                else:
                    raise UpstreamFailure("incomplete_stream")
        except (TimeoutError, httpx.HTTPError, UpstreamFailure) as e:
            kind = (
                e.kind
                if isinstance(e, UpstreamFailure)
                else ("chunk_gap_timeout" if isinstance(e, TimeoutError) else "stream_broken")
            )
            collector.failure = kind
            metrics.UPSTREAM_FAILURES.labels(s.provider.name, kind).inc()
            log.warning(
                "upstream failed mid-stream", extra={"provider": s.provider.name, "kind": kind}
            )
            with anyio.CancelScope(shield=True):
                await self._breaker.record(s.provider.name, False)
            yield error_frame(
                f"Upstream provider failed mid-stream ({kind}); the response is incomplete",
                "upstream_error",
                "upstream_stream_error",
            )
        finally:
            metrics.INFLIGHT_STREAMS.dec()
            collector.upstream_end = time.perf_counter()
            await close_response(s.response)

    # ------------------------------------------------------------ non-streaming

    async def complete(self, body: dict[str, Any], model: str) -> CompletionResult:
        timeout = httpx.Timeout(self._s.total_timeout_s, connect=self._s.connect_timeout_s)

        async def attempt(provider: Provider, real: str) -> CompletionResult:
            payload = provider.payload(body, model=real, stream=False)
            payload.pop("stream_options", None)
            started = time.perf_counter()
            try:
                resp = await self._client.post(
                    provider.chat_url,
                    content=orjson.dumps(payload),
                    headers=provider.headers(),
                    timeout=timeout,
                )
            except httpx.TimeoutException as e:
                raise UpstreamFailure("timeout", detail=type(e).__name__) from e
            except httpx.HTTPError as e:
                raise UpstreamFailure(
                    "connect" if isinstance(e, httpx.ConnectError) else "transport",
                    detail=type(e).__name__,
                ) from e
            if resp.status_code != 200:
                raise self._classify_status(resp.status_code, resp.headers, resp.content)
            try:
                data = orjson.loads(resp.content)
            except orjson.JSONDecodeError as e:
                raise UpstreamFailure("bad_json") from e
            if not isinstance(data, dict) or "choices" not in data:
                raise UpstreamFailure("bad_payload", detail=_upstream_message(resp.content))
            return CompletionResult(provider, resp.content, data, 0, started, time.perf_counter())

        result, failovers = await self._try_each(model, attempt)
        assert isinstance(result, CompletionResult)
        result.failovers = failovers
        return result
