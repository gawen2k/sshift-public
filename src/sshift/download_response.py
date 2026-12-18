"""Own a remote download lease for the entire ASGI response lifetime."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import quote

import anyio
from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from sshift import management

if TYPE_CHECKING:
    from sshift.ssh_browser import DownloadLease


class ResponseBoundaryMiddleware:
    """Apply request policy and headers without buffering an ASGI response."""

    def __init__(self, app: ASGIApp, headers: dict[str, str],
                 boundary: Callable[[Request], Response | None] | None = None) -> None:
        self.app, self.headers, self.boundary = app, headers, boundary

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_headers(message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(self.headers)
            await send(message)

        response = self.boundary(Request(scope)) if self.boundary else None
        if response is not None:
            await response(scope, receive, send_headers)
        else:
            await self.app(scope, receive, send_headers)


class DownloadResponse(StreamingResponse):
    def __init__(self, lease: DownloadLease, name: str) -> None:
        self.lease = lease
        super().__init__(
            lease,
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(lease.size),
                "Content-Disposition": f"attachment; filename=\"download\"; filename*=UTF-8''{quote(name, safe='')}",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def bounded_send(message) -> None:
            try:
                async with asyncio.timeout(management.TRANSFER_IDLE_TIMEOUT):
                    await send(message)
            except TimeoutError:
                from sshift.ssh_browser import BrowserError

                # StreamingResponse treats OSError (including TimeoutError)
                # as a client disconnect, so preserve the fixed timeout code.
                raise BrowserError("timeout") from None

        try:
            async with asyncio.timeout(management.TRANSFER_TIMEOUT):
                await super().__call__(scope, receive, bounded_send)
        except TimeoutError:
            from sshift.ssh_browser import BrowserError

            self.lease.complete = False
            raise BrowserError("timeout") from None
        except BaseException:
            self.lease.complete = False
            raise
        finally:
            # This also runs when send fails before the iterator's first read.
            with anyio.CancelScope(shield=True):
                await self.lease.aclose()
