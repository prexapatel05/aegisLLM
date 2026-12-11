"""StreamingResponse that always closes its body iterator.

Depending on the Starlette/uvicorn ASGI version, a client disconnect either
cancels the response task or makes ``send`` raise. In the second case Starlette
leaves the generator suspended, to be finalized "eventually" by the GC, which
would keep the upstream stream (and its token spend) alive. Closing it explicitly
in ``finally`` makes cancellation prompt in both cases.

``on_close`` covers the last gap: a generator that never started does not run its
own ``finally`` when closed, so resources opened *before* the response (the
upstream stream) are released there.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Awaitable, Callable, Mapping

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",  # tell Nginx not to buffer the stream
}


class RelayResponse(StreamingResponse):
    def __init__(
        self,
        content: AsyncIterable[bytes],
        *,
        headers: Mapping[str, str] | None = None,
        on_close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            content, media_type="text/event-stream", headers={**SSE_HEADERS, **(headers or {})}
        )
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                aclose = getattr(self.body_iterator, "aclose", None)
                if aclose is not None:
                    await aclose()
                if self._on_close is not None:
                    await self._on_close()
