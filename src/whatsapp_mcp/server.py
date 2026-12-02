"""MCP server exposing read-only access to local macOS WhatsApp conversations."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    ImageContent,
    TextContent,
    ToolAnnotations,
)
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from whatsapp_mcp.audit import (
    AuditLogger,
    ClientInfoCache,
    InitializeSnifferMiddleware,
    resolve_agent_identity,
    serialize_and_summarize_response,
)
from whatsapp_mcp.audit_ui import ViewerAuthGuard, is_viewer_path, register_audit_routes
from whatsapp_mcp.db import (
    DEFAULT_MAX_MEDIA_BYTES,
    HARD_MAX_MEDIA_BYTES,
    INLINE_IMAGE_MIME_TYPES,
    WhatsAppRepository,
    is_text_mime,
)

if TYPE_CHECKING:
    from whatsapp_mcp.oauth import LocalOAuthProvider

logger = logging.getLogger(__name__)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

SERVER_INSTRUCTIONS = """\
Read-only access to the user's local macOS WhatsApp Desktop conversations (ChatStorage.sqlite, ContactsV2.sqlite, LID.sqlite).

Recommended workflow:
1. Use `list_chats` (optionally with `query`) or `search_contacts` to find a conversation's `chat_id` or `jid`.
2. Use `get_messages` with `chat_id` or `jid` to read messages chronologically (supports date filters `after`/`before` and pagination).
3. Use `search_messages` to find keywords across all conversations, then call `get_message_context` with a `message_id` to inspect the surrounding thread.
4. Use `get_recent_activity` for a quick summary of messages across all chats in the last N hours.
5. Use `get_media` with a `message_id` to view downloaded images, thumbnails, voice notes, text files, or documents.

