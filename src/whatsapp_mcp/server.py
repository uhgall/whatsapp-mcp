"""MCP server exposing read-only access to local macOS WhatsApp conversations."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import time
from collections.abc import Iterable
from inspect import cleandoc
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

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
    Tool as MCPTool,
    ToolAnnotations,
)
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from whatsapp_mcp.audit import (
    AgentIdentity,
    AuditLogger,
    ClientInfoCache,
    InitializeSnifferMiddleware,
    resolve_agent_identity,
    resolve_http_media_agent,
    describe_blocks,
    serialize_and_summarize_response,
)
from whatsapp_mcp.audit_ui import (
    ViewerAuthGuard,
    is_direct_localhost_scope,
    is_human_ui_path,
    is_viewer_path,
    register_audit_routes,
)
from whatsapp_mcp.browse_ui import register_browse_routes
from whatsapp_mcp.home_ui import register_home_route
from whatsapp_mcp.media_ui import register_media_routes
from whatsapp_mcp.db import (
    DEFAULT_INLINE_MAX_DIMENSION,
    DEFAULT_MAX_MEDIA_BYTES,
    HARD_MAX_MEDIA_BYTES,
    INLINE_IMAGE_MIME_TYPES,
    WhatsAppRepository,
    is_text_mime,
    resize_image_for_preview,
)
from whatsapp_mcp.instructions import load_agent_instructions
from whatsapp_mcp.limits import (
    MEDIA_INLINE_MIN_BYTES,
    CHATS_DEFAULT,
    CHATS_MAX,
    CHATS_MIN,
    CHAT_MEMBER_LIMIT,
    CHAT_PREVIOUS_LIMIT,
    CHAT_PREVIOUS_MINUTES,
    CHAT_PREVIEW_CHARS,
    CONTACTS_DEFAULT,
    CONTACTS_MAX,
    CONTACTS_MIN,
    CONTEXT_DEFAULT,
    CONTEXT_MAX,
    CONTEXT_MIN,
    MESSAGES_DEFAULT,
    MESSAGES_MAX,
    MESSAGES_MIN,
    RECENT_HOURS_DEFAULT,
    RECENT_HOURS_MAX,
    RECENT_HOURS_MIN,
    RECENT_LIMIT_DEFAULT,
    RECENT_LIMIT_MAX,
    RECENT_LIMIT_MIN,
    RESOURCE_CHATS_LIMIT,
    SEARCH_DEFAULT,
    SEARCH_MAX,
    SEARCH_MIN,
    RESOURCE_STATS_TOP_CHATS,
    STATS_TOP_CHATS_DEFAULT,
    STATS_TOP_CHATS_MAX,
    STATS_TOP_CHATS_MIN,
)
from whatsapp_mcp.renderers import RENDERERS, RENDERER_VERSION
from whatsapp_mcp.tool_schema import public_schema
from whatsapp_mcp.ui_assets import static_asset
from whatsapp_mcp.media_urls import (
    MediaURLSigner,
    attachment_content_hash,
    attachment_response,
    content_media_filename,
    is_valid_content_hash,
    safe_media_filename,
    sha256_bytes,
    sha256_file,
)
from whatsapp_mcp.digest import DigestConfig, MediaDigester
from whatsapp_mcp.digest_store import DigestSource, DigestStore
from whatsapp_mcp.openrouter import OpenRouterClient
from whatsapp_mcp.search_index import MessageSearchIndex, resolve_search_index_path

if TYPE_CHECKING:
    from whatsapp_mcp.oauth import LocalOAuthProvider

logger = logging.getLogger(__name__)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


class LocalhostOnlyUIMiddleware:
    """Block human UIs (/ · /browse · /media · /logs · /errors · /static) on the public tunnel; localhost only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and is_human_ui_path(scope.get("path", "")):
            if not is_direct_localhost_scope(scope):
                response = Response("Not Found", status_code=404, media_type="text/plain")
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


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
        # Human UIs are localhost-only (LocalhostOnlyUIMiddleware). Signed /media/* uses HMAC.
        if (
            path in self._public_paths
            or is_viewer_path(path)
            or path.startswith(("/media/", "/static/"))
            or method == "OPTIONS"
        ):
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


