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

from whatsapp_mcp.db import HARD_MAX_MEDIA_BYTES, INLINE_IMAGE_MIME_TYPES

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
        "style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
}

VIEWER_API_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

VIEWER_PUBLIC_PREFIXES = ("/logs", "/api/logs")


def is_viewer_path(path: str) -> bool:
    return path == "/logs" or path.startswith("/logs/") or path == "/api/logs" or path.startswith("/api/logs/")


def _is_direct_localhost(request: Request) -> bool:
    """Return True only when the request comes directly from loopback without a reverse proxy."""
    # Any reverse-proxy forwarding header means traffic came via ngrok / Cloudflare / proxy.
    for hdr in ("x-forwarded-for", "forwarded", "cf-connecting-ip", "x-real-ip"):
        if request.headers.get(hdr):
            return False

    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1"}:
        return False

    host_header = (request.headers.get("host") or "").strip().lower()
    if not host_header:
        return False
    # Strip optional port (handling IPv6 [::1]:8765)
    if host_header.startswith("["):
        host_only = host_header.split("]", 1)[0] + "]"
    else:
        host_only = host_header.split(":", 1)[0]
    return host_only in {"127.0.0.1", "localhost", "[::1]"}


class ViewerAuthGuard:
    """Allows frictionless direct localhost access while protecting remote tunnel access."""

    def __init__(
        self,
        *,
        secret_verifier: Callable[[str], bool] | None = None,
        allow_remote: bool = True,
    ) -> None:
        self._verify_secret = secret_verifier
        self._allow_remote = allow_remote and secret_verifier is not None
        self._signing_key = secrets.token_bytes(32)
        self._failed_attempts: list[float] = []

    def add_secret_verifier(self, verifier: Callable[[str], bool]) -> None:
        """Register an additional secret verifier (e.g. static API key configured on build_http_app)."""
        prev = self._verify_secret
        if prev is None:
            self._verify_secret = verifier
        else:
            self._verify_secret = lambda s: prev(s) or verifier(s)
        self._allow_remote = True

    @property
    def can_login_remotely(self) -> bool:
        return self._allow_remote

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
        """Return (authorized, is_remote_session)."""
        if _is_direct_localhost(request):
            return True, False
        if not self._allow_remote:
            return False, False
        if self._verify_session_cookie(request.cookies.get(VIEWER_COOKIE_NAME)):
            return True, True
        if self._verify_bearer(request):
            return True, True
        return False, False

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
    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>WhatsApp MCP · Activity Log Sign In</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b1120; color: #e2e8f0; display: flex; align-items: center;
      justify-content: center; min-height: 100vh; margin: 0; padding: 16px;
    }}
    .card {{
      background: #111827; border: 1px solid #1f2d42; border-radius: 16px;
      padding: 28px; max-width: 390px; width: 100%; box-shadow: 0 24px 60px rgba(0,0,0,0.45);
    }}
    .badge {{
      display: inline-flex; align-items: center; gap: 6px;
      background: rgba(34, 197, 94, 0.12); color: #4ade80;
      border: 1px solid rgba(34, 197, 94, 0.3);
      border-radius: 999px; font-size: 12px; font-weight: 600;
      padding: 4px 10px; margin-bottom: 14px;
    }}
    h1 {{ font-size: 20px; margin: 0 0 8px; color: #f8fafc; }}
    p {{ font-size: 13px; line-height: 1.5; color: #94a3b8; margin: 0 0 18px; }}
    label {{ display: block; font-size: 12px; font-weight: 600; color: #cbd5e1; margin-bottom: 6px; }}
    input[type=password] {{
      width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 10px;
      border: 1px solid #334155; background: #0b1120; color: #f8fafc; font-size: 14px;
      margin-bottom: 16px; outline: none;
    }}
    input[type=password]:focus {{ border-color: #22c55e; }}
    button {{
      width: 100%; padding: 10px 14px; border-radius: 10px; border: none;
      background: #22c55e; color: #052e16; font-size: 14px; font-weight: 700; cursor: pointer;
    }}
    button:hover {{ background: #4ade80; }}
    .error {{
      background: rgba(239, 68, 68, 0.12); border: 1px solid rgba(239, 68, 68, 0.35);
      color: #fca5a5; padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 14px;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">WhatsApp MCP · Activity Log</div>
    <h1>Sign in to view audit logs</h1>
    <p>Remote access to the activity viewer requires your server passphrase or API key. Local access at <code>127.0.0.1</code> needs no login.</p>
    {err_html}
    <form method="post" action="/logs/login">
      <label for="password">Server passphrase / API key</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus required />
      <button type="submit">Open Activity Viewer</button>
    </form>
  </div>
</body>
</html>
"""
    return HTMLResponse(page, status_code=status_code, headers=VIEWER_HTML_HEADERS)


def render_dashboard_html(*, show_logout: bool = False) -> str:
    """Render the self-contained, zero-dependency HTML Activity Log Viewer."""
    logout_btn = (
        '<form method="post" action="/logs/logout" style="display:inline">'
        '<button type="submit" class="btn btn-ghost" title="Sign out">Sign out</button>'
        "</form>"
        if show_logout
        else ""
    )
    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>WhatsApp MCP · Activity Log</title>
  <style>
    :root {{
      --bg: #0a0f1d;
      --bg-elev: #111827;
      --bg-elev-2: #162033;
      --bg-hover: #1a263b;
      --border: #1f2d42;
      --border-strong: #2d405c;
      --text: #f1f5f9;
      --text-muted: #94a3b8;
      --text-dim: #64748b;
      --accent: #22c55e;
      --accent-soft: rgba(34, 197, 94, 0.14);
      --accent-border: rgba(34, 197, 94, 0.35);
      --danger: #f87171;
      --danger-soft: rgba(248, 113, 113, 0.14);
      --warn: #fbbf24;
      --code-bg: #070c17;
      --shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
      --radius: 14px;
      --font-sans: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
      --font-mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
    }}
    [data-theme="light"] {{
      --bg: #f4f6fa;
      --bg-elev: #ffffff;
      --bg-elev-2: #f8fafc;
      --bg-hover: #f1f5f9;
      --border: #e2e8f0;
      --border-strong: #cbd5e1;
      --text: #0f172a;
      --text-muted: #475569;
      --text-dim: #64748b;
      --accent: #16a34a;
      --accent-soft: rgba(22, 163, 74, 0.10);
      --accent-border: rgba(22, 163, 74, 0.35);
      --danger: #dc2626;
      --danger-soft: rgba(220, 38, 38, 0.10);
      --warn: #d97706;
      --code-bg: #f8fafc;
      --shadow: 0 6px 20px rgba(15, 23, 42, 0.06);
    }}

    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0;
      background: var(--bg); color: var(--text);
      font-family: var(--font-sans); font-size: 14px; line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }}
    .wrap {{ max-width: 1380px; margin: 0 auto; padding: 20px 24px 64px; }}

    /* Top Header */
    .topbar {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 14px; margin-bottom: 22px;
      padding-bottom: 16px; border-bottom: 1px solid var(--border);
    }}
    .brand {{ display: flex; align-items: center; gap: 12px; }}
    .brand-icon {{
      width: 38px; height: 38px; border-radius: 11px;
      background: linear-gradient(135deg, #22c55e, #059669);
      display: flex; align-items: center; justify-content: center;
      color: #052e16; font-weight: 800; font-size: 17px;
      box-shadow: 0 6px 20px rgba(34, 197, 94, 0.25);
    }}
    .brand h1 {{ margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.02em; }}
    .brand-sub {{ font-size: 12px; color: var(--text-muted); display: flex; align-items: center; gap: 8px; }}

    .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
    .seg {{
      display: inline-flex; background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: 10px; padding: 3px; gap: 2px;
    }}
    .seg button {{
      border: none; background: transparent; color: var(--text-muted);
      padding: 5px 10px; border-radius: 7px; font-size: 12px; font-weight: 600;
      cursor: pointer; transition: all 0.15s ease;
    }}
    .seg button:hover {{ color: var(--text); }}
    .seg button.active {{ background: var(--accent-soft); color: var(--accent); }}

    .btn {{
      display: inline-flex; align-items: center; gap: 6px;
      padding: 7px 12px; border-radius: 10px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--bg-elev); color: var(--text);
      cursor: pointer; transition: all 0.15s ease;
    }}
    .btn:hover {{ border-color: var(--border-strong); background: var(--bg-hover); }}
    .btn-ghost {{ background: transparent; }}
    .btn-danger {{ color: var(--danger); }}
    .btn-danger:hover {{ background: var(--danger-soft); border-color: rgba(248, 113, 113, 0.4); }}
    .btn-live.on {{ border-color: var(--accent-border); background: var(--accent-soft); color: var(--accent); }}

    .pulse-dot {{
      width: 7px; height: 7px; border-radius: 50%; background: var(--text-dim);
      display: inline-block;
    }}
    .btn-live.on .pulse-dot {{
      background: var(--accent);
      box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.6);
      animation: pulse 2s infinite;
    }}
    @keyframes pulse {{
      0% {{ box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.55); }}
      70% {{ box-shadow: 0 0 0 7px rgba(34, 197, 94, 0); }}
      100% {{ box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }}
    }}

    /* Overview KPI Grid */
    .kpi-grid {{
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px; margin-bottom: 20px;
    }}
    @media (max-width: 900px) {{ .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
    @media (max-width: 520px) {{ .kpi-grid {{ grid-template-columns: 1fr; }} }}
    .kpi {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 15px 17px; box-shadow: var(--shadow);
    }}
    .kpi-label {{
      font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em;
      color: var(--text-muted); margin-bottom: 6px;
    }}
    .kpi-val {{
      font-size: 26px; font-weight: 700; letter-spacing: -0.02em;
      font-variant-numeric: tabular-nums; color: var(--text);
    }}
    .kpi-sub {{ font-size: 12px; color: var(--text-muted); margin-top: 4px; }}
    .kpi-sub .ok {{ color: var(--accent); font-weight: 600; }}
    .kpi-sub .err {{ color: var(--danger); font-weight: 600; }}

    /* Section Header */
    .sec-head {{
      display: flex; align-items: center; justify-content: space-between;
      gap: 10px; margin: 22px 0 11px;
    }}
    .sec-title {{
      font-size: 13px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
      color: var(--text-muted); display: flex; align-items: center; gap: 8px;
    }}
    .pill {{
      display: inline-flex; align-items: center; gap: 5px;
      padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
      background: var(--bg-elev-2); border: 1px solid var(--border); color: var(--text-muted);
    }}
    .pill-clear {{
      cursor: pointer; color: var(--accent); border-color: var(--accent-border);
      background: var(--accent-soft);
    }}

    /* Per-Agent Stats Grid */
    .agents-grid {{
      display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
      gap: 12px; margin-bottom: 20px;
    }}
    .agent-card {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 15px 16px;
      cursor: pointer; transition: all 0.16s ease; position: relative;
      box-shadow: var(--shadow); overflow: hidden;
    }}
    .agent-card:hover {{ border-color: var(--border-strong); transform: translateY(-1px); }}
    .agent-card.selected {{
      border-color: var(--agent-color, var(--accent));
      box-shadow: 0 0 0 1px var(--agent-color, var(--accent)), var(--shadow);
    }}
    .agent-card::before {{
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px;
      background: var(--agent-color, var(--accent)); opacity: 0.85;
    }}
    .agent-top {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }}
    .agent-id-wrap {{ display: flex; align-items: center; gap: 10px; min-width: 0; }}
    .avatar {{
      width: 34px; height: 34px; border-radius: 10px; flex-shrink: 0;
      display: flex; align-items: center; justify-content: center;
      font-weight: 800; font-size: 13px; color: #0a0f1d;
      background: var(--agent-color, var(--accent));
    }}
    .agent-name {{
      font-weight: 700; font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .agent-sub {{
      font-size: 11px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .agent-calls {{
      text-align: right; flex-shrink: 0; font-variant-numeric: tabular-nums;
    }}
    .agent-calls .num {{ font-size: 20px; font-weight: 800; line-height: 1.1; }}
    .agent-calls .lbl {{ font-size: 11px; color: var(--text-muted); }}

    .bar-track {{
      height: 5px; border-radius: 999px; background: var(--bg-elev-2);
      overflow: hidden; margin-bottom: 11px;
    }}
    .bar-fill {{
      height: 100%; border-radius: 999px; background: var(--agent-color, var(--accent));
      transition: width 0.3s ease;
    }}

    .agent-metrics {{
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 6px; padding: 8px 0; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
      margin-bottom: 10px; font-variant-numeric: tabular-nums;
    }}
    .am-k {{ font-size: 10px; color: var(--text-dim); text-transform: uppercase; letter-spacing: 0.04em; }}
    .am-v {{ font-size: 12px; font-weight: 700; color: var(--text); }}
    .am-v.err {{ color: var(--danger); }}

    .tool-chips {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; }}
    .tool-chip {{
      font-family: var(--font-mono); font-size: 11px;
      padding: 2px 7px; border-radius: 6px;
      background: var(--bg-elev-2); border: 1px solid var(--border); color: var(--text-muted);
    }}
    .tool-chip b {{ color: var(--text); font-weight: 700; margin-left: 3px; }}
    .agent-foot {{
      display: flex; align-items: center; justify-content: space-between;
      font-size: 11px; color: var(--text-dim);
    }}

    /* Activity Chart Card */
    .chart-card {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 14px 18px 12px;
      margin-bottom: 20px; box-shadow: var(--shadow);
    }}
    .chart-head {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 10px; margin-bottom: 10px;
    }}
    .chart-legend {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--text-muted); }}
    .legend-item {{ display: inline-flex; align-items: center; gap: 6px; }}
    .legend-swatch {{ width: 9px; height: 9px; border-radius: 3px; }}
    .chart-wrap {{ position: relative; width: 100%; height: 110px; }}
    .chart-svg {{ width: 100%; height: 100%; display: block; }}
    .chart-tooltip {{
      position: absolute; pointer-events: none; z-index: 20;
      background: var(--bg-elev-2); border: 1px solid var(--border-strong);
      border-radius: 9px; padding: 8px 10px; font-size: 11px; color: var(--text);
      box-shadow: 0 10px 25px rgba(0,0,0,0.4); opacity: 0; transition: opacity 0.1s ease;
      white-space: nowrap;
    }}
    .chart-axis {{
      display: flex; justify-content: space-between; font-size: 11px;
      color: var(--text-dim); margin-top: 4px; font-variant-numeric: tabular-nums;
    }}

    /* Filter Toolbar */
    .toolbar {{
      display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 11px 14px; margin-bottom: 14px;
    }}
    .search-box {{
      flex: 1 1 260px; position: relative; display: flex; align-items: center;
    }}
    .search-box input {{
      width: 100%; padding: 8px 32px 8px 12px; border-radius: 9px;
      border: 1px solid var(--border); background: var(--bg-elev-2);
      color: var(--text); font-size: 13px; outline: none;
    }}
    .search-box input:focus {{ border-color: var(--accent); }}
    .search-clear {{
      position: absolute; right: 8px; background: none; border: none;
      color: var(--text-dim); cursor: pointer; font-size: 15px; display: none;
    }}
    .search-clear.show {{ display: block; }}
    select.filter-sel {{
      padding: 8px 10px; border-radius: 9px; border: 1px solid var(--border);
      background: var(--bg-elev-2); color: var(--text); font-size: 12px; font-weight: 500;
      outline: none; cursor: pointer;
    }}

    /* Events Table */
    .events-card {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); overflow: hidden; box-shadow: var(--shadow);
    }}
    .ev-header, .ev-row {{
      display: grid;
      grid-template-columns: 22px 108px 126px 152px minmax(120px, 1fr) minmax(120px, 1fr) 72px;
      gap: 10px; align-items: center; padding: 10px 14px;
    }}
    @media (max-width: 820px) {{
      .ev-header {{ display: none; }}
      .ev-row {{
        grid-template-columns: 22px 1fr auto;
        row-gap: 6px;
      }}
      .ev-row > .chev {{ grid-column: 1; grid-row: 1; }}
      .ev-row > .col-time {{ grid-column: 2; grid-row: 1; display: flex; align-items: baseline; gap: 8px; }}
      .ev-row > .col-agent {{ grid-column: 3; grid-row: 1; justify-self: end; }}
      .ev-row > .col-action {{ grid-column: 2; grid-row: 2; }}
      .ev-row > .col-dur {{ grid-column: 3; grid-row: 2; justify-self: end; }}
      .ev-row > .col-asked {{ grid-column: 2 / -1; grid-row: 3; }}
      .ev-row > .col-got {{ grid-column: 2 / -1; grid-row: 4; }}
    }}
    .ev-header {{
      background: var(--bg-elev-2); border-bottom: 1px solid var(--border);
      font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em;
      color: var(--text-dim);
    }}
    .ev-item {{ border-bottom: 1px solid var(--border); }}
    .ev-item:last-child {{ border-bottom: none; }}
    .ev-row {{ cursor: pointer; transition: background 0.12s ease; }}
    .ev-row:hover {{ background: var(--bg-hover); }}
    .ev-item.open > .ev-row {{ background: var(--bg-elev-2); }}
    .chev {{
      color: var(--text-dim); font-size: 12px; transition: transform 0.15s ease;
      text-align: center; user-select: none;
    }}
    .ev-item.open .chev {{ transform: rotate(90deg); color: var(--accent); }}

    .col-time {{ font-variant-numeric: tabular-nums; line-height: 1.25; }}
    .time-rel {{ font-size: 12px; font-weight: 600; color: var(--text); }}
    .time-abs {{ font-size: 11px; color: var(--text-dim); }}

    .agent-pill {{
      display: inline-flex; align-items: center; gap: 6px; max-width: 100%;
      padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--bg-elev-2); border: 1px solid var(--border);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .agent-dot {{ width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }}

    .action-badge {{
      display: inline-flex; align-items: center; gap: 5px; max-width: 100%;
      font-family: var(--font-mono); font-size: 11.5px; font-weight: 600;
      padding: 3px 8px; border-radius: 7px;
      background: rgba(56, 189, 248, 0.10); color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.25);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .action-badge.media {{ background: rgba(168, 85, 247, 0.12); color: #c084fc; border-color: rgba(168, 85, 247, 0.28); }}
    .action-badge.search {{ background: rgba(251, 191, 36, 0.12); color: #fbbf24; border-color: rgba(251, 191, 36, 0.28); }}
    .action-badge.resource {{ background: rgba(45, 212, 191, 0.12); color: #2dd4bf; border-color: rgba(45, 212, 191, 0.28); }}
    .action-badge.stats {{ background: rgba(34, 197, 94, 0.12); color: #4ade80; border-color: rgba(34, 197, 94, 0.28); }}

    .col-asked {{
      font-family: var(--font-mono); font-size: 12px; color: var(--text);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .col-got {{
      font-size: 12.5px; color: var(--text-muted);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .col-got.err {{ color: var(--danger); font-weight: 600; }}
    .col-dur {{
      text-align: right; font-variant-numeric: tabular-nums;
      font-size: 12px; color: var(--text-muted); display: flex; align-items: center; justify-content: flex-end; gap: 6px;
    }}
    .status-dot {{ width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }}
    .status-dot.ok {{ background: var(--accent); }}
    .status-dot.err {{ background: var(--danger); }}

    /* Expandable Detail Drawer */
    .ev-detail {{
      display: none; padding: 14px 18px 18px 46px;
      background: var(--code-bg); border-top: 1px solid var(--border);
    }}
    .ev-item.open > .ev-detail {{ display: block; }}
    .detail-grid {{
      display: grid; grid-template-columns: minmax(260px, 0.85fr) minmax(320px, 1.35fr);
      gap: 14px;
    }}
    @media (max-width: 960px) {{ .detail-grid {{ grid-template-columns: 1fr; }} .ev-detail {{ padding-left: 16px; }} }}

    .panel {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: 11px; overflow: hidden; display: flex; flex-direction: column;
    }}
    .panel-head {{
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 8px 12px; background: var(--bg-elev-2); border-bottom: 1px solid var(--border);
      font-size: 11.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em;
      color: var(--text-muted);
    }}
    .panel-tools {{ display: flex; align-items: center; gap: 6px; }}
    .tab-btn {{
      border: 1px solid var(--border); background: transparent; color: var(--text-muted);
      padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; cursor: pointer;
    }}
    .tab-btn.active {{ background: var(--accent-soft); color: var(--accent); border-color: var(--accent-border); }}
    .copy-btn {{
      border: 1px solid var(--border); background: var(--bg-elev); color: var(--text-muted);
      padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; cursor: pointer;
    }}
    .copy-btn:hover {{ color: var(--text); border-color: var(--border-strong); }}
    .panel-body {{ padding: 12px; max-height: 440px; overflow: auto; }}

    pre.json-view {{
      margin: 0; font-family: var(--font-mono); font-size: 12px; line-height: 1.5;
      white-space: pre-wrap; word-break: break-word; color: var(--text);
    }}
    .jk {{ color: #7dd3fc; }}
    .js {{ color: #86efac; }}
    .jn {{ color: #fbbf24; }}
    .jb {{ color: #f472b6; }}
    [data-theme="light"] .jk {{ color: #0369a1; }}
    [data-theme="light"] .js {{ color: #15803d; }}
    [data-theme="light"] .jn {{ color: #b45309; }}
    [data-theme="light"] .jb {{ color: #be185d; }}

    /* Readable Response Renderers */
    .kv-list {{ display: grid; grid-template-columns: auto 1fr; gap: 6px 14px; font-size: 12.5px; }}
    .kv-k {{ color: var(--text-dim); font-family: var(--font-mono); font-size: 11.5px; }}
    .kv-v {{ color: var(--text); word-break: break-word; }}

    .msg-feed {{ display: flex; flex-direction: column; gap: 8px; }}
    .msg-card {{
      padding: 9px 11px; border-radius: 9px;
      background: var(--bg-elev-2); border: 1px solid var(--border);
    }}
    .msg-card.from-me {{ border-left: 3px solid var(--accent); }}
    .msg-card.target {{ border-color: var(--warn); }}
    .msg-meta {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 6px; font-size: 11px; color: var(--text-muted); margin-bottom: 4px;
    }}
    .msg-sender {{ font-weight: 700; color: var(--text); }}
    .msg-text {{ font-size: 13px; color: var(--text); white-space: pre-wrap; word-break: break-word; }}

    .media-preview {{
      margin-top: 10px; text-align: center; background: var(--code-bg);
      border: 1px solid var(--border); border-radius: 10px; padding: 10px;
    }}
    .media-preview img {{
      max-width: 100%; max-height: 280px; border-radius: 7px; object-fit: contain;
    }}
    .media-link-bar {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 8px; margin-top: 10px; padding: 8px 10px; border-radius: 9px;
      background: var(--bg-elev-2); border: 1px solid var(--border); font-size: 12px;
    }}
    .media-link-bar a {{
      color: var(--accent); text-decoration: none; font-weight: 600;
    }}
    .media-link-bar a:hover {{ text-decoration: underline; }}

    /* Recently Accessed Media Gallery */
    .media-gallery-section {{ margin-bottom: 20px; }}
    .media-gallery {{
      display: grid; grid-template-columns: repeat(auto-fill, minmax(215px, 1fr));
      gap: 12px;
    }}
    .mg-card {{
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); overflow: hidden; box-shadow: var(--shadow);
      cursor: pointer; transition: all 0.16s ease; display: flex; flex-direction: column;
    }}
    .mg-card:hover {{ border-color: var(--border-strong); transform: translateY(-1px); }}
    .mg-thumb {{
      height: 132px; background: var(--code-bg); display: flex; align-items: center;
      justify-content: center; overflow: hidden; border-bottom: 1px solid var(--border);
      position: relative;
    }}
    .mg-thumb img {{ width: 100%; height: 100%; object-fit: cover; }}
    .mg-file-icon {{
      font-family: var(--font-mono); font-size: 12px; font-weight: 700; color: var(--text-muted);
      padding: 8px 12px; border-radius: 8px; background: var(--bg-elev-2); border: 1px solid var(--border);
      text-transform: uppercase;
    }}
    .mg-badge {{
      position: absolute; top: 8px; right: 8px; font-size: 10.5px; font-weight: 700;
      padding: 2px 7px; border-radius: 999px; background: rgba(10, 15, 29, 0.78);
      color: #f8fafc; backdrop-filter: blur(4px);
    }}
    .mg-body {{ padding: 10px 12px; display: flex; flex-direction: column; gap: 4px; flex: 1; }}
    .mg-title {{
      font-size: 12.5px; font-weight: 700; color: var(--text);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .mg-sub {{
      font-size: 11px; color: var(--text-muted);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .mg-foot {{
      display: flex; align-items: center; justify-content: space-between; gap: 6px;
      margin-top: auto; padding-top: 6px; font-size: 11px; color: var(--text-dim);
    }}
    .mg-foot a {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
    .mg-foot a:hover {{ text-decoration: underline; }}

    .meta-strip {{
      margin-top: 12px; padding: 9px 12px; border-radius: 9px;
      background: var(--bg-elev); border: 1px solid var(--border);
      display: flex; flex-wrap: wrap; gap: 10px 18px; font-size: 11.5px; color: var(--text-muted);
    }}
    .meta-strip span b {{ color: var(--text); font-weight: 600; }}

    .err-box {{
      padding: 10px 12px; border-radius: 9px; background: var(--danger-soft);
      border: 1px solid rgba(248, 113, 113, 0.35); color: var(--danger);
      font-family: var(--font-mono); font-size: 12px; white-space: pre-wrap;
    }}

    /* Footer / Pagination / Empty */
    .pager {{
      display: flex; align-items: center; justify-content: space-between;
      padding: 12px 16px; border-top: 1px solid var(--border);
      background: var(--bg-elev-2); font-size: 12px; color: var(--text-muted);
    }}
    .empty {{
      padding: 46px 20px; text-align: center; color: var(--text-muted);
    }}
    .empty h3 {{ margin: 0 0 6px; font-size: 15px; color: var(--text); }}
    .empty p {{ margin: 0; font-size: 13px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="brand">
        <div class="brand-icon">W</div>
        <div>
          <h1>WhatsApp MCP · Activity Log</h1>
          <div class="brand-sub">
            <span id="dbPathLabel">Audit viewer</span>
            <span>·</span>
            <span id="lastUpdated">Loading…</span>
          </div>
        </div>
      </div>
      <div class="controls">
        <div class="seg" id="rangeSeg" role="group" aria-label="Time range">
          <button data-hours="1">1h</button>
          <button data-hours="24" class="active">24h</button>
          <button data-hours="168">7d</button>
          <button data-hours="720">30d</button>
          <button data-hours="0">All</button>
        </div>
        <button id="liveBtn" class="btn btn-live on" title="Toggle auto-refresh every 5s">
          <span class="pulse-dot"></span> Live
        </button>
        <button id="refreshBtn" class="btn" title="Refresh now">Refresh</button>
        <button id="exportBtn" class="btn" title="Download JSON log">Export</button>
        <button id="clearBtn" class="btn btn-danger" title="Clear all audit events">Clear</button>
        <button id="themeBtn" class="btn btn-ghost" title="Toggle light/dark theme">Light</button>
        {logout_btn}
      </div>
    </div>

    <div class="kpi-grid">
      <div class="kpi">
        <div class="kpi-label">Total Requests</div>
        <div class="kpi-val" id="kpiCalls">—</div>
        <div class="kpi-sub" id="kpiCallsSub">Loading…</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Active Agents</div>
        <div class="kpi-val" id="kpiAgents">—</div>
        <div class="kpi-sub" id="kpiAgentsSub">Identified callers</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Items &amp; Data Returned</div>
        <div class="kpi-val" id="kpiItems">—</div>
        <div class="kpi-sub" id="kpiBytesSub">—</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Avg Latency &amp; Health</div>
        <div class="kpi-val" id="kpiLatency">—</div>
        <div class="kpi-sub" id="kpiHealthSub">—</div>
      </div>
    </div>

    <div class="sec-head">
      <div class="sec-title">
        Per-Agent Breakdown
        <span class="pill" id="agentCountPill">0 agents</span>
      </div>
      <button id="clearAgentFilter" class="pill pill-clear" style="display:none">
        Showing: <span id="activeAgentLabel"></span> ×
      </button>
    </div>
    <div class="agents-grid" id="agentsGrid"></div>

    <div class="chart-card">
      <div class="chart-head">
        <div class="sec-title" style="margin:0">Activity Timeline</div>
        <div class="chart-legend" id="chartLegend"></div>
      </div>
      <div class="chart-wrap" id="chartWrap">
        <svg class="chart-svg" id="chartSvg" viewBox="0 0 960 110" preserveAspectRatio="none"></svg>
        <div class="chart-tooltip" id="chartTooltip"></div>
      </div>
      <div class="chart-axis">
        <span id="axisStart">—</span>
        <span id="axisMid">—</span>
        <span id="axisEnd">Now</span>
      </div>
    </div>

    <div class="media-gallery-section" id="mediaGallerySection" style="display:none">
      <div class="sec-head">
        <div class="sec-title">
          Recently Accessed Media
          <span class="pill" id="mediaCountPill">0 items</span>
        </div>
      </div>
      <div class="media-gallery" id="mediaGallery"></div>
    </div>

    <div class="sec-head">
      <div class="sec-title">
        Request &amp; Response Feed
        <span class="pill" id="eventsCountPill">0 events</span>
      </div>
    </div>

    <div class="toolbar">
      <div class="search-box">
        <input id="searchInput" type="text" placeholder="Search queries, responses, tools, agents… (press /)" autocomplete="off" />
        <button id="searchClear" class="search-clear" title="Clear search">×</button>
      </div>
      <select id="agentSelect" class="filter-sel" aria-label="Filter by agent">
        <option value="">All Agents</option>
      </select>
      <select id="actionSelect" class="filter-sel" aria-label="Filter by tool">
        <option value="">All Tools &amp; Resources</option>
      </select>
      <button id="mediaOnlyBtn" class="btn" title="Show only media tool calls and signed media URL fetches">Media only</button>
      <div class="seg" id="statusSeg" role="group" aria-label="Status filter">
        <button data-status="" class="active">All</button>
        <button data-status="ok">OK</button>
        <button data-status="error">Errors</button>
      </div>
    </div>

    <div class="events-card">
      <div class="ev-header">
        <div></div>
        <div>When</div>
        <div>Agent</div>
        <div>Action</div>
        <div>Asked</div>
        <div>Got Back</div>
        <div style="text-align:right">Latency</div>
      </div>
      <div id="eventsList"></div>
      <div class="pager" id="pager" style="display:none">
        <span id="pagerInfo"></span>
        <div style="display:flex; gap:8px">
          <button id="prevPageBtn" class="btn">← Newer</button>
          <button id="nextPageBtn" class="btn">Older →</button>
        </div>
      </div>
    </div>
  </div>

<script>
(() => {{
  const state = {{
    hours: 24,
    agentId: "",
    action: "",
    status: "",
    mediaOnly: false,
    query: "",
    limit: 50,
    offset: 0,
    live: true,
    timer: null,
    expandedIds: new Set(),
    viewModes: new Map(), // eventId -> "readable" | "json"
    agentColors: new Map(),
    agentNames: new Map(),
    lastStats: null,
    lastEvents: null,
  }};

  const PALETTE = [
    "#22c55e", "#38bdf8", "#f59e0b", "#a78bfa",
    "#f472b6", "#2dd4bf", "#fb923c", "#60a5fa",
    "#a3e635", "#e879f9"
  ];

  function colorForAgent(agentId, agentName) {{
    const key = (agentName || agentId || "").toLowerCase();
    if (key.includes("chatgpt") || key.includes("openai")) return "#10b981";
    if (key.includes("claude")) return "#f59e0b";
    if (key.includes("cursor")) return "#38bdf8";
    if (key.includes("muse")) return "#a78bfa";
    if (key.includes("gemini")) return "#60a5fa";
    if (state.agentColors.has(agentId)) return state.agentColors.get(agentId);
    let h = 0;
    for (let i = 0; i < agentId.length; i++) h = ((h << 5) - h + agentId.charCodeAt(i)) | 0;
    const c = PALETTE[Math.abs(h) % PALETTE.length];
    state.agentColors.set(agentId, c);
    return c;
  }}

  function esc(s) {{
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}

  function fmtBytes(n) {{
    if (!n || n <= 0) return "0 B";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / (1024 * 1024)).toFixed(2) + " MB";
  }}

  function fmtNum(n) {{
    return Number(n || 0).toLocaleString();
  }}

  function fmtRel(iso) {{
    if (!iso) return "—";
    const diff = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (diff < 5) return "just now";
    if (diff < 60) return Math.floor(diff) + "s ago";
    if (diff < 3600) return Math.floor(diff / 60) + "m ago";
    if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
    return Math.floor(diff / 86400) + "d ago";
  }}

  function fmtLocalTime(iso) {{
    if (!iso) return "—";
    const d = new Date(iso);
    const sameDay = d.toDateString() === new Date().toDateString();
    if (sameDay) {{
      return d.toLocaleTimeString([], {{ hour: "2-digit", minute: "2-digit", second: "2-digit" }});
    }}
    return d.toLocaleString([], {{ month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }});
  }}

  function sourceLabel(src) {{
    const map = {{
      oauth: "OAuth",
      mcp_client_info: "MCP Client",
      header: "Header",
      user_agent: "User-Agent",
      stdio: "stdio",
      unknown: "Unidentified",
    }};
    return map[src] || src;
  }}

  function actionClass(action, kind) {{
    if (kind === "resource") return "resource";
    if (action === "get_media" || action === "media_url_fetch" || kind === "media") return "media";
    if (action.startsWith("search_")) return "search";
    if (action === "get_stats" || action === "get_recent_activity") return "stats";
    return "";
  }}

  function initials(name) {{
    const parts = (name || "?").trim().split(/[\\s_-]+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return (name || "?").slice(0, 2).toUpperCase();
  }}

  function highlightJson(obj) {{
    const raw = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
    const safe = esc(raw);
    return safe.replace(
      /("(\\\\u[a-zA-Z0-9]{{4}}|\\\\[^u]|[^\\\\"])*"(\\s*:)?|\\b(true|false|null)\\b|-?\\d+(?:\\.\\d*)?(?:[eE][+\\-]?\\d+)?)/g,
      (match) => {{
        let cls = "jn";
        if (/^"/.test(match)) {{
          cls = /:$/.test(match) ? "jk" : "js";
        }} else if (/true|false|null/.test(match)) {{
          cls = "jb";
        }}
        return '<span class="' + cls + '">' + match + "</span>";
      }}
    );
  }}

  async function apiGet(path) {{
    const res = await fetch(path, {{ credentials: "same-origin" }});
    if (res.status === 401) {{
      window.location.href = "/logs/login";
      throw new Error("Unauthorized");
    }}
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }}

  async function refreshAll() {{
    try {{
      const hParam = state.hours > 0 ? "hours=" + encodeURIComponent(state.hours) : "";
      const evParams = new URLSearchParams();
      if (state.hours > 0) evParams.set("hours", String(state.hours));
      if (state.agentId) evParams.set("agent_id", state.agentId);
      if (state.action) evParams.set("action", state.action);
      if (state.status) evParams.set("status", state.status);
      if (state.mediaOnly) evParams.set("media_only", "1");
      if (state.query.trim()) evParams.set("q", state.query.trim());
      evParams.set("limit", String(state.limit));
      evParams.set("offset", String(state.offset));

      const [stats, eventsData, mediaGallery] = await Promise.all([
        apiGet("/api/logs/stats" + (hParam ? "?" + hParam : "")),
        apiGet("/api/logs?" + evParams.toString()),
        apiGet("/api/logs/media-gallery" + (hParam ? "?" + hParam : "")),
      ]);

      state.lastStats = stats;
      state.lastEvents = eventsData;
      renderStats(stats);
      renderMediaGallery(mediaGallery.items || []);
      renderEvents(eventsData);
      document.getElementById("lastUpdated").textContent = "Updated " + new Date().toLocaleTimeString();
      if (stats.db_path) {{
        document.getElementById("dbPathLabel").textContent = stats.db_path.replace(/^\\/Users\\/[^/]+/, "~");
      }}
    }} catch (err) {{
      console.error("Failed to refresh audit log:", err);
    }}
  }}

  function renderStats(stats) {{
    const ov = stats.overview || {{}};
    document.getElementById("kpiCalls").textContent = fmtNum(ov.total_calls);
    document.getElementById("kpiCallsSub").innerHTML =
      '<span class="ok">' + fmtNum(ov.ok_calls) + ' ok</span> · ' +
      '<span class="' + (ov.error_calls > 0 ? "err" : "") + '">' + fmtNum(ov.error_calls) + " errors</span>";

    document.getElementById("kpiAgents").textContent = fmtNum(ov.active_agents);
    document.getElementById("kpiAgentsSub").textContent =
      ov.last_event ? "Last call " + fmtRel(ov.last_event) : "No activity yet";

    document.getElementById("kpiItems").textContent = fmtNum(ov.total_items_returned);
    document.getElementById("kpiBytesSub").textContent = fmtBytes(ov.total_response_bytes) + " payload served";

    document.getElementById("kpiLatency").textContent = (ov.avg_duration_ms ?? 0).toFixed(1) + " ms";
    document.getElementById("kpiHealthSub").innerHTML =
      '<span class="' + ((ov.success_rate ?? 100) >= 95 ? "ok" : "err") + '">' +
      (ov.success_rate ?? 100).toFixed(1) + "% success</span>";

    // Sync agent colors & dropdowns
    const agents = stats.agents || [];
    state.agentNames.clear();
    agents.forEach((a) => {{
      const c = colorForAgent(a.agent_id, a.agent_name);
      state.agentColors.set(a.agent_id, c);
      state.agentNames.set(a.agent_id, a.agent_name);
    }});

    document.getElementById("agentCountPill").textContent =
      agents.length + (agents.length === 1 ? " agent" : " agents");

    const clearChip = document.getElementById("clearAgentFilter");
    if (state.agentId) {{
      clearChip.style.display = "inline-flex";
      document.getElementById("activeAgentLabel").textContent =
        state.agentNames.get(state.agentId) || state.agentId;
    }} else {{
      clearChip.style.display = "none";
    }}

    // Agent dropdown
    const aSel = document.getElementById("agentSelect");
    const prevA = state.agentId;
    aSel.innerHTML = '<option value="">All Agents</option>' +
      agents.map((a) =>
        '<option value="' + esc(a.agent_id) + '">' + esc(a.agent_name) + " (" + a.calls + ")</option>"
      ).join("");
    aSel.value = prevA;

    // Action dropdown
    const actSel = document.getElementById("actionSelect");
    const prevAct = state.action;
    const actions = stats.actions || [];
    actSel.innerHTML = '<option value="">All Tools &amp; Resources</option>' +
      actions.map((ac) =>
        '<option value="' + esc(ac.action) + '">' + esc(ac.action) + " (" + ac.calls + ")</option>"
      ).join("");
    actSel.value = prevAct;

    // Per-Agent cards
    const grid = document.getElementById("agentsGrid");
    if (!agents.length) {{
      grid.innerHTML =
        '<div class="agent-card" style="grid-column:1/-1;cursor:default">' +
        '<div class="empty" style="padding:18px 10px"><h3>No agent calls recorded in this timeframe</h3>' +
        '<p>Connect ChatGPT, Claude, Cursor, or any MCP client and run a query to see per-agent stats here.</p></div></div>';
    }} else {{
      grid.innerHTML = agents.map((a) => {{
        const c = state.agentColors.get(a.agent_id) || "#22c55e";
        const selected = state.agentId === a.agent_id ? " selected" : "";
        const m = a.meta || {{}};
        const detailSub = [
          sourceLabel(a.agent_source),
          m.mcp_client_version ? "v" + m.mcp_client_version : null,
          m.redirect_host || null,
          m.transport || null,
        ].filter(Boolean).join(" · ");

        const chips = (a.top_actions || []).slice(0, 4).map((t) =>
          '<span class="tool-chip">' + esc(t.action) + "<b>" + t.count + "</b></span>"
        ).join("");

        return (
          '<div class="agent-card' + selected + '" style="--agent-color:' + c + '" data-agent-id="' + esc(a.agent_id) + '">' +
            '<div class="agent-top">' +
              '<div class="agent-id-wrap">' +
                '<div class="avatar">' + esc(initials(a.agent_name)) + '</div>' +
                '<div style="min-width:0">' +
                  '<div class="agent-name" title="' + esc(a.agent_name) + '">' + esc(a.agent_name) + '</div>' +
                  '<div class="agent-sub" title="' + esc(detailSub) + '">' + esc(detailSub) + '</div>' +
                '</div>' +
              '</div>' +
              '<div class="agent-calls">' +
                '<div class="num">' + fmtNum(a.calls) + '</div>' +
                '<div class="lbl">' + a.share_pct + '%</div>' +
              '</div>' +
            '</div>' +
            '<div class="bar-track"><div class="bar-fill" style="width:' + Math.max(3, a.share_pct) + '%"></div></div>' +
            '<div class="agent-metrics">' +
              '<div><div class="am-k">Items</div><div class="am-v">' + fmtNum(a.items_returned) + '</div></div>' +
              '<div><div class="am-k">Data</div><div class="am-v">' + fmtBytes(a.response_bytes) + '</div></div>' +
              '<div><div class="am-k">Avg</div><div class="am-v">' + a.avg_duration_ms + 'ms</div></div>' +
              '<div><div class="am-k">Errors</div><div class="am-v' + (a.error_calls > 0 ? " err" : "") + '">' + fmtNum(a.error_calls) + '</div></div>' +
            '</div>' +
            '<div class="tool-chips">' + chips + '</div>' +
            '<div class="agent-foot">' +
              '<span>Last seen ' + esc(fmtRel(a.last_seen)) + '</span>' +
              '<span>' + (state.agentId === a.agent_id ? "Filtered ✓" : "Click to filter") + '</span>' +
            '</div>' +
          '</div>'
        );
      }}).join("");

      grid.querySelectorAll(".agent-card[data-agent-id]").forEach((el) => {{
        el.addEventListener("click", () => {{
          const aid = el.getAttribute("data-agent-id");
          state.agentId = state.agentId === aid ? "" : aid;
          state.offset = 0;
          refreshAll();
        }});
      }});
    }}

    renderTimeline(stats.timeline || [], agents);
  }}

  function renderTimeline(buckets, agents) {{
    const svg = document.getElementById("chartSvg");
    const legend = document.getElementById("chartLegend");
    const tooltip = document.getElementById("chartTooltip");
    const wrap = document.getElementById("chartWrap");

    legend.innerHTML = agents.slice(0, 6).map((a) =>
      '<span class="legend-item"><span class="legend-swatch" style="background:' +
      (state.agentColors.get(a.agent_id) || "#22c55e") + '"></span>' + esc(a.agent_name) + "</span>"
    ).join("");

    if (!buckets.length) {{
      svg.innerHTML = "";
      return;
    }}

    document.getElementById("axisStart").textContent = fmtLocalTime(buckets[0].start_iso);
    document.getElementById("axisMid").textContent = fmtLocalTime(buckets[Math.floor(buckets.length / 2)].start_iso);
    document.getElementById("axisEnd").textContent = fmtLocalTime(buckets[buckets.length - 1].end_iso);

    const W = 960, H = 110, padTop = 8, padBot = 4;
    const maxVal = Math.max(1, ...buckets.map((b) => b.total));
    const slotW = W / buckets.length;
    const barW = Math.max(8, slotW - 10);
    const agentOrder = agents.map((a) => a.agent_id);

    let htmlSvg =
      '<line x1="0" y1="' + (H - padBot) + '" x2="' + W + '" y2="' + (H - padBot) + '" stroke="var(--border)" stroke-width="1"/>' +
      '<line x1="0" y1="' + (H / 2) + '" x2="' + W + '" y2="' + (H / 2) + '" stroke="var(--border)" stroke-dasharray="3 4" stroke-width="1"/>';

    buckets.forEach((b, i) => {{
      const x = i * slotW + (slotW - barW) / 2;
      let yCursor = H - padBot;
      const byAgent = b.by_agent || {{}};
      const keys = agentOrder.filter((k) => byAgent[k] > 0);
      Object.keys(byAgent).forEach((k) => {{ if (!keys.includes(k) && byAgent[k] > 0) keys.push(k); }});

      if (b.total === 0) {{
        htmlSvg += '<rect x="' + x.toFixed(1) + '" y="' + (H - padBot - 2) + '" width="' + barW.toFixed(1) + '" height="2" rx="1" fill="var(--border)" opacity="0.6"/>';
      }} else {{
        keys.forEach((aid) => {{
          const cnt = byAgent[aid] || 0;
          const segH = Math.max(3, (cnt / maxVal) * (H - padTop - padBot));
          yCursor -= segH;
          const col = state.agentColors.get(aid) || "#22c55e";
          htmlSvg += '<rect x="' + x.toFixed(1) + '" y="' + Math.max(padTop, yCursor).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + segH.toFixed(1) + '" rx="2.5" fill="' + col + '" opacity="0.92"/>';
        }});
      }}
      // Invisible hover hitbox for this bucket
      htmlSvg += '<rect class="bucket-hit" data-idx="' + i + '" x="' + (i * slotW).toFixed(1) + '" y="0" width="' + slotW.toFixed(1) + '" height="' + H + '" fill="transparent" style="cursor:crosshair"/>';
    }});

    svg.innerHTML = htmlSvg;

    svg.querySelectorAll(".bucket-hit").forEach((rect) => {{
      rect.addEventListener("mouseenter", (e) => {{
        const b = buckets[Number(rect.getAttribute("data-idx"))];
        if (!b) return;
        const lines = ['<div style="font-weight:700;margin-bottom:3px">' + esc(fmtLocalTime(b.start_iso)) + " – " + esc(fmtLocalTime(b.end_iso)) + "</div>"];
        lines.push('<div>Total: <b>' + b.total + '</b></div>');
        Object.entries(b.by_agent || {{}}).forEach(([aid, cnt]) => {{
          const col = state.agentColors.get(aid) || "#22c55e";
          const nm = state.agentNames.get(aid) || aid;
          lines.push('<div style="display:flex;align-items:center;gap:5px"><span style="width:7px;height:7px;border-radius:2px;background:' + col + ';display:inline-block"></span>' + esc(nm) + ": <b>" + cnt + "</b></div>");
        }});
        tooltip.innerHTML = lines.join("");
        tooltip.style.opacity = "1";
      }});
      rect.addEventListener("mousemove", (e) => {{
        const r = wrap.getBoundingClientRect();
        let left = e.clientX - r.left + 12;
        if (left + 190 > r.width) left = e.clientX - r.left - 190;
        tooltip.style.left = Math.max(4, left) + "px";
        tooltip.style.top = "6px";
      }});
      rect.addEventListener("mouseleave", () => {{
        tooltip.style.opacity = "0";
      }});
    }});
  }}

  function renderMediaGallery(items) {{
    const sec = document.getElementById("mediaGallerySection");
    const grid = document.getElementById("mediaGallery");
    const pill = document.getElementById("mediaCountPill");
    if (!items || !items.length) {{
      sec.style.display = "none";
      grid.innerHTML = "";
      return;
    }}
    sec.style.display = "block";
    pill.textContent = items.length + (items.length === 1 ? " item" : " items");
    grid.innerHTML = items.map((item) => {{
      const isImg = item.mime_type && item.mime_type.startsWith("image/");
      const thumbQ = item.is_thumbnail ? "?thumbnail=1" : "";
      const thumbHtml = isImg
        ? '<img src="/api/logs/media/' + encodeURIComponent(item.message_id) + thumbQ + '" alt="Media" loading="lazy" />'
        : '<div class="mg-file-icon">' + esc((item.message_type || "file").slice(0, 12)) + "</div>";
      const counts = [];
      if (item.tool_calls > 0) counts.push(item.tool_calls + " tool");
      if (item.url_fetches > 0) counts.push(item.url_fetches + " view" + (item.url_fetches === 1 ? "" : "s"));
      const badge = counts.join(" · ") || "media";
      const title = item.caption || item.filename || ("Message #" + item.message_id);
      const sub = [item.chat_name, item.sender_name, item.size_bytes ? fmtBytes(item.size_bytes) : null].filter(Boolean).join(" · ");
      const openHref = item.media_url
        ? '<a href="' + esc(item.media_url) + '" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">Open ↗</a>'
        : '<span>' + esc(fmtRel(item.last_accessed)) + '</span>';
      return (
        '<div class="mg-card" data-mid="' + esc(item.message_id) + '" title="Click to filter feed to message #' + esc(item.message_id) + '">' +
          '<div class="mg-thumb">' + thumbHtml + '<span class="mg-badge">' + esc(badge) + '</span></div>' +
          '<div class="mg-body">' +
            '<div class="mg-title">' + esc(title) + '</div>' +
            '<div class="mg-sub">' + esc(sub) + '</div>' +
            '<div class="mg-foot">' +
              '<span>' + esc((item.agents || []).slice(0, 2).join(", ")) + '</span>' +
              openHref +
            '</div>' +
          '</div>' +
        '</div>'
      );
    }}).join("");

    grid.querySelectorAll(".mg-card[data-mid]").forEach((card) => {{
      card.addEventListener("click", () => {{
        const mid = card.getAttribute("data-mid");
        searchInput.value = mid;
        state.query = mid;
        searchClear.classList.add("show");
        state.offset = 0;
        refreshAll();
      }});
    }});
  }}

  function hasReadableView(ev) {{
    if (ev.status !== "ok") return true;
    const r = ev.response;
    if (!r || typeof r !== "object") return false;
    if ((ev.action === "get_media" || ev.action === "media_url_fetch") && (r.media_metadata || r.message_id)) return true;
    if (Array.isArray(r.messages) || Array.isArray(r.chats) || Array.isArray(r.contacts)) return true;
    if (ev.action === "get_stats" || ev.action === "get_chat_info") return true;
    return false;
  }}

  function renderReadableResponse(ev) {{
    if (ev.status !== "ok") {{
      return '<div class="err-box">' + esc(ev.error_message || ev.response_summary || "Error") + "</div>";
    }}
    const r = ev.response;
    if (!r || typeof r !== "object") {{
      return '<pre class="json-view">' + esc(String(r)) + "</pre>";
    }}

    // get_media & media_url_fetch readable view with inline image preview & signed URL link!
    if ((ev.action === "get_media" || ev.action === "media_url_fetch") && (r.media_metadata || r.message_id)) {{
      const m = r.media_metadata || r;
      const previewInfo = m.inline_preview_resized && m.inline_preview_bytes != null
        ? fmtBytes(m.inline_preview_bytes) + " (downscaled from " + fmtBytes(m.size_bytes) + ")"
        : "";
      const rows = [
        ["status", m.status || "ok"],
        ["chat", m.chat_name],
        ["sender", m.sender_name],
        ["type", (m.message_type || "media") + (m.is_thumbnail ? " (thumbnail)" : "")],
        ["mime_type", m.mime_type || "—"],
        ["filename", m.filename || "—"],
        ["size", m.size_bytes != null ? fmtBytes(m.size_bytes) : "—"],
        ["vision_preview", previewInfo],
        ["caption", m.caption || "—"],
        ["note", m.note || ""],
      ].filter(([, v]) => v !== "" && v != null);

      let out = '<div class="kv-list">' + rows.map(([k, v]) =>
        '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(v) + "</div>"
      ).join("") + "</div>";

      if (m.media_url) {{
        const expLabel = m.media_url_expires_at ? ("Expires " + fmtLocalTime(m.media_url_expires_at)) : "Permanent signed URL";
        out +=
          '<div class="media-link-bar">' +
            '<span>' + esc(expLabel) + '</span>' +
            '<a href="' + esc(m.media_url) + '" target="_blank" rel="noopener noreferrer">Open full-res media ↗</a>' +
          '</div>';
      }}

      const isImg = m.mime_type && m.mime_type.startsWith("image/");
      if ((m.status === "ok" || m.status == null) && isImg && m.message_id) {{
        const thumbQ = m.is_thumbnail ? "?thumbnail=1" : "";
        out +=
          '<div class="media-preview">' +
            '<img src="/api/logs/media/' + encodeURIComponent(m.message_id) + thumbQ + '" alt="Media preview" loading="lazy" />' +
          "</div>";
      }}

      // Also show extracted text block if present (TXT / vCard / DOCX)
      const blocks = Array.isArray(r.blocks) ? r.blocks : [];
      if (blocks.length >= 2 && blocks[1].type === "text" && typeof blocks[1].text === "string") {{
        out += '<div style="margin-top:10px;font-size:11px;font-weight:700;color:var(--text-muted);text-transform:uppercase">Extracted Text</div>' +
          '<pre class="json-view" style="margin-top:6px;padding:8px;background:var(--bg-elev-2);border-radius:8px;border:1px solid var(--border)">' +
          esc(blocks[1].text.slice(0, 4000)) + "</pre>";
      }}
      return out;
    }}

    // Message list (get_messages, search_messages, get_message_context)
    if (Array.isArray(r.messages)) {{
      if (!r.messages.length) return '<div style="color:var(--text-muted);font-size:12.5px">No messages returned.</div>';
      const header = r.chat && (r.chat.name || r.chat.chat_name)
        ? '<div style="font-size:12px;font-weight:700;margin-bottom:8px;color:var(--text-muted)">Chat: ' + esc(r.chat.name || r.chat.chat_name) + "</div>"
        : "";
      return header + '<div class="msg-feed">' + r.messages.slice(0, 60).map((m) => {{
        const cls = (m.from_me ? " from-me" : "") + (m.is_target ? " target" : "");
        const chatTag = m.chat_name ? ' <span class="pill">' + esc(m.chat_name) + "</span>" : "";
        const typeTag = m.message_type && m.message_type !== "text"
          ? ' <span class="pill">' + esc(m.message_type) + "</span>"
          : "";
        return (
          '<div class="msg-card' + cls + '">' +
            '<div class="msg-meta">' +
              '<div><span class="msg-sender">' + esc(m.sender_name || "Unknown") + "</span>" + chatTag + typeTag + "</div>" +
              '<div>' + esc(m.timestamp ? fmtLocalTime(m.timestamp) : "") + " · #" + esc(m.message_id) + "</div>" +
            "</div>" +
            '<div class="msg-text">' + esc(m.text || (m.media ? "[" + m.message_type + "]" : "(empty)")) + "</div>" +
          "</div>"
        );
      }}).join("") + (r.messages.length > 60 ? '<div style="font-size:11px;color:var(--text-dim);text-align:center">Showing first 60 of ' + r.messages.length + " messages (switch to Raw JSON for all)</div>" : "") + "</div>";
    }}

    // get_recent_activity (chats with nested messages)
    if (ev.action === "get_recent_activity" && Array.isArray(r.chats)) {{
      if (!r.chats.length) return '<div style="color:var(--text-muted);font-size:12.5px">No recent messages in window.</div>';
      return '<div class="msg-feed">' + r.chats.map((c) => {{
        const msgsHtml = (c.messages || []).slice(0, 10).map((m) =>
          '<div style="margin-top:4px;font-size:12.5px"><b>' + esc(m.sender_name) + ':</b> ' + esc(m.text || "[" + m.message_type + "]") + "</div>"
        ).join("");
        return (
          '<div class="msg-card">' +
            '<div class="msg-meta"><span class="msg-sender">' + esc(c.chat_name) + '</span><span>' + (c.messages || []).length + " msg(s)</span></div>" +
            msgsHtml +
          "</div>"
        );
      }}).join("") + "</div>";
    }}

    // list_chats
    if (Array.isArray(r.chats)) {{
      if (!r.chats.length) return '<div style="color:var(--text-muted);font-size:12.5px">No chats returned.</div>';
      return '<div class="msg-feed">' + r.chats.slice(0, 40).map((c) =>
        '<div class="msg-card">' +
          '<div class="msg-meta">' +
            '<div><span class="msg-sender">' + esc(c.name) + '</span> <span class="pill">' + esc(c.chat_type) + "</span>" +
            (c.unread_count > 0 ? ' <span class="pill" style="color:var(--accent);border-color:var(--accent-border)">' + c.unread_count + " unread</span>" : "") +
            "</div>" +
            '<div>#' + esc(c.chat_id) + " · " + fmtNum(c.message_count) + " msgs</div>" +
          "</div>" +
          '<div class="msg-text" style="color:var(--text-muted);font-size:12px">' + esc(c.last_message_preview || "") + "</div>" +
        "</div>"
      ).join("") + "</div>";
    }}

    // search_contacts
    if (Array.isArray(r.contacts)) {{
      if (!r.contacts.length) return '<div style="color:var(--text-muted);font-size:12.5px">No contacts returned.</div>';
      return '<div class="msg-feed">' + r.contacts.map((c) =>
        '<div class="msg-card">' +
          '<div class="msg-meta"><span class="msg-sender">' + esc(c.name) + '</span><span>' + esc(c.phone_number || c.jid) + "</span></div>" +
          '<div style="font-size:11.5px;color:var(--text-dim);font-family:var(--font-mono)">' + esc(c.jid) + (c.direct_chat_id ? " · chat_id=" + c.direct_chat_id : "") + "</div>" +
        "</div>"
      ).join("") + "</div>";
    }}

    // get_chat_info / get_stats key-value summary
    const entries = Object.entries(r).filter(([, v]) => v !== null && v !== undefined && typeof v !== "object");
    return '<div class="kv-list">' + entries.map(([k, v]) =>
      '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(v) + "</div>"
    ).join("") + "</div>";
  }}

  function renderEvents(data) {{
    const events = data.events || [];
    const total = data.total || 0;
    document.getElementById("eventsCountPill").textContent =
      fmtNum(total) + (total === 1 ? " event" : " events");

    const listEl = document.getElementById("eventsList");
    if (!events.length) {{
      listEl.innerHTML =
        '<div class="empty"><h3>No matching events</h3>' +
        '<p>Try widening the time window or clearing filters.</p></div>';
      document.getElementById("pager").style.display = "none";
      return;
    }}

    listEl.innerHTML = events.map((ev) => {{
      const isOpen = state.expandedIds.has(ev.id);
      const col = colorForAgent(ev.agent_id, ev.agent_name);
      const actCls = actionClass(ev.action, ev.kind);
      const isErr = ev.status !== "ok";
      const readableAvailable = hasReadableView(ev);
      const mode = state.viewModes.get(ev.id) || (readableAvailable ? "readable" : "json");

      const reqArgs = ev.request && typeof ev.request === "object" ? Object.entries(ev.request) : [];
      const reqTable = reqArgs.length
        ? '<div class="kv-list">' + reqArgs.map(([k, v]) =>
            '<div class="kv-k">' + esc(k) + '</div><div class="kv-v">' + esc(typeof v === "object" ? JSON.stringify(v) : v) + "</div>"
          ).join("") + "</div>"
        : '<div style="color:var(--text-dim);font-size:12px">No arguments (defaults used)</div>';

      const respBody = mode === "readable" && readableAvailable
        ? renderReadableResponse(ev)
        : '<pre class="json-view">' + highlightJson(ev.response) + "</pre>";

      const m = ev.agent_meta || {{}};
      const metaBits = [
        ["Agent ID", ev.agent_id],
        ["Identified via", sourceLabel(ev.agent_source)],
        m.oauth_client_name ? ["OAuth Client", m.oauth_client_name] : null,
        m.redirect_host ? ["Callback", m.redirect_host] : null,
        m.mcp_client_name ? ["MCP Client", m.mcp_client_name + (m.mcp_client_version ? " v" + m.mcp_client_version : "")] : null,
        m.transport ? ["Transport", m.transport] : null,
        m.remote_ip ? ["IP", m.remote_ip] : null,
        ["Payload", fmtBytes(ev.response_bytes)],
        ["UTC", ev.timestamp_iso],
        m.user_agent ? ["User-Agent", m.user_agent] : null,
      ].filter(Boolean).map(([k, v]) => "<span>" + esc(k) + ": <b>" + esc(v) + "</b></span>").join("");

      return (
        '<div class="ev-item' + (isOpen ? " open" : "") + '" data-ev-id="' + ev.id + '">' +
          '<div class="ev-row">' +
            '<div class="chev">▸</div>' +
            '<div class="col-time" title="' + esc(ev.timestamp_iso) + '">' +
              '<div class="time-rel">' + esc(fmtRel(ev.timestamp_iso)) + "</div>" +
              '<div class="time-abs">' + esc(fmtLocalTime(ev.timestamp_iso)) + "</div>" +
            "</div>" +
            '<div class="col-agent"><span class="agent-pill" title="' + esc(ev.agent_name + " (" + sourceLabel(ev.agent_source) + ")") + '">' +
              '<span class="agent-dot" style="background:' + col + '"></span>' + esc(ev.agent_name) +
            "</span></div>" +
            '<div class="col-action"><span class="action-badge ' + actCls + '" title="' + esc(ev.action) + '">' + esc(ev.action) + "</span></div>" +
            '<div class="col-asked" title="' + esc(ev.request_summary) + '">' + esc(ev.request_summary) + "</div>" +
            '<div class="col-got' + (isErr ? " err" : "") + '" title="' + esc(ev.response_summary) + '">' + esc(ev.response_summary) + "</div>" +
            '<div class="col-dur">' + ev.duration_ms + 'ms <span class="status-dot ' + (isErr ? "err" : "ok") + '"></span></div>' +
          "</div>" +
          '<div class="ev-detail">' +
            '<div class="detail-grid">' +
              '<div class="panel">' +
                '<div class="panel-head">' +
                  '<span>Asked (Request)</span>' +
                  '<div class="panel-tools"><button class="copy-btn" data-copy="req" data-id="' + ev.id + '">Copy JSON</button></div>' +
                "</div>" +
                '<div class="panel-body">' + reqTable + "</div>" +
              "</div>" +
              '<div class="panel">' +
                '<div class="panel-head">' +
                  '<span>Got Back (Response)</span>' +
                  '<div class="panel-tools">' +
                    (readableAvailable ? '<button class="tab-btn' + (mode === "readable" ? " active" : "") + '" data-mode="readable" data-id="' + ev.id + '">Readable</button>' : "") +
                    '<button class="tab-btn' + (mode === "json" ? " active" : "") + '" data-mode="json" data-id="' + ev.id + '">Raw JSON</button>' +
                    '<button class="copy-btn" data-copy="resp" data-id="' + ev.id + '">Copy</button>' +
                  "</div>" +
                "</div>" +
                '<div class="panel-body">' + respBody + "</div>" +
              "</div>" +
            "</div>" +
            '<div class="meta-strip">' + metaBits + "</div>" +
          "</div>" +
        "</div>"
      );
    }}).join("");

    const evById = new Map(events.map((e) => [e.id, e]));

    listEl.querySelectorAll(".ev-item").forEach((item) => {{
      const id = Number(item.getAttribute("data-ev-id"));
      item.querySelector(".ev-row").addEventListener("click", () => {{
        if (state.expandedIds.has(id)) {{
          state.expandedIds.delete(id);
          item.classList.remove("open");
        }} else {{
          state.expandedIds.add(id);
          item.classList.add("open");
        }}
      }});
    }});

    listEl.querySelectorAll(".tab-btn[data-mode]").forEach((btn) => {{
      btn.addEventListener("click", (e) => {{
        e.stopPropagation();
        const id = Number(btn.getAttribute("data-id"));
        const mode = btn.getAttribute("data-mode");
        state.viewModes.set(id, mode);
        renderEvents(state.lastEvents);
      }});
    }});

    listEl.querySelectorAll(".copy-btn[data-copy]").forEach((btn) => {{
      btn.addEventListener("click", async (e) => {{
        e.stopPropagation();
        const id = Number(btn.getAttribute("data-id"));
        const which = btn.getAttribute("data-copy");
        const ev = evById.get(id);
        if (!ev) return;
        const payload = which === "req" ? ev.request : ev.response;
        try {{
          await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
          const old = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(() => (btn.textContent = old), 1200);
        }} catch (_err) {{}}
      }});
    }});

    // Pagination
    const pager = document.getElementById("pager");
    if (total > state.limit || state.offset > 0) {{
      pager.style.display = "flex";
      const start = state.offset + 1;
      const end = Math.min(total, state.offset + events.length);
      document.getElementById("pagerInfo").textContent = "Showing " + start + "–" + end + " of " + fmtNum(total);
      document.getElementById("prevPageBtn").disabled = state.offset <= 0;
      document.getElementById("nextPageBtn").disabled = !data.has_more;
    }} else {{
      pager.style.display = "none";
    }}
  }}

  // Event bindings
  document.querySelectorAll("#rangeSeg button").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      document.querySelectorAll("#rangeSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.hours = Number(btn.getAttribute("data-hours"));
      state.offset = 0;
      refreshAll();
    }});
  }});

  document.querySelectorAll("#statusSeg button").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      document.querySelectorAll("#statusSeg button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.status = btn.getAttribute("data-status") || "";
      state.offset = 0;
      refreshAll();
    }});
  }});

  document.getElementById("agentSelect").addEventListener("change", (e) => {{
    state.agentId = e.target.value;
    state.offset = 0;
    refreshAll();
  }});

  document.getElementById("clearAgentFilter").addEventListener("click", () => {{
    state.agentId = "";
    state.offset = 0;
    refreshAll();
  }});

  document.getElementById("actionSelect").addEventListener("change", (e) => {{
    state.action = e.target.value;
    state.offset = 0;
    refreshAll();
  }});

  const mediaOnlyBtn = document.getElementById("mediaOnlyBtn");
  mediaOnlyBtn.addEventListener("click", () => {{
    state.mediaOnly = !state.mediaOnly;
    mediaOnlyBtn.classList.toggle("btn-live", state.mediaOnly);
    mediaOnlyBtn.classList.toggle("on", state.mediaOnly);
    state.offset = 0;
    refreshAll();
  }});

  let searchDebounce = null;
  const searchInput = document.getElementById("searchInput");
  const searchClear = document.getElementById("searchClear");
  searchInput.addEventListener("input", () => {{
    state.query = searchInput.value;
    searchClear.classList.toggle("show", Boolean(state.query));
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => {{
      state.offset = 0;
      refreshAll();
    }}, 220);
  }});
  searchClear.addEventListener("click", () => {{
    searchInput.value = "";
    state.query = "";
    searchClear.classList.remove("show");
    state.offset = 0;
    refreshAll();
  }});
  document.addEventListener("keydown", (e) => {{
    if (e.key === "/" && document.activeElement !== searchInput && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {{
      e.preventDefault();
      searchInput.focus();
    }}
  }});

  document.getElementById("prevPageBtn").addEventListener("click", () => {{
    state.offset = Math.max(0, state.offset - state.limit);
    refreshAll();
  }});
  document.getElementById("nextPageBtn").addEventListener("click", () => {{
    state.offset += state.limit;
    refreshAll();
  }});

  document.getElementById("refreshBtn").addEventListener("click", refreshAll);

  const liveBtn = document.getElementById("liveBtn");
  function syncLiveTimer() {{
    if (state.timer) clearInterval(state.timer);
    state.timer = state.live ? setInterval(refreshAll, 5000) : null;
    liveBtn.classList.toggle("on", state.live);
  }}
  liveBtn.addEventListener("click", () => {{
    state.live = !state.live;
    syncLiveTimer();
    if (state.live) refreshAll();
  }});

  document.getElementById("exportBtn").addEventListener("click", () => {{
    const q = state.hours > 0 ? "?hours=" + encodeURIComponent(state.hours) : "";
    window.location.href = "/api/logs/export" + q;
  }});

  document.getElementById("clearBtn").addEventListener("click", async () => {{
    if (!confirm("Clear all recorded activity log entries? This cannot be undone.")) return;
    const res = await fetch("/api/logs/clear", {{
      method: "POST",
      credentials: "same-origin",
      headers: {{ "X-Requested-With": "whatsapp-mcp-viewer" }},
    }});
    if (res.ok) {{
      state.offset = 0;
      state.expandedIds.clear();
      refreshAll();
    }}
  }});

  // Light / Dark theme toggle
  const themeBtn = document.getElementById("themeBtn");
  function applyTheme(t) {{
    document.documentElement.setAttribute("data-theme", t);
    themeBtn.textContent = t === "dark" ? "Light" : "Dark";
    try {{ localStorage.setItem("wa_mcp_theme", t); }} catch (_e) {{}}
  }}
  const savedTheme = (() => {{ try {{ return localStorage.getItem("wa_mcp_theme"); }} catch (_e) {{ return null; }} }})();
  applyTheme(savedTheme === "light" ? "light" : "dark");
  themeBtn.addEventListener("click", () => {{
    const cur = document.documentElement.getAttribute("data-theme");
    applyTheme(cur === "dark" ? "light" : "dark");
  }});

  syncLiveTimer();
  refreshAll();
}})();
</script>
</body>
</html>
"""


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
        if not guard.can_login_remotely:
            return JSONResponse(
                {
                    "error": "Forbidden",
                    "detail": "Audit log viewer is restricted to localhost unless a server passphrase or API key is configured.",
                },
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )
        if is_html:
            return RedirectResponse("/logs/login", status_code=302, headers=VIEWER_API_HEADERS)
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers=VIEWER_API_HEADERS)

    async def logs_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=True)
        return HTMLResponse(
            render_dashboard_html(show_logout=is_remote),
            headers=VIEWER_HTML_HEADERS,
        )

    async def logs_login(request: Request) -> Response:
        if _is_direct_localhost(request):
            return RedirectResponse("/logs", status_code=302, headers=VIEWER_API_HEADERS)
        if not guard.can_login_remotely:
            return _unauthorized(request, is_html=False)
        if request.method == "GET":
            return _render_login_html()

        if guard.is_locked_out():
            return _render_login_html(
                error="Too many failed attempts. Please wait 5 minutes before trying again.",
                status_code=429,
            )

        form = await request.form()
        password = str(form.get("password", ""))
        if not guard.check_password(password):
            guard.record_failure()
            return _render_login_html(error="Incorrect passphrase or API key.", status_code=401)

        resp = RedirectResponse("/logs", status_code=302, headers=VIEWER_API_HEADERS)
        guard.issue_cookie(resp, request)
        return resp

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
            limit=_parse_int_param(request, "limit", 50),
            offset=_parse_int_param(request, "offset", 0),
        )
        return JSONResponse(data, headers=VIEWER_API_HEADERS)

    async def api_media_gallery(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        items = audit_logger.list_media_gallery(
            hours=_parse_float_param(request, "hours"),
            limit=_parse_int_param(request, "limit", 24),
        )
        return JSONResponse({"items": items}, headers=VIEWER_API_HEADERS)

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
        try:
            att = repo.get_media(
                message_id=mid,
                thumbnail=want_thumb,
                allow_thumbnail_fallback=True,
                max_bytes=HARD_MAX_MEDIA_BYTES,
            )
        except Exception:
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        if att.status != "ok" or att.data is None or att.mime_type not in INLINE_IMAGE_MIME_TYPES:
            return Response(status_code=404, headers=VIEWER_API_HEADERS)
        return Response(
            content=att.data,
            media_type=att.mime_type,
            headers={
                **VIEWER_API_HEADERS,
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    return {
        "logs_page": logs_page,
        "logs_login": logs_login,
        "logs_logout": logs_logout,
        "api_logs": api_logs,
        "api_stats": api_stats,
        "api_media_gallery": api_media_gallery,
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
    mcp.custom_route("/api/logs/export", methods=["GET"])(h["api_export"])
    mcp.custom_route("/api/logs/clear", methods=["POST"])(h["api_clear"])
    mcp.custom_route("/api/logs/media/{message_id}", methods=["GET"])(h["api_media_preview"])
    return guard


def build_standalone_viewer_app(
    audit_logger: AuditLogger,
    *,
    repo: WhatsAppRepository | None = None,
) -> Starlette:
    """Build a standalone localhost-only Starlette app for viewing logs without running the MCP endpoint."""
    guard = ViewerAuthGuard(secret_verifier=None, allow_remote=False)
    h = _build_viewer_handlers(audit_logger, repo=repo, guard=guard)

    async def root_redirect(_request: Request) -> RedirectResponse:
        return RedirectResponse("/logs", status_code=302)

    return Starlette(
        routes=[
            Route("/", root_redirect, methods=["GET"]),
            Route("/logs", h["logs_page"], methods=["GET"]),
            Route("/api/logs", h["api_logs"], methods=["GET"]),
            Route("/api/logs/stats", h["api_stats"], methods=["GET"]),
            Route("/api/logs/media-gallery", h["api_media_gallery"], methods=["GET"]),
            Route("/api/logs/export", h["api_export"], methods=["GET"]),
            Route("/api/logs/clear", h["api_clear"], methods=["POST"]),
            Route("/api/logs/media/{message_id}", h["api_media_preview"], methods=["GET"]),
        ]
    )
