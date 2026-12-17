"""Persistent SQLite audit logging and agent identification for whatsapp-mcp."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from whatsapp_mcp.limits import (
    AUDIT_EXPORT_DEFAULT,
    AUDIT_EXPORT_MAX,
    AUDIT_GALLERY_DEFAULT,
    AUDIT_GALLERY_MAX,
    AUDIT_LIST_DEFAULT,
    AUDIT_LIST_MAX,
    AUDIT_STORED_RESPONSE_CHARS,
)

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context

    from whatsapp_mcp.oauth import LocalOAuthProvider

logger = logging.getLogger(__name__)

DEFAULT_AUDIT_LOG_PATH = Path("~/.config/whatsapp-mcp/audit_log.sqlite").expanduser()
MAX_STORED_RESPONSE_CHARS = AUDIT_STORED_RESPONSE_CHARS
MAX_SNIFF_BODY_BYTES = 16_384  # Only peek tiny JSON-RPC initialize bodies

# Friendly display names for known AI clients / User-Agents / redirect hosts / media proxies
_KNOWN_AGENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"openai[-_\s]?image|oai[-_\s]?image", re.I), "OpenAI Image Proxy"),
    (re.compile(r"chatgpt|openai", re.I), "ChatGPT"),
    (re.compile(r"claude[-_\s]?desktop", re.I), "Claude Desktop"),
    (re.compile(r"claude[-_\s]?code", re.I), "Claude Code"),
    (re.compile(r"claude|anthropic", re.I), "Claude"),
    (re.compile(r"cursor", re.I), "Cursor"),
    (re.compile(r"\bmuse\b", re.I), "Muse"),
    (re.compile(r"windsurf|codeium", re.I), "Windsurf"),
    (re.compile(r"vscode|visual\s*studio\s*code|copilot", re.I), "VS Code"),
    (re.compile(r"mcp[-_\s]?inspector", re.I), "MCP Inspector"),
    (re.compile(r"zed", re.I), "Zed"),
    (re.compile(r"raycast", re.I), "Raycast"),
    (re.compile(r"gemini", re.I), "Gemini"),
    (re.compile(r"perplexity", re.I), "Perplexity"),
    (re.compile(r"goose", re.I), "Goose"),
    (re.compile(r"cline", re.I), "Cline"),
    (re.compile(r"python-httpx|httpx", re.I), "Python (httpx)"),
    (re.compile(r"python-requests", re.I), "Python (requests)"),
    (re.compile(r"\bcurl/", re.I), "curl"),
)

_BROWSER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"edg/", re.I), "Browser (Edge)"),
    (re.compile(r"firefox/", re.I), "Browser (Firefox)"),
    (re.compile(r"chrome/|crios/", re.I), "Browser (Chrome)"),
    (re.compile(r"safari/", re.I), "Browser (Safari)"),
)


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else ts
    return datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _friendly_agent_name(*candidates: str | None) -> str | None:
    for raw in candidates:
        if not raw:
            continue
        text = raw.strip()
        if not text:
            continue
        for pattern, friendly in _KNOWN_AGENT_PATTERNS:
            if pattern.search(text):
                return friendly
    return None


def _short_token_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


@dataclass(frozen=True)
class AgentIdentity:
    agent_id: str
    agent_name: str
    source: str  # "header" | "oauth" | "mcp_client_info" | "user_agent" | "stdio" | "unknown"
    meta: dict[str, Any]


class ClientInfoCache:
    """Thread-safe bounded cache mapping HTTP client keys to MCP initialize clientInfo."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max = max_entries
        self._lock = threading.Lock()
        self._data: OrderedDict[str, dict[str, str]] = OrderedDict()

    def remember(self, keys: list[str], info: dict[str, str]) -> None:
        if not keys or not info:
            return
        with self._lock:
            for key in keys:
                if not key:
                    continue
                self._data[key] = dict(info)
                self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def lookup(self, keys: list[str]) -> dict[str, str] | None:
        with self._lock:
            for key in keys:
                if not key:
                    continue
                hit = self._data.get(key)
                if hit is not None:
                    self._data.move_to_end(key)
                    return dict(hit)
        return None


def _http_client_cache_keys(headers: dict[str, str], remote_ip: str | None = None) -> list[str]:
    keys: list[str] = []
    sess = headers.get("mcp-session-id", "").strip()
    if sess:
        keys.append(f"session:{sess}")
    ua = headers.get("user-agent", "").strip()
    auth = headers.get("authorization", "").strip()
    tok_key: str | None = None
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            tok_key = _short_token_key(tok)
    elif headers.get("x-api-key", "").strip():
        tok_key = _short_token_key(headers["x-api-key"].strip())

    # Combine token + user-agent so multiple agents sharing a static API key never collide
    if tok_key and ua:
        keys.append(f"tok_ua:{tok_key}|{ua}")
    elif tok_key and not ua:
        keys.append(f"tok:{tok_key}")
    if ua:
        ip_part = remote_ip or ""
        keys.append(f"ua:{ua}|{ip_part}")
        keys.append(f"ua:{ua}")
    return keys


class InitializeSnifferMiddleware:
    """Non-intrusive ASGI middleware that captures MCP `initialize` clientInfo on stateless HTTP."""

    def __init__(self, app: ASGIApp, cache: ClientInfoCache, *, mcp_path: str = "/mcp") -> None:
        self.app = app
        self._cache = cache
        self._mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "")
        if method != "POST" or path != self._mcp_path:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        content_len_raw = headers.get("content-length")
        if content_len_raw is not None:
            try:
                if int(content_len_raw) > MAX_SNIFF_BODY_BYTES:
                    await self.app(scope, receive, send)
                    return
            except ValueError:
                pass

        # Buffer small POST body (up to MAX_SNIFF_BODY_BYTES) to check if it's an initialize call,
        # then replay the exact messages unchanged to the downstream MCP app.
        buffered: list[Message] = []
        chunks: list[bytes] = []
        total = 0
        more_body = True
        while more_body and total <= MAX_SNIFF_BODY_BYTES:
            msg = await receive()
            buffered.append(msg)
            if msg["type"] != "http.request":
                break
            chunk = msg.get("body", b"")
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
            more_body = bool(msg.get("more_body", False))

        if not more_body and total <= MAX_SNIFF_BODY_BYTES and chunks:
            try:
                payload = json.loads(b"".join(chunks).decode("utf-8"))
                self._extract_client_info(payload, headers, scope)
            except Exception:
                pass

        idx = 0

        async def replay_receive() -> Message:
            nonlocal idx
            if idx < len(buffered):
                msg = buffered[idx]
                idx += 1
                return msg
            return await receive()

        await self.app(scope, replay_receive, send)

    def _extract_client_info(self, payload: Any, headers: dict[str, str], scope: Scope) -> None:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict) or item.get("method") != "initialize":
                continue
            params = item.get("params")
            if not isinstance(params, dict):
                continue
            ci = params.get("clientInfo")
            if not isinstance(ci, dict):
                continue
            name = str(ci.get("name") or "").strip()
            version = str(ci.get("version") or "").strip()
            if not name:
                continue
            client_tuple = scope.get("client")
            remote_ip = headers.get("x-forwarded-for", "").split(",")[0].strip() or (
                client_tuple[0] if client_tuple else None
            )
            keys = _http_client_cache_keys(headers, remote_ip=remote_ip)
            info = {"name": name}
            if version:
                info["version"] = version
            self._cache.remember(keys, info)


