"""Bounded UTF-8 editor input, kept only in request memory."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

from sshift import management
from sshift.management import ManagementError

if TYPE_CHECKING:
    from sshift.ssh_browser import BrowseRequest

TEXT_LIMIT = 1024 * 1024


def decode_content(content: bytes) -> str:
    """Preserve BOM and newline bytes while rejecting binary/control content."""
    if len(content) > TEXT_LIMIT:
        raise ManagementError("text_limit", "텍스트 편집은 1 MiB까지 지원합니다.", 413)
    try:
        value = content.decode("utf-8")
    except UnicodeDecodeError:
        raise ManagementError("text_encoding", "UTF-8 텍스트 파일만 편집할 수 있습니다.", 422) from None
    if any((ord(char) < 32 and char not in "\t\r\n") or ord(char) == 127 for char in value):
        raise ManagementError("text_encoding", "UTF-8 텍스트 파일만 편집할 수 있습니다.", 422)
    return value


def read_request(data: object) -> BrowseRequest:
    from sshift.ssh_browser import BrowseRequest, BrowserError

    if not isinstance(data, dict) or set(data) != {"context", "path"}:
        raise ValueError("Invalid text request")
    request = BrowseRequest.parse(data)
    if not request.path:
        raise BrowserError("invalid_path")
    return request


@dataclass(frozen=True)
class SaveRequest:
    context: str
    path: str
    revision: str
    size: int

    @classmethod
    def parse(cls, data: object) -> SaveRequest:
        if not isinstance(data, dict) or set(data) != {"context", "path", "revision", "size"}:
            raise ValueError("Invalid text save request")
        browse = read_request({"context": data["context"], "path": data["path"]})
        revision, size = data["revision"], data["size"]
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise ValueError("Invalid file revision")
        if type(size) is not int or size < 0:
            raise ValueError("Invalid text size")
        if size > TEXT_LIMIT:
            raise ManagementError("text_limit", "텍스트 편집은 1 MiB까지 지원합니다.", 413)
        return cls(browse.context, browse.path, revision, size)


async def input_chunks(request: Request) -> AsyncIterator[bytes]:
    stream = request.stream().__aiter__()
    received = 0
    while True:
        try:
            async with asyncio.timeout(management.TRANSFER_IDLE_TIMEOUT):
                chunk = await anext(stream)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise ManagementError("request_timeout", "입력 전송 시간이 초과되었습니다.", 408) from None
        received += len(chunk)
        if received > TEXT_LIMIT:
            raise ManagementError("text_limit", "텍스트 편집은 1 MiB까지 지원합니다.", 413)
        if chunk:
            yield chunk


async def collect_content(chunks: AsyncIterable[bytes], size: int,
                          verify: Callable[[], None]) -> bytes:
    content = bytearray()
    async for chunk in chunks:
        verify()
        if not isinstance(chunk, bytes):
            raise ValueError("Invalid text body")
        if len(content) + len(chunk) > TEXT_LIMIT:
            raise ManagementError("text_limit", "텍스트 편집은 1 MiB까지 지원합니다.", 413)
        if len(content) + len(chunk) > size:
            raise ValueError("Text body length does not match")
        content.extend(chunk)
    verify()
    if len(content) != size:
        raise ValueError("Text body length does not match")
    result = bytes(content)
    decode_content(result)
    return result
