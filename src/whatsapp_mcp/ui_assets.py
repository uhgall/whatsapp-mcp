"""Static HTML/CSS/JS for the human UIs (/, /browse, /logs), shipped in ``whatsapp_mcp/static``."""

from __future__ import annotations

from importlib.resources import files

from starlette.requests import Request
from starlette.responses import Response

_STATIC = files("whatsapp_mcp") / "static"

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}

STATIC_ASSET_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


def load_page(name: str, **slots: str) -> str:
    """Read ``static/<name>`` and fill ``<!--SLOT-->`` markers (values must already be safe HTML)."""
    text = (_STATIC / name).read_text(encoding="utf-8")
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
