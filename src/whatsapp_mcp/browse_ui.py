"""Human-friendly thread browser that runs the real (audited) MCP tools."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import anyio

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from whatsapp_mcp.audit import AgentIdentity
from whatsapp_mcp.limits import (
    BROWSE_CHATS_DEFAULT,
    BROWSE_TEXT_PREVIEW_CHARS,
    CONTACTS_DEFAULT,
    CONTEXT_DEFAULT,
    DIGEST_SHORT_WORDS_DEFAULT,
    MESSAGES_DEFAULT,
    RECENT_HOURS_DEFAULT,
    RECENT_LIMIT_DEFAULT,
    SEARCH_DEFAULT,
    STATS_TOP_CHATS_DEFAULT,
)
from whatsapp_mcp.audit_ui import VIEWER_API_HEADERS, VIEWER_HTML_HEADERS, ViewerAuthGuard
from whatsapp_mcp.media_urls import attachment_response, safe_media_filename
from whatsapp_mcp.ui_assets import load_page

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from whatsapp_mcp.db import WhatsAppRepository

logger = logging.getLogger(__name__)

# Types a browser may render inline from our origin. Anything else (HTML, SVG, XML, scripts…)
# is served as a download so a file shared in a chat can't run script against /api/browse.
_INLINE_SAFE_PREFIXES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "audio/", "video/")
_INLINE_SAFE_EXACT = {"application/pdf", "text/plain", "text/csv", "text/vcard"}

TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "list_chats",
        "label": "Chats",
        "blurb": "Browse conversations by recent activity.",
        "fields": [
            {"name": "query", "label": "Filter name / phone", "type": "text"},
            {
                "name": "chat_type",
                "label": "Type",
                "type": "select",
                "options": ["all", "direct", "group", "community", "broadcast", "channel", "status"],
                "default": "all",
            },
            {"name": "only_unread", "label": "Unread only", "type": "checkbox"},
            {"name": "include_archived", "label": "Include archived", "type": "checkbox", "default": True},
            {"name": "include_preview", "label": "Message previews", "type": "checkbox", "default": True},
            {"name": "limit", "label": "Limit", "type": "number", "default": BROWSE_CHATS_DEFAULT},
            {"name": "offset", "label": "Offset", "type": "number", "hidden": True},
        ],
    },
    {
        "id": "get_messages",
        "label": "Read thread",
        "blurb": "Read a chat by ID or WhatsApp JID.",
        "fields": [
            {"name": "chat_id", "label": "Chat ID", "type": "number"},
            {"name": "jid", "label": "JID", "type": "text"},
            {"name": "limit", "label": "Limit", "type": "number", "default": MESSAGES_DEFAULT},
            {"name": "offset", "label": "Offset", "type": "number", "default": 0},
            {"name": "after", "label": "After (ISO date)", "type": "text"},
            {"name": "before", "label": "Before (ISO date)", "type": "text"},
            {"name": "sender", "label": "Sender", "type": "text"},
            {"name": "include_system", "label": "Include system", "type": "checkbox"},
            {"name": "oldest_first", "label": "Oldest first", "type": "checkbox"},
        ],
    },
    {
        "id": "search_messages",
        "label": "Search",
        "blurb": "Full-text search across chats (word prefixes); 'like' mode for substrings.",
        "fields": [
            {"name": "query", "label": "Query", "type": "text"},
            {"name": "chat_id", "label": "Chat ID (optional)", "type": "number"},
            {"name": "jid", "label": "JID", "type": "text"},
            {"name": "mode", "label": "Mode", "type": "select", "options": ["auto", "fts", "like"], "default": "auto"},
            {"name": "sort", "label": "Sort", "type": "select", "options": ["recent", "relevance"], "default": "recent"},
            {"name": "exact_phrase", "label": "Exact phrase", "type": "checkbox"},
            {"name": "sender", "label": "Sender", "type": "text"},
            {"name": "after", "label": "After", "type": "text"},
            {"name": "before", "label": "Before", "type": "text"},
            {"name": "message_type", "label": "Type", "type": "text"},
            {"name": "starred_only", "label": "Starred only", "type": "checkbox"},
            {"name": "limit", "label": "Limit", "type": "number", "default": SEARCH_DEFAULT},
            {"name": "offset", "label": "Offset", "type": "number", "default": 0},
        ],
    },
    {
        "id": "get_message_context",
        "label": "Around message",
        "blurb": "Show the few messages before and after one message_id (same chat).",
        "fields": [
            {"name": "message_id", "label": "Message ID", "type": "number", "required": True},
            {"name": "before_count", "label": "Before", "type": "number", "default": CONTEXT_DEFAULT},
            {"name": "after_count", "label": "After", "type": "number", "default": CONTEXT_DEFAULT},
            {"name": "include_system", "label": "Include system", "type": "checkbox"},
        ],
    },
    {
        "id": "search_contacts",
        "label": "Contacts",
        "blurb": "Find people by name, phone, or JID.",
        "fields": [
            {"name": "query", "label": "Query", "type": "text"},
            {"name": "limit", "label": "Limit", "type": "number", "default": CONTACTS_DEFAULT},
        ],
    },
    {
        "id": "get_chat_info",
        "label": "Chat info",
        "blurb": "Metadata for one conversation.",
        "fields": [
            {"name": "chat_id", "label": "Chat ID", "type": "number"},
            {"name": "jid", "label": "JID", "type": "text"},
        ],
    },
    {
        "id": "get_recent_activity",
        "label": "Recent activity",
        "blurb": "Cross-chat digest for the last N hours.",
        "fields": [
            {"name": "hours", "label": "Hours", "type": "number", "default": RECENT_HOURS_DEFAULT},
            {"name": "only_unread", "label": "Unread only", "type": "checkbox"},
            {"name": "limit", "label": "Limit", "type": "number", "default": RECENT_LIMIT_DEFAULT},
            {"name": "include_system", "label": "Include system", "type": "checkbox"},
        ],
    },
    {
        "id": "get_media",
        "label": "Media",
        "blurb": "Fetch attachment by message_id (prefer expand-in-thread buttons).",
        "fields": [
            {"name": "message_id", "label": "Message ID", "type": "number", "required": True},
            {"name": "thumbnail", "label": "Thumbnail only", "type": "checkbox"},
        ],
    },
    {
        "id": "get_stats",
        "label": "Statistics",
        "blurb": "Message counts, date range and most active chats.",
        "fields": [
            {"name": "top_chats", "label": "Top chats", "type": "number", "default": STATS_TOP_CHATS_DEFAULT},
            {"name": "after", "label": "After", "type": "text"},
            {"name": "before", "label": "Before", "type": "text"},
        ],
    },
    {
        "id": "digest_media",
        "label": "Digest",
        "blurb": "Summarize an attachment via OpenRouter (image, video, audio, PDF, docs).",
        "fields": [
            {"name": "message_id", "label": "Message ID", "type": "number", "required": True},
            {"name": "short_words", "label": "Maximum summary words", "type": "number", "default": DIGEST_SHORT_WORDS_DEFAULT},
            {"name": "focus", "label": "Focus (optional)", "type": "text"},
            {"name": "force", "label": "Force refresh", "type": "checkbox"},
        ],
    },
]

_CATALOG_BY_ID = {t["id"]: t for t in TOOL_CATALOG}
_INT_FIELDS = {"top_chats", "limit", "offset", "before_count", "after_count", "short_words"}


def render_browse_html(*, request: Request | None = None, show_logout: bool = False) -> str:
    return load_page("browse.html", request=request, show_logout=show_logout)


def coerce_tool_args(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Validate browser form input against the catalog and convert types."""
    tool = _CATALOG_BY_ID.get(name)
    if tool is None:
        raise ValueError(f"Unknown tool '{name}'")
    fields = {f["name"]: f for f in tool["fields"]}
    if name == "get_recent_activity" and "unread_only" in raw and "only_unread" not in raw:
        raw = {**raw, "only_unread": raw["unread_only"]}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        spec = fields.get(key)
        if spec is None:
            continue
        if spec["type"] == "checkbox":
            out[key] = bool(val)
        elif spec["type"] == "number":
            if val is None or val == "":
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise ValueError(f"{spec['label']} must be a number") from None
            out[key] = int(num) if (key.endswith("_id") or key in _INT_FIELDS or num == int(num)) else num
        elif val is not None and str(val).strip():
            out[key] = str(val).strip()
    for f in tool["fields"]:
        if f.get("required") and f["name"] not in out:
            raise ValueError(f"Missing required field: {f['label']}")
    return out


