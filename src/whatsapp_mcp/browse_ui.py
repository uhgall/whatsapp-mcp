"""Human-friendly thread browser for manually exercising the same read-only MCP tools."""

from __future__ import annotations

import json
import traceback
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from whatsapp_mcp.audit_ui import (
    DOWNLOAD_MAX_MEDIA_BYTES,
    VIEWER_API_HEADERS,
    VIEWER_HTML_HEADERS,
    ViewerAuthGuard,
)
from whatsapp_mcp.db import HARD_MAX_MEDIA_BYTES
from whatsapp_mcp.media_urls import safe_media_filename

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
        "label": "Around message",
        "blurb": "Show the few messages before and after one message_id (same chat).",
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
        "blurb": "Fetch attachment by message_id (prefer expand-in-thread buttons).",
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
      --danger: #f07178;
      --me: #1f3d32;
      --them: #1a2436;
      --radius: 12px;
      --font: "IBM Plex Sans", "Segoe UI", sans-serif;
      --mono: "IBM Plex Mono", ui-monospace, Menlo, monospace;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; min-height: 100vh; color: var(--text); font-family: var(--font);
      background:
        radial-gradient(1100px 520px at 8% -12%, #163024 0%, transparent 55%),
        radial-gradient(800px 420px at 100% 0%, #1a2540 0%, transparent 50%),
        var(--bg);
    }}
    header {{
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 12px 16px; border-bottom: 1px solid var(--line);
      background: rgba(12,18,32,0.9); backdrop-filter: blur(10px);
      position: sticky; top: 0; z-index: 5;
    }}
    header h1 {{ margin: 0; font-size: 15px; font-weight: 650; }}
    header .sub {{ color: var(--muted); font-size: 12px; }}
    header nav {{ display: flex; gap: 8px; align-items: center; }}
    a.pill, button.ghost, button.run, button.soft {{
      border: 1px solid var(--line); background: var(--panel); color: var(--text);
      border-radius: 999px; padding: 6px 11px; font-size: 12px; text-decoration: none; cursor: pointer;
    }}
    a.pill:hover, button.ghost:hover, button.soft:hover {{ border-color: #3a4d6e; }}
    button.run {{
      background: var(--accent); color: #062816; border-color: transparent; font-weight: 700;
      border-radius: 10px; padding: 8px 12px;
    }}
    .layout {{
      display: grid; grid-template-columns: 300px 1fr;
      min-height: calc(100vh - 54px);
    }}
    @media (max-width: 860px) {{
      .layout {{ grid-template-columns: 1fr; }}
      .side {{ border-right: none; border-bottom: 1px solid var(--line); max-height: 42vh; }}
    }}
    .side {{
      border-right: 1px solid var(--line); padding: 12px; overflow: auto;
      display: flex; flex-direction: column; gap: 12px;
    }}
    .main {{
      padding: 0; overflow: auto; display: flex; flex-direction: column; min-width: 0;
    }}
    .side h2, .thread-bar .label {{
      margin: 0 0 8px; font-size: 11px; text-transform: uppercase;
      letter-spacing: 0.08em; color: var(--muted);
    }}
    .tool {{
      width: 100%; text-align: left; border: 1px solid transparent; background: transparent;
      color: var(--text); border-radius: 10px; padding: 8px 9px; cursor: pointer; margin-bottom: 2px;
    }}
    .tool:hover {{ background: var(--panel); }}
    .tool.active {{ background: var(--accent-dim); border-color: rgba(61,214,140,0.35); }}
    .tool .name {{ font-size: 13px; font-weight: 600; display: block; }}
    .tool .blurb {{ font-size: 11px; color: var(--muted); margin-top: 2px; display: block; }}
    .card {{
      background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 12px;
    }}
    label {{ display: block; font-size: 11px; color: var(--muted); margin: 8px 0 4px; }}
    input[type=text], input[type=number], select {{
      width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--line);
      border-radius: 8px; padding: 7px 9px; font-size: 13px;
    }}
    .row {{ display: flex; gap: 8px; align-items: center; margin-top: 8px; flex-wrap: wrap; }}
    .row label.chk {{ display: flex; gap: 8px; align-items: center; margin: 0; color: var(--text); font-size: 12px; }}
    .chip {{
      background: var(--panel-2); border: 1px solid var(--line); border-radius: 999px; padding: 2px 8px;
      font-family: var(--mono); font-size: 11px; color: var(--muted);
    }}
    .chip.ok {{ color: var(--accent); border-color: rgba(61,214,140,0.35); }}
    .chip.err {{ color: var(--danger); }}
    .thread-bar {{
      position: sticky; top: 0; z-index: 2;
      display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
      padding: 12px 16px; border-bottom: 1px solid var(--line);
      background: rgba(12,18,32,0.92); backdrop-filter: blur(8px);
    }}
    .thread-bar .title {{ font-size: 14px; font-weight: 650; }}
    .thread-bar .meta {{ display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }}
    .feed {{ padding: 14px 16px 28px; }}
    .msg {{
      border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; margin: 0 0 8px;
      background: var(--them); max-width: 820px;
    }}
    .msg.me {{ background: var(--me); margin-left: 28px; }}
    .msg.target {{ border-color: rgba(61,214,140,0.55); box-shadow: inset 3px 0 0 var(--accent); }}
    .msg .who {{
      font-size: 11px; color: var(--muted); margin-bottom: 4px;
      display: flex; justify-content: space-between; gap: 8px;
    }}
    .msg .body {{ font-size: 14px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; }}
    .msg .actions {{ margin-top: 8px; display: flex; gap: 6px; flex-wrap: wrap; }}
    .msg .actions button {{
      font-size: 11px; border-radius: 999px; border: 1px solid var(--line); background: var(--panel);
      color: var(--text); padding: 4px 9px; cursor: pointer;
    }}
    .msg .actions button:hover, .msg .actions button.open {{ border-color: rgba(61,214,140,0.45); color: var(--accent); }}
    .msg .media-slot {{
      margin-top: 10px; display: none;
    }}
    .msg .media-slot.open {{ display: block; }}
    .media-card {{
      border: 1px solid var(--line); border-radius: 10px; padding: 10px; background: #0d1524;
    }}
    .media-card .meta-line {{ font-size: 11px; color: var(--muted); margin-bottom: 8px; }}
    .media-card img {{ display: block; max-width: 100%; max-height: 420px; border-radius: 8px; background: #070b14; }}
    .media-card audio, .media-card video {{ width: 100%; margin-top: 4px; }}
    .media-card .file-actions {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }}
    .media-card .file-actions a {{
      font-size: 11px; border-radius: 999px; border: 1px solid var(--line); background: var(--panel);
      color: var(--text); padding: 4px 10px; text-decoration: none;
    }}
    .media-card pre.extract {{
      margin-top: 8px; max-height: 180px; overflow: auto; font-size: 11px;
      background: #070b14; border-radius: 8px; padding: 8px; white-space: pre-wrap;
    }}
    .type-pill {{
      display: inline-block; font-size: 10px; font-weight: 650; letter-spacing: 0.04em;
      text-transform: uppercase; color: var(--accent); background: var(--accent-dim);
      border: 1px solid rgba(61,214,140,0.3); border-radius: 999px; padding: 1px 7px; margin-right: 6px;
    }}
    .chat {{
      width: 100%; text-align: left; border: 1px solid var(--line); background: var(--panel-2);
      color: var(--text); border-radius: 10px; padding: 10px; margin: 0 0 8px; cursor: pointer;
    }}
    .chat:hover {{ border-color: #3a4d6e; }}
    .chat .title {{ font-weight: 600; font-size: 13px; }}
    .chat .preview {{
      color: var(--muted); font-size: 12px; margin-top: 3px;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .ctx-banner, .empty {{
      font-size: 12px; color: var(--muted); margin: 0 0 10px; padding: 8px 10px;
      border: 1px solid var(--line); border-radius: 10px; background: var(--panel-2);
    }}
    .empty {{ border: none; background: transparent; padding: 18px 4px; }}
    .errbox {{
      background: rgba(240,113,120,0.1); border: 1px solid rgba(240,113,120,0.35);
      color: #ffb4b8; padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 10px;
    }}
    details.rawbox {{ margin: 0 16px 16px; }}
    details.rawbox summary {{ cursor: pointer; color: var(--muted); font-size: 11px; }}
    pre.raw {{
      background: #070b14; border: 1px solid var(--line); border-radius: 10px; padding: 10px;
      overflow: auto; max-height: 28vh; font-family: var(--mono); font-size: 11px; color: #c6d4ea;
    }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>WhatsApp MCP · Browse</h1>
      <div class="sub">Read chats the same way agents do — without losing your place</div>
    </div>
    <nav>
      <a class="pill" href="/">Home</a>
      <a class="pill" href="/logs">Activity log</a>
      {logout_btn}
    </nav>
  </header>
  <div class="layout">
    <aside class="side">
      <div>
        <h2>Tools</h2>
        <div id="toolList"></div>
      </div>
      <div>
        <h2 id="formTitle">Chats</h2>
        <div class="card" id="formCard"></div>
      </div>
    </aside>
    <section class="main">
      <div class="thread-bar" id="threadBar">
        <div>
          <div class="label">Result</div>
          <div class="title" id="threadTitle">Pick a chat or run a tool</div>
        </div>
        <div class="meta" id="resultMeta"></div>
      </div>
      <div class="feed" id="resultView"><div class="empty">Chats load on the left — click one to read the thread here.</div></div>
      <details class="rawbox">
        <summary>Raw JSON</summary>
        <pre class="raw" id="rawJson">{{}}</pre>
      </details>
    </section>
  </div>
  <script>
    const CATALOG = {catalog_json};
    let active = CATALOG[0].id;
    let lastPayload = null;
    let reqSeq = 0;
    let threadState = null; // {{ chat_id, chat_name, limit, offset, has_more }}

    function el(tag, attrs = {{}}, kids = []) {{
      const n = document.createElement(tag);
      Object.entries(attrs).forEach(([k, v]) => {{
        if (k === "className") n.className = v;
        else if (k === "text") n.textContent = v;
        else if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2).toLowerCase(), v);
        else if (v != null) n.setAttribute(k, v);
      }});
      (Array.isArray(kids) ? kids : [kids]).forEach(c => {{
        if (c == null) return;
        n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
      }});
      return n;
    }}

    function fmtTime(iso) {{
      if (!iso) return "";
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return iso;
      return d.toLocaleString(undefined, {{
        month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
      }});
    }}

    function setTitle(text) {{
      document.getElementById("threadTitle").textContent = text;
    }}

    function renderToolList() {{
      const root = document.getElementById("toolList");
      root.innerHTML = "";
      CATALOG.forEach(t => {{
        root.appendChild(el("button", {{
          className: "tool" + (t.id === active ? " active" : ""),
          type: "button",
          onClick: () => {{
            active = t.id;
            renderToolList();
            renderForm();
          }}
        }}, [
          el("span", {{ className: "name", text: t.label }}),
          el("span", {{ className: "blurb", text: t.blurb }}),
        ]));
      }});
    }}

    function renderForm(presets = {{}}) {{
      const tool = CATALOG.find(t => t.id === active);
      document.getElementById("formTitle").textContent = tool.label;
      const card = document.getElementById("formCard");
      card.innerHTML = "";
      card.appendChild(el("div", {{ className: "chip", text: "MCP · " + tool.id }}));
      const form = el("form", {{ id: "toolForm" }});
      tool.fields.forEach(f => {{
        if (f.type === "checkbox") {{
          const checked = presets[f.name] != null ? !!presets[f.name] : !!f.default;
          form.appendChild(el("div", {{ className: "row" }}, [
            el("label", {{ className: "chk" }}, [
              el("input", {{ type: "checkbox", name: f.name, ...(checked ? {{ checked: "checked" }} : {{}}) }}),
              f.label
            ])
          ]));
          return;
        }}
        form.appendChild(el("label", {{ text: f.label + (f.required ? " *" : "") }}));
        const presetVal = presets[f.name] != null ? presets[f.name] : f.default;
        if (f.type === "select") {{
          const s = el("select", {{ name: f.name }});
          (f.options || []).forEach(o => {{
            const opt = el("option", {{ value: o, text: o }});
            if (o === presetVal) opt.selected = true;
            s.appendChild(opt);
          }});
          form.appendChild(s);
        }} else {{
          form.appendChild(el("input", {{
            type: f.type || "text",
            name: f.name,
            value: presetVal != null ? String(presetVal) : "",
            ...(f.required ? {{ required: "required" }} : {{}})
          }}));
        }}
      }});
      form.appendChild(el("div", {{ className: "row", style: "margin-top:12px" }}, [
        el("button", {{ className: "run", type: "submit", text: "Run" }})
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
          }} else args[f.name] = v;
        }});
        await runTool(tool.id, args);
      }});
      card.appendChild(form);
      if (tool.id === "list_chats" && !presets._skip_autoload) {{
        setTimeout(() => runTool("list_chats", {{ limit: 40, chat_type: "all" }}), 0);
      }}
    }}

    function selectTool(id, presets = {{}}, {{ autoload = false }} = {{}}) {{
      active = id;
      renderToolList();
      const p = Object.assign({{}}, presets);
      if (!autoload) p._skip_autoload = true;
      renderForm(p);
    }}

    async function apiTool(name, args) {{
      const res = await fetch("/api/browse/tool", {{
        method: "POST",
        headers: {{
          "Content-Type": "application/json",
          "X-Requested-With": "whatsapp-mcp-viewer"
        }},
        body: JSON.stringify({{ name, arguments: args }})
      }});
      const data = await res.json();
      return {{ res, data }};
    }}

    async function runTool(name, args) {{
      const seq = ++reqSeq;
      const meta = document.getElementById("resultMeta");
      const view = document.getElementById("resultView");
      meta.innerHTML = "";
      meta.appendChild(el("span", {{ className: "chip", text: name }}));
      view.innerHTML = '<div class="empty">Loading…</div>';
      try {{
        const {{ res, data }} = await apiTool(name, args);
        if (seq !== reqSeq) return;
        lastPayload = data;
        document.getElementById("rawJson").textContent = JSON.stringify(data, null, 2);
        meta.innerHTML = "";
        meta.appendChild(el("span", {{ className: "chip", text: name }}));
        if (!res.ok || data.error) {{
          meta.appendChild(el("span", {{ className: "chip err", text: "error" }}));
          view.innerHTML = "";
          view.appendChild(el("div", {{ className: "errbox", text: data.error || data.detail || res.statusText }}));
          setTitle("Error");
          return;
        }}
        meta.appendChild(el("span", {{ className: "chip ok", text: (data.duration_ms || 0) + " ms" }}));
        if (data.result && data.result.mode) {{
          meta.appendChild(el("span", {{ className: "chip", text: "mode=" + data.result.mode }}));
        }}
        view.innerHTML = "";
        view.appendChild(renderResult(name, data.result, args));
      }} catch (err) {{
        if (seq !== reqSeq) return;
        view.innerHTML = "";
        view.appendChild(el("div", {{ className: "errbox", text: String(err) }}));
      }}
    }}

    function renderResult(name, result, args = {{}}) {{
      const wrap = el("div");
      if (!result) {{
        wrap.appendChild(el("div", {{ className: "empty", text: "Empty result" }}));
        return wrap;
      }}

      if (name === "list_chats" && Array.isArray(result.chats)) {{
        threadState = null;
        setTitle("Chats");
        if (!result.chats.length) wrap.appendChild(el("div", {{ className: "empty", text: "No chats" }}));
        result.chats.forEach(c => {{
          wrap.appendChild(el("button", {{
            className: "chat", type: "button",
            onClick: () => openChat(c)
          }}, [
            el("div", {{ className: "title", text: (c.name || c.jid || ("Chat " + c.chat_id)) + (c.unread_count ? (" · " + c.unread_count + " unread") : "") }}),
            el("div", {{ className: "preview", text: (c.last_message_preview || c.chat_type || "") }}),
          ]));
        }});
        return wrap;
      }}

      if (Array.isArray(result.messages)) {{
        const fromSearch = name === "search_messages" || name === "deep_search";
        const inThread = name === "get_messages" || name === "get_message_context";
        if (name === "get_messages") {{
          const chat = result.chat || {{}};
          const chatName = chat.name || chat.chat_name || ("Chat " + (args.chat_id || ""));
          threadState = {{
            chat_id: args.chat_id || chat.chat_id,
            chat_name: chatName,
            limit: args.limit || 50,
            offset: args.offset || 0,
            has_more: !!result.has_more
          }};
          setTitle(chatName);
          const bar = el("div", {{ className: "row", style: "margin-bottom:10px" }}, [
            el("button", {{
              className: "soft", type: "button", text: "← Chats",
              onClick: () => {{
                selectTool("list_chats", {{}}, {{ autoload: true }});
              }}
            }}),
            threadState.has_more ? el("button", {{
              className: "soft", type: "button", text: "Load older",
              onClick: () => {{
                const next = Object.assign({{}}, threadState);
                next.offset = (threadState.offset || 0) + (threadState.limit || 50);
                selectTool("get_messages", {{
                  chat_id: next.chat_id,
                  limit: next.limit,
                  offset: next.offset
                }});
                runTool("get_messages", {{
                  chat_id: next.chat_id,
                  limit: next.limit,
                  offset: next.offset
                }});
              }}
            }}) : null
          ]);
          wrap.appendChild(bar);
        }} else if (name === "get_message_context") {{
          const chatName = (result.chat && (result.chat.chat_name || result.chat.name)) || "chat";
          setTitle("Around message · " + chatName);
          wrap.appendChild(el("div", {{
            className: "ctx-banner",
            text: "Neighbors before & after #" + (result.target_message_id || "?") + " (highlighted)."
          }}));
        }} else if (fromSearch) {{
          setTitle("Search results");
          threadState = null;
        }}

        result.messages.forEach(m => wrap.appendChild(renderMessage(m, {{
          showAround: fromSearch,
          inThread
        }})));
        if (!result.messages.length) wrap.appendChild(el("div", {{ className: "empty", text: "No messages" }}));
        return wrap;
      }}

      if (Array.isArray(result.contacts)) {{
        setTitle("Contacts");
        result.contacts.forEach(c => {{
          wrap.appendChild(el("div", {{ className: "msg" }}, [
            el("div", {{ className: "who", text: c.name || c.push_name || "Contact" }}),
            el("div", {{ className: "body", text: [c.phone_number, c.jid, c.lid].filter(Boolean).join(" · ") }}),
            c.direct_chat_id ? el("div", {{ className: "actions" }}, [
              el("button", {{
                type: "button", text: "Open chat",
                onClick: () => openChat({{ chat_id: c.direct_chat_id, name: c.name || c.push_name }})
              }})
            ]) : null
          ]));
        }});
        return wrap;
      }}

      // Standalone get_media (from tool form) — keep as full-pane preview
      if (result.media || result.status || result.preview_url) {{
        setTitle("Media");
        wrap.appendChild(renderMediaResult(result));
        return wrap;
      }}

      setTitle(name);
      wrap.appendChild(el("pre", {{ className: "raw", text: JSON.stringify(result, null, 2) }}));
      return wrap;
    }}

    function openChat(c) {{
      selectTool("get_messages", {{ chat_id: c.chat_id, limit: 50 }});
      runTool("get_messages", {{ chat_id: c.chat_id, limit: 50 }});
    }}

    function renderMediaResult(result) {{
      const meta = result.media || {{}};
      const mime = result.mime_type || meta.mime_type || "";
      const status = result.status || meta.status || "";
      const preview = result.preview_url || meta.preview_url;
      const download = result.download_url || meta.download_url || preview;
      const card = el("div", {{ className: "media-card" }});
      card.appendChild(el("div", {{
        className: "meta-line",
        text: [
          meta.message_type || "media",
          status,
          meta.filename || "",
          meta.size_bytes != null ? (Math.round(meta.size_bytes / 1024) + " KB") : "",
          meta.downloaded === false ? "not on this Mac" : ""
        ].filter(Boolean).join(" · ")
      }}));
      if (status === "not_downloaded" || status === "no_media") {{
        card.appendChild(el("div", {{
          className: "body",
          text: meta.remediation || result.note || "Not downloaded. Open the chat in WhatsApp Desktop and tap the attachment."
        }}));
        return card;
      }}
      if (preview && mime.startsWith("image/")) {{
        card.appendChild(el("img", {{ src: preview, alt: meta.caption || meta.filename || "image" }}));
      }} else if (preview && mime.startsWith("audio/")) {{
        card.appendChild(el("audio", {{ src: preview, controls: "controls" }}));
      }} else if (preview && mime.startsWith("video/")) {{
        card.appendChild(el("video", {{ src: preview, controls: "controls" }}));
      }} else if (preview && mime === "application/pdf") {{
        card.appendChild(el("iframe", {{
          src: preview, title: "PDF preview",
          style: "width:100%;height:420px;border:0;border-radius:8px;background:#fff"
        }}));
      }}
      const actions = el("div", {{ className: "file-actions" }});
      if (download) {{
        actions.appendChild(el("a", {{ href: download, target: "_blank", rel: "noopener", text: "Open tab" }}));
        actions.appendChild(el("a", {{
          href: download + (download.includes("?") ? "&" : "?") + "download=1",
          text: "Download"
        }}));
      }}
      if (meta.local_path) {{
        actions.appendChild(el("a", {{
          href: "#", text: "Copy path",
          onClick: (e) => {{ e.preventDefault(); navigator.clipboard.writeText(meta.local_path); }}
        }}));
      }}
      if (actions.childNodes.length) card.appendChild(actions);
      if (result.text_content) card.appendChild(el("pre", {{ className: "extract", text: result.text_content }}));
      if (meta.caption) card.appendChild(el("div", {{ className: "body", style: "margin-top:8px", text: meta.caption }}));
      return card;
    }}

    function mediaButtonLabel(m, open) {{
      if (open) return "Hide";
      const t = (m.message_type || "").toLowerCase();
      if (t === "image" || t === "sticker" || t === "gif") return "View image";
      if (t === "audio") return "Play audio";
      if (t === "video") return "Play video";
      if (t === "document") return "Open file";
      if (t === "link") return "Preview link";
      return "View media";
    }}

    async function toggleInlineMedia(m, slot, btn) {{
      const open = slot.classList.contains("open");
      if (open) {{
        slot.classList.remove("open");
        slot.innerHTML = "";
        btn.textContent = mediaButtonLabel(m, false);
        btn.classList.remove("open");
        return;
      }}
      slot.classList.add("open");
      btn.classList.add("open");
      btn.textContent = "Hide";
      slot.innerHTML = "";
      slot.appendChild(el("div", {{ className: "empty", text: "Loading attachment…" }}));
      try {{
        const {{ res, data }} = await apiTool("get_media", {{ message_id: m.message_id }});
        if (!res.ok || data.error) {{
          slot.innerHTML = "";
          slot.appendChild(el("div", {{ className: "errbox", text: data.error || "Failed to load media" }}));
          return;
        }}
        slot.innerHTML = "";
        slot.appendChild(renderMediaResult(data.result));
        // Keep scroll position near this message
        btn.scrollIntoView({{ block: "nearest", behavior: "smooth" }});
      }} catch (err) {{
        slot.innerHTML = "";
        slot.appendChild(el("div", {{ className: "errbox", text: String(err) }}));
      }}
    }}

    function renderMessage(m, {{ showAround = false, inThread = false }} = {{}}) {{
      const hasMedia = !!(m.media && (m.media.local_path || m.media.has_thumbnail || m.media.downloaded != null || m.media.url));
      const isMediaType = ["image","video","audio","document","sticker","gif","link"].includes((m.message_type || "").toLowerCase());
      const text = m.text
        || (m.media && (m.media.title || (m.media.downloaded === false ? "[not downloaded]" : "[" + (m.message_type || "media") + "]")))
        || "[" + (m.message_type || "message") + "]";
      const who = (m.from_me ? "You" : (m.sender_name || "Unknown"))
        + (m.chat_name && !inThread ? (" · " + m.chat_name) : "");
      const when = fmtTime(m.timestamp);

      const slot = el("div", {{ className: "media-slot" }});
      const actions = [];
      if (showAround) {{
        actions.push(el("button", {{
          type: "button", text: "Around this",
          title: "Load neighbors for this search hit",
          onClick: () => runTool("get_message_context", {{
            message_id: m.message_id, before_count: 8, after_count: 8
          }})
        }}));
      }}
      let mediaBtn = null;
      if (hasMedia || isMediaType) {{
        mediaBtn = el("button", {{
          type: "button",
          text: mediaButtonLabel(m, false),
          title: "Expand or collapse attachment here in the thread",
          onClick: () => toggleInlineMedia(m, slot, mediaBtn)
        }});
        actions.push(mediaBtn);
      }}
      if (m.chat_id && !inThread) {{
        actions.push(el("button", {{
          type: "button", text: "Open chat",
          onClick: () => openChat({{ chat_id: m.chat_id, name: m.chat_name }})
        }}));
      }}

      const bodyKids = [];
      if (isMediaType) bodyKids.push(el("span", {{ className: "type-pill", text: m.message_type }}));
      bodyKids.push(document.createTextNode(text));

      const kids = [
        el("div", {{ className: "who" }}, [
          el("span", {{ text: who }}),
          el("span", {{ text: when || ("#" + m.message_id) }})
        ]),
        el("div", {{ className: "body" }}, bodyKids),
      ];
      if (actions.length) kids.push(el("div", {{ className: "actions" }}, actions));
      kids.push(slot);
      return el("div", {{
        className: "msg" + (m.from_me ? " me" : "") + (m.is_target ? " target" : "")
      }}, kids);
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
            return JSONResponse(
                {"error": "Missing browser request header"},
                status_code=403,
                headers=VIEWER_API_HEADERS,
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400, headers=VIEWER_API_HEADERS)

        name = str(body.get("name") or "").strip()
        raw_args = body.get("arguments") or {}
        if not isinstance(raw_args, dict):
            return JSONResponse(
                {"error": "arguments must be an object"},
                status_code=400,
                headers=VIEWER_API_HEADERS,
            )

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

    async def api_media(request: Request) -> Response:
        ok, _ = guard.is_authorized(request)
        if not ok:
            return _unauthorized(request, is_html=False)
        raw_id = request.path_params.get("message_id", "")
        try:
            mid = int(raw_id)
        except ValueError:
            return JSONResponse({"error": "Invalid message_id"}, status_code=400, headers=VIEWER_API_HEADERS)
        want_thumb = request.query_params.get("thumbnail", "").lower() in {"1", "true", "yes"}
        want_download = request.query_params.get("download", "").lower() in {"1", "true", "yes"}
        max_sz = DOWNLOAD_MAX_MEDIA_BYTES if want_download else HARD_MAX_MEDIA_BYTES
        try:
            att = repo.get_media(
                message_id=mid,
                thumbnail=want_thumb,
                allow_thumbnail_fallback=True,
                max_bytes=max_sz,
                hard_max_bytes=max_sz,
            )
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=404, headers=VIEWER_API_HEADERS)
        if att.status != "ok" or att.data is None:
            return JSONResponse(
                {"error": "Media unavailable", "status": att.status, "note": att.note},
                status_code=404,
                headers=VIEWER_API_HEADERS,
            )
        mime = att.mime_type or "application/octet-stream"
        fname = safe_media_filename(
            att.filename,
            message_id=mid,
            mime_type=mime,
            thumbnail=att.is_thumbnail,
        )
        disposition = "attachment" if want_download else "inline"
        return Response(
            content=att.data,
            media_type=mime,
            headers={
                **VIEWER_API_HEADERS,
                "Content-Disposition": f'{disposition}; filename="{fname}"',
                "Cache-Control": "private, max-age=60",
            },
        )

    mcp.custom_route("/browse", methods=["GET"])(browse_page)
    mcp.custom_route("/api/browse/tool", methods=["POST"])(api_tool)
    mcp.custom_route("/api/browse/catalog", methods=["GET"])(api_catalog)
    mcp.custom_route("/api/browse/media/{message_id}", methods=["GET"])(api_media)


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
        mid = int(getattr(attachment, "message_id", args.get("message_id") or 0))
        thumb = bool(args.get("thumbnail") or getattr(attachment, "is_thumbnail", False))
        preview_url = f"/api/browse/media/{mid}"
        if thumb:
            preview_url += "?thumbnail=1"
        meta["preview_url"] = preview_url
        meta["download_url"] = f"/api/browse/media/{mid}?download=1"
        payload: dict[str, Any] = {
            "status": getattr(attachment, "status", None),
            "media": meta,
            "mime_type": getattr(attachment, "mime_type", None) or meta.get("mime_type"),
            "preview_url": preview_url,
            "download_url": meta["download_url"],
        }
        if include_bytes and getattr(attachment, "data", None) is not None:
            import base64

            payload["data_base64"] = base64.b64encode(attachment.data).decode("ascii")
        text = getattr(attachment, "text_content", None)
        if text:
            payload["text_content"] = text[:20_000]
        note = getattr(attachment, "note", None)
        if note:
            payload["note"] = note
        return payload
    raise ValueError(f"Unsupported tool: {name}")
