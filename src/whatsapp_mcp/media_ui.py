"""Localhost page for downloaded WhatsApp media and their digests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from whatsapp_mcp.audit_ui import LOGOUT_FORM, VIEWER_API_HEADERS, VIEWER_HTML_HEADERS, ViewerAuthGuard
from whatsapp_mcp.db import MESSAGE_TYPES, WhatsAppRepository
from whatsapp_mcp.digest import DIGEST_PROMPT_VERSION, MediaDigester, build_system_prompt, digest_text
from whatsapp_mcp.limits import (
    DIGEST_BACKFILL_PER_TYPE,
    DIGEST_CHAT_LANGUAGE_DEFAULT,
    DIGEST_SHORT_WORDS_DEFAULT,
)
from whatsapp_mcp.ui_assets import load_page

MEDIA_PAGE_LIMIT = 24
MEDIA_PAGE_MAX = 60
MEDIA_TYPE_TABS = ("image", "video", "audio", "document", "gif", "sticker")
_TYPE_CODE = {name: code for code, name in MESSAGE_TYPES.items() if name in MEDIA_TYPE_TABS}
_PROMPT_KIND = {
    "image": "image",
    "video": "video",
    "audio": "audio",
    "document": "document",
    "gif": "video",
    "sticker": "sticker",
}
_PROMPT_NOTE = {
    "video": "A clip the model rejects as too short is sent again as a single frame, using the image prompt.",
    "gif": "WhatsApp GIFs are mp4 and use the video prompt. A GIF of one second or less is sent as one frame with the image prompt.",
    "sticker": "Short is the meaning of the sticker. Long is similar but more detailed.",
        "document": (
            "PDF files use the same rules, with the text described as OCR. "
            "A zip with 20 files or fewer is opened and each file is digested as its own attachment, flagged from_zip. "
            "A zip with more than 20 files is digested from the file list only."
        ),
}
_LANGUAGE_NOTE = (
    "Each media type has its own prompt. "
    "The digest is written in the chat's main language. "
    "That language is detected from recent messages, main language first. "
    "If the chat has no usable text, the language is English. "
    "Long keeps the original text and adds a translation into the chat language when they differ. "
    "Short and long are stored for full-text search, so they include words someone might reasonably search for."
)


def render_media_html(*, show_logout: bool = False) -> str:
    return load_page("media.html", logout=LOGOUT_FORM if show_logout else "")


def _digest_part(part: Any) -> str | None:
    text = digest_text(part)
    return text or None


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
    # Pull a window past the page so offset works without scanning the whole library.
    ids = repo.list_local_media_message_ids(message_type_codes=codes, limit=offset + limit + 1)
    page_ids = ids[offset : offset + limit]
    has_more = len(ids) > offset + limit
    records = digester.store.get_many_by_message_ids(page_ids)
    items: list[dict[str, Any]] = []
    spent = 0.0
    digested = 0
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
        if rec is not None:
            digest = {
                "short": _digest_part(rec.get("short")),
                "long": _digest_part(rec.get("long")),
                "model": rec.get("model"),
                "prompt_version": rec.get("prompt_version"),
                "language": rec.get("language"),
                "cost_usd": rec.get("cost_usd"),
                "tokens_in": rec.get("tokens_in"),
                "tokens_out": rec.get("tokens_out"),
            }
            if rec.get("cost_usd"):
                spent += float(rec["cost_usd"])
            digested += 1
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
                "zip_members": (rec.get("zip_members") or []) if rec else [],
            }
        )
    payload: dict[str, Any] = {
        "items": items,
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "message_type": type_name,
    }
    if type_name in _PROMPT_KIND:
        kind = _PROMPT_KIND[type_name]
        payload["prompt"] = build_system_prompt(
            kind=kind,
            short_words=DIGEST_SHORT_WORDS_DEFAULT,
            language=DIGEST_CHAT_LANGUAGE_DEFAULT,
        )
        payload["prompt_version"] = DIGEST_PROMPT_VERSION
        extra = _PROMPT_NOTE.get(type_name)
        payload["prompt_note"] = f"{_LANGUAGE_NOTE} {extra}".strip() if extra else _LANGUAGE_NOTE
        if type_name == "document":
            payload["prompt_pdf"] = build_system_prompt(
                kind="pdf",
                short_words=DIGEST_SHORT_WORDS_DEFAULT,
                language=DIGEST_CHAT_LANGUAGE_DEFAULT,
            )
            payload["prompt_zip"] = build_system_prompt(
                kind="zip",
                short_words=DIGEST_SHORT_WORDS_DEFAULT,
                language=DIGEST_CHAT_LANGUAGE_DEFAULT,
            )
        payload["cost"] = {
            "files": len(items),
            "digested": digested,
            "spent_usd": round(spent, 4),
            "avg_usd": round(spent / digested, 5) if digested else 0,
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
        return HTMLResponse(render_media_html(show_logout=is_remote), headers=VIEWER_HTML_HEADERS)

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
        data = list_media_with_digests(
            repo, digester, limit=limit, offset=offset, message_type=message_type or None
        )
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def errors_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=True)
        return HTMLResponse(load_page("errors.html", logout=LOGOUT_FORM if is_remote else ""), headers=VIEWER_HTML_HEADERS)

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
        return JSONResponse({"items": digester.store.list_errors(handled=handled)}, headers=VIEWER_API_HEADERS)

    async def api_errors_handled(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse({"error": "Missing browser request header"}, status_code=403, headers=VIEWER_API_HEADERS)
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