def _media_view(source: dict[str, Any], message_id: int, thumbnail: bool) -> dict[str, Any]:
    """Use the original metadata and extracted text without parsing the agent's response."""
    meta = source["media_metadata"]
    preview_url = f"/api/browse/media/{message_id}" + ("?thumbnail=1" if thumbnail else "")
    payload: dict[str, Any] = {
        "status": meta.get("status"),
        "media": meta,
        "mime_type": meta.get("mime_type"),
        "preview_url": preview_url,
        "download_url": f"/api/browse/media/{message_id}?download=1" + ("&thumbnail=1" if thumbnail else ""),
    }
    for block in source["blocks"]:
        if block["type"] == "text":
            payload["text_content"] = block["text"][:BROWSE_TEXT_PREVIEW_CHARS]
            break
    if meta.get("note"):
        payload["note"] = meta["note"]
    return payload


ToolRunner = Callable[[str, dict[str, Any], AgentIdentity], Awaitable[Any]]


def mcp_tool_runner(mcp: MCPServer) -> ToolRunner:
    """Run tools through the MCP server so browse calls hit the same code path and audit log as agents."""

    async def run(name: str, args: dict[str, Any], agent: AgentIdentity) -> Any:
        # Not an MCP tool. Agents receive cached short/long digests; this button only forces one.
        if name == "digest_media":
            digester = getattr(mcp, "media_digester", None)
            if digester is None:
                raise ToolError("Digests are not available")

            def _call() -> dict[str, Any]:
                return digester.digest(
                    int(args["message_id"]),
                    short_words=args.get("short_words"),
                    force=bool(args.get("force")),
                    focus=args.get("focus"),
                )

            payload = await anyio.to_thread.run_sync(_call)
            return SimpleNamespace(is_error=False, structured_content=payload, content=[])
        call_as = getattr(mcp, "call_tool_as", None)
        if call_as is not None:
            return await call_as(name, args, agent=agent)
        return await mcp.call_tool(name, args)

    return run


