"""Human-friendly thread browser for manually exercising the same read-only MCP tools."""

from __future__ import annotations

import json
import traceback
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from whatsapp_mcp.audit_ui import (
    VIEWER_API_HEADERS,
    VIEWER_HTML_HEADERS,
    ViewerAuthGuard,
)

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from whatsapp_mcp.db import WhatsAppRepository

TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "list_chats",
        "label": "Chats",
        "blurb": "Browse conversations by recent activity.",
        "fields": [
            {"name": "query", "label": "Filter name / phone", "type": "text"},
            {
                "name": "chat_type",
                "label": "Type",
                "type": "select",
                "options": ["all", "direct", "group", "broadcast", "channel"],
                "default": "all",
            },
            {"name": "only_unread", "label": "Unread only", "type": "checkbox"},
            {"name": "limit", "label": "Limit", "type": "number", "default": 40},
        ],
    },
    {
        "id": "get_messages",
        "label": "Read thread",
        "blurb": "Load messages for one chat.",
        "fields": [
            {"name": "chat_id", "label": "Chat ID", "type": "number", "required": True},
            {"name": "limit", "label": "Limit", "type": "number", "default": 50},
            {"name": "offset", "label": "Offset", "type": "number", "default": 0},
            {"name": "after", "label": "After (ISO date)", "type": "text"},
            {"name": "before", "label": "Before (ISO date)", "type": "text"},
            {"name": "sender", "label": "Sender", "type": "text"},
            {"name": "include_system", "label": "Include system", "type": "checkbox"},
            {"name": "oldest_first", "label": "Oldest first", "type": "checkbox"},
        ],
    },
    {
        "id": "search_messages",
        "label": "Search",
        "blurb": "FTS keyword search across chats (falls back to LIKE).",
        "fields": [
            {"name": "query", "label": "Query", "type": "text", "required": True},
            {"name": "chat_id", "label": "Chat ID (optional)", "type": "number"},
            {"name": "mode", "label": "Mode", "type": "select", "options": ["auto", "fts", "like"], "default": "auto"},
            {"name": "exact_phrase", "label": "Exact phrase", "type": "checkbox"},
            {"name": "sender", "label": "Sender", "type": "text"},
            {"name": "after", "label": "After", "type": "text"},
            {"name": "before", "label": "Before", "type": "text"},
            {"name": "message_type", "label": "Type", "type": "text"},
            {"name": "starred_only", "label": "Starred only", "type": "checkbox"},
            {"name": "limit", "label": "Limit", "type": "number", "default": 30},
        ],
    },
    {
        "id": "deep_search",
        "label": "Deep search",
        "blurb": "Exhaustive substring match when FTS misses a fragment.",
        "fields": [
            {"name": "query", "label": "Substring", "type": "text", "required": True},
            {"name": "chat_id", "label": "Chat ID (optional)", "type": "number"},
            {"name": "sender", "label": "Sender", "type": "text"},
            {"name": "limit", "label": "Limit", "type": "number", "default": 30},
        ],
    },
    {
        "id": "get_message_context",
        "label": "Message context",
        "blurb": "Surrounding turns around one message.",
        "fields": [
            {"name": "message_id", "label": "Message ID", "type": "number", "required": True},
            {"name": "before_count", "label": "Before", "type": "number", "default": 10},
            {"name": "after_count", "label": "After", "type": "number", "default": 10},
            {"name": "include_system", "label": "Include system", "type": "checkbox"},
        ],
    },
    {
        "id": "search_contacts",
        "label": "Contacts",
        "blurb": "Find people by name, phone, or JID.",
        "fields": [
            {"name": "query", "label": "Query", "type": "text"},
            {"name": "limit", "label": "Limit", "type": "number", "default": 25},
        ],
    },
    {
        "id": "get_chat_info",
        "label": "Chat info",
        "blurb": "Metadata for one conversation.",
        "fields": [
            {"name": "chat_id", "label": "Chat ID", "type": "number"},
            {"name": "jid", "label": "JID", "type": "text"},
        ],
    },
    {
        "id": "get_recent_activity",
        "label": "Recent activity",
        "blurb": "Cross-chat digest for the last N hours.",
        "fields": [
            {"name": "hours", "label": "Hours", "type": "number", "default": 24},
            {"name": "unread_only", "label": "Unread only", "type": "checkbox"},
            {"name": "limit", "label": "Limit", "type": "number", "default": 100},
        ],
    },
    {
        "id": "get_stats",
        "label": "Stats",
        "blurb": "Totals and top chats.",
        "fields": [{"name": "top_chats", "label": "Top chats", "type": "number", "default": 10}],
    },
    {
        "id": "get_media",
        "label": "Media",
        "blurb": "Fetch attachment metadata (and optional inline text extract).",
        "fields": [
            {"name": "message_id", "label": "Message ID", "type": "number", "required": True},
            {"name": "thumbnail", "label": "Thumbnail only", "type": "checkbox"},
            {"name": "include_bytes", "label": "Include base64 (local testing)", "type": "checkbox"},
        ],
    },
]


