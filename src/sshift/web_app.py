"""Authenticated hosted HTTP entry point, independent of the local application."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from sshift import management, service_control, text_editor
from sshift.dev_runtime import health_payload
from sshift.download_response import DownloadResponse, ResponseBoundaryMiddleware
from sshift.ssh_browser import (
    BrowseRequest,
    BrowserError,
    OperationRequest,
    PermissionRequest,
    parse_context,
)
from sshift.ssh_diagnostics import DiagnosticError
from sshift.ssh_terminal import (
    PtyHandle,
    TerminalError,
    TerminalOpenRequest,
    TerminalService,
    parse_session_id,
    resolve_initial_dir,
)
from sshift.web_auth import COOKIE, SESSION_MAX, AuthService, ResendMailer, User, WebError
from sshift.web_settings import WebSettings
from sshift.web_sites import HostedBrowser, SiteConnector, SiteService
from sshift.web_store import WebStore

STATIC = Path(__file__).resolve().parent / "static"


def client_ip(request: Request, proxy_mode: str) -> str:
    """Only the local connector may assert a single canonical visitor IP."""
    peer = request.client.host if request.client else "unknown"
    if proxy_mode == "direct" or peer not in {"127.0.0.1", "::1"}:
        return peer
    header = "cf-connecting-ip" if proxy_mode == "cloudflare" else "x-forwarded-for"
    values = request.headers.getlist(header)
    if len(values) != 1:
        raise ValueError("Missing or duplicate visitor IP")
    try:
        return str(ipaddress.ip_address(values[0]))
    except ValueError:
        raise ValueError("Invalid visitor IP") from None


def error_response(
    error: WebError | BrowserError | DiagnosticError | TerminalError | management.ManagementError,
) -> JSONResponse:
    return JSONResponse(
        {"status": "error", "code": error.code, "message": error.message},
        status_code=error.status,
    )


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


async def body(
    request: Request, fields: set[str], *extra_shapes: set[str],
) -> dict[str, object]:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise ValueError("Invalid content type")
    data = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(data) + len(chunk) > 65536:
                    raise WebError("request_too_large", "입력 내용이 너무 큽니다.", 413)
                data.extend(chunk)
    except TimeoutError:
        raise WebError("request_timeout", "입력 전송 시간이 초과되었습니다.", 408) from None
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("Invalid JSON") from None
    if not isinstance(value, dict) or set(value) not in (fields, *extra_shapes):
        raise ValueError("Invalid fields")
    return value


def account(user: User) -> dict[str, object]:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
        "csrf": user.csrf,
    }


def create_app(
    settings: WebSettings,
    *,
    sender: Callable[[str, str], Awaitable[None]] | None = None,
    connector: SiteConnector | None = None,
    clock: Callable[[], float] | None = None,
    terminal_service: TerminalService | None = None,
) -> FastAPI:
    settings.validate()
    store = WebStore(settings.state_dir)
    auth = AuthService(store, settings, sender or ResendMailer(settings), clock or time.time)
    sites = SiteService(store, settings, clock or time.time)
    site_connector = connector or SiteConnector(sites)
    browser = HostedBrowser(sites, site_connector)
    terminals = terminal_service or TerminalService()
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        sweep = asyncio.create_task(browser.sweep())
        try:
            yield
        finally:
            sweep.cancel()
            await asyncio.gather(sweep, return_exceptions=True)
            await terminals.aclose()
            await browser.aclose()

    app = FastAPI(title="SSHIFT", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.auth, app.state.sites, app.state.browser = auth, sites, browser
    app.state.terminals = terminals
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    authority = urlsplit(settings.origin).netloc

    def boundary(request: Request) -> Response | None:
        # Installed apps can start with an external navigation. Only the public
        # entry document may cross that boundary; API requests remain isolated.
        entry_navigation = (
            request.method == "GET"
            and request.url.path == "/"
            and request.headers.getlist("sec-fetch-site") in (["same-site"], ["cross-site"])
            and request.headers.getlist("sec-fetch-mode") == ["navigate"]
            and request.headers.getlist("sec-fetch-dest") == ["document"]
        )
        if (
            request.headers.getlist("host") != [authority]
            or (
                request.headers.getlist("sec-fetch-site") not in ([], ["same-origin"], ["none"])
                and not entry_navigation
            )
            or (request.headers.getlist("origin") not in ([], [settings.origin]))
            or (
                request.method not in {"GET", "HEAD"}
                and request.headers.getlist("origin") != [settings.origin]
            )
        ):
            return error_response(
                WebError("forbidden", "SSHIFT 웹 화면에서 다시 시도하세요.", 403)
            )
        elif settings.proxy_mode != "direct" and (
            request.client is None
            or request.client.host not in {"127.0.0.1", "::1"}
            or request.headers.getlist("x-forwarded-proto") not in (["http"], ["https"])
        ):
            return error_response(
                WebError("forbidden", "HTTPS 웹 주소에서 다시 시도하세요.", 403)
            )
        elif settings.proxy_mode != "direct" and request.headers["x-forwarded-proto"] == "http":
            if request.method in {"GET", "HEAD"}:
                return RedirectResponse(settings.origin + request.url.path, status_code=308)
            else:
                return error_response(
                    WebError("forbidden", "HTTPS 웹 주소에서 다시 시도하세요.", 403)
                )
        return None

    app.add_middleware(ResponseBoundaryMiddleware, boundary=boundary, headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Strict-Transport-Security": "max-age=31536000",
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    })

    async def handled(request: Request, error: Exception) -> JSONResponse:
        if isinstance(
            error, (WebError, BrowserError, DiagnosticError, TerminalError, management.ManagementError)
        ):
            return error_response(error)
        if isinstance(error, sqlite3.Error):
            return error_response(
                WebError(
                    "state_unavailable",
                    "현재 계정 상태를 확인할 수 없습니다. 잠시 후 다시 시도하세요.",
                    503,
                )
            )
        return error_response(WebError("invalid_request", "입력 내용을 다시 확인하세요.", 400))

    for error in (WebError, BrowserError, DiagnosticError, TerminalError, management.ManagementError,
                  ValueError, sqlite3.Error):
        app.add_exception_handler(error, handled)

    def current(request: Request) -> User:
        user = auth.current(request.cookies.get(COOKIE))
        if request.method not in {"GET", "HEAD"}:
            headers = request.headers.getlist("x-sshift-csrf")
            if len(headers) != 1 or not secrets.compare_digest(
                headers[0].encode(), user.csrf.encode()
            ):
                raise WebError("forbidden", "로그인 화면을 새로고침하고 다시 시도하세요.", 403)
        return user

    # Keep an evaluated dependency alias for the nested factory's route annotations.
    user_dependency = Depends(current)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "web.html")

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return health_payload()

    @app.post("/api/service/restart")
    async def restart_service(request: Request, background_tasks: BackgroundTasks,
                              user: User = user_dependency) -> dict[str, object]:
        await body(request, set())
        if user.role != "admin":
            raise WebError("forbidden", "관리자 권한이 필요합니다.", 403)
        try:
            job = service_control.start_restart(settings.state_dir, service_control.workspace_root(),
                                                defer=background_tasks.add_task)
        except RuntimeError as exc:
            raise WebError("service_unavailable", str(exc), 409) from exc
        return {"status": "ok", "accepted": True, "job": job}

    @app.get("/api/service/restarts/{job_id}")
    def restart_job(job_id: str, user: User = user_dependency) -> dict[str, object]:
        if user.role != "admin":
            raise WebError("forbidden", "관리자 권한이 필요합니다.", 403)
        try:
            job = service_control.restart_status(settings.state_dir, job_id)
        except ValueError as exc:
            raise WebError("invalid_request", str(exc), 400) from exc
        except FileNotFoundError as exc:
            raise WebError("not_found", "재시작 작업을 찾을 수 없습니다.", 404) from exc
        return {"status": "ok", **job}

    @app.post("/api/auth/request")
    async def request_code(request: Request) -> dict[str, str]:
        data = await body(request, {"email", "purpose"})
        await auth.request(
            data["email"], data["purpose"], client_ip(request, settings.proxy_mode)
        )
        return {
            "status": "ok",
            "message": "인증 가능한 이메일이면 6자리 코드를 보냈습니다. 5분 안에 입력하세요. 재발송은 60초 후 가능합니다.",
        }

    @app.post("/api/auth/verify")
    async def verify_code(request: Request) -> JSONResponse:
        data = await body(request, {"email", "purpose", "code"})
        token, user = auth.verify(data["email"], data["purpose"], data["code"])
        response = JSONResponse({"status": "ok", "account": account(user)})
        response.set_cookie(
            COOKIE, token, max_age=SESSION_MAX, secure=True, httponly=True, samesite="lax", path="/"
        )
        return response

    @app.get("/api/account")
    def me(user: User = user_dependency) -> dict[str, object]:
        return {"status": "ok", "account": account(user)}

    @app.post("/api/account")
    async def profile(request: Request, user: User = user_dependency) -> dict[str, str]:
        data = await body(request, {"display_name"})
        auth.profile(user, data["display_name"])
        return {"status": "ok"}

    @app.post("/api/auth/logout")
    async def logout(request: Request, user: User = user_dependency) -> JSONResponse:
        data = await body(request, {"all_sessions"})
        if type(data["all_sessions"]) is not bool:
            raise ValueError("Invalid logout scope")
        auth.logout(user, all_sessions=bool(data["all_sessions"]))
        session_scope = None if data["all_sessions"] else user.session
        browser.invalidate(owner=user.id, session=session_scope)
        terminals.invalidate(owner=user.id, login_session=session_scope)
        response = JSONResponse({"status": "ok"})
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @app.get("/api/admin/users")
    def users(user: User = user_dependency) -> dict[str, object]:
        return {"status": "ok", "users": auth.users(user)}

    @app.post("/api/admin/users/{user_id}")
    async def update_user(
        user_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, str]:
        data = await body(request, {"status", "role"})
        auth.update_user(user, user_id, data["status"], data["role"])
        browser.invalidate(owner=user_id)
        terminals.invalidate(owner=user_id)
        return {"status": "ok"}

    @app.get("/api/sites")
    def list_sites(user: User = user_dependency) -> dict[str, object]:
        return {"status": "ok", "sites": sites.list(user)}

    async def save(request: Request, user: User, site_id: str | None = None) -> dict[str, object]:
        base_fields = {
            "name",
            "host",
            "port",
            "username",
            "root",
            "host_key",
            "private_key",
            "passphrase",
        }
        data = await body(request, base_fields, base_fields | {"terminal_enabled"})
        site = await asyncio.to_thread(sites.save, user, data, site_id)
        if site_id is not None:
            browser.invalidate(owner=user.id, site=site_id)
            terminals.invalidate(owner=user.id, site_id=site_id)
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", "site": site.public()}

    @app.post("/api/sites")
    async def new_site(request: Request, user: User = user_dependency) -> dict[str, object]:
        return await save(request, user)

    @app.post("/api/sites/{site_id}")
    async def edit_site(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, object]:
        return await save(request, user, site_id)

    @app.post("/api/sites/{site_id}/archive")
    async def archive_site(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, str]:
        await body(request, set())
        sites.retire(user, site_id)
        browser.invalidate(owner=user.id, site=site_id)
        terminals.invalidate(owner=user.id, site_id=site_id)
        return {"status": "ok"}

    @app.post("/api/sites/{site_id}/diagnose")
    async def diagnose(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, str]:
        await body(request, set())
        root = await browser.diagnose(user, site_id)
        auth.current(request.cookies.get(COOKIE))
        return {
            "status": "ok",
            "root": root,
            "message": "SSH 인증과 원격 폴더 접근을 확인했습니다.",
        }

    @app.post("/api/sites/{site_id}/open")
    async def open_site(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, object]:
        await body(request, set())
        listing = await browser.open(user, site_id)
        try:
            auth.current(request.cookies.get(COOKIE))
        except WebError:
            browser.discard(listing["context"])
            raise
        return {"status": "ok", **listing}

    @app.post("/api/files/list")
    async def listing(request: Request, user: User = user_dependency) -> dict[str, object]:
        data = await body(
            request, {"context", "path"}, {"context", "path", "cursor"},
            {"context", "path", "directories"}, {"context", "path", "cursor", "directories"},
        )
        result = await browser.list(user, BrowseRequest.parse(data))
        try:
            auth.current(request.cookies.get(COOKIE))
        except WebError:
            browser.invalidate(owner=user.id, session=user.session)
            raise
        return {"status": "ok", **result}

    @app.post("/api/files/storage")
    async def storage(request: Request, user: User = user_dependency) -> dict[str, object]:
        data = await body(request, {"context"})
        result = await browser.storage(user, parse_context(data["context"]))
        try:
            auth.current(request.cookies.get(COOKIE))
        except WebError:
            browser.invalidate(owner=user.id, session=user.session)
            raise
        return {"status": "ok", **result}

    @app.post("/api/host/metrics")
    async def host_metrics(request: Request, user: User = user_dependency) -> dict[str, object]:
        data = await body(request, {"context"})
        result = await browser.metrics(user, parse_context(data["context"]))
        try:
            auth.current(request.cookies.get(COOKIE))
        except WebError:
            browser.invalidate(owner=user.id, session=user.session)
            raise
        return {"status": "ok", **result}

    @app.post("/api/files/activity")
    async def activity(request: Request, user: User = user_dependency) -> dict[str, str]:
        data = await body(request, {"context"})
        browser.activity(user, parse_context(data["context"]))
        return {"status": "ok"}

    @app.post("/api/files/close")
    async def close(request: Request, user: User = user_dependency) -> dict[str, str]:
        data = await body(request, {"context"})
        ctx_id = parse_context(data["context"])
        terminals.invalidate(
            owner=user.id,
            login_session=user.session,
            context=ctx_id,
            ws_code=4410,
            code="session_closed",
        )
        browser.close(user, ctx_id)
        return {"status": "ok"}

    @app.post("/api/sites/{site_id}/terminal/open")
    async def open_terminal(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, object]:
        data = await body(
            request, {"context", "cols", "rows"}, {"context", "path", "cols", "rows"}
        )
        parsed = TerminalOpenRequest.parse(data, allow_flag=False)
        binding = browser.binding(user, parsed.context)
        if binding.site != site_id:
            raise BrowserError("context_expired")
        site = sites.get(user, site_id)
        if site.revision != binding.revision:
            raise BrowserError("context_expired")
        if not site.terminal_enabled:
            raise TerminalError("terminal_disabled")
        initial_dir = resolve_initial_dir(site.root, parsed.path)

        async def start_hosted(cols: int, rows: int) -> PtyHandle:
            return await site_connector.connect_terminal(site, initial_dir, cols, rows)

        result = terminals.open(
            owner=user.id,
            login_session=user.session,
            site_id=site.id,
            context=parsed.context,
            starter=start_hosted,
            cols=parsed.cols,
            rows=parsed.rows,
        )
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", **result}

    @app.post("/api/sites/{site_id}/terminal/close")
    async def close_terminal(
        site_id: str, request: Request, user: User = user_dependency
    ) -> dict[str, str]:
        data = await body(request, {"session_id"})
        session_id = parse_session_id(data["session_id"])
        terminals.close(session_id, owner=user.id, login_session=user.session, site_id=site_id)
        return {"status": "ok"}

    def ws_boundary(websocket: WebSocket) -> bool:
        if (
            websocket.headers.getlist("host") != [authority]
            or websocket.headers.getlist("sec-fetch-site") not in ([], ["same-origin"], ["none"])
            or websocket.headers.getlist("origin") != [settings.origin]
        ):
            return False
        if settings.proxy_mode != "direct" and (
            websocket.client is None
            or websocket.client.host not in {"127.0.0.1", "::1"}
            or websocket.headers.getlist("x-forwarded-proto") != ["https"]
        ):
            return False
        return True

    @app.websocket("/api/sites/{site_id}/terminal/ws/{session_id}")
    async def hosted_terminal_ws(websocket: WebSocket, site_id: str, session_id: str) -> None:
        if not ws_boundary(websocket):
            await websocket.close(code=4403)
            return
        try:
            valid_id = parse_session_id(session_id)
            user = auth.current(websocket.cookies.get(COOKIE))
            site = sites.get(user, site_id)
        except (ValueError, WebError):
            await websocket.close(code=4401)
            return
        if not site.terminal_enabled:
            await websocket.close(code=4403)
            return
        expected_revision = site.revision
        cookie_token = websocket.cookies.get(COOKIE)

        def revalidate() -> bool:
            try:
                current_user = auth.current(cookie_token)
                current_site = sites.get(current_user, site_id)
            except WebError:
                return False
            return (
                current_user.id == user.id
                and current_user.session == user.session
                and current_site.revision == expected_revision
                and current_site.terminal_enabled
            )

        await terminals.run_websocket(
            websocket,
            valid_id,
            owner=user.id,
            login_session=user.session,
            site_id=site.id,
            revalidate=revalidate,
        )

    @app.post("/api/files/download")
    async def download(request: Request, user: User = user_dependency) -> Response:
        data = await body(request, {"context", "path"})
        operation = OperationRequest.parse("download", data)
        lease = await browser.download(user, operation)
        return DownloadResponse(lease, operation.path.rsplit("/", 1)[-1])

    @app.post("/api/files/download-folder")
    async def download_folder(request: Request, user: User = user_dependency) -> Response:
        data = await body(request, {"context", "path"})
        operation = OperationRequest.parse("download-folder", data)
        lease = await browser.download_folder(user, operation)
        name = operation.path.rsplit("/", 1)[-1] if operation.path else "folder"
        return DownloadResponse(lease, name + ".zip")

    @app.post("/api/files/text/read")
    async def read_text_file(request: Request, user: User = user_dependency) -> dict[str, object]:
        operation = text_editor.read_request(await body(request, {"context", "path"}))
        result = await browser.read_text(user, operation)
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", **result}

    @app.post("/api/files/text/save")
    async def save_text_file(request: Request, user: User = user_dependency) -> dict[str, object]:
        operation = text_editor.SaveRequest.parse(management.upload_metadata(request))
        result = await browser.save_text(user, operation, text_editor.input_chunks(request))
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", **result}

    @app.post("/api/files/permissions")
    async def folder_permissions(request: Request, user: User = user_dependency) -> dict[str, object]:
        data = await body(request, {"context", "path", "enabled", "confirmation"})
        result = await browser.set_permissions(user, PermissionRequest.parse(data))
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", **result}

    @app.post("/api/files/mkdir")
    @app.post("/api/files/delete")
    @app.post("/api/files/move")
    @app.post("/api/files/rename")
    @app.post("/api/files/upload")
    async def manage_files(request: Request, user: User = user_dependency) -> dict[str, object]:
        operation_name = request.url.path.rsplit("/", 1)[-1]
        management.require_operation_enabled(operation_name)
        if operation_name == "upload":
            data = management.upload_metadata(request)
            chunks = management.upload_chunks(request)
        else:
            shapes = {
                "mkdir": {"context", "path", "name"},
                "delete": {"context", "path", "recursive", "confirmed"},
                "move": {"context", "path", "destination"},
                "rename": {"context", "path", "name"},
            }
            data = await body(request, shapes[operation_name])
            chunks = None
        operation = OperationRequest.parse(operation_name, data)
        result = await browser.operate(user, operation, chunks)
        auth.current(request.cookies.get(COOKIE))
        return {"status": "ok", **result}

    return app


def hosted_app() -> FastAPI:
    return create_app(WebSettings.from_environment())
