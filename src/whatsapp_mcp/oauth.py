"""Self-hosted OAuth 2.1 provider with passphrase approval for whatsapp-mcp.

Implements the MCP OAuth 2.1 specification (PKCE, Dynamic Client Registration,
Protected Resource Metadata, token rotation, and revocation) without requiring
any external identity provider or putting secrets in URLs.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

DEFAULT_OAUTH_STATE_PATH = Path("~/.config/whatsapp-mcp/oauth_state.sqlite").expanduser()
DEFAULT_ACCESS_TOKEN_TTL = 24 * 3600  # 24 hours
DEFAULT_REFRESH_TOKEN_TTL = 90 * 24 * 3600  # 90 days
PENDING_AUTH_TTL = 300  # 5 minutes
AUTH_CODE_TTL = 300  # 5 minutes
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_WINDOW_SECONDS = 300

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Note: omit `form-action` because Chromium/Safari enforce it on 302 redirects
    # after form POST, which breaks OAuth redirects to external callback URLs (e.g. chatgpt.com).
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    ),
}


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_url(url: str) -> str:
    return url.rstrip("/")


@dataclass
class _PendingAuth:
    request_id: str
    client_id: str
    client_name: str
    params: AuthorizationParams
    csrf_token: str
    expires_at: float


class LocalOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Passphrase-gated OAuth 2.1 provider backed by a local SQLite state file."""

    def __init__(
        self,
        *,
        public_url: str,
        password: str,
        mcp_path: str = "/mcp",
        state_db_path: Path | str | None = None,
        access_token_ttl: int = DEFAULT_ACCESS_TOKEN_TTL,
        refresh_token_ttl: int = DEFAULT_REFRESH_TOKEN_TTL,
    ) -> None:
        if not password or len(password) < 8:
            raise ValueError("OAuth password must be at least 8 characters long.")

        parsed = urlparse(public_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"Invalid public_url '{public_url}'. Expected e.g. 'https://wa.example.com'."
            )

        self.issuer_url = _normalize_url(public_url.strip())
        norm_mcp_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
        self.resource_server_url = f"{self.issuer_url}{norm_mcp_path}"
        self.approve_path = "/oauth/approve"
        self._password = password
        self._access_token_ttl = access_token_ttl
        self._refresh_token_ttl = refresh_token_ttl

        self.state_db_path = Path(state_db_path or DEFAULT_OAUTH_STATE_PATH).expanduser()
        self._init_db()

        # Short-lived approval prompts and auth codes stay in memory only
        self._pending: dict[str, _PendingAuth] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._failed_attempts: list[float] = []

    def build_auth_settings(self) -> AuthSettings:
        return AuthSettings.model_validate(
            {
                "issuer_url": self.issuer_url,
                "resource_server_url": self.resource_server_url,
                "validate_token_resource": True,
                "client_registration_options": ClientRegistrationOptions(
                    enabled=True,
                    default_scopes=["whatsapp:read"],
                    valid_scopes=None,
                ),
                "revocation_options": RevocationOptions(enabled=True),
            }
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.state_db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.state_db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_db_path.parent, 0o700)
        except OSError:
            pass
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_access_tokens (
                    token_hash TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_access_grant ON oauth_access_tokens (grant_id);
                CREATE INDEX IF NOT EXISTS idx_refresh_grant ON oauth_refresh_tokens (grant_id);
                """
            )
        try:
            os.chmod(self.state_db_path, 0o600)
        except OSError:
            pass

    def reset_state(self) -> None:
        """Revoke all registered clients and issued tokens."""
        self._pending.clear()
        self._auth_codes.clear()
        with self._connect() as conn:
            conn.execute("DELETE FROM oauth_access_tokens")
            conn.execute("DELETE FROM oauth_refresh_tokens")
            conn.execute("DELETE FROM oauth_clients")

    @property
    def passphrase(self) -> str:
        """Configured OAuth approval passphrase (for the auth-gated home dashboard only)."""
        return self._password

    def verify_password(self, candidate: str) -> bool:
        """Constant-time check against the configured server passphrase."""
        return bool(candidate) and hmac.compare_digest(candidate, self._password)

    def session_summary(self) -> dict[str, int]:
        """Return counts of registered clients and active (non-expired) signed-in grants."""
        now = int(time.time())
        try:
            with self._connect() as conn:
                clients = int(conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0])
                active_grants = int(
                    conn.execute(
                        "SELECT COUNT(DISTINCT grant_id) FROM ("
                        "  SELECT grant_id FROM oauth_access_tokens WHERE expires_at > ? "
                        "  UNION "
                        "  SELECT grant_id FROM oauth_refresh_tokens WHERE expires_at > ?"
                        ")",
                        (now, now),
                    ).fetchone()[0]
                )
            return {"clients": clients, "active_grants": active_grants}
        except sqlite3.Error:
            return {"clients": 0, "active_grants": 0}

    def _prune_ephemeral(self) -> None:
        now = time.time()
        expired_pending = [k for k, v in self._pending.items() if v.expires_at <= now]
        for k in expired_pending:
            self._pending.pop(k, None)
        expired_codes = [k for k, v in self._auth_codes.items() if v.expires_at <= now]
        for k in expired_codes:
            self._auth_codes.pop(k, None)

    def _resolve_resource(self, requested: str | None) -> str:
        """Bind token audience to this MCP server; reject requests targeting another resource."""
        if not requested:
            return self.resource_server_url
        req_norm = _normalize_url(requested)
        # Accept either the exact resource URL (https://host/mcp) or the issuer base URL (https://host)
        if req_norm in (self.resource_server_url, self.issuer_url):
            return self.resource_server_url
        raise AuthorizeError(
            error="invalid_target",
            error_description=f"Resource '{requested}' is not served by this server.",
        )

    # --- OAuthAuthorizationServerProvider methods ---

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT client_json FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate_json(row["client_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            client_info.client_id = secrets.token_urlsafe(24)
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO oauth_clients (client_id, client_json, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), time.time()),
            )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._prune_ephemeral()
        resolved_resource = self._resolve_resource(params.resource)
        normalized_params = params.model_copy(update={"resource": resolved_resource})

        req_id = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        client_name = client.client_name or urlparse(str(params.redirect_uri)).netloc or client.client_id
        self._pending[req_id] = _PendingAuth(
            request_id=req_id,
            client_id=client.client_id or "",
            client_name=client_name,
            params=normalized_params,
            csrf_token=csrf_token,
            expires_at=time.time() + PENDING_AUTH_TTL,
        )
        return f"{self.issuer_url}{self.approve_path}?req={req_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._prune_ephemeral()
        code_obj = self._auth_codes.get(authorization_code)
        if code_obj is None:
            return None
        if code_obj.client_id != client.client_id or code_obj.expires_at <= time.time():
            return None
        return code_obj

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Single-use authorization code
        stored = self._auth_codes.pop(authorization_code.code, None)
        if stored is None or stored.client_id != client.client_id or stored.expires_at <= time.time():
            raise TokenError(error="invalid_grant", error_description="Authorization code is invalid or expired.")

        return self._issue_token_pair(
            client_id=stored.client_id,
            scopes=stored.scopes or ["whatsapp:read"],
            resource=stored.resource or self.resource_server_url,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        token_hash = _sha256_hex(refresh_token)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT client_id, scopes, resource, expires_at
                FROM oauth_refresh_tokens
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        if row["client_id"] != client.client_id or row["expires_at"] <= int(time.time()):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=[s for s in row["scopes"].split() if s],
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject="owner",
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        old_hash = _sha256_hex(refresh_token.token)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT grant_id, client_id, scopes, resource, expires_at FROM oauth_refresh_tokens WHERE token_hash = ?",
                (old_hash,),
            ).fetchone()
            if row is None or row["client_id"] != client.client_id or row["expires_at"] <= int(time.time()):
                raise TokenError(error="invalid_grant", error_description="Refresh token is invalid or expired.")
            # Rotate both access and refresh tokens for this grant
            grant_id = row["grant_id"]
            conn.execute("DELETE FROM oauth_access_tokens WHERE grant_id = ?", (grant_id,))
            conn.execute("DELETE FROM oauth_refresh_tokens WHERE grant_id = ?", (grant_id,))

        granted_scopes = scopes or [s for s in row["scopes"].split() if s] or ["whatsapp:read"]
        return self._issue_token_pair(
            client_id=row["client_id"],
            scopes=granted_scopes,
            resource=row["resource"] or self.resource_server_url,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = _sha256_hex(token)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT client_id, scopes, resource, expires_at
                FROM oauth_access_tokens
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= int(time.time()):
            with self._connect() as conn:
                conn.execute("DELETE FROM oauth_access_tokens WHERE token_hash = ?", (token_hash,))
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=[s for s in row["scopes"].split() if s],
            expires_at=row["expires_at"],
            resource=row["resource"],
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = _sha256_hex(token.token)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT grant_id FROM oauth_access_tokens WHERE token_hash = ? "
                "UNION SELECT grant_id FROM oauth_refresh_tokens WHERE token_hash = ?",
                (token_hash, token_hash),
            ).fetchone()
            if row is not None:
                grant_id = row["grant_id"]
                conn.execute("DELETE FROM oauth_access_tokens WHERE grant_id = ?", (grant_id,))
                conn.execute("DELETE FROM oauth_refresh_tokens WHERE grant_id = ?", (grant_id,))

    def _issue_token_pair(self, *, client_id: str, scopes: list[str], resource: str) -> OAuthToken:
        now = int(time.time())
        grant_id = secrets.token_urlsafe(16)
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        scope_str = " ".join(scopes)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_access_tokens (token_hash, grant_id, client_id, scopes, resource, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (_sha256_hex(access_token), grant_id, client_id, scope_str, resource, now + self._access_token_ttl),
            )
            conn.execute(
                """
                INSERT INTO oauth_refresh_tokens (token_hash, grant_id, client_id, scopes, resource, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (_sha256_hex(refresh_token), grant_id, client_id, scope_str, resource, now + self._refresh_token_ttl),
            )

        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=scope_str or None,
            refresh_token=refresh_token,
        )

    # --- Approval UI routes (/oauth/approve) ---

    def _is_locked_out(self) -> bool:
        now = time.time()
        self._failed_attempts = [t for t in self._failed_attempts if now - t < LOCKOUT_WINDOW_SECONDS]
        return len(self._failed_attempts) >= MAX_FAILED_ATTEMPTS

    def _render_approval_page(
        self,
        pending: _PendingAuth,
        *,
        error: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        redirect_host = urlparse(str(pending.params.redirect_uri)).netloc or str(pending.params.redirect_uri)
        safe_client = html.escape(pending.client_name)
        safe_host = html.escape(redirect_host)
        safe_req = html.escape(pending.request_id)
        safe_csrf = html.escape(pending.csrf_token)
        err_html = f'<div class="error">{html.escape(error)}</div>' if error else ""

        page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Authorize WhatsApp MCP</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f172a; color: #e2e8f0; display: flex; align-items: center;
      justify-content: center; min-height: 100vh; margin: 0; padding: 16px;
    }}
    .card {{
      background: #1e293b; border: 1px solid #334155; border-radius: 14px;
      padding: 28px; max-width: 420px; width: 100%; box-shadow: 0 20px 50px rgba(0,0,0,0.4);
    }}
    h1 {{ font-size: 20px; margin: 0 0 8px; color: #f8fafc; }}
    p {{ font-size: 14px; line-height: 1.5; color: #cbd5e1; margin: 0 0 16px; }}
    .badge {{
      display: inline-block; background: #064e3b; color: #6ee7b7; border: 1px solid #047857;
      border-radius: 999px; font-size: 12px; font-weight: 600; padding: 3px 10px; margin-bottom: 14px;
    }}
    .meta {{
      background: #0f172a; border: 1px solid #334155; border-radius: 8px;
      padding: 12px; font-size: 13px; margin-bottom: 18px;
    }}
    .meta div {{ margin: 4px 0; word-break: break-all; }}
    .meta strong {{ color: #f8fafc; }}
    label {{ display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; }}
    input[type=password] {{
      width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px;
      border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 15px;
      margin-bottom: 16px;
    }}
    .actions {{ display: flex; flex-direction: row-reverse; gap: 10px; }}
    button {{
      flex: 1; padding: 10px 14px; border-radius: 8px; border: none; font-size: 14px;
      font-weight: 600; cursor: pointer;
    }}
    .approve {{ background: #22c55e; color: #052e16; }}
    .deny {{ background: #334155; color: #e2e8f0; }}
    .error {{
      background: #450a0a; border: 1px solid #991b1b; color: #fca5a5;
      padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px;
    }}
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">Read-Only WhatsApp MCP</span>
    <h1>Authorize AI Client</h1>
    <p>An external client is requesting <strong>read-only</strong> access to your local macOS WhatsApp conversations.</p>
    <div class="meta">
      <div><strong>Client:</strong> {safe_client}</div>
      <div><strong>Callback host:</strong> {safe_host}</div>
      <div><strong>Permissions:</strong> Search &amp; read messages/chats (no sending)</div>
    </div>
    {err_html}
    <form method="post" action="{self.approve_path}">
      <input type="hidden" name="req" value="{safe_req}" />
      <input type="hidden" name="csrf" value="{safe_csrf}" />
      <label for="password">Server passphrase</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus />
      <div class="actions">
        <button class="approve" type="submit" name="decision" value="approve">Approve</button>
        <button class="deny" type="submit" name="decision" value="deny">Deny</button>
      </div>
    </form>
  </div>
</body>
</html>
"""
        resp = HTMLResponse(page, status_code=status_code, headers=SECURITY_HEADERS)
        resp.set_cookie(
            "wa_mcp_csrf",
            pending.csrf_token,
            max_age=PENDING_AUTH_TTL,
            httponly=True,
            samesite="lax",
            secure=self.issuer_url.startswith("https://"),
        )
        return resp

    async def handle_approve_get(self, request: Request) -> Response:
        self._prune_ephemeral()
        req_id = request.query_params.get("req", "")
        pending = self._pending.get(req_id)
        if pending is None or pending.expires_at <= time.time():
            return HTMLResponse(
                "<h3>Authorization request expired or not found.</h3><p>Please restart the connection from your AI client.</p>",
                status_code=400,
                headers=SECURITY_HEADERS,
            )
        return self._render_approval_page(pending)

    async def handle_approve_post(self, request: Request) -> Response:
        self._prune_ephemeral()
        form = await request.form()
        req_id = str(form.get("req", ""))
        csrf_form = str(form.get("csrf", ""))
        csrf_cookie = request.cookies.get("wa_mcp_csrf", "")
        decision = str(form.get("decision", "deny"))
        password = str(form.get("password", ""))

        pending = self._pending.get(req_id)
        if pending is None or pending.expires_at <= time.time():
            return HTMLResponse(
                "<h3>Authorization request expired or already used.</h3>",
                status_code=400,
                headers=SECURITY_HEADERS,
            )

        if not (
            hmac.compare_digest(csrf_form, pending.csrf_token)
            and hmac.compare_digest(csrf_cookie, pending.csrf_token)
        ):
            return self._render_approval_page(
                pending, error="Invalid session token. Please try again.", status_code=403
            )

        if decision != "approve":
            self._pending.pop(req_id, None)
            deny_url = construct_redirect_uri(
                str(pending.params.redirect_uri),
                error="access_denied",
                error_description="The user denied the authorization request.",
                state=pending.params.state,
            )
            return RedirectResponse(deny_url, status_code=302, headers=SECURITY_HEADERS)

        if self._is_locked_out():
            return self._render_approval_page(
                pending,
                error="Too many failed attempts. Wait 5 minutes before trying again.",
                status_code=429,
            )

        if not hmac.compare_digest(password, self._password):
            self._failed_attempts.append(time.time())
            return self._render_approval_page(
                pending, error="Incorrect passphrase.", status_code=401
            )

        # Passphrase verified! Consume pending request and issue single-use authorization code
        self._pending.pop(req_id, None)
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=pending.params.scopes or ["whatsapp:read"],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=AnyUrl(str(pending.params.redirect_uri)),
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource or self.resource_server_url,
            subject="owner",
        )
        redirect_url = construct_redirect_uri(
            str(pending.params.redirect_uri),
            code=code,
            state=pending.params.state,
        )
        return RedirectResponse(redirect_url, status_code=302, headers=SECURITY_HEADERS)
