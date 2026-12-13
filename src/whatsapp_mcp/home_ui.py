"""Landing page for HTTP mode (`/`) with cloud-agent connection details."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from whatsapp_mcp.audit_ui import LOGOUT_FORM, VIEWER_HTML_HEADERS, ViewerAuthGuard
from whatsapp_mcp.ui_assets import load_page

if TYPE_CHECKING:
    from whatsapp_mcp.oauth import LocalOAuthProvider

# Suggested connector name when adding this server in ChatGPT / Claude.ai / Muse.
DEFAULT_MCP_NAME = "whatsapp"


def _copy_row(*, label: str, value: str, hint: str = "") -> str:
    safe_label = html.escape(label)
    safe_value = html.escape(value)
    safe_hint = html.escape(hint) if hint else ""
    hint_html = f'<div class="hint">{safe_hint}</div>' if safe_hint else ""
    return (
        f'<div class="field">'
        f'<div class="field-label">{safe_label}</div>'
        f'<div class="copy-row">'
        f'<code class="value" data-copy="{safe_value}">{safe_value}</code>'
        f'<button type="button" class="copy-btn" data-copy="{safe_value}" aria-label="Copy {safe_label}">Copy</button>'
        f"</div>"
        f"{hint_html}"
        f"</div>"
    )


def render_home_html(
    *,
    mcp_name: str = DEFAULT_MCP_NAME,
    mcp_url: str | None = None,
    oauth_passphrase: str | None = None,
    show_logout: bool = False,
) -> str:
    """Render the landing page. Secrets are only filled when the caller has authorized the request."""
    if mcp_url and oauth_passphrase:
        setup = (
            '<section class="setup">'
            "<h2>Connect a cloud agent</h2>"
            "<p>In ChatGPT, Claude.ai, Muse, or another remote MCP client, add a connector with "
            "<strong>OAuth</strong> (leave Client ID &amp; Secret blank). Paste these values, then "
            "approve the browser prompt with your passphrase.</p>"
            f"{_copy_row(label='MCP name', value=mcp_name, hint='Friendly label in the client — any name works.')}"
            f"{_copy_row(label='MCP URL', value=mcp_url, hint='Streamable HTTP endpoint (OAuth 2.1 + PKCE).')}"
            f"{_copy_row(label='OAuth passphrase', value=oauth_passphrase, hint='Entered on the approval page when the agent connects.')}"
            '<p class="setup-note">Auth type: <strong>OAuth</strong> · Dynamic Client Registration · no client secret needed</p>'
            "</section>"
        )
    elif mcp_url:
        setup = (
            '<section class="setup">'
            "<h2>Connect a cloud agent</h2>"
            f"<p>MCP URL is <code>{html.escape(mcp_url)}</code>. Configure "
            "<code>WHATSAPP_MCP_OAUTH_PASSWORD</code> in <code>local/.env</code> to enable OAuth approval.</p>"
            "</section>"
        )
    else:
        setup = (
            '<section class="setup">'
            "<h2>Connect a cloud agent</h2>"
            "<p>Set <code>WHATSAPP_MCP_PUBLIC_URL</code> and <code>WHATSAPP_MCP_OAUTH_PASSWORD</code> "
            "in gitignored <code>local/.env</code>, then restart. Open this page again to copy the "
            "MCP name, URL, and passphrase.</p>"
            "</section>"
        )

    logout = LOGOUT_FORM if show_logout else ""
    return load_page("home.html", setup=setup, logout=logout)


def register_home_route(
    mcp,
    *,
    guard: ViewerAuthGuard,
    oauth_provider: LocalOAuthProvider | None = None,
    mcp_path: str = "/mcp",
) -> None:
    """Mount an auth-aware landing page at ``/`` (localhost free; remote needs passphrase)."""

    norm_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"

    def _unauthorized() -> Response:
        return HTMLResponse("Not Found", status_code=404, headers=VIEWER_HTML_HEADERS)

    async def home_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized()

        mcp_url: str | None = None
        passphrase: str | None = None
        if oauth_provider is not None:
            mcp_url = oauth_provider.resource_server_url
            passphrase = oauth_provider.passphrase
        elif getattr(mcp, "_public_url", None):
            base = str(mcp._public_url).rstrip("/")
            mcp_url = f"{base}{norm_path}"

        return HTMLResponse(
            render_home_html(
                mcp_name=DEFAULT_MCP_NAME,
                mcp_url=mcp_url,
                oauth_passphrase=passphrase,
                show_logout=is_remote,
            ),
            headers=VIEWER_HTML_HEADERS,
        )

    mcp.custom_route("/", methods=["GET"])(home_page)


# Kept for the standalone localhost-only viewer app (no OAuth secrets to show).
async def home_page(_request: Request) -> Response:
    return HTMLResponse(render_home_html(), headers=VIEWER_HTML_HEADERS)
