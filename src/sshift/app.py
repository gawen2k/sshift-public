"""HTTP entry point for the local SSHIFT application."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from sshift import management, text_editor
from sshift.dev_runtime import health_payload
from sshift.download_response import DownloadResponse, ResponseBoundaryMiddleware
from sshift.folder_permissions import LocalPermissions
from sshift.host_metrics import default_metrics_runner
from sshift.local_vault import LocalVault, is_vault_target
from sshift.ssh_browser import (
    BrowseRequest,
    BrowserError,
    BrowserService,
    OperationRequest,
    PermissionRequest,
    parse_context,
)
from sshift.ssh_diagnostics import (
    CommandResult,
    ConnectionRequest,
    DiagnosticError,
    DiagnosticService,
)
from sshift.ssh_terminal import (
    PtyHandle,
    PtyProcess,
    TerminalError,
    TerminalOpenRequest,
    TerminalService,
    parse_session_id,
    resolve_initial_dir,
    terminal_ssh_command,
)
from sshift.web_auth import WebError

STATIC_DIR = Path(__file__).resolve().parent / "static"
REQUEST_LIMIT = 8192
REQUEST_TOKEN = secrets.token_urlsafe(32)
ssh_slot = threading.Lock()
diagnostics = DiagnosticService(slot=ssh_slot)
browser = BrowserService(slot=ssh_slot, permissions=LocalPermissions(Path(
    os.environ.get("SSHIFT_LOCAL_STATE_DIR")
    or str(Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "sshift")
)))
terminals = TerminalService()
vault = LocalVault(
    browser,
    on_lock=lambda site_id: terminals.invalidate(site_id=site_id, ws_code=4410, code="session_closed"),
)
browser._session_factory = vault.connect
browser.permission_scope = vault.permission_scope


async def _default_local_terminal_spawn(command: list[str], cols: int, rows: int) -> PtyHandle:
    return await PtyProcess.spawn(command, cols, rows)


local_terminal_spawn = _default_local_terminal_spawn


def _metrics_runner(connection: ConnectionRequest):
    if is_vault_target(connection.target):
        site = vault.get(connection.target)
        if connection.root != site.root:
            raise DiagnosticError("invalid_root")

        async def run(command: list[str]) -> CommandResult:
            return await vault.connector.run(site, command)

        return run
    return default_metrics_runner(connection)


browser._metrics_runner = _metrics_runner

@asynccontextmanager
async def lifespan(application: FastAPI):
    sweep = asyncio.create_task(vault.sweep())
    try:
        yield
    finally:
        sweep.cancel()
        await asyncio.gather(sweep, return_exceptions=True)
        vault.close()
        await terminals.aclose()
        await browser.aclose()


app = FastAPI(title="SSHIFT", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


app.add_middleware(ResponseBoundaryMiddleware, headers={
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
})


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/vault", include_in_schema=False)
def vault_index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "web.html").read_text().replace(
        "<body>", '<body data-client-mode="local">', 1))


@app.get("/api/health")
def health() -> dict[str, str]:
    return health_payload()


def get_diagnostics() -> DiagnosticService:
    return diagnostics


def get_browser() -> BrowserService:
    return browser


def get_terminals() -> TerminalService:
    return terminals


def _local_ws_request(websocket: WebSocket) -> bool:
    hosts = websocket.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = hosts[0]
    try:
        authority = urlsplit(f"http://{host}")
        port = authority.port
    except ValueError:
        return False
    if (
        authority.hostname not in {"127.0.0.1", "localhost", "::1"}
        or authority.username is not None
        or authority.password is not None
        or authority.path
        or authority.query
        or authority.fragment
        or (port is not None and not 1 <= port <= 65535)
        or websocket.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}
    ):
        return False
    origins = websocket.headers.getlist("origin")
    if len(origins) != 1:
        return False
    expected_scheme = "https" if websocket.url.scheme == "wss" else "http"
    return origins[0] == f"{expected_scheme}://{host}"


def _local_request(request: Request, *, require_origin: bool) -> bool:
    # A loopback bind alone does not prevent cross-site requests or DNS rebinding.
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = hosts[0]
    try:
        authority = urlsplit(f"http://{host}")
        port = authority.port
    except ValueError:
        return False
    if (
        authority.hostname not in {"127.0.0.1", "localhost", "::1"}
        or authority.username is not None
        or authority.password is not None
        or authority.path
        or authority.query
        or authority.fragment
        or (port is not None and not 1 <= port <= 65535)
        or request.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}
    ):
        return False
    origins = request.headers.getlist("origin")
    if len(origins) > 1 or (require_origin and not origins):
        return False
    return not origins or origins[0] == f"{request.url.scheme}://{host}"


def _error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"status": "error", "code": code, "message": message}, status_code=status)


@app.get("/api/ssh/token")
def request_token(request: Request) -> Response:
    if (
        not _local_request(request, require_origin=False)
        or request.headers.get("x-sshift-request") != "1"
    ):
        return _error("forbidden", "로컬 SSHIFT 화면에서 다시 시도하세요.", 403)
    return JSONResponse({"token": REQUEST_TOKEN})


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data: dict[str, object] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate field")
        data[key] = value
    return data


class RequestError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        self.code, self.message, self.status = code, message, status


def _authorize_request(request: Request) -> None:
    tokens = request.headers.getlist("x-sshift-token")
    token = tokens[0] if len(tokens) == 1 else ""
    if not _local_request(request, require_origin=True) or not secrets.compare_digest(
        token.encode(), REQUEST_TOKEN.encode()
    ):
        raise RequestError("forbidden", "로컬 SSHIFT 화면에서 다시 시도하세요.", 403)


async def _json_request(request: Request, limit: int = REQUEST_LIMIT) -> object:
    _authorize_request(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise RequestError("invalid_request", "요청 내용을 다시 확인하세요.", 400)
    try:
        body = bytearray()
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise RequestError("request_too_large", "입력 내용이 너무 큽니다.", 413)
                body.extend(chunk)
        return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except TimeoutError:
        raise RequestError("request_timeout", "입력 전송 시간이 초과되었습니다.", 408) from None
    except (ValueError, RecursionError):
        raise RequestError("invalid_request", "요청 내용을 다시 확인하세요.", 400) from None


@app.post("/api/vault/{action}")
async def vault_action(action: str, request: Request) -> Response:
    try:
        data = await _json_request(request, 131072)
        if not isinstance(data, dict):
            raise ValueError("서버 파일 요청을 확인하세요.")
        if action == "unlock" and set(data) == {"file", "password"}:
            site = await vault.unlock(data["file"], data["password"])
            return JSONResponse({"status": "ok", "site": site.public()})
        if action == "list" and not data:
            return JSONResponse({"status": "ok", "sites": [s.public() for s in vault.sites.values()]})
        if action == "lock" and set(data) == {"site"} and isinstance(data["site"], str):
            vault.lock(data["site"])
            return JSONResponse({"status": "ok"})
        raise ValueError("서버 파일 요청을 확인하세요.")
    except (RequestError, DiagnosticError, WebError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError as error:
        return _error("invalid_vault", str(error), 400)


@app.post("/api/vault/sites/{site_id}/{action}")
async def vault_site_action(site_id: str, action: str, request: Request) -> Response:
    task = asyncio.current_task()
    try:
        if await _json_request(request) != {}:
            raise ValueError("Invalid fields")
        site = vault.get(site_id)
        connection = ConnectionRequest(site.id, site.root)
        assert task is not None
        vault.pending[task] = site.id
        if action == "open":
            listing = await vault.open(connection)
            return JSONResponse({"status": "ok", **listing})
        if action == "diagnose":
            async def run(command):
                return await vault.connector.run(site, command)
            root = await DiagnosticService(run, slot=ssh_slot).diagnose(connection)
            vault.get(site.id)
            return JSONResponse({"status": "ok", "root": root, "message": "SSH 연결과 원격 폴더를 확인했습니다."})
        raise ValueError("Invalid action")
    except (RequestError, DiagnosticError, BrowserError, WebError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "서버 파일 요청을 확인하세요.", 400)
    except asyncio.CancelledError:
        return _error("vault_locked", "서버 설정 파일이 잠겼습니다.", 410)
    finally:
        if task is not None:
            vault.pending.pop(task, None)


@app.post("/api/ssh/diagnose")
async def diagnose(
    request: Request,
    service: Annotated[DiagnosticService, Depends(get_diagnostics)],
) -> Response:
    try:
        connection = ConnectionRequest.parse(await _json_request(request))
        root = await service.diagnose(connection)
    except (RequestError, DiagnosticError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "SSH 대상과 원격 폴더를 다시 입력하세요.", 400)
    return JSONResponse(
        {
            "status": "ok",
            "root": root,
            "message": "SSH 인증과 원격 폴더 접근을 확인했습니다. 파일 탐색을 눌러 목록을 조회하세요.",
        }
    )


@app.post("/api/files/open")
async def open_browser(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        connection = ConnectionRequest.parse(await _json_request(request))
        listing = (await vault.open(connection) if is_vault_target(connection.target)
                   else await service.open(connection))
    except (RequestError, DiagnosticError, BrowserError, WebError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except asyncio.CancelledError:
        return _error("vault_locked", "서버 설정 파일이 잠겼습니다.", 410)
    except ValueError:
        return _error("invalid_request", "SSH 대상과 원격 폴더를 다시 입력하세요.", 400)
    return JSONResponse({"status": "ok", **listing})


@app.post("/api/files/list")
async def list_directory(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        browse_request = BrowseRequest.parse(await _json_request(request))
        listing = await service.list(browse_request)
    except (RequestError, DiagnosticError, BrowserError, WebError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "탐색 요청 내용을 다시 확인하세요.", 400)
    return JSONResponse({"status": "ok", **listing})


@app.post("/api/files/storage")
async def storage(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        data = await _json_request(request)
        if not isinstance(data, dict) or set(data) != {"context"}:
            raise ValueError("Invalid storage request")
        result = await service.storage(parse_context(data["context"]))
    except (RequestError, DiagnosticError, BrowserError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "스토리지 조회 요청을 다시 확인하세요.", 400)
    return JSONResponse({"status": "ok", **result})


@app.post("/api/host/metrics")
async def host_metrics(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        data = await _json_request(request)
        if not isinstance(data, dict) or set(data) != {"context"}:
            raise ValueError("Invalid metrics request")
        result = await service.metrics(parse_context(data["context"]))
    except (RequestError, DiagnosticError, BrowserError, WebError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "리소스 조회 요청을 다시 확인하세요.", 400)
    return JSONResponse({"status": "ok", **result})


@app.post("/api/files/activity")
async def browser_activity(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        data = await _json_request(request)
        if not isinstance(data, dict) or set(data) != {"context"}:
            raise ValueError("Invalid activity request")
        service.activity(parse_context(data["context"]))
    except (RequestError, BrowserError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "탐색 요청 내용을 다시 확인하세요.", 400)
    return JSONResponse({"status": "ok"})


@app.post("/api/files/close")
async def close_browser(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
    terminal_service: Annotated[TerminalService, Depends(get_terminals)],
) -> Response:
    try:
        data = await _json_request(request)
        if not isinstance(data, dict) or set(data) != {"context"}:
            raise ValueError("Invalid close request")
        ctx_id = parse_context(data["context"])
        terminal_service.invalidate(context=ctx_id, ws_code=4410, code="session_closed")
        service.close(ctx_id)
    except (RequestError, BrowserError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "탐색 요청 내용을 다시 확인하세요.", 400)
    return JSONResponse({"status": "ok"})


@app.post("/api/terminal/open")
async def open_terminal(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
    terminal_service: Annotated[TerminalService, Depends(get_terminals)],
) -> Response:
    try:
        parsed = TerminalOpenRequest.parse(await _json_request(request), allow_flag=True)
        service._prune()
        ctx = service._contexts.get(parsed.context)
        if ctx is None:
            raise BrowserError("context_expired")
        initial_dir = resolve_initial_dir(ctx.connection.root, parsed.path)
        target = ctx.connection.target
        if is_vault_target(target):
            site = vault.get(target)
            if not site.terminal_enabled:
                raise TerminalError("terminal_disabled")

            async def start_vault(cols: int, rows: int) -> PtyHandle:
                return await vault.connector.connect_terminal(site, initial_dir, cols, rows)

            result = terminal_service.open(
                owner="local",
                context=parsed.context,
                starter=start_vault,
                cols=parsed.cols,
                rows=parsed.rows,
                site_id=site.id,
            )
        else:
            if parsed.allow_terminal is not True:
                raise TerminalError("terminal_disabled")
            cmd = terminal_ssh_command(target, initial_dir)

            async def start_local(cols: int, rows: int) -> PtyHandle:
                return await local_terminal_spawn(cmd, cols, rows)

            result = terminal_service.open(
                owner="local",
                context=parsed.context,
                starter=start_local,
                cols=parsed.cols,
                rows=parsed.rows,
            )
        return JSONResponse({"status": "ok", **result})
    except (RequestError, BrowserError, DiagnosticError, WebError, TerminalError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "터미널 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/terminal/close")
async def close_terminal(
    request: Request,
    terminal_service: Annotated[TerminalService, Depends(get_terminals)],
) -> Response:
    try:
        data = await _json_request(request)
        if not isinstance(data, dict) or set(data) != {"session_id"}:
            raise ValueError("Invalid terminal close request")
        session_id = parse_session_id(data["session_id"])
        terminal_service.close(session_id, owner="local")
        return JSONResponse({"status": "ok"})
    except (RequestError, TerminalError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "터미널 요청 내용을 다시 확인하세요.", 400)


@app.websocket("/api/terminal/ws/{session_id}")
async def terminal_ws(
    websocket: WebSocket,
    session_id: str,
    service: Annotated[BrowserService, Depends(get_browser)],
    terminal_service: Annotated[TerminalService, Depends(get_terminals)],
) -> None:
    if not _local_ws_request(websocket):
        await websocket.close(code=4403)
        return
    try:
        valid_id = parse_session_id(session_id)
    except ValueError:
        await websocket.close(code=4401)
        return
    record = terminal_service._sessions.get(valid_id)
    site_id = record.site_id if record is not None else None
    context_id = record.context if record is not None else ""

    def revalidate() -> bool:
        service._prune()
        if context_id not in service._contexts:
            return False
        if site_id is not None:
            try:
                return vault.get(site_id).terminal_enabled
            except WebError:
                return False
        return True

    await terminal_service.run_websocket(
        websocket,
        valid_id,
        owner="local",
        site_id=site_id,
        revalidate=revalidate,
    )


@app.post("/api/files/download")
async def download_file(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        operation = OperationRequest.parse("download", await _json_request(request))
        lease = await service.download(operation)
        return DownloadResponse(lease, operation.path.rsplit("/", 1)[-1])
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "파일 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/files/download-folder")
async def download_folder(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        operation = OperationRequest.parse("download-folder", await _json_request(request))
        lease = await service.download_folder(operation)
        name = operation.path.rsplit("/", 1)[-1] if operation.path else "folder"
        return DownloadResponse(lease, name + ".zip")
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "파일 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/files/text/read")
async def read_text_file(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        operation = text_editor.read_request(await _json_request(request))
        result = await service.read_text(operation)
        return JSONResponse({"status": "ok", **result})
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "파일 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/files/text/save")
async def save_text_file(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        _authorize_request(request)
        operation = text_editor.SaveRequest.parse(management.upload_metadata(request))
        result = await service.save_text(operation, text_editor.input_chunks(request))
        return JSONResponse({"status": "ok", **result})
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "파일 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/files/permissions")
async def folder_permissions(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        _authorize_request(request)
        result = await service.set_permissions(PermissionRequest.parse(await _json_request(request)))
        return JSONResponse({"status": "ok", **result})
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "폴더 권한 요청 내용을 다시 확인하세요.", 400)


@app.post("/api/files/mkdir")
@app.post("/api/files/delete")
@app.post("/api/files/move")
@app.post("/api/files/rename")
@app.post("/api/files/upload")
async def manage_files(
    request: Request,
    service: Annotated[BrowserService, Depends(get_browser)],
) -> Response:
    try:
        # Preserve the auth boundary even for locked operations and binary input.
        _authorize_request(request)
        operation_name = request.url.path.rsplit("/", 1)[-1]
        management.require_operation_enabled(operation_name)
        if operation_name == "upload":
            data = management.upload_metadata(request)
            chunks = management.upload_chunks(request)
        else:
            data = await _json_request(request)
            chunks = None
        operation = OperationRequest.parse(operation_name, data)
        result = await service.operate(operation, chunks)
        return JSONResponse({"status": "ok", **result})
    except (RequestError, DiagnosticError, BrowserError, management.ManagementError) as error:
        return _error(error.code, error.message, error.status)
    except ValueError:
        return _error("invalid_request", "파일 요청 내용을 다시 확인하세요.", 400)