async def run_browse_tool(
    runner: ToolRunner, name: str, args: dict[str, Any], agent: AgentIdentity
) -> dict[str, Any]:
    if name == "get_media":
        # Previews stream from /api/browse/media. Record the arguments actually used.
        args = {
            "message_id": args["message_id"],
            "thumbnail": bool(args.get("thumbnail")),
            "include_image_content": False,
            "include_binary_base64": False,
        }
    result = await runner(name, args, agent)
    _raise_if_error(result)
    source = result.structured_content
    payload = {
        "arguments": args,
        "result": source,
        "agent_texts": [b.text for b in result.content if isinstance(b, TextContent)] or None,
    }
    if name == "get_media":
        payload["source"] = source
        payload["result"] = _media_view(source, args["message_id"], args["thumbnail"])
    return payload


def _raise_if_error(result: Any) -> None:
    if getattr(result, "is_error", False):
        texts = [b.text for b in result.content if isinstance(b, TextContent)]
        raise ToolError("\n".join(texts) or "Tool returned an error")


def _viewer_agent(request: Request, *, is_remote: bool) -> AgentIdentity:
    remote_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        request.client.host if request.client else None
    )
    meta: dict[str, Any] = {"transport": "browse_ui", "remote": is_remote}
    if remote_ip:
        meta["remote_ip"] = remote_ip
    if request.headers.get("user-agent"):
        meta["user_agent"] = request.headers["user-agent"]
    return AgentIdentity(
        agent_id="viewer:browse-remote" if is_remote else "viewer:browse",
        agent_name="Browse UI (remote)" if is_remote else "Browse UI (local)",
        source="viewer",
        meta=meta,
    )


def _inline_safe(mime: str) -> bool:
    return mime in _INLINE_SAFE_EXACT or mime.startswith(_INLINE_SAFE_PREFIXES)


