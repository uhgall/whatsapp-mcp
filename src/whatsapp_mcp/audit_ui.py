"""HTML activity log viewer and JSON API routes for whatsapp-mcp."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from whatsapp_mcp.db import INLINE_IMAGE_MIME_TYPES
from whatsapp_mcp.media_urls import attachment_content_hash, attachment_response, safe_media_filename
from whatsapp_mcp.ui_assets import load_page

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from whatsapp_mcp.audit import AuditLogger
    from whatsapp_mcp.db import WhatsAppRepository

VIEWER_COOKIE_NAME = "wa_mcp_viewer"
VIEWER_SESSION_TTL = 12 * 3600  # 12 hours
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 300

VIEWER_HTML_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self'; "
        "frame-src 'self'; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
}

VIEWER_API_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

VIEWER_PUBLIC_PREFIXES = (
    "/api/ready",
    "/logs",
    "/api/logs",
    "/browse",
    "/api/browse",
    "/media",
    "/api/media",
    "/errors",
    "/api/errors",
)


def is_viewer_path(path: str) -> bool:
    return (
        path == "/api/ready"
        or path == "/logs"
        or path.startswith("/logs/")
        or path == "/api/logs"
        or path.startswith("/api/logs/")
        or path == "/browse"
        or path.startswith("/browse/")
        or path == "/api/browse"
        or path.startswith("/api/browse/")
        or path == "/media"
        or path == "/api/media"
        or path.startswith("/api/media/")
        or path == "/errors"
        or path == "/api/errors"
        or path.startswith("/api/errors/")
    )


def is_human_ui_path(path: str) -> bool:
    """Home / Browse / Media / Logs / Errors / static UI assets — localhost only; not published on the tunnel."""
    if path == "/" or path == "":
        return True
    if path.startswith("/static/"):
        return True
    return is_viewer_path(path)


def _host_only(host_header: str) -> str:
    host_header = host_header.strip().lower()
    if not host_header:
        return ""
    if host_header.startswith("["):
        return host_header.split("]", 1)[0] + "]"
    return host_header.split(":", 1)[0]


def _is_direct_localhost(request: Request) -> bool:
    """Return True only when the request comes directly from loopback without a reverse proxy."""
    # Any reverse-proxy forwarding header means traffic came via Cloudflare / ngrok / proxy.
    for hdr in ("x-forwarded-for", "forwarded", "cf-connecting-ip", "x-real-ip"):
        if request.headers.get(hdr):
            return False

    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1"}:
        return False

    return _host_only(request.headers.get("host") or "") in {"127.0.0.1", "localhost", "[::1]"}


def is_direct_localhost_scope(scope: dict[str, Any]) -> bool:
    """ASGI equivalent of ``_is_direct_localhost`` for middleware."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    for hdr in ("x-forwarded-for", "forwarded", "cf-connecting-ip", "x-real-ip"):
        if headers.get(hdr):
            return False
    client = scope.get("client")
    client_host = client[0] if client else ""
    if client_host not in {"127.0.0.1", "::1"}:
        return False
    return _host_only(headers.get("host") or "") in {"127.0.0.1", "localhost", "[::1]"}


class ViewerAuthGuard:
    """Human UIs are localhost-only. Remote tunnel traffic never gets / · /browse · /logs."""

    def __init__(
        self,
        *,
        secret_verifier: Callable[[str], bool] | None = None,
        allow_remote: bool = False,
    ) -> None:
        self._verify_secret = secret_verifier
        # Human dashboards stay on the Mac; the public tunnel only publishes MCP/OAuth/media.
        self._allow_remote = False
        self._signing_key = secrets.token_bytes(32)
        self._failed_attempts: list[float] = []

    def add_secret_verifier(self, verifier: Callable[[str], bool]) -> None:
        """Register an additional secret verifier (kept for passphrase checks / future use)."""
        prev = self._verify_secret
        if prev is None:
            self._verify_secret = verifier
        else:
            self._verify_secret = lambda s: prev(s) or verifier(s)

    @property
    def can_login_remotely(self) -> bool:
        return False

    def _sign_session(self, expires_at: int) -> str:
        payload = f"viewer:{expires_at}"
        sig = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{expires_at}.{sig}"

    def _verify_session_cookie(self, raw_cookie: str | None) -> bool:
        if not raw_cookie or "." not in raw_cookie:
            return False
        exp_str, sig = raw_cookie.split(".", 1)
        if not exp_str.isdigit():
            return False
        exp = int(exp_str)
        if exp <= int(time.time()):
            return False
        expected = self._sign_session(exp).split(".", 1)[1]
        return hmac.compare_digest(sig, expected)

    def _verify_bearer(self, request: Request) -> bool:
        if self._verify_secret is None:
            return False
        auth = request.headers.get("authorization", "")
        token: str | None = None
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        elif request.headers.get("x-api-key"):
            token = request.headers["x-api-key"].strip()
        return bool(token and self._verify_secret(token))

    def is_authorized(self, request: Request) -> tuple[bool, bool]:
        """Return (authorized, is_remote_session). Remote is never authorized for human UIs."""
        if _is_direct_localhost(request):
            return True, False
        return False, True

    def is_locked_out(self) -> bool:
        now = time.time()
        self._failed_attempts = [t for t in self._failed_attempts if now - t < LOGIN_LOCKOUT_SECONDS]
        return len(self._failed_attempts) >= MAX_LOGIN_ATTEMPTS

    def record_failure(self) -> None:
        self._failed_attempts.append(time.time())

    def check_password(self, password: str) -> bool:
        return bool(self._verify_secret and self._verify_secret(password))

    def issue_cookie(self, response: Response, request: Request) -> None:
        exp = int(time.time()) + VIEWER_SESSION_TTL
        is_https = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        response.set_cookie(
            VIEWER_COOKIE_NAME,
            self._sign_session(exp),
            max_age=VIEWER_SESSION_TTL,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )


def _render_login_html(*, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    err_html = f'<div class="error">{html.escape(error)}</div>' if error else ""
    return HTMLResponse(load_page("login.html", error=err_html), status_code=status_code, headers=VIEWER_HTML_HEADERS)


def render_dashboard_html(*, request: Request | None = None, show_logout: bool = False) -> str:
    """Render the Activity Log viewer page."""
    return load_page("logs.html", request=request, show_logout=show_logout)


def _parse_float_param(request: Request, name: str) -> float | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_int_param(request: Request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _build_viewer_handlers(
    audit_logger: AuditLogger,
    *,
    repo: WhatsAppRepository | None = None,
    guard: ViewerAuthGuard,
) -> dict[str, Any]:
    """Create Starlette route handler callables for the HTML viewer and JSON API."""

    def _unauthorized(request: Request, *, is_html: bool) -> Response:
        # Human UIs are not published on the public tunnel — only localhost.
        if is_html:
            return HTMLResponse("Not Found", status_code=404, headers=VIEWER_HTML_HEADERS)
        return JSONResponse({"error": "Not Found"}, status_code=404, headers=VIEWER_API_HEADERS)

    async def logs_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=True)
        return HTMLResponse(
            render_dashboard_html(request=request, show_logout=is_remote),
            headers=VIEWER_HTML_HEADERS,
        )

    async def logs_login(request: Request) -> Response:
        # Login is unused for remote (UIs are localhost-only); keep local convenience redirect.
        if _is_direct_localhost(request):
            return RedirectResponse("/logs", status_code=302, headers=VIEWER_API_HEADERS)
        return _unauthorized(request, is_html=True)

    async def logs_logout(_request: Request) -> Response:
        resp = RedirectResponse("/logs/login", status_code=302, headers=VIEWER_API_HEADERS)
        resp.delete_cookie(VIEWER_COOKIE_NAME, path="/")
        return resp

    async def api_logs(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        media_only = request.query_params.get("media_only", "").lower() in {"1", "true", "yes"}
        data = audit_logger.list_events(
            agent_id=request.query_params.get("agent_id") or None,
            action=request.query_params.get("action") or None,
            status=request.query_params.get("status") or None,
            query=request.query_params.get("q") or None,
            hours=_parse_float_param(request, "hours"),
            media_only=media_only,
            summaries_only=request.query_params.get("summaries_only") == "1",
            event_id=_parse_int_param(request, "event_id", 0) if "event_id" in request.query_params else None,
            limit=_parse_int_param(request, "limit", 50),
            offset=_parse_int_param(request, "offset", 0),
        )
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def api_media_gallery(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        data = audit_logger.list_media_gallery(
            hours=_parse_float_param(request, "hours"),
            query=request.query_params.get("q") or None,
            media_type=request.query_params.get("type") or None,
            limit=_parse_int_param(request, "limit", 24),
            offset=_parse_int_param(request, "offset", 0),
        )
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def api_media_revoked(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        return JSONResponse({"items": audit_logger.list_revoked_media()}, headers=VIEWER_API_HEADERS)

    def _hashes_from_repo_for_message(mid: int) -> list[str]:
        if repo is None:
            return []
        found: list[str] = []
        for want_thumb in (False, True):
            try:
                att = repo.get_media(
                    message_id=mid,
                    thumbnail=want_thumb,
                    allow_thumbnail_fallback=False,
                    read_data=False,
                )
            except Exception:
                continue
            h = attachment_content_hash(att) if att.status == "ok" else None
            if h and h not in found:
                found.append(h)
        return found

    async def api_media_delete(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse(
                {"error": "Missing X-Requested-With header"},
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )
        mid: int | None = None
        chash: str | None = None
        label: str | None = None

        raw_id = request.path_params.get("message_id")
        if raw_id is not None and raw_id != "":
            try:
                mid = int(raw_id)
            except ValueError:
                return JSONResponse({"error": "Invalid message_id"}, status_code=400, headers=VIEWER_API_HEADERS)

        try:
            body = await request.json()
            if isinstance(body, dict):
                if body.get("content_hash"):
                    chash = str(body["content_hash"]).strip().lower()
                if mid is None and body.get("message_id") is not None:
                    mid = int(body["message_id"])
                if body.get("label"):
                    label = str(body["label"])[:160]
        except Exception:
            pass

        if mid is None and not chash:
            return JSONResponse(
                {"error": "Must provide content_hash or message_id"},
                status_code=400,
                headers=VIEWER_API_HEADERS,
            )

        # Also hash the local file (full + thumb) on the fly so legacy pre-hash entries
        # are revoked by SHA-256 across EVERY chat where this exact media appears.
        extra_hashes = _hashes_from_repo_for_message(mid) if mid is not None else []
        result = audit_logger.delete_and_revoke_media(
            content_hash=chash,
            message_id=mid,
            extra_hashes=extra_hashes,
            label=label,
        )
        return JSONResponse(result, headers=VIEWER_API_HEADERS)

    async def api_media_unrevoke(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse(
                {"error": "Missing X-Requested-With header"},
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )
        mid: int | None = None
        chash: str | None = None
        raw_id = request.path_params.get("message_id")
        if raw_id is not None and raw_id != "":
            try:
                mid = int(raw_id)
            except ValueError:
                return JSONResponse({"error": "Invalid message_id"}, status_code=400, headers=VIEWER_API_HEADERS)
        try:
            body = await request.json()
            if isinstance(body, dict):
                if body.get("content_hash"):
                    chash = str(body["content_hash"]).strip().lower()
                if mid is None and body.get("message_id") is not None:
                    mid = int(body["message_id"])
        except Exception:
            pass
        if mid is None and not chash:
            return JSONResponse(
                {"error": "Must provide content_hash or message_id"},
                status_code=400,
                headers=VIEWER_API_HEADERS,
            )
        unrevoked = audit_logger.unrevoke_media(content_hash=chash, message_id=mid)
        return JSONResponse(
            {"content_hash": chash, "message_id": mid, "unrevoked": unrevoked},
            headers=VIEWER_API_HEADERS,
        )

    async def api_stats(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        data = audit_logger.get_stats(hours=_parse_float_param(request, "hours"))
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def api_export(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        events = audit_logger.export_events(hours=_parse_float_param(request, "hours"))
        body = json.dumps(events, indent=2, ensure_ascii=False)
        return Response(
            content=body.encode("utf-8"),
            media_type="application/json",
            headers={
                **VIEWER_API_HEADERS,
                "Content-Disposition": 'attachment; filename="whatsapp-mcp-audit-log.json"',
            },
        )

    async def api_clear(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        # Lightweight CSRF guard for state-changing POST
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse(
                {"error": "Missing X-Requested-With header"},
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )
        deleted = audit_logger.clear()
        return JSONResponse({"deleted": deleted}, headers=VIEWER_API_HEADERS)

    async def api_media_preview(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        if repo is None:
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        raw_id = request.path_params.get("message_id", "")
        try:
            mid = int(raw_id)
        except ValueError:
            return Response(status_code=400, headers=VIEWER_API_HEADERS)
        want_thumb = request.query_params.get("thumbnail", "").lower() in {"1", "true", "yes"}
        want_download = request.query_params.get("download", "").lower() in {"1", "true", "yes"}
        try:
            att = repo.get_media(
                message_id=mid,
                thumbnail=want_thumb,
                allow_thumbnail_fallback=True,
                read_data=False,
            )
        except Exception:
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        if att.status != "ok":
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        mime = att.mime_type or "application/octet-stream"
        if not want_download and mime not in INLINE_IMAGE_MIME_TYPES:
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        fname = safe_media_filename(
            att.filename,
            message_id=mid,
            mime_type=mime,
            thumbnail=att.is_thumbnail,
        )
        return attachment_response(
            att,
            filename=fname,
            disposition="attachment" if want_download else "inline",
            headers={**VIEWER_API_HEADERS, "Content-Security-Policy": "default-src 'none'"},
        )

    return {
        "logs_page": logs_page,
        "logs_login": logs_login,
        "logs_logout": logs_logout,
        "api_logs": api_logs,
        "api_stats": api_stats,
        "api_media_gallery": api_media_gallery,
        "api_media_revoked": api_media_revoked,
        "api_media_delete": api_media_delete,
        "api_media_unrevoke": api_media_unrevoke,
        "api_export": api_export,
        "api_clear": api_clear,
        "api_media_preview": api_media_preview,
    }


def register_audit_routes(
    mcp: MCPServer,
    audit_logger: AuditLogger,
    *,
    repo: WhatsAppRepository | None = None,
    secret_verifier: Callable[[str], bool] | None = None,
) -> ViewerAuthGuard:
    """Mount the HTML viewer and JSON API routes onto an MCPServer instance."""
    guard = ViewerAuthGuard(secret_verifier=secret_verifier)
    h = _build_viewer_handlers(audit_logger, repo=repo, guard=guard)

    mcp.custom_route("/logs", methods=["GET"])(h["logs_page"])
    mcp.custom_route("/logs/login", methods=["GET", "POST"])(h["logs_login"])
    mcp.custom_route("/logs/logout", methods=["POST"])(h["logs_logout"])
    mcp.custom_route("/api/logs", methods=["GET"])(h["api_logs"])
    mcp.custom_route("/api/logs/stats", methods=["GET"])(h["api_stats"])
    mcp.custom_route("/api/logs/media-gallery", methods=["GET"])(h["api_media_gallery"])
    mcp.custom_route("/api/logs/media/revoked", methods=["GET"])(h["api_media_revoked"])
    mcp.custom_route("/api/logs/media/delete", methods=["POST"])(h["api_media_delete"])
    mcp.custom_route("/api/logs/media/unrevoke", methods=["POST"])(h["api_media_unrevoke"])
    mcp.custom_route("/api/logs/media/{message_id}/delete", methods=["POST"])(h["api_media_delete"])
    mcp.custom_route("/api/logs/media/{message_id}/unrevoke", methods=["POST"])(h["api_media_unrevoke"])
    mcp.custom_route("/api/logs/export", methods=["GET"])(h["api_export"])
    mcp.custom_route("/api/logs/clear", methods=["POST"])(h["api_clear"])
    mcp.custom_route("/api/logs/media/{message_id}", methods=["GET"])(h["api_media_preview"])
    return guard


def build_standalone_viewer_app(
    audit_logger: AuditLogger,
    *,
    repo: WhatsAppRepository | None = None,
    mcp: MCPServer | None = None,
) -> Starlette:
    """Build a standalone localhost-only Starlette app for viewing logs without running the MCP endpoint.

    When ``mcp`` and ``repo`` are given, /browse is mounted too and runs tools through ``mcp``.
    """
    from whatsapp_mcp.home_ui import home_page
    from whatsapp_mcp.ui_assets import static_asset

    guard = ViewerAuthGuard(secret_verifier=None, allow_remote=False)
    h = _build_viewer_handlers(audit_logger, repo=repo, guard=guard)

    routes = [
        Route("/", home_page, methods=["GET"]),
        Route("/static/{name}", static_asset, methods=["GET"]),
        Route("/logs", h["logs_page"], methods=["GET"]),
        Route("/api/logs", h["api_logs"], methods=["GET"]),
        Route("/api/logs/stats", h["api_stats"], methods=["GET"]),
        Route("/api/logs/media-gallery", h["api_media_gallery"], methods=["GET"]),
        Route("/api/logs/media/revoked", h["api_media_revoked"], methods=["GET"]),
        Route("/api/logs/media/delete", h["api_media_delete"], methods=["POST"]),
        Route("/api/logs/media/unrevoke", h["api_media_unrevoke"], methods=["POST"]),
        Route("/api/logs/media/{message_id}/delete", h["api_media_delete"], methods=["POST"]),
        Route("/api/logs/media/{message_id}/unrevoke", h["api_media_unrevoke"], methods=["POST"]),
        Route("/api/logs/export", h["api_export"], methods=["GET"]),
        Route("/api/logs/clear", h["api_clear"], methods=["POST"]),
        Route("/api/logs/media/{message_id}", h["api_media_preview"], methods=["GET"]),
    ]

    if repo is not None and mcp is not None:
        from whatsapp_mcp.browse_ui import browse_routes, mcp_tool_runner

        for path, methods, handler in browse_routes(mcp_tool_runner(mcp), repo, guard=guard):
            routes.append(Route(path, handler, methods=methods))
        digester = getattr(mcp, "media_digester", None)
        if digester is not None:
            from whatsapp_mcp.media_ui import media_routes

            for path, methods, handler in media_routes(repo, digester, guard=guard):
                routes.append(Route(path, handler, methods=methods))

    return Starlette(routes=routes)