async def resolve_agent_identity(
    context: Context[Any, Any] | None,
    *,
    oauth_provider: LocalOAuthProvider | None = None,
    client_info_cache: ClientInfoCache | None = None,
    oauth_client_cache: dict[str, dict[str, Any]] | None = None,
) -> AgentIdentity:
    """Best-effort identification of which AI agent / MCP client invoked a tool or resource."""
    meta: dict[str, Any] = {}
    headers: dict[str, str] = {}
    transport = "direct"
    remote_ip: str | None = None

    if context is not None:
        try:
            raw_headers = context.headers
            if raw_headers:
                headers = {k.lower(): v for k, v in raw_headers.items()}
                transport = "http"
        except Exception:
            raw_headers = None

        try:
            req = context.request_context.request
            if req is not None:
                transport = "http"
                client = getattr(req, "client", None)
                if client and getattr(client, "host", None):
                    remote_ip = str(client.host)
        except Exception:
            pass

        xff = headers.get("x-forwarded-for", "").split(",")[0].strip()
        if xff:
            remote_ip = xff
        if remote_ip:
            meta["remote_ip"] = remote_ip

        if headers.get("user-agent"):
            meta["user_agent"] = headers["user-agent"]
        if headers.get("origin"):
            meta["origin"] = headers["origin"]
        if headers.get("mcp-session-id"):
            meta["session_id"] = headers["mcp-session-id"]

        # Check MCP session initialize clientInfo (stdio, SSE, stateful HTTP)
        try:
            session = context.session
            if session is not None and transport == "direct":
                transport = "stdio"
            client_params = getattr(session, "client_params", None)
            ci = getattr(client_params, "clientInfo", None) if client_params else None
            if ci is not None:
                if getattr(ci, "name", None):
                    meta["mcp_client_name"] = str(ci.name)
                if getattr(ci, "version", None):
                    meta["mcp_client_version"] = str(ci.version)
        except Exception:
            pass

    meta["transport"] = transport

    # Check cached initialize clientInfo for stateless HTTP
    if "mcp_client_name" not in meta and client_info_cache is not None and headers:
        cached_ci = client_info_cache.lookup(_http_client_cache_keys(headers, remote_ip=remote_ip))
        if cached_ci:
            meta["mcp_client_name"] = cached_ci["name"]
            if cached_ci.get("version"):
                meta["mcp_client_version"] = cached_ci["version"]

    # Check OAuth 2.1 access token & registered client metadata
    access_token = get_access_token()
    oauth_client_id: str | None = None
    oauth_client_name: str | None = None
    oauth_redirect_host: str | None = None
    if access_token is not None and access_token.client_id:
        oauth_client_id = access_token.client_id
        meta["oauth_client_id"] = oauth_client_id
        cached_oauth = oauth_client_cache.get(oauth_client_id) if oauth_client_cache is not None else None
        if cached_oauth is None and oauth_provider is not None:
            try:
                client_obj = await oauth_provider.get_client(oauth_client_id)
                if client_obj is not None:
                    r_host = None
                    if client_obj.redirect_uris:
                        r_host = urlparse(str(client_obj.redirect_uris[0])).netloc or None
                    cached_oauth = {
                        "client_name": client_obj.client_name,
                        "redirect_host": r_host,
                        "client_uri": str(client_obj.client_uri) if client_obj.client_uri else None,
                    }
                    if oauth_client_cache is not None:
                        oauth_client_cache[oauth_client_id] = cached_oauth
            except Exception:
                cached_oauth = None
        if cached_oauth:
            oauth_client_name = cached_oauth.get("client_name")
            oauth_redirect_host = cached_oauth.get("redirect_host")
            if oauth_client_name:
                meta["oauth_client_name"] = oauth_client_name
            if oauth_redirect_host:
                meta["redirect_host"] = oauth_redirect_host

    # Priority 1: Explicit X-Agent-Name / X-Client-Name header
    explicit_name = (headers.get("x-agent-name") or headers.get("x-client-name") or "").strip()
    if explicit_name:
        meta["explicit_header"] = explicit_name
        slug = re.sub(r"[^a-z0-9._-]+", "-", explicit_name.lower()).strip("-") or "custom"
        return AgentIdentity(
            agent_id=f"header:{slug}",
            agent_name=explicit_name[:80],
            source="header",
            meta=meta,
        )

    # Priority 2: OAuth 2.1 client identity
    if oauth_client_id:
        friendly = _friendly_agent_name(
            oauth_client_name,
            oauth_redirect_host,
            meta.get("mcp_client_name"),
            meta.get("user_agent"),
        )
        display = oauth_client_name or friendly or oauth_redirect_host or f"OAuth Client ({oauth_client_id[:8]})"
        return AgentIdentity(
            agent_id=f"oauth:{oauth_client_id}",
            agent_name=display[:80],
            source="oauth",
            meta=meta,
        )

    # Priority 3: MCP clientInfo (initialize handshake)
    mcp_name = meta.get("mcp_client_name")
    if mcp_name:
        friendly = _friendly_agent_name(mcp_name, meta.get("user_agent"))
        display = friendly or mcp_name
        slug = re.sub(r"[^a-z0-9._-]+", "-", mcp_name.lower()).strip("-") or "mcp"
        return AgentIdentity(
            agent_id=f"mcp:{slug}",
            agent_name=display[:80],
            source="mcp_client_info",
            meta=meta,
        )

    # Priority 4: HTTP User-Agent
    ua = meta.get("user_agent")
    if ua:
        friendly = _friendly_agent_name(ua, meta.get("origin"))
        base_ua = ua.split()[0][:48]
        display = friendly or base_ua
        slug = re.sub(r"[^a-z0-9._-]+", "-", display.lower()).strip("-") or "http"
        return AgentIdentity(
            agent_id=f"ua:{slug}",
            agent_name=display[:80],
            source="user_agent",
            meta=meta,
        )

    # Priority 5: Transport fallback
    if transport == "stdio":
        return AgentIdentity(
            agent_id="stdio:local",
            agent_name="Local MCP Client (stdio)",
            source="stdio",
            meta=meta,
        )

    return AgentIdentity(
        agent_id="unknown",
        agent_name="Unknown Agent",
        source="unknown",
        meta=meta,
    )