def browse_routes(
    runner: ToolRunner,
    repo: WhatsAppRepository,
    *,
    guard: ViewerAuthGuard,
) -> list[tuple[str, list[str], Callable[[Request], Awaitable[Response]]]]:
    """Build (path, methods, handler) tuples for /browse and /api/browse/*."""

    def _unauthorized(*, is_html: bool) -> Response:
        if is_html:
            return HTMLResponse("Not Found", status_code=404, headers=VIEWER_HTML_HEADERS)
        return JSONResponse({"error": "Not Found"}, status_code=404, headers=VIEWER_API_HEADERS)

    async def browse_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=True)
        return HTMLResponse(render_browse_html(request=request, show_logout=is_remote), headers=VIEWER_HTML_HEADERS)

    async def api_catalog(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        return JSONResponse({"tools": TOOL_CATALOG}, headers=VIEWER_API_HEADERS)

    async def api_tool(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse({"error": "Missing browser request header"}, status_code=403, headers=VIEWER_API_HEADERS)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400, headers=VIEWER_API_HEADERS)
        if not isinstance(body, dict) or not isinstance(body.get("arguments") or {}, dict):
            return JSONResponse({"error": "arguments must be an object"}, status_code=400, headers=VIEWER_API_HEADERS)

        name = str(body.get("name") or "").strip()
        t0 = time.perf_counter()

        def elapsed() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 1)

        try:
            args = coerce_tool_args(name, body.get("arguments") or {})
            result = await run_browse_tool(runner, name, args, _viewer_agent(request, is_remote=is_remote))
        except (ValueError, ToolError) as exc:
            return JSONResponse({"error": str(exc), "duration_ms": elapsed()}, status_code=400, headers=VIEWER_API_HEADERS)
        except Exception as exc:
            logger.exception("Browse tool %s failed", name)
            cause = exc.__cause__ or exc
            return JSONResponse(
                {"error": f"{type(cause).__name__}: {cause}", "duration_ms": elapsed()},
                status_code=500,
                headers=VIEWER_API_HEADERS,
            )
        return JSONResponse(
            {"name": name, **result, "duration_ms": elapsed()},
            headers=VIEWER_API_HEADERS,
        )

    async def api_media(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(is_html=False)
        try:
            mid = int(request.path_params.get("message_id", ""))
        except ValueError:
            return JSONResponse({"error": "Invalid message_id"}, status_code=400, headers=VIEWER_API_HEADERS)
        want_thumb = request.query_params.get("thumbnail", "").lower() in {"1", "true", "yes"}
        want_download = request.query_params.get("download", "").lower() in {"1", "true", "yes"}
        try:
            att = repo.get_media(message_id=mid, thumbnail=want_thumb, allow_thumbnail_fallback=True, read_data=False)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=404, headers=VIEWER_API_HEADERS)
        if att.status != "ok":
            return JSONResponse(
                {"error": "Media unavailable", "status": att.status, "note": att.note},
                status_code=404,
                headers=VIEWER_API_HEADERS,
            )
        mime = att.mime_type or "application/octet-stream"
        fname = safe_media_filename(att.filename, message_id=mid, mime_type=mime, thumbnail=att.is_thumbnail)
        inline = not want_download and _inline_safe(mime)
        return attachment_response(
            att,
            filename=fname,
            disposition="inline" if inline else "attachment",
            headers={**VIEWER_API_HEADERS, "Cache-Control": "private, max-age=60"},
        )

    return [
        ("/browse", ["GET"], browse_page),
        ("/api/browse/catalog", ["GET"], api_catalog),
        ("/api/browse/tool", ["POST"], api_tool),
        ("/api/browse/media/{message_id}", ["GET"], api_media),
    ]


def register_browse_routes(mcp: MCPServer, repo: WhatsAppRepository, *, guard: ViewerAuthGuard) -> None:
    """Mount /browse and /api/browse/* on the MCP server's HTTP app."""
    for path, methods, handler in browse_routes(mcp_tool_runner(mcp), repo, guard=guard):
        mcp.custom_route(path, methods=methods)(handler)
