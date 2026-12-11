"""Simple landing page for HTTP mode (`/`)."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from whatsapp_mcp.audit_ui import VIEWER_HTML_HEADERS

HOME_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>WhatsApp MCP</title>
  <style>
    :root {
      --bg: #0c1220;
      --panel: #121a2b;
      --line: #243149;
      --text: #e8eef9;
      --muted: #8fa0bb;
      --accent: #3dd68c;
      --accent-dim: rgba(61, 214, 140, 0.14);
      --radius: 14px;
      --font: "IBM Plex Sans", "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; color: var(--text); font-family: var(--font);
      background:
        radial-gradient(900px 480px at 12% -8%, #163024 0%, transparent 55%),
        radial-gradient(700px 420px at 100% 0%, #1a2540 0%, transparent 50%),
        var(--bg);
      display: flex; align-items: center; justify-content: center; padding: 24px;
    }
    .card {
      width: min(520px, 100%); background: var(--panel); border: 1px solid var(--line);
      border-radius: var(--radius); padding: 28px 26px; box-shadow: 0 24px 60px rgba(0,0,0,0.35);
    }
    .badge {
      display: inline-flex; align-items: center; gap: 6px;
      background: var(--accent-dim); color: var(--accent);
      border: 1px solid rgba(61,214,140,0.35); border-radius: 999px;
      font-size: 12px; font-weight: 650; padding: 4px 10px; margin-bottom: 14px;
    }
    h1 { margin: 0 0 8px; font-size: 22px; letter-spacing: -0.01em; }
    p { margin: 0 0 20px; color: var(--muted); font-size: 14px; line-height: 1.5; }
    .links { display: grid; gap: 10px; }
    a.item {
      display: block; text-decoration: none; color: var(--text);
      border: 1px solid var(--line); border-radius: 12px; padding: 14px 14px;
      background: #0d1524; transition: border-color 0.15s ease, background 0.15s ease;
    }
    a.item:hover { border-color: rgba(61,214,140,0.45); background: #122033; }
    a.item strong { display: block; font-size: 14px; margin-bottom: 3px; }
    a.item span { display: block; font-size: 12px; color: var(--muted); line-height: 1.4; }
    .foot { margin-top: 18px; font-size: 11px; color: var(--muted); }
    .foot code { color: #c6d4ea; }
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">WhatsApp MCP · read-only</div>
    <h1>Local WhatsApp for agents</h1>
    <p>Pick a human UI, or point an MCP client at <code>/mcp</code>.</p>
    <div class="links">
      <a class="item" href="/browse">
        <strong>Browse</strong>
        <span>Read chats, search, and run the same tools agents use.</span>
      </a>
      <a class="item" href="/logs">
        <strong>Activity log</strong>
        <span>See which agents called which tools, plus media access.</span>
      </a>
      <a class="item" href="/health">
        <strong>Health</strong>
        <span>JSON status check for monitoring.</span>
      </a>
    </div>
    <div class="foot">MCP endpoint: <code>/mcp</code> · localhost needs no login; remote UIs use your passphrase</div>
  </div>
</body>
</html>
"""


def render_home_html() -> str:
    return HOME_HTML


def register_home_route(mcp) -> None:
    """Mount a public landing page at ``/``."""

    async def home(_request: Request) -> Response:
        return HTMLResponse(render_home_html(), headers=VIEWER_HTML_HEADERS)

    mcp.custom_route("/", methods=["GET"])(home)
