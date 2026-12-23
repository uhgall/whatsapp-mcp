"""Localhost page for downloaded WhatsApp media and their digests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from whatsapp_mcp.audit_ui import (
    VIEWER_API_HEADERS,
    VIEWER_HTML_HEADERS,
    ViewerAuthGuard,
)
from whatsapp_mcp.db import MESSAGE_TYPES, WhatsAppRepository
from whatsapp_mcp.digest import MediaDigester
from whatsapp_mcp.digest_extract import classify_attachment
from whatsapp_mcp.limits import DIGEST_BACKFILL_PER_TYPE
from whatsapp_mcp.ui_assets import load_page

MEDIA_PAGE_LIMIT = 24
MEDIA_PAGE_MAX = 60
MEDIA_TYPE_TABS = ("image", "video", "audio", "document", "gif", "sticker")
_TYPE_CODE = {name: code for code, name in MESSAGE_TYPES.items() if name in MEDIA_TYPE_TABS}


def render_media_html(*, request: Request | None = None, show_logout: bool = False) -> str:
    return load_page("media.html", request=request, show_logout=show_logout)


def list_media_with_digests(
    repo: WhatsAppRepository,
    digester: MediaDigester,
    *,
    limit: int = MEDIA_PAGE_LIMIT,
    offset: int = 0,
    message_type: str | None = None,
) -> dict[str, Any]:
    """Newest downloaded attachments, each with its short and long digest when one exists."""
    limit = max(1, min(int(limit), MEDIA_PAGE_MAX))
    offset = max(0, int(offset))
    type_name = (message_type or "").strip().lower() or None
    codes = (_TYPE_CODE[type_name],) if type_name in _TYPE_CODE else None
    ids = repo.list_local_media_message_ids(message_type_codes=codes, offset=offset, limit=limit + 1)
    page_ids = ids[:limit]
    has_more = len(ids) > limit
    records = digester.store.get_many_by_message_ids(page_ids, model=digester.config.model)
    previous = digester.store.previous_versions(page_ids)
    retry_later = digester.store.active_skips(page_ids, model=digester.config.model)
    items: list[dict[str, Any]] = []
    spent = 0.0
    digested = 0
    seen = set()
    for message_id in page_ids:
        try:
            attachment = repo.get_media(
                message_id=message_id,
                thumbnail=False,
                allow_thumbnail_fallback=False,
                read_data=False,
            )
        except Exception:
            continue
        if attachment.status != "ok":
            continue
        rec = records.get(message_id)
        digest = None
        digest_status = None
        if rec is not None:
            digest = {
                "short": rec.get("short"),
                "long": rec.get("long"),
                "model": rec.get("resolved_model") or rec.get("model"),
                "configured_model": rec.get("model"),
                "prompt": rec.get("system_prompt"),
                "prompt_kind": rec.get("prompt_kind"),
                "upload_mime": rec.get("upload_mime") or (
                    "audio/flac" if rec.get("audio_path") == "wav_to_flac" else None
                ),
                "upload_bytes": rec.get("upload_bytes"),
                "languages": rec.get("languages"),
                "prompt_version": rec.get("prompt_version"),
                "language": rec.get("language"),
                "cost_usd": rec.get("cost_usd"),
                "tokens_in": rec.get("tokens_in"),
                "tokens_out": rec.get("tokens_out"),
            }
            key = (rec["content_hash"], rec["language"], rec["input_kind"])
            if key not in seen and rec.get("cost_usd"):
                seen.add(key)
                spent += float(rec["cost_usd"])
            digested += 1
        elif (attachment.size_bytes or 0) > digester.config.max_bytes:
            digest_status = "too_large"
        elif classify_attachment(
            mime=attachment.mime_type, filename=attachment.filename, message_type=attachment.message_type
        ) == "other":
            digest_status = "unsupported"
        elif message_id in retry_later:
            digest_status = "upload_too_large" if retry_later[message_id] == "upload_too_large" else "retry_later"
        items.append(
            {
                "message_id": message_id,
                "chat_name": attachment.chat_name,
                "sender_name": attachment.sender_name,
                "message_type": attachment.message_type,
                "timestamp": attachment.timestamp,
                "caption": attachment.caption,
                "filename": attachment.filename,
                "mime_type": attachment.mime_type,
                "size_bytes": attachment.size_bytes,
                "preview_url": f"/api/browse/media/{message_id}",
                "download_url": f"/api/browse/media/{message_id}?download=1",
                "digest": digest,
                "digest_status": digest_status,
                "previous_digests": previous.get(message_id, []),
                "zip_members": (rec.get("zip_members") or []) if rec else [],
            }
        )
    payload: dict[str, Any] = {
        "items": items,
        "digest_max_bytes": digester.config.max_bytes,
        "background_enabled": digester.worker.background_enabled(),
        "configured": digester.client.configured,
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "message_type": type_name,
    }
    if type_name:
        payload["cost"] = {
            "files": len(items),
            "digested": digested,
            "spent_usd": round(spent, 4),
        }
    return payload


def media_routes(
    repo: WhatsAppRepository,
    digester: MediaDigester,
    *,
    guard: ViewerAuthGuard,
) -> list[tuple[str, list[str], Callable[[Request], Awaitable[Response]]]]:
    def _unauthorized(*, is_html: bool) -> Response:
        if is_html:
            return HTMLResponse("Not Found", status_code=404, headers=VIEWER_HTML_HEADERS)
        return JSONResponse({"error": "Not Found"}, status_code=404, headers=VIEWER_API_HEADERS)

    async def media_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=True)
        return HTMLResponse(render_media_html(request=request, show_logout=is_remote), headers=VIEWER_HTML_HEADERS)

    async def api_media(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        message_type = (request.query_params.get("type") or "").strip().lower()
        if message_type and message_type not in _TYPE_CODE:
            return JSONResponse({"error": "Unknown media type"}, status_code=400, headers=VIEWER_API_HEADERS)
        default_limit = DIGEST_BACKFILL_PER_TYPE if message_type else MEDIA_PAGE_LIMIT
        try:
            limit = int(request.query_params.get("limit") or default_limit)
        except ValueError:
            limit = default_limit
        try:
            offset = int(request.query_params.get("offset") or 0)
        except ValueError:
            offset = 0
        data = await anyio.to_thread.run_sync(
            lambda: list_media_with_digests(
                repo, digester, limit=limit, offset=offset, message_type=message_type or None
            )
        )
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def errors_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=True)
        return HTMLResponse(
            load_page("errors.html", request=request, show_logout=is_remote), headers=VIEWER_HTML_HEADERS
        )

    async def api_errors(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        which = (request.query_params.get("handled") or "open").strip().lower()
        handled: bool | None
        if which == "handled":
            handled = True
        elif which == "all":
            handled = None
        else:
            handled = False
        return JSONResponse(
            {"items": digester.store.list_errors(handled=handled)}, headers=VIEWER_API_HEADERS
        )

    async def api_errors_handled(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse(
                {"error": "Missing browser request header"}, status_code=403, headers=VIEWER_API_HEADERS
            )
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400, headers=VIEWER_API_HEADERS)
        try:
            error_id = int(body.get("id"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid id"}, status_code=400, headers=VIEWER_API_HEADERS)
        handled = bool(body.get("handled"))
        if not digester.store.set_handled(error_id, handled):
            return JSONResponse({"error": "Not found"}, status_code=404, headers=VIEWER_API_HEADERS)
        return JSONResponse({"id": error_id, "handled": handled}, headers=VIEWER_API_HEADERS)

    return [
        ("/media", ["GET"], media_page),
        ("/api/media", ["GET"], api_media),
        ("/errors", ["GET"], errors_page),
        ("/api/errors", ["GET"], api_errors),
        ("/api/errors/handled", ["POST"], api_errors_handled),
    ]


def register_media_routes(
    mcp: MCPServer,
    repo: WhatsAppRepository,
    digester: MediaDigester,
    *,
    guard: ViewerAuthGuard,
) -> None:
    """Mount the media page, the error log, and their APIs on the MCP server's HTTP app."""
    for path, methods, handler in media_routes(repo, digester, guard=guard):
        mcp.custom_route(path, methods=methods)(handler)
