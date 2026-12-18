"""Server-owned operation policy and bounded binary upload input."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import Request

ALLOWED_WRITE_OPERATIONS = frozenset({"mkdir", "upload", "delete", "move", "rename"})
BLOCKED_MESSAGE = "이 폴더에 편집 권한을 추가한 뒤 다시 시도하세요. 하위 폴더는 별도 설정이 필요합니다."
TRANSFER_LIMIT = 64 * 1024 * 1024
TRANSFER_TIMEOUT = 600
TRANSFER_IDLE_TIMEOUT = 15


class ManagementError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def require_operation_enabled(operation: str) -> None:
    if operation not in ALLOWED_WRITE_OPERATIONS:
        raise ManagementError("management_blocked", BLOCKED_MESSAGE, 403)


def require_editable(paths: set[str], path: str) -> None:
    if path not in paths:
        raise ManagementError("management_blocked", BLOCKED_MESSAGE, 403)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def upload_metadata(request: Request) -> object:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/octet-stream":
        raise ValueError("Invalid content type")
    headers = request.headers.getlist("x-sshift-metadata")
    if len(headers) != 1 or len(headers[0].encode()) > 8192:
        raise ValueError("Invalid metadata")
    try:
        return json.loads(headers[0], object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("Invalid metadata") from None


async def upload_chunks(request: Request) -> AsyncIterator[bytes]:
    """Count actual input and apply an idle timeout without buffering the file."""
    received = 0
    stream = request.stream().__aiter__()
    while True:
        try:
            async with asyncio.timeout(TRANSFER_IDLE_TIMEOUT):
                chunk = await anext(stream)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise ManagementError("request_timeout", "입력 전송 시간이 초과되었습니다.", 408) from None
        received += len(chunk)
        if received > TRANSFER_LIMIT:
            raise ManagementError("request_too_large", "파일 전송 제한을 초과했습니다.", 413)
        if chunk:
            yield chunk