def resolve_http_media_agent(headers: dict[str, str], remote_ip: str | None = None) -> AgentIdentity:
    """Identify the caller (image proxy, browser, AI client) fetching a signed /media/ URL."""
    lower = {k.lower(): v for k, v in headers.items()}
    ua = (lower.get("user-agent") or "").strip()
    referer = (lower.get("referer") or "").strip()
    xff = (lower.get("x-forwarded-for") or "").split(",")[0].strip()
    ip = xff or remote_ip

    meta: dict[str, Any] = {"transport": "http-media"}
    if ip:
        meta["remote_ip"] = ip
    if ua:
        meta["user_agent"] = ua
    if referer:
        # Store only scheme + host from referer to avoid leaking query parameters
        parsed_ref = urlparse(referer)
        if parsed_ref.netloc:
            meta["referer_host"] = parsed_ref.netloc

    friendly = _friendly_agent_name(ua, referer)
    if not friendly and ua:
        for pat, label in _BROWSER_PATTERNS:
            if pat.search(ua):
                ref_host = meta.get("referer_host")
                friendly = f"{label} · {ref_host}" if ref_host else label
                break
    if not friendly:
        friendly = (ua.split()[0][:48] if ua else None) or "Media Client"

    slug = re.sub(r"[^a-z0-9._-]+", "-", friendly.lower()).strip("-") or "media"
    return AgentIdentity(
        agent_id=f"media:{slug}",
        agent_name=friendly[:80],
        source="user_agent" if ua else "unknown",
        meta=meta,
    )


def summarize_request(kind: str, action: str, arguments: dict[str, Any]) -> str:
    """Create a concise human-readable summary of what the agent requested."""
    if kind == "resource":
        return str(arguments.get("uri") or action)

    if not arguments:
        return "(default parameters)"

    parts: list[str] = []
    # Highlight the most meaningful parameters first
    preferred_order = (
        "query",
        "chat_id",
        "jid",
        "message_id",
        "sender",
        "message_type",
        "after",
        "before",
        "hours",
        "chat_type",
        "thumbnail",
        "starred_only",
        "only_unread",
        "unread_only",
        "limit",
        "offset",
    )
    seen: set[str] = set()
    for key in preferred_order:
        if key in arguments and arguments[key] is not None and arguments[key] != "":
            val = arguments[key]
            seen.add(key)
            if isinstance(val, str):
                short = val if len(val) <= 48 else val[:45] + "..."
                parts.append(f'{key}="{short}"')
            else:
                parts.append(f"{key}={val}")

    for key, val in arguments.items():
        if key in seen or val is None or val == "":
            continue
        if isinstance(val, str):
            short = val if len(val) <= 40 else val[:37] + "..."
            parts.append(f'{key}="{short}"')
        else:
            parts.append(f"{key}={val}")

    return ", ".join(parts) if parts else "(default parameters)"