def render_browse_html(*, show_logout: bool = False) -> str:
    logout_btn = (
        '<form method="post" action="/logs/logout" style="display:inline">'
        '<button type="submit" class="ghost">Sign out</button></form>'
        if show_logout
        else ""
    )
    catalog_json = json.dumps(TOOL_CATALOG, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>WhatsApp MCP · Browse</title>
  <style>
    :root {{
      --bg: #0c1220;
      --panel: #121a2b;
      --panel-2: #182338;
      --line: #243149;
      --text: #e8eef9;
      --muted: #8fa0bb;
      --accent: #3dd68c;
      --accent-dim: rgba(61, 214, 140, 0.14);
      --warn: #f0b429;
      --danger: #f07178;
      --me: #1f3d32;
      --them: #1a2436;
      --radius: 12px;
      --font: "IBM Plex Sans", "Segoe UI", sans-serif;
      --mono: "IBM Plex Mono", ui-monospace, Menlo, monospace;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; min-height: 100vh; background: radial-gradient(1200px 600px at 10% -10%, #163024 0%, transparent 55%),
        radial-gradient(900px 500px at 100% 0%, #1a2540 0%, transparent 50%), var(--bg);
      color: var(--text); font-family: var(--font);
    }}
    header {{
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 14px 18px; border-bottom: 1px solid var(--line); background: rgba(12,18,32,0.85);
      backdrop-filter: blur(10px); position: sticky; top: 0; z-index: 5;
    }}
    header h1 {{ margin: 0; font-size: 16px; font-weight: 650; letter-spacing: 0.01em; }}
    header .sub {{ color: var(--muted); font-size: 12px; }}
    header nav {{ display: flex; gap: 8px; align-items: center; }}
    a.pill, button.pill, button.ghost, button.run {{
      border: 1px solid var(--line); background: var(--panel); color: var(--text);
      border-radius: 999px; padding: 7px 12px; font-size: 12px; text-decoration: none; cursor: pointer;
    }}
    a.pill:hover, button.pill:hover, button.ghost:hover {{ border-color: #3a4d6e; }}
    button.run {{
      background: var(--accent); color: #062816; border-color: transparent; font-weight: 700;
      border-radius: 10px; padding: 9px 14px;
    }}
    .layout {{
      display: grid; grid-template-columns: 240px minmax(280px, 380px) 1fr;
      gap: 0; min-height: calc(100vh - 58px);
    }}
    @media (max-width: 980px) {{
      .layout {{ grid-template-columns: 1fr; }}
      .tools, .work {{ border-right: none !important; max-height: none; }}
    }}
    .tools, .work, .out {{
      border-right: 1px solid var(--line); padding: 14px; overflow: auto;
    }}
    .out {{ border-right: none; }}
    .tools h2, .work h2, .out h2 {{
      margin: 0 0 10px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted);
    }}
    .tool {{
      width: 100%; text-align: left; border: 1px solid transparent; background: transparent;
      color: var(--text); border-radius: 10px; padding: 10px 10px; cursor: pointer; margin-bottom: 4px;
    }}
    .tool:hover {{ background: var(--panel); }}
    .tool.active {{ background: var(--accent-dim); border-color: rgba(61,214,140,0.35); }}
    .tool .name {{ font-size: 13px; font-weight: 600; display: block; }}
    .tool .blurb {{ font-size: 11px; color: var(--muted); margin-top: 2px; display: block; }}
    .card {{
      background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 14px;
    }}
    label {{ display: block; font-size: 11px; color: var(--muted); margin: 10px 0 4px; }}
    input[type=text], input[type=number], select {{
      width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--line);
      border-radius: 8px; padding: 8px 10px; font-size: 13px;
    }}
    .row {{ display: flex; gap: 8px; align-items: center; margin-top: 8px; }}
    .row label.chk {{ display: flex; gap: 8px; align-items: center; margin: 0; color: var(--text); font-size: 12px; }}
    .meta {{
      display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; font-size: 12px; color: var(--muted);
    }}
    .chip {{
      background: var(--panel-2); border: 1px solid var(--line); border-radius: 999px; padding: 3px 9px;
      font-family: var(--mono); font-size: 11px;
    }}
    .chip.ok {{ color: var(--accent); border-color: rgba(61,214,140,0.35); }}
    .chip.err {{ color: var(--danger); }}
    .msg {{
      border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; margin: 0 0 8px;
      background: var(--them); max-width: 920px;
    }}
    .msg.me {{ background: var(--me); margin-left: 24px; }}
    .msg .who {{ font-size: 11px; color: var(--muted); margin-bottom: 4px; display: flex; justify-content: space-between; gap: 8px; }}
    .msg .body {{ font-size: 14px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }}
    .msg .actions {{ margin-top: 8px; display: flex; gap: 6px; flex-wrap: wrap; }}
    .msg .actions button {{
      font-size: 11px; border-radius: 999px; border: 1px solid var(--line); background: var(--panel);
      color: var(--text); padding: 4px 9px; cursor: pointer;
    }}
    .chat {{
      width: 100%; text-align: left; border: 1px solid var(--line); background: var(--panel-2);
      color: var(--text); border-radius: 10px; padding: 10px; margin: 0 0 8px; cursor: pointer;
    }}
    .chat:hover {{ border-color: #3a4d6e; }}
    .chat .title {{ font-weight: 600; font-size: 13px; }}
    .chat .preview {{ color: var(--muted); font-size: 12px; margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    pre.raw {{
      background: #070b14; border: 1px solid var(--line); border-radius: 10px; padding: 12px;
      overflow: auto; max-height: 40vh; font-family: var(--mono); font-size: 11px; color: #c6d4ea;
    }}
    .empty {{ color: var(--muted); font-size: 13px; padding: 18px 4px; }}
    details {{ margin-top: 12px; }}
    summary {{ cursor: pointer; color: var(--muted); font-size: 12px; }}
    .errbox {{
      background: rgba(240,113,120,0.1); border: 1px solid rgba(240,113,120,0.35);
      color: #ffb4b8; padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 10px;
    }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>WhatsApp MCP · Browse</h1>
      <div class="sub">Same read-only tools agents use — clickable, for humans</div>
    </div>
    <nav>
      <a class="pill" href="/logs">Activity log</a>
      {logout_btn}
    </nav>
  </header>
  <div class="layout">
    <aside class="tools">
      <h2>Tools</h2>
      <div id="toolList"></div>
    </aside>
    <section class="work">
      <h2 id="formTitle">Chats</h2>
      <div class="card" id="formCard"></div>
    </section>
    <section class="out">
      <h2>Result</h2>
      <div id="resultMeta" class="meta"></div>
      <div id="resultView"><div class="empty">Pick a tool and run it.</div></div>
      <details>
        <summary>Raw JSON</summary>
        <pre class="raw" id="rawJson">{{}}</pre>
      </details>
    </section>
  </div>
  <script>
    const CATALOG = {catalog_json};
    let active = CATALOG[0].id;
    let lastPayload = null;

    function el(tag, attrs = {{}}, kids = []) {{
      const n = document.createElement(tag);
      Object.entries(attrs).forEach(([k, v]) => {{
        if (k === "className") n.className = v;
        else if (k === "text") n.textContent = v;
        else if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2).toLowerCase(), v);
        else n.setAttribute(k, v);
      }});
      (Array.isArray(kids) ? kids : [kids]).forEach(c => {{
        if (c == null) return;
        n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      }});
      return n;
    }}

    function renderToolList() {{
      const root = document.getElementById("toolList");
      root.innerHTML = "";
      CATALOG.forEach(t => {{
        root.appendChild(el("button", {{
          className: "tool" + (t.id === active ? " active" : ""),
          type: "button",
          onClick: () => {{ active = t.id; renderToolList(); renderForm(); }}
        }}, [
          el("span", {{ className: "name", text: t.label }}),
          el("span", {{ className: "blurb", text: t.blurb }}),
        ]));
      }});
    }}

    function renderForm() {{
      const tool = CATALOG.find(t => t.id === active);
      document.getElementById("formTitle").textContent = tool.label;
      const card = document.getElementById("formCard");
      card.innerHTML = "";
      card.appendChild(el("div", {{ className: "chip", text: "MCP · " + tool.id }}));
      const form = el("form", {{ id: "toolForm" }});
      tool.fields.forEach(f => {{
        if (f.type === "checkbox") {{
          form.appendChild(el("div", {{ className: "row" }}, [
            el("label", {{ className: "chk" }}, [
              el("input", {{ type: "checkbox", name: f.name, ...(f.default ? {{ checked: "checked" }} : {{}}) }}),
              f.label
            ])
          ]));
          return;
        }}
        form.appendChild(el("label", {{ text: f.label + (f.required ? " *" : "") }}));
        if (f.type === "select") {{
          const s = el("select", {{ name: f.name }});
          (f.options || []).forEach(o => {{
            const opt = el("option", {{ value: o, text: o }});
            if (o === f.default) opt.selected = true;
            s.appendChild(opt);
          }});
          form.appendChild(s);
        }} else {{
          form.appendChild(el("input", {{
            type: f.type || "text",
            name: f.name,
            value: f.default != null ? String(f.default) : "",
            ...(f.required ? {{ required: "required" }} : {{}})
          }}));
        }}
      }});
      form.appendChild(el("div", {{ className: "row", style: "margin-top:14px" }}, [
        el("button", {{ className: "run", type: "submit", text: "Run " + tool.label }})
      ]));
      form.addEventListener("submit", async (e) => {{
        e.preventDefault();
        const fd = new FormData(form);
        const args = {{}};
        tool.fields.forEach(f => {{
          if (f.type === "checkbox") {{
            args[f.name] = fd.get(f.name) === "on";
            return;
          }}
          let v = fd.get(f.name);
          if (v == null || String(v).trim() === "") return;
          v = String(v).trim();
          if (f.type === "number") {{
            const n = Number(v);
            if (!Number.isNaN(n)) args[f.name] = n;
          }} else {{
            args[f.name] = v;
          }}
        }});
        await runTool(tool.id, args);
      }});
      card.appendChild(form);
      if (tool.id === "list_chats") {{
        // Auto-load chats for a friendly landing experience.
        setTimeout(() => runTool("list_chats", {{ limit: 40, chat_type: "all" }}), 0);
      }}
    }}

    async function runTool(name, args) {{
      const meta = document.getElementById("resultMeta");
      const view = document.getElementById("resultView");
      meta.innerHTML = "";
      meta.appendChild(el("span", {{ className: "chip", text: name }}));
      view.innerHTML = '<div class="empty">Running…</div>';
      try {{
        const res = await fetch("/api/browse/tool", {{
          method: "POST",
          headers: {{
            "Content-Type": "application/json",
            "X-Requested-With": "whatsapp-mcp-viewer"
          }},
          body: JSON.stringify({{ name, arguments: args }})
        }});
        const data = await res.json();
        lastPayload = data;
        document.getElementById("rawJson").textContent = JSON.stringify(data, null, 2);
        meta.innerHTML = "";
        meta.appendChild(el("span", {{ className: "chip", text: name }}));
        if (!res.ok || data.error) {{
          meta.appendChild(el("span", {{ className: "chip err", text: "error" }}));
          view.innerHTML = "";
          view.appendChild(el("div", {{ className: "errbox", text: data.error || data.detail || res.statusText }}));
          return;
        }}
        meta.appendChild(el("span", {{ className: "chip ok", text: (data.duration_ms || 0) + " ms" }}));
        if (data.result && data.result.mode) {{
          meta.appendChild(el("span", {{ className: "chip", text: "mode=" + data.result.mode }}));
        }}
        view.innerHTML = "";
        view.appendChild(renderResult(name, data.result));
      }} catch (err) {{
        view.innerHTML = "";
        view.appendChild(el("div", {{ className: "errbox", text: String(err) }}));
      }}
    }}

    function renderResult(name, result) {{
      const wrap = el("div");
      if (!result) {{
        wrap.appendChild(el("div", {{ className: "empty", text: "Empty result" }}));
        return wrap;
      }}
      if (name === "list_chats" && Array.isArray(result.chats)) {{
        if (!result.chats.length) wrap.appendChild(el("div", {{ className: "empty", text: "No chats" }}));
        result.chats.forEach(c => {{
          wrap.appendChild(el("button", {{
            className: "chat", type: "button",
            onClick: () => {{
              active = "get_messages";
              renderToolList();
              renderForm();
              const form = document.getElementById("toolForm");
              if (form && form.chat_id) form.chat_id.value = c.chat_id;
              runTool("get_messages", {{ chat_id: c.chat_id, limit: 50 }});
            }}
          }}, [
            el("div", {{ className: "title", text: (c.name || c.jid || ("Chat " + c.chat_id)) + (c.unread_count ? (" · " + c.unread_count + " unread") : "") }}),
            el("div", {{ className: "preview", text: (c.last_message_preview || c.chat_type || "") + " · id " + c.chat_id }}),
          ]));
        }});
        return wrap;
      }}

      if (Array.isArray(result.messages)) {{
        result.messages.forEach(m => wrap.appendChild(renderMessage(m)));
        if (!result.messages.length) wrap.appendChild(el("div", {{ className: "empty", text: "No messages" }}));
        return wrap;
      }}

      if (Array.isArray(result.contacts)) {{
        result.contacts.forEach(c => {{
          wrap.appendChild(el("div", {{ className: "msg" }}, [
            el("div", {{ className: "who", text: c.name || c.push_name || "Contact" }}),
            el("div", {{ className: "body", text: [c.phone_number, c.jid, c.lid].filter(Boolean).join(" · ") }}),
            c.direct_chat_id ? el("div", {{ className: "actions" }}, [
              el("button", {{
                type: "button", text: "Open chat",
                onClick: () => runTool("get_messages", {{ chat_id: c.direct_chat_id, limit: 50 }})
              }})
            ]) : null
          ]));
        }});
        return wrap;
      }}

      if (result.media || result.status) {{
        wrap.appendChild(el("div", {{ className: "msg" }}, [
          el("div", {{ className: "who", text: "get_media" }}),
          el("div", {{ className: "body", text: JSON.stringify(result, null, 2).slice(0, 4000) }})
        ]));
        return wrap;
      }}

      wrap.appendChild(el("pre", {{ className: "raw", text: JSON.stringify(result, null, 2) }}));
      return wrap;
    }}

    function renderMessage(m) {{
      const text = m.text || (m.media && (m.media.title || (m.media.downloaded === false ? "[attachment not downloaded]" : "[" + (m.message_type || "media") + "]"))) || "[" + (m.message_type || "message") + "]";
      const who = (m.from_me ? "You" : (m.sender_name || "Unknown"))
        + (m.chat_name ? (" · " + m.chat_name) : "")
        + (m.timestamp ? (" · " + m.timestamp) : "");
      const node = el("div", {{ className: "msg" + (m.from_me ? " me" : "") }}, [
        el("div", {{ className: "who" }}, [
          el("span", {{ text: who }}),
          el("span", {{ text: "#" + m.message_id }})
        ]),
        el("div", {{ className: "body", text: text }}),
        el("div", {{ className: "actions" }}, [
          el("button", {{
            type: "button", text: "Context",
            onClick: () => {{
              active = "get_message_context";
              renderToolList();
              renderForm();
              runTool("get_message_context", {{ message_id: m.message_id, before_count: 8, after_count: 8 }});
            }}
          }}),
          (m.media ? el("button", {{
            type: "button", text: "Media",
            onClick: () => runTool("get_media", {{ message_id: m.message_id }})
          }}) : null),
          (m.chat_id ? el("button", {{
            type: "button", text: "Open chat",
            onClick: () => runTool("get_messages", {{ chat_id: m.chat_id, limit: 50 }})
          }}) : null),
        ])
      ]);
      return node;
    }}

    renderToolList();
    renderForm();
  </script>
</body>
</html>
"""


def register_browse_routes(
    mcp: MCPServer,
    repo: WhatsAppRepository,
    *,
    guard: ViewerAuthGuard,
) -> None:
    """Mount /browse HTML UI and /api/browse/* JSON helpers."""

    def _unauthorized(request: Request, *, is_html: bool) -> Response:
        if not guard.can_login_remotely:
            return JSONResponse(
                {
                    "error": "Forbidden",
                    "detail": "Browse UI is restricted to localhost unless a server passphrase or API key is configured.",
                },
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )
        if is_html:
            return RedirectResponse(
                "/logs/login?next=/browse",
                status_code=302,
                headers=VIEWER_API_HEADERS,
            )
        return JSONResponse({"error": "Unauthorized"}, status_code=401, headers=VIEWER_API_HEADERS)

    async def browse_page(request: Request) -> Response:
        ok, is_remote = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=True)
        return HTMLResponse(
            render_browse_html(show_logout=is_remote),
            headers=VIEWER_HTML_HEADERS,
        )

    def _coerce_args(name: str, raw: dict[str, Any]) -> dict[str, Any]:
        allowed = {t["id"]: t for t in TOOL_CATALOG}
        if name not in allowed:
            raise ValueError(f"Unknown tool '{name}'")
        fields = {f["name"]: f for f in allowed[name]["fields"]}
        out: dict[str, Any] = {}
        for key, val in raw.items():
            if key not in fields:
                continue
            spec = fields[key]
            if spec["type"] == "checkbox":
                out[key] = bool(val)
            elif spec["type"] == "number":
                if val is None or val == "":
                    continue
                if key.endswith("_id") or key in {
                    "limit",
                    "offset",
                    "before_count",
                    "after_count",
                    "top_chats",
                }:
                    out[key] = int(val)
                elif key == "hours":
                    out[key] = float(val)
                else:
                    num = float(val)
                    out[key] = int(num) if num == int(num) else num
            else:
                if val is None:
                    continue
                s = str(val).strip()
                if s:
                    out[key] = s
        for f in allowed[name]["fields"]:
            if f.get("required") and f["name"] not in out:
                raise ValueError(f"Missing required field: {f['name']}")
        return out

    async def api_tool(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        if request.headers.get("x-requested-with") != "whatsapp-mcp-viewer":
            return JSONResponse({"error": "Missing browser request header"}, status_code=403, headers=VIEWER_API_HEADERS)

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400, headers=VIEWER_API_HEADERS)

        name = str(body.get("name") or "").strip()
        raw_args = body.get("arguments") or {}
        if not isinstance(raw_args, dict):
            return JSONResponse({"error": "arguments must be an object"}, status_code=400, headers=VIEWER_API_HEADERS)

        import time

        t0 = time.perf_counter()
        try:
            args = _coerce_args(name, raw_args)
            result = _dispatch_tool(repo, name, args)
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return JSONResponse(
                {"name": name, "arguments": args, "result": result, "duration_ms": duration_ms},
                headers=VIEWER_API_HEADERS,
            )
        except Exception as exc:
            return JSONResponse(
                {
                    "error": str(exc),
                    "detail": traceback.format_exc()[-2000:],
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                },
                status_code=400,
                headers=VIEWER_API_HEADERS,
            )

    async def api_catalog(_request: Request) -> Response:
        ok, _ = guard.is_authorized(_request)
        if not ok:
            return _unauthorized(_request, is_html=False)
        return JSONResponse({"tools": TOOL_CATALOG}, headers=VIEWER_API_HEADERS)

    mcp.custom_route("/browse", methods=["GET"])(browse_page)
    mcp.custom_route("/api/browse/tool", methods=["POST"])(api_tool)
    mcp.custom_route("/api/browse/catalog", methods=["GET"])(api_catalog)


def _dispatch_tool(repo: WhatsAppRepository, name: str, args: dict[str, Any]) -> Any:
    if name == "list_chats":
        return repo.list_chats(**args)
    if name == "get_messages":
        return repo.get_messages(**args)
    if name == "search_messages":
        return repo.search_messages(**args)
    if name == "deep_search":
        return repo.deep_search(**args)
    if name == "get_message_context":
        return repo.get_message_context(**args)
    if name == "search_contacts":
        return repo.search_contacts(**args)
    if name == "get_chat_info":
        return repo.get_chat_info(**args)
    if name == "get_recent_activity":
        return repo.get_recent_activity(**args)
    if name == "get_stats":
        return repo.get_stats(**args)
    if name == "get_media":
        include_bytes = bool(args.pop("include_bytes", False))
        attachment = repo.get_media(**args)
        meta = attachment.to_metadata_dict() if hasattr(attachment, "to_metadata_dict") else {}
        payload: dict[str, Any] = {
            "status": getattr(attachment, "status", None),
            "media": meta,
        }
        if include_bytes and getattr(attachment, "data", None) is not None:
            import base64

            payload["data_base64"] = base64.b64encode(attachment.data).decode("ascii")
            payload["mime_type"] = attachment.mime_type
        # Prefer extracted text for documents when available
        text = getattr(attachment, "text_content", None)
        if text:
            payload["text_content"] = text[:20_000]
        return payload
    raise ValueError(f"Unsupported tool: {name}")