All timestamps are ISO-8601 UTC. No messages can be sent, modified, or deleted by this server.
"""


class BearerAuthMiddleware:
    """Pure ASGI middleware enforcing Bearer token / X-API-Key authentication for HTTP transports."""

    def __init__(self, app: ASGIApp, api_key: str, *, public_paths: tuple[str, ...] = ("/health",)) -> None:
        self.app = app
        self._api_key = api_key
        self._public_paths = set(public_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "").upper()
        # Viewer routes (/logs, /api/logs*) enforce their own localhost/cookie/Bearer auth guard.
        if path in self._public_paths or is_viewer_path(path) or method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        token: str | None = None

        auth_header = headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        elif "x-api-key" in headers:
            token = headers["x-api-key"].strip()

        if not token or not hmac.compare_digest(token, self._api_key):
            response = JSONResponse(
                {"error": "Unauthorized", "detail": "Provide a valid Authorization: Bearer <token> or X-API-Key header."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class AuditedMCPServer(MCPServer):
    """MCPServer subclass that transparently logs every tool call and resource read."""

    def __init__(
        self,
        *args: Any,
        audit_logger: AuditLogger | None = None,
        oauth_provider: LocalOAuthProvider | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.audit_logger = audit_logger
        self._oauth_provider = oauth_provider
        self.client_info_cache = ClientInfoCache()
        self._oauth_client_cache: dict[str, dict[str, Any]] = {}
        self._viewer_guard: ViewerAuthGuard | None = None

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> Any:
        if self.audit_logger is None:
            return await super().call_tool(name, arguments, context)

        t0 = time.perf_counter()
        try:
            result = await super().call_tool(name, arguments, context)
        except Exception as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            await self._record_safe(
                context=context,
                kind="tool",
                action=name,
                arguments=arguments,
                result=None,
                duration_ms=duration_ms,
                error=exc,
            )
            raise

        duration_ms = (time.perf_counter() - t0) * 1000.0
        await self._record_safe(
            context=context,
            kind="tool",
            action=name,
            arguments=arguments,
            result=result,
            duration_ms=duration_ms,
            error=None,
        )
        return result

    async def read_resource(
        self,
        uri: AnyUrl | str,
        context: Context[Any, Any] | None = None,
    ) -> Any:
        if self.audit_logger is None:
            return await super().read_resource(uri, context)

        uri_str = str(uri)
        t0 = time.perf_counter()
        try:
            result = await super().read_resource(uri, context)
        except Exception as exc:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            await self._record_safe(
                context=context,
                kind="resource",
                action=uri_str,
                arguments={"uri": uri_str},
                result=None,
                duration_ms=duration_ms,
                error=exc,
            )
            raise

        # Materialize iterable once so both audit logger and caller can consume it
        materialized: Any = list(result) if isinstance(result, Iterable) and not isinstance(result, (str, bytes)) else result
        duration_ms = (time.perf_counter() - t0) * 1000.0
        await self._record_safe(
            context=context,
            kind="resource",
            action=uri_str,
            arguments={"uri": uri_str},
            result=materialized,
            duration_ms=duration_ms,
            error=None,
        )
        return materialized

    async def _record_safe(
        self,
        *,
        context: Context[Any, Any] | None,
        kind: str,
        action: str,
        arguments: dict[str, Any],
        result: Any,
        duration_ms: float,
        error: Exception | None,
    ) -> None:
        if self.audit_logger is None:
            return
        try:
            agent = await resolve_agent_identity(
                context,
                oauth_provider=self._oauth_provider,
                client_info_cache=self.client_info_cache,
                oauth_client_cache=self._oauth_client_cache,
            )
            if error is not None:
                err_msg = str(error)
                self.audit_logger.record(
                    agent=agent,
                    kind=kind,
                    action=action,
                    arguments=arguments,
                    response_json=json.dumps({"error": err_msg}, ensure_ascii=False),
                    response_summary=f"Error: {err_msg[:100]}",
                    response_bytes=len(err_msg.encode("utf-8")),
                    items_returned=0,
                    duration_ms=duration_ms,
                    status="error",
                    error_message=err_msg,
                )
            else:
                is_err = isinstance(result, CallToolResult) and bool(result.is_error)
                resp_json, resp_summary, resp_bytes, items_returned = serialize_and_summarize_response(
                    kind, action, result
                )
                err_msg = resp_summary if is_err else None
                self.audit_logger.record(
                    agent=agent,
                    kind=kind,
                    action=action,
                    arguments=arguments,
                    response_json=resp_json,
                    response_summary=resp_summary,
                    response_bytes=resp_bytes,
                    items_returned=items_returned,
                    duration_ms=duration_ms,
                    status="error" if is_err else "ok",
                    error_message=err_msg,
                )
        except Exception:
            logger.debug("Audit logging failed for %s %s", kind, action, exc_info=True)


def create_server(
    db_dir: str | Path | None = None,
    *,
    oauth_provider: LocalOAuthProvider | None = None,
    audit_logger: AuditLogger | None = None,
    audit_log_path: str | Path | None = None,
    enable_audit_log: bool = True,
    viewer_api_key: str | None = None,
) -> tuple[AuditedMCPServer, WhatsAppRepository]:
    """Create and configure the WhatsApp MCPServer and its backing read-only repository."""
    repo = WhatsAppRepository(db_dir=db_dir)

    active_audit = audit_logger
    if active_audit is None and enable_audit_log:
        resolved_audit_path = audit_log_path or os.environ.get("WHATSAPP_MCP_AUDIT_LOG_DB")
        active_audit = AuditLogger(db_path=resolved_audit_path)

    mcp = AuditedMCPServer(
        name="whatsapp-mcp",
        title="WhatsApp Conversations (macOS)",
        description="Read-only MCP server for searching and reading local macOS WhatsApp Desktop SQLite conversations.",
        instructions=SERVER_INSTRUCTIONS,
        version="0.1.0",
        auth_server_provider=oauth_provider,
        auth=oauth_provider.build_auth_settings() if oauth_provider else None,
        audit_logger=active_audit,
        oauth_provider=oauth_provider,
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        if not repo.chat_db_path.exists():
            return JSONResponse({"status": "error", "detail": "ChatStorage.sqlite not found"}, status_code=503)
        return JSONResponse({"status": "ok"})

    if oauth_provider is not None:

        @mcp.custom_route(oauth_provider.approve_path, methods=["GET", "POST"])
        async def oauth_approve(request: Request) -> Response:
            if request.method == "POST":
                return await oauth_provider.handle_approve_post(request)
            return await oauth_provider.handle_approve_get(request)

    if active_audit is not None:
        secret_verifier = None
        if oauth_provider is not None and viewer_api_key:
            secret_verifier = lambda s: oauth_provider.verify_password(s) or (
                bool(s) and hmac.compare_digest(s, viewer_api_key)
            )
        elif oauth_provider is not None:
            secret_verifier = oauth_provider.verify_password
        elif viewer_api_key:
            secret_verifier = lambda s: bool(s) and hmac.compare_digest(s, viewer_api_key)

        mcp._viewer_guard = register_audit_routes(
            mcp,
            active_audit,
            repo=repo,
            secret_verifier=secret_verifier,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def list_chats(
        query: str | None = None,
        chat_type: str = "all",
        include_archived: bool = True,
        only_unread: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List WhatsApp conversations ordered by most recent message date.

        Args:
            query: Optional search filter matching chat name, contact name, phone number, or JID.
            chat_type: Filter by type: "all" (excludes status updates), "direct", "group", "community", "channel", "broadcast", or "status".
            include_archived: Whether to include archived chats (default True).
            only_unread: If True, return only chats with unread messages.
            limit: Maximum chats to return (1-100, default 25).
            offset: Pagination offset (default 0).
        """
        return repo.list_chats(
            query=query,
            chat_type=chat_type,
            include_archived=include_archived,
            only_unread=only_unread,
            limit=limit,
            offset=offset,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_chat_info(
        chat_id: int | None = None,
        jid: str | None = None,
    ) -> dict[str, Any]:
        """Get detailed metadata for a chat, including message counts, date range, and group participants.

        Args:
            chat_id: Numeric chat_id returned by list_chats or search_contacts.
            jid: WhatsApp JID (e.g. "15551234567@s.whatsapp.net", "12345@lid", or "120363...@g.us").
        """
        return repo.get_chat_info(chat_id=chat_id, jid=jid)

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_messages(
        chat_id: int | None = None,
        jid: str | None = None,
        limit: int = 50,
        offset: int = 0,
        after: str | None = None,
        before: str | None = None,
        sender: str | None = None,
        include_system: bool = False,
        oldest_first: bool = False,
    ) -> dict[str, Any]:
        """Read messages from a specific WhatsApp chat (returned in chronological order).

        Args:
            chat_id: Numeric chat_id from list_chats.
            jid: WhatsApp JID (alternative to chat_id).
            limit: Number of messages to return (1-200, default 50).
            offset: Pagination offset. When oldest_first=False, offset=0 gets the newest messages and larger offsets page backward in time.
            after: Only include messages on or after this ISO-8601 date/timestamp (e.g. "2026-11-01" or "2026-11-01T10:00:00Z").
            before: Only include messages on or before this ISO-8601 date/timestamp (date-only includes the entire day).
            sender: Optional filter by sender name, phone number, JID, or "me".
            include_system: Include system/group notices (default False).
            oldest_first: If True, paginate from the oldest matching message forward instead of newest backward.
        """
        return repo.get_messages(
            chat_id=chat_id,
            jid=jid,
            limit=limit,
            offset=offset,
            after=after,
            before=before,
            sender=sender,
            include_system=include_system,
            oldest_first=oldest_first,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def search_messages(
        query: str | None = None,
        chat_id: int | None = None,
        jid: str | None = None,
        sender: str | None = None,
        after: str | None = None,
        before: str | None = None,
        message_type: str | None = None,
        starred_only: bool = False,
        exact_phrase: bool = False,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search WhatsApp messages (text and media captions) across all chats or within one chat.

        Args:
            query: Search keywords (space-separated terms all match by default; set exact_phrase=True for literal substring).
            chat_id: Optional numeric chat_id to restrict search to one conversation.
            jid: Optional chat JID to restrict search to one conversation.
            sender: Optional filter by sender name, phone number, JID, or "me".
            after: Only include messages on or after this ISO-8601 date/timestamp.
            before: Only include messages on or before this ISO-8601 date/timestamp.
            message_type: Optional type filter: "text", "image", "video", "audio", "document", "link", "location", "contact", "call", "poll", "gif", "sticker", "event", "deleted".
            starred_only: If True, return only starred messages.
            exact_phrase: If True, match `query` as an exact substring instead of matching all space-separated words.
            limit: Maximum results to return (1-100, default 30).
            offset: Pagination offset (default 0).
        """
        return repo.search_messages(
            query=query,
            chat_id=chat_id,
            jid=jid,
            sender=sender,
            after=after,
            before=before,
            message_type=message_type,
            starred_only=starred_only,
            exact_phrase=exact_phrase,
            limit=limit,
            offset=offset,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_message_context(
        message_id: int,
        before_count: int = 10,
        after_count: int = 10,
        include_system: bool = False,
    ) -> dict[str, Any]:
        """Get surrounding messages immediately before and after a specific message_id in its chat.

        Useful after finding a message via `search_messages` to read the surrounding conversation.

        Args:
            message_id: The message_id to center the context window around.
            before_count: Number of preceding messages to include (0-50, default 10).
            after_count: Number of following messages to include (0-50, default 10).
            include_system: Include system/group notices (default False).
        """
        return repo.get_message_context(
            message_id=message_id,
            before_count=before_count,
            after_count=after_count,
            include_system=include_system,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def search_contacts(
        query: str = "",
        limit: int = 25,
    ) -> dict[str, Any]:
        """Search WhatsApp contacts by name, business name, push name, phone number, or JID/LID.

        Args:
            query: Search string (leave empty to list top contacts).
            limit: Maximum contacts to return (1-100, default 25).
        """
        return repo.search_contacts(query=query, limit=limit)

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_recent_activity(
        hours: float = 24.0,
        unread_only: bool = False,
        include_system: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Get recent WhatsApp messages across all chats from the past N hours, grouped by chat.

        Args:
            hours: Lookback window in hours (0.1-720, default 24).
            unread_only: If True, only include chats with unread messages.
            include_system: Include system/group notices (default False).
            limit: Maximum total messages to return across all chats (1-250, default 100).
        """
        return repo.get_recent_activity(
            hours=hours,
            unread_only=unread_only,
            include_system=include_system,
            limit=limit,
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_stats(
        top_chats: int = 10,
        after: str | None = None,
        before: str | None = None,
    ) -> dict[str, Any]:
        """Get high-level WhatsApp database statistics and most active chats.

        Args:
            top_chats: Number of most active chats to include (0-50, default 10).
            after: Optional ISO-8601 start date for message counts and top chats.
            before: Optional ISO-8601 end date for message counts and top chats.
        """
        return repo.get_stats(top_chats=top_chats, after=after, before=before)

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_media(
        message_id: int,
        thumbnail: bool = False,
        allow_thumbnail_fallback: bool = True,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        include_binary_base64: bool = True,
    ) -> list[ContentBlock]:
        """Read a locally stored WhatsApp media attachment or thumbnail for a message.

        Returns metadata JSON plus the attachment payload:
        - Images (JPEG, PNG, GIF, WebP) and thumbnails -> MCP ImageContent
        - Audio / voice notes (Opus/Ogg, M4A, MP3, WAV) -> MCP AudioContent
        - Text files (TXT, MD, CSV, JSON, HTML, VCF) -> decoded text content
        - Office documents (DOCX, PPTX, XLSX) -> extracted text (when available) plus embedded binary resource
        - Other binary files (PDF, video, ZIP, etc.) -> embedded binary resource (base64) when include_binary_base64=True

        Only reads files already stored locally in WhatsApp Desktop's container; never downloads from WhatsApp servers.

        Args:
            message_id: Numeric message_id from get_messages, search_messages, get_message_context, or get_recent_activity.
            thumbnail: If True, return the local thumbnail preview instead of the full media file (useful for videos or large files).
            allow_thumbnail_fallback: If True (default) and the full file is not downloaded locally, return the local thumbnail preview if available.
            max_bytes: Maximum file size in bytes to read (default 5 MiB, max 20 MiB). Larger files return metadata only.
            include_binary_base64: If True (default), include a base64 EmbeddedResource for non-image/non-audio binary files (PDF, Office docs, video, etc.). Set False to return metadata and extracted text only.
        """
        try:
            attachment = repo.get_media(
                message_id=message_id,
                thumbnail=thumbnail,
                allow_thumbnail_fallback=allow_thumbnail_fallback,
                max_bytes=max_bytes,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        blocks: list[ContentBlock] = [
            TextContent(
                type="text",
                text=json.dumps(attachment.to_metadata_dict(), indent=2, ensure_ascii=False),
            )
        ]

        if attachment.status != "ok":
            return blocks

        mime = attachment.mime_type or "application/octet-stream"
        if mime in INLINE_IMAGE_MIME_TYPES and attachment.data is not None:
            blocks.append(
                ImageContent(
                    type="image",
                    data=base64.b64encode(attachment.data).decode("ascii"),
                    mime_type=mime,
                )
            )
        elif mime.startswith("audio/") and attachment.data is not None:
            blocks.append(
                AudioContent(
                    type="audio",
                    data=base64.b64encode(attachment.data).decode("ascii"),
                    mime_type=mime,
                )
            )
        else:
            if attachment.text_content is not None:
                blocks.append(TextContent(type="text", text=attachment.text_content))
            if (
                attachment.data is not None
                and include_binary_base64
                and not is_text_mime(mime)
            ):
                blocks.append(
                    EmbeddedResource(
                        type="resource",
                        resource=BlobResourceContents(
                            uri=f"whatsapp://media/{message_id}",
                            mime_type=mime,
                            blob=base64.b64encode(attachment.data).decode("ascii"),
                        ),
                    )
                )

        return blocks

    @mcp.resource("whatsapp://chats", mime_type="application/json")
    def resource_recent_chats() -> str:
        """Top 50 most recently active WhatsApp conversations."""
        return json.dumps(repo.list_chats(limit=50), indent=2, ensure_ascii=False)

    @mcp.resource("whatsapp://stats", mime_type="application/json")
    def resource_stats() -> str:
        """Overview statistics for the local WhatsApp database."""
        return json.dumps(repo.get_stats(top_chats=15), indent=2, ensure_ascii=False)

    @mcp.resource("whatsapp://media/{message_id}", mime_type="application/octet-stream")
    def resource_media(message_id: str) -> bytes:
        """Raw bytes of a downloaded WhatsApp media attachment (up to 20 MiB)."""
        try:
            mid = int(message_id)
        except ValueError as exc:
            raise ResourceError(f"Invalid message_id '{message_id}': expected integer.") from exc
        try:
            attachment = repo.get_media(
                message_id=mid,
                allow_thumbnail_fallback=False,
                max_bytes=HARD_MAX_MEDIA_BYTES,
            )
        except ValueError as exc:
            raise ResourceError(str(exc)) from exc
        if attachment.status != "ok" or attachment.data is None:
            raise ResourceError(
                attachment.note or f"Media for message_id={mid} is unavailable ({attachment.status})."
            )
        return attachment.data

    return mcp, repo


def build_http_app(
    mcp: MCPServer,
    *,
    transport: str = "streamable-http",
    host: str = "127.0.0.1",
    api_key: str | None = None,
    mcp_path: str = "/mcp",
    public_url: str | None = None,
    stateless_http: bool = True,
    allowed_hosts: list[str] | None = None,
    allow_any_host: bool = False,
) -> ASGIApp:
    """Build the Starlette ASGI app for Streamable HTTP or SSE with optional OAuth or Bearer auth."""
    if not mcp_path.startswith("/"):
        mcp_path = f"/{mcp_path}"

    effective_hosts: list[str] = list(allowed_hosts or [])
    if public_url:
        netloc = urlparse(public_url).netloc
        if netloc:
            effective_hosts.append(netloc)

    if allow_any_host or (mcp.settings.auth is not None and not allowed_hosts):
        # OAuth Bearer authentication already prevents DNS rebinding attacks and allows
        # both server-side (ChatGPT/Claude) and browser-based MCP clients to connect cleanly.
        transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    elif effective_hosts:
        hosts = list(
            dict.fromkeys(
                [
                    "127.0.0.1:*",
                    "localhost:*",
                    "[::1]:*",
                    *effective_hosts,
                ]
            )
        )
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
        )
    else:
        transport_security = None

    if transport == "streamable-http":
        app: ASGIApp = mcp.streamable_http_app(
            streamable_http_path=mcp_path,
            stateless_http=stateless_http,
            transport_security=transport_security,
            host=host,
        )
    elif transport == "sse":
        sse_path = "/sse" if mcp_path == "/mcp" else mcp_path
        app = mcp.sse_app(
            sse_path=sse_path,
            message_path="/messages/",
            transport_security=transport_security,
            host=host,
        )
    else:
        raise ValueError(f"Unsupported HTTP transport: {transport}")

    if api_key and isinstance(mcp, AuditedMCPServer) and mcp._viewer_guard is not None:
        key_copy = api_key
        mcp._viewer_guard.add_secret_verifier(lambda s: bool(s) and hmac.compare_digest(s, key_copy))

    if isinstance(mcp, AuditedMCPServer) and transport == "streamable-http":
        app = InitializeSnifferMiddleware(app, mcp.client_info_cache, mcp_path=mcp_path)

    if api_key and mcp.settings.auth is None:
        app = BearerAuthMiddleware(app, api_key=api_key)

    return app