def _estimate_b64_decoded_bytes(b64_str: str) -> int:
    pad = b64_str.count("=", -2)
    return max(0, (len(b64_str) * 3) // 4 - pad)


def _summarize_structured_payload(action: str, payload: dict[str, Any]) -> tuple[str, int | None]:
    if action == "list_chats":
        chats = payload.get("chats")
        if isinstance(chats, list):
            total = payload.get("total", len(chats))
            return f"{len(chats)} chats (of {total})", len(chats)
    elif action == "get_messages":
        msgs = payload.get("messages")
        chat = payload.get("chat") or {}
        if isinstance(msgs, list):
            cname = chat.get("name") or f"chat #{chat.get('chat_id', '?')}"
            return f"{len(msgs)} messages · {cname}", len(msgs)
    elif action == "search_messages":
        msgs = payload.get("messages")
        if isinstance(msgs, list):
            q = payload.get("query")
            suffix = f' for "{q[:30]}"' if isinstance(q, str) and q else ""
            return f"{len(msgs)} matches{suffix}", len(msgs)
    elif action == "get_message_context":
        msgs = payload.get("messages")
        chat = payload.get("chat") or {}
        if isinstance(msgs, list):
            cname = chat.get("chat_name") or f"chat #{chat.get('chat_id', '?')}"
            return f"{len(msgs)} context messages · {cname}", len(msgs)
    elif action == "search_contacts":
        contacts = payload.get("contacts")
        if isinstance(contacts, list):
            total = payload.get("total", len(contacts))
            return f"{len(contacts)} contacts (of {total})", len(contacts)
    elif action == "get_recent_activity":
        total_msgs = payload.get("total_messages_returned")
        active = payload.get("active_chat_count")
        if isinstance(total_msgs, int):
            return f"{total_msgs} messages across {active} chats", total_msgs
    elif action == "get_chat_info":
        name = payload.get("name") or payload.get("jid") or "chat"
        cnt = payload.get("stored_message_count")
        extra = f" ({cnt} msgs)" if isinstance(cnt, int) else ""
        return f"Chat info: {name}{extra}", 1
    elif action == "get_stats":
        total_msgs = payload.get("total_messages")
        if isinstance(total_msgs, int):
            return f"Stats: {total_msgs:,} total messages", 1
    return "OK", None


def serialize_and_summarize_response(
    kind: str,
    action: str,
    result: Any,
) -> tuple[str, str, int, int | None]:
    """Convert a tool or resource result into safe JSON + summary + byte size + item count.

    Binary blobs (images, audio, PDFs) are never stored verbatim as multi-MB base64 strings
    inside the SQLite log; instead we store structured metadata (mime_type, size_bytes,
    message_id) while accurately recording the actual response byte size.
    """
    total_bytes = 0
    items_returned: int | None = None

    if isinstance(result, CallToolResult):
        if result.structured_content is not None and not result.is_error:
            raw_json = json.dumps(result.structured_content, ensure_ascii=False, default=str)
            total_bytes = len(raw_json.encode("utf-8"))
            summary, items_returned = _summarize_structured_payload(action, result.structured_content)
            return _cap_json(raw_json), summary, total_bytes, items_returned

        blocks_out: list[dict[str, Any]] = []
        media_meta: dict[str, Any] | None = None
        parsed_first_dict: dict[str, Any] | None = None

        for block in result.content:
            if isinstance(block, TextContent):
                text = block.text
                total_bytes += len(text.encode("utf-8"))
                parsed: Any = None
                if text.startswith("{") or text.startswith("["):
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        parsed = None
                if isinstance(parsed, dict) and parsed_first_dict is None:
                    parsed_first_dict = parsed
                    if action == "get_media":
                        media_meta = parsed
                blocks_out.append({"type": "text", "text": parsed if parsed is not None else text})
            elif isinstance(block, ImageContent):
                bsize = _estimate_b64_decoded_bytes(block.data)
                total_bytes += bsize
                blocks_out.append(
                    {
                        "type": "image",
                        "mime_type": block.mime_type,
                        "size_bytes": bsize,
                        "preview_omitted": True,
                    }
                )
            elif isinstance(block, AudioContent):
                bsize = _estimate_b64_decoded_bytes(block.data)
                total_bytes += bsize
                blocks_out.append(
                    {
                        "type": "audio",
                        "mime_type": block.mime_type,
                        "size_bytes": bsize,
                        "preview_omitted": True,
                    }
                )
            elif isinstance(block, EmbeddedResource):
                res = block.resource
                if isinstance(res, BlobResourceContents):
                    bsize = _estimate_b64_decoded_bytes(res.blob)
                    total_bytes += bsize
                    blocks_out.append(
                        {
                            "type": "resource_blob",
                            "uri": str(res.uri),
                            "mime_type": res.mime_type,
                            "size_bytes": bsize,
                            "preview_omitted": True,
                        }
                    )
                elif isinstance(res, TextResourceContents):
                    total_bytes += len(res.text.encode("utf-8"))
                    blocks_out.append(
                        {
                            "type": "resource_text",
                            "uri": str(res.uri),
                            "mime_type": res.mime_type,
                            "text": res.text,
                        }
                    )
            else:
                dumped = block.model_dump(mode="json") if hasattr(block, "model_dump") else str(block)
                s = json.dumps(dumped, ensure_ascii=False, default=str)
                total_bytes += len(s.encode("utf-8"))
                blocks_out.append({"type": "other", "value": dumped})

        if result.is_error:
            err_text = next((b.text for b in result.content if isinstance(b, TextContent)), "Tool error")
            summary = f"Error: {err_text[:100]}"
            stored_obj: Any = {"is_error": True, "blocks": blocks_out}
        elif action == "get_media" and media_meta is not None:
            status = media_meta.get("status", "ok")
            mime = media_meta.get("mime_type") or media_meta.get("message_type") or "media"
            sz = media_meta.get("size_bytes")
            thumb_tag = " (thumbnail)" if media_meta.get("is_thumbnail") else ""
            resized_tag = ""
            if media_meta.get("inline_preview_resized") and isinstance(
                media_meta.get("inline_preview_bytes"), int
            ):
                resized_tag = f" → preview {_format_bytes(int(media_meta['inline_preview_bytes']))}"
            url_tag = " · link" if media_meta.get("media_url") else ""
            if status == "ok":
                sz_str = f" · {_format_bytes(int(sz))}" if isinstance(sz, int) else ""
                summary = f"{mime}{thumb_tag}{sz_str}{resized_tag}{url_tag}"
                items_returned = 1
            else:
                summary = f"Media {status}: {media_meta.get('note', '')[:80]}".strip()
                items_returned = 0
            stored_obj = {"media_metadata": media_meta, "blocks": blocks_out}
        elif len(blocks_out) == 1 and isinstance(parsed_first_dict, dict):
            summary, items_returned = _summarize_structured_payload(action, parsed_first_dict)
            stored_obj = parsed_first_dict
        else:
            summary = f"{len(blocks_out)} content block(s) · {_format_bytes(total_bytes)}"
            stored_obj = {"blocks": blocks_out}

        raw_json = json.dumps(stored_obj, ensure_ascii=False, default=str)
        return _cap_json(raw_json), summary, total_bytes, items_returned

    # Resource read results: Iterable[ReadResourceContents]
    if kind == "resource" and isinstance(result, (list, tuple)):
        res_items: list[dict[str, Any]] = []
        for entry in result:
            content = getattr(entry, "content", entry)
            mime = getattr(entry, "mime_type", None)
            if isinstance(content, bytes):
                bsize = len(content)
                total_bytes += bsize
                res_items.append(
                    {
                        "type": "binary",
                        "mime_type": mime or "application/octet-stream",
                        "size_bytes": bsize,
                    }
                )
            elif isinstance(content, str):
                total_bytes += len(content.encode("utf-8"))
                parsed = None
                if content.startswith("{") or content.startswith("["):
                    try:
                        parsed = json.loads(content)
                    except json.JSONDecodeError:
                        parsed = None
                res_items.append(
                    {
                        "type": "text",
                        "mime_type": mime or "text/plain",
                        "content": parsed if parsed is not None else content,
                    }
                )
        summary = f"Resource ({len(res_items)} item(s) · {_format_bytes(total_bytes)})"
        raw_json = json.dumps(res_items[0] if len(res_items) == 1 else res_items, ensure_ascii=False, default=str)
        return _cap_json(raw_json), summary, total_bytes, len(res_items)

    raw_json = json.dumps(result, ensure_ascii=False, default=str)
    total_bytes = len(raw_json.encode("utf-8"))
    return _cap_json(raw_json), f"OK · {_format_bytes(total_bytes)}", total_bytes, None


def _cap_json(raw_json: str) -> str:
    if len(raw_json) <= MAX_STORED_RESPONSE_CHARS:
        return raw_json
    preview = raw_json[: MAX_STORED_RESPONSE_CHARS - 256]
    return json.dumps(
        {
            "_truncated": True,
            "_original_chars": len(raw_json),
            "_preview": preview,
        },
        ensure_ascii=False,
    )


class AuditLogger:
    """SQLite-backed audit logger for MCP tool calls and resource reads."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path or DEFAULT_AUDIT_LOG_PATH).expanduser()
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    timestamp_iso TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    agent_source TEXT NOT NULL,
                    agent_meta_json TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    action TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    request_summary TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    response_summary TEXT NOT NULL,
                    response_bytes INTEGER NOT NULL DEFAULT 0,
                    items_returned INTEGER,
                    duration_ms REAL NOT NULL,
                    status TEXT NOT NULL,
                    error_message TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events (timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_agent_ts ON audit_events (agent_id, timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_action_ts ON audit_events (action, timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_status ON audit_events (status);

                CREATE TABLE IF NOT EXISTS revoked_media (
                    message_id INTEGER PRIMARY KEY,
                    revoked_at REAL NOT NULL,
                    revoked_at_iso TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_blobs (
                    content_hash TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    is_thumbnail INTEGER NOT NULL DEFAULT 0,
                    mime_type TEXT,
                    filename TEXT,
                    size_bytes INTEGER,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (content_hash, message_id, is_thumbnail)
                );
                CREATE INDEX IF NOT EXISTS idx_media_blobs_mid ON media_blobs (message_id);

                CREATE TABLE IF NOT EXISTS revoked_hashes (
                    content_hash TEXT PRIMARY KEY,
                    revoked_at REAL NOT NULL,
                    revoked_at_iso TEXT NOT NULL,
                    label TEXT
                );
                """
            )
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def record(
        self,
        *,
        agent: AgentIdentity,
        kind: str,
        action: str,
        arguments: dict[str, Any],
        response_json: str,
        response_summary: str,
        response_bytes: int,
        items_returned: int | None,
        duration_ms: float,
        status: str = "ok",
        error_message: str | None = None,
        timestamp: float | None = None,
    ) -> int:
        ts = time.time() if timestamp is None else timestamp
        ts_iso = _utc_iso(ts)
        req_json = json.dumps(arguments, ensure_ascii=False, default=str)
        req_summary = summarize_request(kind, action, arguments)
        meta_json = json.dumps(agent.meta, ensure_ascii=False, default=str)

        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO audit_events (
                        timestamp, timestamp_iso,
                        agent_id, agent_name, agent_source, agent_meta_json,
                        kind, action,
                        request_json, request_summary,
                        response_json, response_summary,
                        response_bytes, items_returned,
                        duration_ms, status, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        ts_iso,
                        agent.agent_id,
                        agent.agent_name,
                        agent.source,
                        meta_json,
                        kind,
                        action,
                        req_json,
                        req_summary,
                        response_json,
                        response_summary,
                        int(response_bytes),
                        items_returned,
                        round(float(duration_ms), 2),
                        status,
                        error_message,
                    ),
                )
                return int(cur.lastrowid or 0)

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        def _parse_json(raw: str) -> Any:
            try:
                return json.loads(raw)
            except Exception:
                return raw

        return {
            "id": row["id"],
            "timestamp": row["timestamp"],
            "timestamp_iso": row["timestamp_iso"],
            "agent_id": row["agent_id"],
            "agent_name": row["agent_name"],
            "agent_source": row["agent_source"],
            "agent_meta": _parse_json(row["agent_meta_json"]),
            "kind": row["kind"],
            "action": row["action"],
            "request": _parse_json(row["request_json"]),
            "request_summary": row["request_summary"],
            "response": _parse_json(row["response_json"]),
            "response_summary": row["response_summary"],
            "response_bytes": row["response_bytes"],
            "items_returned": row["items_returned"],
            "duration_ms": row["duration_ms"],
            "status": row["status"],
            "error_message": row["error_message"],
        }

    def list_events(
        self,
        *,
        agent_id: str | None = None,
        action: str | None = None,
        status: str | None = None,
        query: str | None = None,
        hours: float | None = None,
        media_only: bool = False,
        limit: int = AUDIT_LIST_DEFAULT,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), AUDIT_LIST_MAX))
        offset = max(0, int(offset))
        where: list[str] = []
        params: list[Any] = []

        if hours is not None and hours > 0:
            cutoff = time.time() - (hours * 3600.0)
            where.append("timestamp >= ?")
            params.append(cutoff)
        if media_only:
            where.append("action IN ('get_media', 'media_url_fetch')")
        if agent_id:
            where.append("agent_id = ?")
            params.append(agent_id)
        if action:
            where.append("action = ?")
            params.append(action)
        if status in ("ok", "error"):
            where.append("status = ?")
            params.append(status)
        if query and query.strip():
            like = f"%{_escape_like(query.strip())}%"
            where.append(
                "(agent_name LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' "
                "OR request_summary LIKE ? ESCAPE '\\' OR request_json LIKE ? ESCAPE '\\' "
                "OR response_summary LIKE ? ESCAPE '\\' OR response_json LIKE ? ESCAPE '\\' "
                "OR COALESCE(error_message, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([like] * 7)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM audit_events {where_sql}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM audit_events
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(rows)) < total,
            "events": [self._row_to_event(r) for r in rows],
        }

    def get_stats(self, *, hours: float | None = None) -> dict[str, Any]:
        """Compute overview KPIs, per-agent breakdowns, tool stats, and activity timeline."""
        now = time.time()
        where_sql = ""
        params: list[Any] = []
        cutoff: float | None = None
        if hours is not None and hours > 0:
            cutoff = now - (hours * 3600.0)
            where_sql = "WHERE timestamp >= ?"
            params = [cutoff]

        with self._connect() as conn:
            ov = conn.execute(
                f"""
                SELECT COUNT(*) AS total_calls,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_calls,
                       SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_calls,
                       COUNT(DISTINCT agent_id) AS active_agents,
                       COALESCE(SUM(COALESCE(items_returned, 0)), 0) AS total_items,
                       COALESCE(SUM(response_bytes), 0) AS total_bytes,
                       AVG(duration_ms) AS avg_duration_ms,
                       MIN(timestamp) AS first_ts,
                       MAX(timestamp) AS last_ts
                FROM audit_events
                {where_sql}
                """,
                params,
            ).fetchone()

            total_calls = int(ov["total_calls"] or 0)
            ok_calls = int(ov["ok_calls"] or 0)
            error_calls = int(ov["error_calls"] or 0)

            # Per-agent aggregation
            agent_rows = conn.execute(
                f"""
                SELECT agent_id,
                       MAX(agent_name) AS agent_name,
                       MAX(agent_source) AS agent_source,
                       COUNT(*) AS calls,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_calls,
                       SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_calls,
                       COALESCE(SUM(COALESCE(items_returned, 0)), 0) AS items_returned,
                       COALESCE(SUM(response_bytes), 0) AS response_bytes,
                       AVG(duration_ms) AS avg_duration_ms,
                       MIN(timestamp) AS first_ts,
                       MAX(timestamp) AS last_ts
                FROM audit_events
                {where_sql}
                GROUP BY agent_id
                ORDER BY calls DESC, last_ts DESC
                """,
                params,
            ).fetchall()

            # Latest agent metadata & name per agent_id
            latest_meta_rows = conn.execute(
                f"""
                SELECT e.agent_id, e.agent_name, e.agent_source, e.agent_meta_json
                FROM audit_events e
                JOIN (
                    SELECT agent_id, MAX(id) AS max_id
                    FROM audit_events
                    {where_sql}
                    GROUP BY agent_id
                ) latest ON e.id = latest.max_id
                """,
                params,
            ).fetchall()
            latest_by_agent = {r["agent_id"]: r for r in latest_meta_rows}

            # Top actions per agent
            agent_action_rows = conn.execute(
                f"""
                SELECT agent_id, action, COUNT(*) AS cnt
                FROM audit_events
                {where_sql}
                GROUP BY agent_id, action
                ORDER BY agent_id, cnt DESC
                """,
                params,
            ).fetchall()
            top_actions_by_agent: dict[str, list[dict[str, Any]]] = {}
            for r in agent_action_rows:
                bucket = top_actions_by_agent.setdefault(r["agent_id"], [])
                if len(bucket) < 5:
                    bucket.append({"action": r["action"], "count": int(r["cnt"])})

            agents: list[dict[str, Any]] = []
            for r in agent_rows:
                aid = r["agent_id"]
                latest = latest_by_agent.get(aid)
                meta_obj: dict[str, Any] = {}
                if latest is not None:
                    try:
                        meta_obj = json.loads(latest["agent_meta_json"])
                    except Exception:
                        meta_obj = {}
                calls = int(r["calls"])
                agents.append(
                    {
                        "agent_id": aid,
                        "agent_name": latest["agent_name"] if latest else r["agent_name"],
                        "agent_source": latest["agent_source"] if latest else r["agent_source"],
                        "calls": calls,
                        "ok_calls": int(r["ok_calls"] or 0),
                        "error_calls": int(r["error_calls"] or 0),
                        "share_pct": round((calls / total_calls) * 100.0, 1) if total_calls else 0.0,
                        "items_returned": int(r["items_returned"] or 0),
                        "response_bytes": int(r["response_bytes"] or 0),
                        "avg_duration_ms": round(float(r["avg_duration_ms"] or 0.0), 1),
                        "first_seen": _utc_iso(r["first_ts"]) if r["first_ts"] is not None else None,
                        "last_seen": _utc_iso(r["last_ts"]) if r["last_ts"] is not None else None,
                        "top_actions": top_actions_by_agent.get(aid, []),
                        "meta": meta_obj,
                    }
                )

            # Overall action breakdown
            action_rows = conn.execute(
                f"""
                SELECT action, kind, COUNT(*) AS calls,
                       SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_calls,
                       AVG(duration_ms) AS avg_duration_ms
                FROM audit_events
                {where_sql}
                GROUP BY action, kind
                ORDER BY calls DESC, action ASC
                """,
                params,
            ).fetchall()
            actions = [
                {
                    "action": r["action"],
                    "kind": r["kind"],
                    "calls": int(r["calls"]),
                    "error_calls": int(r["error_calls"] or 0),
                    "avg_duration_ms": round(float(r["avg_duration_ms"] or 0.0), 1),
                }
                for r in action_rows
            ]

            # Activity timeline buckets (24 buckets across window)
            num_buckets = 24
            if cutoff is not None:
                start_ts = cutoff
                end_ts = now
            elif ov["first_ts"] is not None and ov["last_ts"] is not None:
                start_ts = float(ov["first_ts"])
                end_ts = max(now, float(ov["last_ts"]))
                if end_ts - start_ts < 3600:
                    start_ts = end_ts - 3600
            else:
                start_ts = now - 24 * 3600
                end_ts = now

            span = max(60.0, end_ts - start_ts)
            bucket_sec = span / num_buckets
            buckets: list[dict[str, Any]] = [
                {
                    "start_ts": start_ts + i * bucket_sec,
                    "start_iso": _utc_iso(start_ts + i * bucket_sec),
                    "end_iso": _utc_iso(start_ts + (i + 1) * bucket_sec),
                    "total": 0,
                    "by_agent": {},
                }
                for i in range(num_buckets)
            ]

            ts_rows = conn.execute(
                f"SELECT timestamp, agent_id FROM audit_events {where_sql}", params
            ).fetchall()
            for r in ts_rows:
                idx = int((float(r["timestamp"]) - start_ts) / bucket_sec)
                idx = max(0, min(num_buckets - 1, idx))
                b = buckets[idx]
                b["total"] += 1
                aid = r["agent_id"]
                b["by_agent"][aid] = b["by_agent"].get(aid, 0) + 1

        return {
            "hours": hours,
            "generated_at": _utc_iso(now),
            "db_path": str(self.db_path),
            "overview": {
                "total_calls": total_calls,
                "ok_calls": ok_calls,
                "error_calls": error_calls,
                "success_rate": round((ok_calls / total_calls) * 100.0, 1) if total_calls else 100.0,
                "active_agents": int(ov["active_agents"] or 0),
                "total_items_returned": int(ov["total_items"] or 0),
                "total_response_bytes": int(ov["total_bytes"] or 0),
                "avg_duration_ms": round(float(ov["avg_duration_ms"] or 0.0), 1),
                "first_event": _utc_iso(ov["first_ts"]) if ov["first_ts"] is not None else None,
                "last_event": _utc_iso(ov["last_ts"]) if ov["last_ts"] is not None else None,
            },
            "agents": agents,
            "actions": actions,
            "timeline": buckets,
        }

    def _extract_event_media_refs(self, request_json: str, response_json: str) -> tuple[int | None, str | None]:
        mid: int | None = None
        chash: str | None = None
        try:
            resp = json.loads(response_json)
        except Exception:
            resp = None
        if isinstance(resp, dict):
            meta = resp.get("media_metadata") if isinstance(resp.get("media_metadata"), dict) else resp
            if isinstance(meta, dict):
                if isinstance(meta.get("message_id"), int):
                    mid = meta["message_id"]
                if isinstance(meta.get("content_hash"), str) and meta["content_hash"]:
                    chash = meta["content_hash"]
        try:
            req = json.loads(request_json)
        except Exception:
            req = None
        if isinstance(req, dict):
            if mid is None:
                raw_mid = req.get("message_id")
                if isinstance(raw_mid, int):
                    mid = raw_mid
                elif isinstance(raw_mid, str) and raw_mid.isdigit():
                    mid = int(raw_mid)
            if chash is None and isinstance(req.get("content_hash"), str) and req["content_hash"]:
                chash = req["content_hash"]
        return mid, chash

    def register_media_blob(
        self,
        content_hash: str,
        *,
        message_id: int,
        is_thumbnail: bool = False,
        mime_type: str | None = None,
        filename: str | None = None,
        size_bytes: int | None = None,
    ) -> None:
        """Persist content_hash -> (message_id, is_thumbnail) mapping for content-addressed serving & revocation."""
        if not content_hash:
            return
        now = time.time()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO media_blobs (
                        content_hash, message_id, is_thumbnail, mime_type, filename, size_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        content_hash,
                        int(message_id),
                        1 if is_thumbnail else 0,
                        mime_type,
                        filename,
                        int(size_bytes) if size_bytes is not None else None,
                        now,
                    ),
                )

    def lookup_media_blob_sources(self, content_hash: str) -> list[tuple[int, bool]]:
        """Return all known (message_id, is_thumbnail) sources for a content_hash (newest first)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT message_id, is_thumbnail
                FROM media_blobs
                WHERE content_hash = ?
                ORDER BY is_thumbnail ASC, created_at DESC
                """,
                (content_hash,),
            ).fetchall()
        return [(int(r["message_id"]), bool(r["is_thumbnail"])) for r in rows]

    def lookup_hashes_for_message(self, message_id: int) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT content_hash FROM media_blobs WHERE message_id = ?",
                (int(message_id),),
            ).fetchall()
        return [str(r["content_hash"]) for r in rows]

    def is_media_revoked(
        self,
        *,
        message_id: int | None = None,
        content_hash: str | None = None,
    ) -> bool:
        """Return True if the content_hash OR message_id (or any hash linked to it) has been revoked."""
        with self._connect() as conn:
            if content_hash:
                if conn.execute(
                    "SELECT 1 FROM revoked_hashes WHERE content_hash = ?",
                    (content_hash,),
                ).fetchone():
                    return True
            if message_id is not None:
                mid = int(message_id)
                if conn.execute(
                    "SELECT 1 FROM revoked_media WHERE message_id = ?",
                    (mid,),
                ).fetchone():
                    return True
                if conn.execute(
                    """
                    SELECT 1 FROM media_blobs b
                    JOIN revoked_hashes r ON r.content_hash = b.content_hash
                    WHERE b.message_id = ?
                    LIMIT 1
                    """,
                    (mid,),
                ).fetchone():
                    return True
        return False

    def _collect_linked_refs(
        self,
        conn: sqlite3.Connection,
        *,
        content_hash: str | None = None,
        message_id: int | None = None,
        extra_hashes: list[str] | None = None,
    ) -> tuple[set[str], set[int]]:
        hashes: set[str] = set()
        mids: set[int] = set()
        if content_hash:
            hashes.add(content_hash)
        for h in extra_hashes or ():
            if h:
                hashes.add(h)
        if message_id is not None:
            mids.add(int(message_id))

        # Expand transitively through media_blobs so identical photos across chats are all covered
        changed = True
        while changed:
            changed = False
            if hashes:
                ph = ",".join("?" for _ in hashes)
                for row in conn.execute(
                    f"SELECT DISTINCT message_id FROM media_blobs WHERE content_hash IN ({ph})",
                    list(hashes),
                ).fetchall():
                    m = int(row["message_id"])
                    if m not in mids:
                        mids.add(m)
                        changed = True
            if mids:
                ph = ",".join("?" for _ in mids)
                for row in conn.execute(
                    f"SELECT DISTINCT content_hash FROM media_blobs WHERE message_id IN ({ph})",
                    list(mids),
                ).fetchall():
                    h = str(row["content_hash"])
                    if h not in hashes:
                        hashes.add(h)
                        changed = True
        return hashes, mids

    def delete_and_revoke_media(
        self,
        *,
        content_hash: str | None = None,
        message_id: int | None = None,
        extra_hashes: list[str] | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        """Revoke a media item's public link everywhere it appears and remove its audit log entries."""
        now = time.time()
        now_iso = _utc_iso(now)
        with self._lock:
            with self._connect() as conn:
                hashes, mids = self._collect_linked_refs(
                    conn,
                    content_hash=content_hash,
                    message_id=message_id,
                    extra_hashes=extra_hashes,
                )

                # Also scan media audit events to pick up any other message_ids sharing the same content_hash
                rows = conn.execute(
                    """
                    SELECT id, request_json, response_json
                    FROM audit_events
                    WHERE action IN ('get_media', 'media_url_fetch')
                    """
                ).fetchall()

                event_refs: list[tuple[int, int | None, str | None]] = []
                for r in rows:
                    ev_mid, ev_hash = self._extract_event_media_refs(r["request_json"], r["response_json"])
                    event_refs.append((int(r["id"]), ev_mid, ev_hash))
                    if (ev_hash and ev_hash in hashes) or (ev_mid is not None and ev_mid in mids):
                        if ev_hash:
                            hashes.add(ev_hash)
                        if ev_mid is not None:
                            mids.add(ev_mid)

                ids_to_delete = [
                    ev_id
                    for ev_id, ev_mid, ev_hash in event_refs
                    if (ev_hash and ev_hash in hashes) or (ev_mid is not None and ev_mid in mids)
                ]

                deleted = 0
                if ids_to_delete:
                    for i in range(0, len(ids_to_delete), 500):
                        chunk = ids_to_delete[i : i + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        cur = conn.execute(
                            f"DELETE FROM audit_events WHERE id IN ({placeholders})",
                            chunk,
                        )
                        deleted += int(cur.rowcount or 0)

                for h in hashes:
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_hashes (content_hash, revoked_at, revoked_at_iso, label) VALUES (?, ?, ?, ?)",
                        (h, now, now_iso, label),
                    )
                for m in mids:
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_media (message_id, revoked_at, revoked_at_iso) VALUES (?, ?, ?)",
                        (m, now, now_iso),
                    )

        return {
            "deleted_events": deleted,
            "revoked": True,
            "revoked_hashes": sorted(hashes),
            "revoked_message_ids": sorted(mids),
        }

    def unrevoke_media(
        self,
        *,
        content_hash: str | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Restore a previously revoked content_hash / message_id (and any linked references)."""
        with self._lock:
            with self._connect() as conn:
                hashes, mids = self._collect_linked_refs(
                    conn,
                    content_hash=content_hash,
                    message_id=message_id,
                )
                removed = 0
                if hashes:
                    ph = ",".join("?" for _ in hashes)
                    cur = conn.execute(
                        f"DELETE FROM revoked_hashes WHERE content_hash IN ({ph})",
                        list(hashes),
                    )
                    removed += int(cur.rowcount or 0)
                if mids:
                    ph = ",".join("?" for _ in mids)
                    cur = conn.execute(
                        f"DELETE FROM revoked_media WHERE message_id IN ({ph})",
                        list(mids),
                    )
                    removed += int(cur.rowcount or 0)
                return removed > 0

    def list_revoked_media(self) -> list[dict[str, Any]]:
        """List revoked media items (deduplicated by content_hash, plus any legacy hashless message_ids)."""
        with self._connect() as conn:
            hash_rows = conn.execute(
                "SELECT content_hash, revoked_at, revoked_at_iso, label FROM revoked_hashes ORDER BY revoked_at DESC"
            ).fetchall()
            mid_to_hashes: dict[int, set[str]] = {}
            hash_to_mids: dict[str, list[int]] = {}
            for b in conn.execute("SELECT content_hash, message_id FROM media_blobs").fetchall():
                h = str(b["content_hash"])
                m = int(b["message_id"])
                mid_to_hashes.setdefault(m, set()).add(h)
                hash_to_mids.setdefault(h, []).append(m)

            mid_rows = conn.execute(
                "SELECT message_id, revoked_at, revoked_at_iso FROM revoked_media ORDER BY revoked_at DESC"
            ).fetchall()

        revoked_hash_set = {str(r["content_hash"]) for r in hash_rows}
        items: list[dict[str, Any]] = []
        for r in hash_rows:
            h = str(r["content_hash"])
            items.append(
                {
                    "content_hash": h,
                    "message_ids": sorted(set(hash_to_mids.get(h, []))),
                    "label": r["label"] or f"sha256:{h[:12]}",
                    "revoked_at": float(r["revoked_at"]),
                    "revoked_at_iso": r["revoked_at_iso"],
                }
            )
        for r in mid_rows:
            m = int(r["message_id"])
            if mid_to_hashes.get(m, set()) & revoked_hash_set:
                continue  # Already represented by its content_hash entry
            items.append(
                {
                    "content_hash": None,
                    "message_id": m,
                    "message_ids": [m],
                    "label": f"Message #{m}",
                    "revoked_at": float(r["revoked_at"]),
                    "revoked_at_iso": r["revoked_at_iso"],
                }
            )
        items.sort(key=lambda x: x["revoked_at"], reverse=True)
        return items

    def list_media_gallery(
        self,
        *,
        hours: float | None = None,
        query: str | None = None,
        media_type: str | None = None,
        limit: int = AUDIT_GALLERY_DEFAULT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Aggregate accessed media deduplicated by content_hash (falling back to message_id)."""
        cutoff = (time.time() - hours * 3600.0) if (hours is not None and hours > 0) else None
        with self._connect() as conn:
            revoked_hash_set = {
                str(r["content_hash"])
                for r in conn.execute("SELECT content_hash FROM revoked_hashes").fetchall()
            }
            revoked_mid_set = {
                int(r["message_id"])
                for r in conn.execute("SELECT message_id FROM revoked_media").fetchall()
            }
            # Map known message_id -> content_hash (preferring full-res over thumbnail)
            mid_to_hash: dict[int, str] = {}
            for b in conn.execute(
                "SELECT message_id, content_hash, is_thumbnail FROM media_blobs ORDER BY is_thumbnail ASC, created_at DESC"
            ).fetchall():
                m = int(b["message_id"])
                if m not in mid_to_hash:
                    mid_to_hash[m] = str(b["content_hash"])

            rows = conn.execute(
                """
                SELECT timestamp, timestamp_iso, agent_id, agent_name, action, request_json, response_json
                FROM audit_events
                WHERE action IN ('get_media', 'media_url_fetch') AND status = 'ok'
                ORDER BY timestamp DESC, id DESC
                """
            ).fetchall()

        all_time_keys: set[str] = set()
        by_key: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                resp = json.loads(row["response_json"])
            except Exception:
                continue
            if not isinstance(resp, dict):
                continue
            meta = resp.get("media_metadata") if isinstance(resp.get("media_metadata"), dict) else resp
            if not isinstance(meta, dict):
                continue
            if meta.get("status") not in (None, "ok"):
                continue

            mid, chash = self._extract_event_media_refs(row["request_json"], row["response_json"])
            if chash is None and mid is not None:
                chash = mid_to_hash.get(mid)
            if mid is None and chash is None:
                continue

            group_key = f"h:{chash}" if chash else f"m:{mid}"
            all_time_keys.add(group_key)
            if cutoff is not None and float(row["timestamp"]) < cutoff:
                continue

            entry = by_key.get(group_key)
            if entry is None:
                entry = {
                    "media_key": group_key,
                    "content_hash": chash,
                    "message_id": mid,
                    "message_ids": [],
                    "chat_name": meta.get("chat_name"),
                    "chat_names": [],
                    "sender_name": meta.get("sender_name"),
                    "message_type": meta.get("message_type") or "media",
                    "mime_type": meta.get("mime_type"),
                    "filename": meta.get("filename"),
                    "caption": meta.get("caption"),
                    "size_bytes": meta.get("size_bytes"),
                    "is_thumbnail": bool(meta.get("is_thumbnail")),
                    "media_url": meta.get("media_url"),
                    "revoked": bool(
                        (chash and chash in revoked_hash_set)
                        or (mid is not None and mid in revoked_mid_set)
                    ),
                    "last_accessed": row["timestamp_iso"],
                    "tool_calls": 0,
                    "url_fetches": 0,
                    "agents": [],
                }
                by_key[group_key] = entry

            if mid is not None:
                if entry["message_id"] is None:
                    entry["message_id"] = mid
                if mid not in entry["message_ids"]:
                    entry["message_ids"].append(mid)
                if mid in revoked_mid_set:
                    entry["revoked"] = True

            cname = meta.get("chat_name")
            if cname and cname not in entry["chat_names"]:
                entry["chat_names"].append(cname)

            # Enrich missing fields from older events (e.g. media_url minted on get_media)
            for key in ("chat_name", "sender_name", "mime_type", "filename", "caption", "size_bytes", "media_url"):
                if not entry.get(key) and meta.get(key):
                    entry[key] = meta[key]
            if not meta.get("is_thumbnail"):
                entry["is_thumbnail"] = False

            if row["action"] == "media_url_fetch":
                entry["url_fetches"] += 1
            else:
                entry["tool_calls"] += 1

            aname = row["agent_name"]
            if aname and aname not in entry["agents"]:
                entry["agents"].append(aname)

        items = list(by_key.values())
        revoked_count = len(self.list_revoked_media())

        # Optional media category filter
        mtype = (media_type or "").strip().lower()
        if mtype == "image":
            items = [
                it for it in items
                if (it.get("mime_type") or "").lower().startswith("image/")
                or (it.get("message_type") or "").lower() in ("image", "sticker")
            ]
        elif mtype == "audio":
            items = [
                it for it in items
                if (it.get("mime_type") or "").lower().startswith("audio/")
                or (it.get("message_type") or "").lower() == "audio"
            ]
        elif mtype == "video":
            items = [
                it for it in items
                if (it.get("mime_type") or "").lower().startswith("video/")
                or (it.get("message_type") or "").lower() == "video"
            ]
        elif mtype == "other":
            items = [
                it for it in items
                if not (
                    (it.get("mime_type") or "").lower().startswith(("image/", "audio/", "video/"))
                    or (it.get("message_type") or "").lower() in ("image", "sticker", "audio", "video")
                )
            ]

        # Optional text search
        q = (query or "").strip().lower()
        if q:
            items = [
                it
                for it in items
                if q in (it.get("content_hash") or "").lower()
                or any(q in str(m) for m in it.get("message_ids") or [])
                or any(q in c.lower() for c in it.get("chat_names") or [])
                or q in (it.get("chat_name") or "").lower()
                or q in (it.get("sender_name") or "").lower()
                or q in (it.get("caption") or "").lower()
                or q in (it.get("filename") or "").lower()
                or q in (it.get("mime_type") or "").lower()
                or any(q in a.lower() for a in it.get("agents") or [])
            ]

        total = len(items)
        eff_offset = max(0, int(offset))
        raw_limit = int(limit)
        if raw_limit <= 0:
            page = items[eff_offset:]
            eff_limit = len(page)
        else:
            eff_limit = min(raw_limit, AUDIT_GALLERY_MAX)
            page = items[eff_offset : eff_offset + eff_limit]

        return {
            "items": page,
            "total": total,
            "total_all_time": len(all_time_keys),
            "revoked_count": revoked_count,
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": (eff_offset + len(page)) < total,
        }

    def export_events(self, *, hours: float | None = None, limit: int = AUDIT_EXPORT_DEFAULT) -> list[dict[str, Any]]:
        where_sql = ""
        params: list[Any] = []
        if hours is not None and hours > 0:
            where_sql = "WHERE timestamp >= ?"
            params = [time.time() - hours * 3600.0]
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_events {where_sql} ORDER BY timestamp DESC, id DESC LIMIT ?",
                [*params, max(1, min(limit, AUDIT_EXPORT_MAX))],
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def clear(self) -> int:
        with self._lock:
            with self._connect() as conn:
                count = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
                conn.execute("DELETE FROM audit_events")
                return int(count)
