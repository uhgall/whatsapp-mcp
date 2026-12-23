"""Shared navigation and packaged HTML, CSS and JavaScript for the local viewer."""

from __future__ import annotations

from importlib.resources import files

from starlette.requests import Request
from starlette.responses import Response

_STATIC = files("whatsapp_mcp") / "static"

_PAGES = {
    "home.html": ("/", "Home"),
    "browse.html": ("/browse", "Browse"),
    "media.html": ("/media", "Media"),
    "logs.html": ("/logs", "Activity log"),
    "errors.html": ("/errors", "Errors"),
}


def _navigation(page: str, request: Request | None, show_logout: bool) -> str:
    """Use a stable order, omitting unavailable routes in the standalone and no-audit viewers."""
    routes = getattr(request.app, "routes", None) if request is not None else None
    mounted = {getattr(route, "path", None) for route in routes} if routes is not None else None
    links = ['<nav class="topnav" aria-label="Main navigation">']
    for name, (path, label) in _PAGES.items():
        if mounted is not None and path not in mounted:
            continue
        current = ' aria-current="page"' if name == page else ""
        links.append(f'<a href="{path}"{current}>{label}</a>')
    if show_logout:
        links.append(
            '<form method="post" action="/logs/logout" class="logout-form">'
            '<button type="submit">Sign out</button></form>'
        )
    links.append(
        '<button type="button" id="themeBtn" class="theme-toggle" '
        'title="Switch to light theme" aria-label="Switch to light theme">Light</button>'
    )
    return "".join(links) + "</nav>"


_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}

STATIC_ASSET_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


def load_page(name: str, *, request: Request | None = None, show_logout: bool = False, **slots: str) -> str:
    """Read ``static/<name>`` and fill ``<!--SLOT-->`` markers (values must already be safe HTML)."""
    text = (_STATIC / name).read_text(encoding="utf-8")
    if '<script src="/static/theme.js"></script>' not in text:
        text = text.replace("<head>", '<head>\n  <script src="/static/theme.js"></script>', 1)
    if name in _PAGES:
        slots["navigation"] = _navigation(name, request, show_logout)
    for key, value in slots.items():
        text = text.replace(f"<!--{key.upper()}-->", value)
    return text


async def static_asset(request: Request) -> Response:
    """Serve CSS/JS from the package. Public: these files contain no data or secrets."""
    name = request.path_params.get("name", "")
    suffix = name[name.rfind(".") :] if "." in name else ""
    if "/" in name or "\\" in name or name.startswith(".") or suffix not in _CONTENT_TYPES:
        return Response(status_code=404)
    resource = _STATIC / name
    if not resource.is_file():
        return Response(status_code=404)
    return Response(
        content=resource.read_bytes(),
        media_type=_CONTENT_TYPES[suffix],
        headers=STATIC_ASSET_HEADERS,
    )
