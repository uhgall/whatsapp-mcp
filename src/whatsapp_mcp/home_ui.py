"""Landing page for HTTP mode (`/`)."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from whatsapp_mcp.audit_ui import VIEWER_HTML_HEADERS
from whatsapp_mcp.ui_assets import load_page


def render_home_html() -> str:
    return load_page("home.html")


async def home_page(_request: Request) -> Response:
    return HTMLResponse(render_home_html(), headers=VIEWER_HTML_HEADERS)


def register_home_route(mcp) -> None:
    """Mount a public landing page at ``/``."""
    mcp.custom_route("/", methods=["GET"])(home_page)