def _result(name: str, source: dict[str, Any], blocks: list[ContentBlock] | None = None) -> CallToolResult:
    """Hold the exact response and its source together until the public MCP boundary."""
    text = RENDERERS[name](source)
    return CallToolResult(
        content=[TextContent(type="text", text=text), *(blocks or [])],
        structured_content=source,
    )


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

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema = public_schema(tool.input_schema)
        return tools

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> Any:
        result = await self._call_tool_audited(name, arguments, context=context, agent=None)
        # Browse and audit retain the source. Only text and requested native blocks go over MCP.
        if isinstance(result, CallToolResult):
            return result.model_copy(update={"structured_content": None})
        return result

    async def call_tool_as(self, name: str, arguments: dict[str, Any], *, agent: AgentIdentity) -> Any:
        """Run a tool on behalf of a non-MCP caller (e.g. the /browse UI), audited under ``agent``."""
        return await self._call_tool_audited(name, arguments, context=None, agent=agent)

    async def _call_tool_audited(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        context: Context[Any, Any] | None,
        agent: AgentIdentity | None,
    ) -> Any:
        inputs = arguments
        if name == "get_recent_activity" and "unread_only" in arguments:
            inputs = arguments.copy()
            inputs.setdefault("only_unread", inputs.pop("unread_only"))
        if self.audit_logger is None:
            return await super().call_tool(name, inputs, context)

        t0 = time.perf_counter()
        try:
            result = await super().call_tool(name, inputs, context)
        except Exception as exc:
            await self._record_safe(
                context=context,
                agent=agent,
                kind="tool",
                action=name,
                arguments=arguments,
                result=None,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error=exc,
            )
            raise

        await self._record_safe(
            context=context,
            agent=agent,
            kind="tool",
            action=name,
            arguments=arguments,
            result=result,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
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
        agent: AgentIdentity | None = None,
    ) -> None:
        if self.audit_logger is None:
            return
        try:
            if agent is None:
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
                    agent_texts=[err_msg] if kind == "tool" else None,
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
                    agent_texts=[b.text for b in result.content if isinstance(b, TextContent)]
                    if isinstance(result, CallToolResult) else None,
                    renderer_version=RENDERER_VERSION if isinstance(result, CallToolResult) else None,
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
    media_signer: MediaURLSigner | None = None,
    audit_logger: AuditLogger | None = None,
    audit_log_path: str | Path | None = None,
    enable_audit_log: bool = True,
    viewer_api_key: str | None = None,
    search_index_path: str | Path | None = None,
    enable_search_index: bool = True,
) -> tuple[AuditedMCPServer, WhatsAppRepository]:
    """Create and configure the WhatsApp MCPServer and its backing read-only repository.

    The FTS index is created here but not built; call ``repo.search_index.start_background(...)``
    from the process entry point (searches use LIKE until the first build completes).
    """
    digest_config = DigestConfig.from_env()
    digest_store = DigestStore(digest_config.db_path)
    source = DigestSource(digest_store.db_path, digest_config.model)
    search_index = None
    resolved_search = resolve_search_index_path(search_index_path) if enable_search_index else None
    if resolved_search is not None:
        try:
            search_index = MessageSearchIndex(resolved_search, digests=source)
        except Exception:
            logger.warning("Search index unavailable; falling back to LIKE search", exc_info=True)

    repo = WhatsAppRepository(db_dir=db_dir, search_index=search_index, digests=source)

    digester = MediaDigester(repo, client=OpenRouterClient(), config=digest_config, store=digest_store)

    active_audit = audit_logger
    if active_audit is None and enable_audit_log:
        resolved_audit_path = audit_log_path or os.environ.get("WHATSAPP_MCP_AUDIT_LOG_DB")
        active_audit = AuditLogger(db_path=resolved_audit_path)

    mcp = AuditedMCPServer(
        name="whatsapp-mcp",
        title="WhatsApp Conversations (macOS)",
        description="Read-only MCP server for searching and reading local macOS WhatsApp Desktop SQLite conversations.",
        instructions=load_agent_instructions(),
        version="0.4.0",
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

    mcp.custom_route("/static/{name}", methods=["GET"])(static_asset)

    if oauth_provider is not None:

        @mcp.custom_route(oauth_provider.approve_path, methods=["GET", "POST"])
        async def oauth_approve(request: Request) -> Response:
            if request.method == "POST":
                return await oauth_provider.handle_approve_post(request)
            return await oauth_provider.handle_approve_get(request)

    if media_signer is not None:

        def _audit_media_fetch(
            request: Request,
            *,
            t0: float,
            attachment: Any,
            content_hash: str,
            message_id: int,
            want_thumb: bool,
        ) -> None:
            if active_audit is None or request.method.upper() != "GET":
                return
            try:
                duration_ms = (time.perf_counter() - t0) * 1000.0
                remote_ip = request.client.host if request.client else None
                agent = resolve_http_media_agent(dict(request.headers), remote_ip=remote_ip)
                media_meta = attachment.to_metadata_dict()
                media_meta["content_hash"] = content_hash
                mime = attachment.mime_type or "application/octet-stream"
                sz = attachment.size_bytes or len(attachment.data or b"")
                thumb_tag = " (thumbnail)" if attachment.is_thumbnail else ""
                active_audit.record(
                    agent=agent,
                    kind="media",
                    action="media_url_fetch",
                    arguments={
                        "message_id": message_id,
                        "content_hash": content_hash,
                        "thumbnail": want_thumb,
                    },
                    response_json=json.dumps({"media_metadata": media_meta}, ensure_ascii=False, default=str),
                    response_summary=f"{mime}{thumb_tag} · {sz:,} B · {attachment.chat_name or ''}".rstrip(" ·"),
                    response_bytes=sz,
                    items_returned=1,
                    duration_ms=duration_ms,
                    status="ok",
                )
            except Exception:
                logger.debug("Audit logging failed for media_url_fetch", exc_info=True)

        def _is_initial_fetch(request: Request) -> bool:
            # Players re-request byte ranges while seeking; audit only the first fetch.
            rng = (request.headers.get("range") or "").replace(" ", "").lower()
            return not rng or rng.startswith("bytes=0-")

        def _parse_exp_param(request: Request) -> tuple[int | None, JSONResponse | None]:
            raw_exp = request.query_params.get("exp")
            if raw_exp is None or raw_exp == "":
                return None, None
            try:
                return int(raw_exp), None
            except ValueError:
                return None, JSONResponse({"error": "Invalid exp parameter"}, status_code=400)

        def _build_media_response(
            request: Request,
            *,
            attachment: Any,
            filename: str,
            content_hash: str,
        ) -> Response:
            etag = f'"{content_hash}"'
            headers = {
                "Cache-Control": "private, no-cache",
                "ETag": etag,
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
            if_none_match = (request.headers.get("if-none-match") or "").strip()
            if if_none_match and (if_none_match == etag or if_none_match == f"W/{etag}"):
                return Response(status_code=304, headers=headers)
            return attachment_response(attachment, filename=filename, headers=headers)

        async def serve_content_signed_media(request: Request) -> Response:
            t0 = time.perf_counter()
            chash = (request.path_params.get("content_hash") or "").lower()
            sig = request.path_params.get("sig", "")
            if not is_valid_content_hash(chash):
                return JSONResponse({"error": "Invalid content hash"}, status_code=400)

            exp_val, exp_err = _parse_exp_param(request)
            if exp_err is not None:
                return exp_err

            valid, reason = media_signer.verify_content(
                content_hash=chash,
                sig=sig,
                exp=exp_val,
            )
            if not valid:
                return JSONResponse({"error": "Forbidden", "detail": reason}, status_code=403)

            # Enforce revocation BEFORE ETag 304 so revoking kills access immediately
            if active_audit is not None and active_audit.is_media_revoked(content_hash=chash):
                return JSONResponse(
                    {"error": "Forbidden", "detail": "Media URL has been revoked"},
                    status_code=403,
                )

            sources: list[tuple[int, bool]] = []
            if active_audit is not None:
                sources.extend(active_audit.lookup_media_blob_sources(chash))
            for pair in media_signer.lookup_content_sources(chash):
                if pair not in sources:
                    sources.append(pair)

            attachment = None
            matched_mid = 0
            matched_thumb = False
            for src_mid, src_thumb in sources:
                try:
                    cand = repo.get_media(
                        message_id=src_mid,
                        thumbnail=src_thumb,
                        allow_thumbnail_fallback=True,
                        read_data=False,
                    )
                except ValueError:
                    continue
                if cand.status == "ok" and attachment_content_hash(cand) == chash:
                    attachment = cand
                    matched_mid = src_mid
                    matched_thumb = src_thumb
                    break

            if attachment is None:
                return JSONResponse({"error": "Media unavailable"}, status_code=404)

            mime = attachment.mime_type or "application/octet-stream"
            fname = content_media_filename(
                chash,
                mime_type=mime,
                filename=attachment.filename,
                thumbnail=attachment.is_thumbnail,
            )
            resp = _build_media_response(request, attachment=attachment, filename=fname, content_hash=chash)
            if resp.status_code in (200, 206) and _is_initial_fetch(request):
                _audit_media_fetch(
                    request,
                    t0=t0,
                    attachment=attachment,
                    content_hash=chash,
                    message_id=matched_mid,
                    want_thumb=matched_thumb,
                )
            return resp

        async def serve_signed_media(request: Request) -> Response:
            """Legacy per-message_id v1 signed URL handler (also enforces content-hash revocation)."""
            t0 = time.perf_counter()
            raw_id = request.path_params.get("message_id", "")
            sig = request.path_params.get("sig", "")
            try:
                mid = int(raw_id)
            except ValueError:
                return JSONResponse({"error": "Invalid message_id"}, status_code=400)

            want_thumb = request.query_params.get("thumb", "").lower() in {"1", "true", "yes"}
            exp_val, exp_err = _parse_exp_param(request)
            if exp_err is not None:
                return exp_err

            valid, reason = media_signer.verify(
                message_id=mid,
                sig=sig,
                thumbnail=want_thumb,
                exp=exp_val,
            )
            if not valid:
                return JSONResponse({"error": "Forbidden", "detail": reason}, status_code=403)

            if active_audit is not None and active_audit.is_media_revoked(message_id=mid):
                return JSONResponse(
                    {"error": "Forbidden", "detail": "Media URL has been revoked"},
                    status_code=403,
                )

            try:
                attachment = repo.get_media(
                    message_id=mid,
                    thumbnail=want_thumb,
                    allow_thumbnail_fallback=True,
                    read_data=False,
                )
            except ValueError:
                return JSONResponse({"error": "Not found"}, status_code=404)

            chash = attachment_content_hash(attachment) if attachment.status == "ok" else None
            if chash is None:
                return JSONResponse(
                    {"error": "Media unavailable", "status": attachment.status},
                    status_code=404,
                )

            if active_audit is not None and active_audit.is_media_revoked(content_hash=chash):
                return JSONResponse(
                    {"error": "Forbidden", "detail": "Media URL has been revoked"},
                    status_code=403,
                )

            mime = attachment.mime_type or "application/octet-stream"
            fname = safe_media_filename(
                attachment.filename,
                message_id=mid,
                mime_type=mime,
                thumbnail=attachment.is_thumbnail,
            )
            resp = _build_media_response(request, attachment=attachment, filename=fname, content_hash=chash)
            if resp.status_code in (200, 206) and _is_initial_fetch(request):
                _audit_media_fetch(
                    request,
                    t0=t0,
                    attachment=attachment,
                    content_hash=chash,
                    message_id=mid,
                    want_thumb=want_thumb,
                )
            return resp

        mcp.custom_route("/media/h/{content_hash}/{sig}/{filename}", methods=["GET", "HEAD"])(
            serve_content_signed_media
        )
        mcp.custom_route("/media/h/{content_hash}/{sig}", methods=["GET", "HEAD"])(
            serve_content_signed_media
        )
        mcp.custom_route("/media/{message_id}/{sig}/{filename}", methods=["GET", "HEAD"])(serve_signed_media)
        mcp.custom_route("/media/{message_id}/{sig}", methods=["GET", "HEAD"])(serve_signed_media)

    if active_audit is not None:
        secret_verifier = None
        if oauth_provider is not None and viewer_api_key:

            def secret_verifier(s: str) -> bool:
                return oauth_provider.verify_password(s) or (bool(s) and hmac.compare_digest(s, viewer_api_key))
        elif oauth_provider is not None:
            secret_verifier = oauth_provider.verify_password
        elif viewer_api_key:

            def secret_verifier(s: str) -> bool:
                return bool(s) and hmac.compare_digest(s, viewer_api_key)

        mcp._viewer_guard = register_audit_routes(
            mcp,
            active_audit,
            repo=repo,
            secret_verifier=secret_verifier,
        )
        register_browse_routes(mcp, repo, guard=mcp._viewer_guard)
        register_media_routes(mcp, repo, digester, guard=mcp._viewer_guard)
        register_home_route(mcp, guard=mcp._viewer_guard, oauth_provider=oauth_provider, repo=repo)
    else:
        # Browse UI still useful without audit log (localhost-only when no verifier).
        browse_guard = ViewerAuthGuard(secret_verifier=None, allow_remote=False)
        if viewer_api_key:
            browse_guard.add_secret_verifier(lambda s, key=viewer_api_key: bool(s) and hmac.compare_digest(s, key))
        if oauth_provider is not None:
            browse_guard.add_secret_verifier(oauth_provider.verify_password)
        register_browse_routes(mcp, repo, guard=browse_guard)
        register_media_routes(mcp, repo, digester, guard=browse_guard)
        register_home_route(mcp, guard=browse_guard, oauth_provider=oauth_provider, repo=repo)
        mcp._viewer_guard = browse_guard

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Find chats by name, phone or JID, newest activity first. All excludes status. "
            f"Groups show up to {CHAT_MEMBER_LIMIT} other active members with IDs plus remaining count. Previews give the latest substantive "
            f"message and up to {CHAT_PREVIOUS_LIMIT} earlier ones from the past {CHAT_PREVIOUS_MINUTES} minutes, each ≤{CHAT_PREVIEW_CHARS} characters. "
            f"Set include_preview=false for a directory. Limit {CHATS_MIN}–{CHATS_MAX}. Continue with next_offset."
        ),
    )
    def list_chats(
        query: str | None = None,
        chat_type: str = "all",
        include_archived: bool = True,
        only_unread: bool = False,
        limit: int = CHATS_DEFAULT,
        offset: int = 0,
        include_preview: bool = True,
    ) -> CallToolResult:
        page = repo.list_chats(
            query=query,
            chat_type=chat_type,
            include_archived=include_archived,
            only_unread=only_unread,
            include_preview=include_preview,
            limit=limit,
            offset=offset,
        )
        return _result("list_chats", page)

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Provide chat_id or jid for chat details, stored counts, dates and group participants."
        ),
    )
    def get_chat_info(
        chat_id: int | None = None,
        jid: str | None = None,
    ) -> CallToolResult:
        return _result("get_chat_info", repo.get_chat_info(chat_id=chat_id, jid=jid))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Read a chat by chat_id or jid. Returns chronological messages with attachment descriptions. "
            "Pages start at the newest unless oldest_first. Sender accepts name, phone, JID or 'me'. "
            f"Dates are inclusive ISO 8601. Use #N as message_id=N with get_media. Limit {MESSAGES_MIN}–{MESSAGES_MAX}."
        ),
    )
    def get_messages(
        chat_id: int | None = None,
        jid: str | None = None,
        limit: int = MESSAGES_DEFAULT,
        offset: int = 0,
        after: str | None = None,
        before: str | None = None,
        sender: str | None = None,
        include_system: bool = False,
        oldest_first: bool = False,
    ) -> CallToolResult:
        result = repo.get_messages(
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
        repo.add_chat_headers([result["chat"]])
        return _result("get_messages", digester.attach_to_result(result, include_long=False))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Find messages by text, captions, saved descriptions or filters alone. Scope by chat_id or jid. "
            "Sender accepts name, phone, JID or 'me'. Dates are inclusive ISO 8601. Auto matches all word prefixes "
            "with substring fallback. Use exact_phrase for a phrase or like for substrings inside words and codes. "
            f"Relevance requires full-text search. Includes stored attachment details. Limit {SEARCH_MIN}–{SEARCH_MAX}."
        ),
    )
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
        mode: str = "auto",
        sort: str = "recent",
        limit: int = SEARCH_DEFAULT,
        offset: int = 0,
    ) -> CallToolResult:
        result = repo.search_messages(
            query=query,
            chat_id=chat_id,
            jid=jid,
            sender=sender,
            after=after,
            before=before,
            message_type=message_type,
            starred_only=starred_only,
            exact_phrase=exact_phrase,
            mode=mode,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        repo.add_chat_headers(result["messages"])
        return _result("search_messages", digester.attach_to_result(result, include_long=True))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            f"Read a target message and {CONTEXT_MIN}–{CONTEXT_MAX} messages on each side in chronological order."
        ),
    )
    def get_message_context(
        message_id: int,
        before_count: int = CONTEXT_DEFAULT,
        after_count: int = CONTEXT_DEFAULT,
        include_system: bool = False,
    ) -> CallToolResult:
        result = repo.get_message_context(
            message_id=message_id,
            before_count=before_count,
            after_count=after_count,
            include_system=include_system,
        )
        repo.add_chat_headers([result["chat"]])
        return _result("get_message_context", digester.attach_to_result(result, include_long=False))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Find contacts by name, alias, phone, JID or LID and get direct chat IDs. "
            f"Omit query to list contacts. Limit {CONTACTS_MIN}–{CONTACTS_MAX}."
        ),
    )
    def search_contacts(
        query: str = "",
        limit: int = CONTACTS_DEFAULT,
    ) -> CallToolResult:
        return _result("search_contacts", repo.search_contacts(query=query, limit=limit))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            f"Read the last {RECENT_HOURS_MIN}–{RECENT_HOURS_MAX:g} hours grouped by chat. Limit {RECENT_LIMIT_MIN}–{RECENT_LIMIT_MAX} messages total. "
            "only_unread selects chats with unread messages."
        ),
    )
    def get_recent_activity(
        hours: float = RECENT_HOURS_DEFAULT,
        only_unread: bool = False,
        include_system: bool = False,
        limit: int = RECENT_LIMIT_DEFAULT,
    ) -> CallToolResult:
        result = repo.get_recent_activity(
            hours=hours,
            unread_only=only_unread,
            include_system=include_system,
            limit=limit,
        )
        repo.add_chat_headers(result["chats"])
        return _result("get_recent_activity", digester.attach_to_result(result, include_long=False))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            f"Get counts, date range and {STATS_TOP_CHATS_MIN}–{STATS_TOP_CHATS_MAX} top chats. Inclusive ISO dates filter message counts and rankings."
        ),
    )
    def get_stats(
        top_chats: int = STATS_TOP_CHATS_DEFAULT,
        after: str | None = None,
        before: str | None = None,
    ) -> CallToolResult:
        return _result("get_stats", repo.get_stats(top_chats=top_chats, after=after, before=before))

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Read a local attachment by message_id. No download from WhatsApp. Use thumbnail for a preview. "
            "Images and audio return native blocks. max_dimension limits the image preview in pixels, 0 keeps the original. "
            "Set include_image_content=false to skip image bytes. Text and Office files may include extracted text. "
            f"include_binary_base64 controls other binary files. Inline limit {MEDIA_INLINE_MIN_BYTES // 1024} KiB–{HARD_MAX_MEDIA_BYTES // 1048576} MiB. "
            + ("Show photos using the returned signed link." if media_signer else "Public links are off.")
        ),
    )
    def get_media(
        message_id: int,
        thumbnail: bool = False,
        allow_thumbnail_fallback: bool = True,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        include_binary_base64: bool = True,
        max_dimension: int = DEFAULT_INLINE_MAX_DIMENSION,
        original_resolution: bool = False,
        include_image_content: bool = True,
    ) -> CallToolResult:
        try:
            attachment = repo.get_media(
                message_id=message_id,
                thumbnail=thumbnail,
                allow_thumbnail_fallback=allow_thumbnail_fallback,
                max_bytes=max_bytes,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        meta = attachment.to_metadata_dict()
        repo.add_chat_headers([meta])
        cached_digest = digester.lookup(message_id)
        if cached_digest is not None:
            meta["digest"] = cached_digest["short"]
        mime = attachment.mime_type or "application/octet-stream"
        is_inline_image = mime in INLINE_IMAGE_MIME_TYPES

        # Compute SHA-256 content hash so identical photos across chats share one canonical URL
        content_hash: str | None = None
        if attachment.data is not None:
            content_hash = sha256_bytes(attachment.data)
        elif attachment.local_path and attachment.status == "too_large":
            try:
                lp = Path(attachment.local_path)
                if lp.is_file():
                    content_hash = sha256_file(lp)
            except OSError:
                content_hash = None

        if content_hash is not None:
            meta["content_hash"] = content_hash
            if media_signer is not None:
                media_signer.register_content_source(
                    content_hash,
                    message_id=message_id,
                    is_thumbnail=attachment.is_thumbnail,
                )
            if active_audit is not None:
                try:
                    active_audit.register_media_blob(
                        content_hash,
                        message_id=message_id,
                        is_thumbnail=attachment.is_thumbnail,
                        mime_type=mime,
                        filename=attachment.filename,
                        size_bytes=attachment.size_bytes,
                    )
                except Exception:
                    logger.debug("Failed to register media_blob", exc_info=True)

        # Mint a persistent content-addressed signed URL whenever HTTP media serving is enabled
        can_serve_http = (
            media_signer is not None
            and content_hash is not None
            and (
                (attachment.status == "ok" and attachment.data is not None)
                or (attachment.status == "too_large" and attachment.full_media_downloaded)
            )
        )
        media_url: str | None = None
        is_revoked = active_audit is not None and active_audit.is_media_revoked(
            message_id=message_id,
            content_hash=content_hash,
        )
        if can_serve_http and media_signer is not None and content_hash is not None and not is_revoked:
            media_url, expires_at = media_signer.mint_content_url(
                content_hash=content_hash,
                filename=attachment.filename,
                mime_type=mime,
                thumbnail=attachment.is_thumbnail,
            )
            meta["media_url"] = media_url
            if expires_at is not None:
                meta["media_url_expires_at"] = expires_at
        elif is_revoked:
            meta["media_url_revoked"] = True

        # Prepare inline vision preview (optionally downscaled for speed; media_url always has full-res original)
        inline_image_bytes: bytes | None = None
        inline_image_mime: str = mime
        if (
            attachment.status == "ok"
            and is_inline_image
            and attachment.data is not None
            and include_image_content
        ):
            if not original_resolution and max_dimension > 0:
                preview_bytes, preview_mime, was_resized = resize_image_for_preview(
                    attachment.data, mime, max_dimension=max_dimension
                )
                inline_image_bytes = preview_bytes
                inline_image_mime = preview_mime
                if was_resized:
                    meta["inline_preview_resized"] = True
                    meta["inline_preview_bytes"] = len(preview_bytes)
                    meta["inline_preview_max_dimension"] = max_dimension
            else:
                inline_image_bytes = attachment.data

        blocks: list[ContentBlock] = []
        if attachment.status != "ok":
            return _result("get_media", {"media_metadata": meta, "blocks": []})

        if is_inline_image and inline_image_bytes is not None:
            blocks.append(
                ImageContent(
                    type="image",
                    data=base64.b64encode(inline_image_bytes).decode("ascii"),
                    mime_type=inline_image_mime,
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
        elif not is_inline_image:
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

        source = {"media_metadata": meta, "blocks": describe_blocks(blocks)}
        return _result("get_media", source, blocks)

    @mcp.resource(
        "whatsapp://chats",
        mime_type="application/json",
        description=cleandoc(f"""Top {RESOURCE_CHATS_LIMIT} most recently active WhatsApp conversations."""),
    )
    def resource_recent_chats() -> str:
        return json.dumps(repo.list_chats(limit=RESOURCE_CHATS_LIMIT), separators=(",", ":"), ensure_ascii=False)

    @mcp.resource("whatsapp://stats", mime_type="application/json")
    def resource_stats() -> str:
        """Overview statistics for the local WhatsApp database."""
        return json.dumps(repo.get_stats(top_chats=RESOURCE_STATS_TOP_CHATS), indent=2, ensure_ascii=False)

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

    mcp.media_digester = digester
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

    # Outermost: never expose human dashboards via Cloudflare / ngrok / any reverse proxy.
    app = LocalhostOnlyUIMiddleware(app)

    return app
