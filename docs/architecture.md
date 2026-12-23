# Architecture

High-level design of `whatsapp-mcp` as of v0.4.0.

One Python process reads WhatsApp Desktop’s SQLite **live, read-only**, and exposes it as MCP tools to local and cloud agents. Optional HTTP mode adds OAuth, signed media URLs, audit, and human UIs.

```text
                    ┌─────────────────────────────────────────┐
                    │         Clients                         │
                    │  Cursor / Claude Desktop (stdio)        │
                    │  ChatGPT / Claude.ai / Muse (HTTP+OAuth)│
                    │  You in a browser (/ · /browse · /logs) │
                    └──────────────────┬──────────────────────┘
                                       │
          stdio MCP          Streamable HTTP + OAuth 2.1
                                       │
                    ┌──────────────────▼──────────────────────┐
                    │              whatsapp-mcp                 │
                    │                                          │
                    │  MCP tools (list/search/get/media/…)     │
                    │  Agent instructions (handshake)          │
                    │                                          │
                    │  ┌────────────┐  ┌────────────────────┐ │
                    │  │ db.py      │  │ search_index.py    │ │
                    │  │ live RO    │◄─┤ FTS5 sidecar       │ │
                    │  │ ChatStorage│  │ (background sync)  │ │
                    │  │ ContactsV2 │  └────────────────────┘ │
                    │  │ LID        │                          │
                    │  └─────┬──────┘  ┌────────────────────┐ │
                    │        │         │ media_urls.py      │ │
                    │        │         │ HMAC /media/h/…    │ │
                    │        │         └────────────────────┘ │
                    │        │         ┌────────────────────┐ │
                    │        │         │ audit + /logs UI   │ │
                    │        │         │ oauth provider     │ │
                    │        │         │ /browse tool UI    │ │
                    │        │         └────────────────────┘ │
                    └────────┼────────────────────────────────┘
                             │ mode=ro / query_only
                    ┌────────▼────────────────────────────────┐
                    │  WhatsApp Desktop (macOS container)      │
                    │  ChatStorage · ContactsV2 · LID · Media  │
                    └─────────────────────────────────────────┘

  Side paths (LaunchAgents):
    start-remote.sh → Cloudflare Tunnel (default) + HTTP server
    weekly ChatStorage backup → local/backups/ (size-gated, keep 3)
```

## Layers

| Layer | Role |
| --- | --- |
| **Source of truth** | WhatsApp Desktop DBs + media files on disk. We never write them. |
| **Repository (`db.py`)** | Short-lived `mode=ro` connections, JID/LID/name resolution, message formatting, media reads, blob sanitization. |
| **Search sidecar** | One FTS5 document per message holds its body, caption and current digest text. An incrementing link revision refreshes old messages when media processing finishes. Searches fall back to a read-only SQL join for substrings, sender filters, emoji and index rebuilds. |
| **Attachment digests** | `digest_worker.py` schedules opt-in work. `digest.py` coordinates local extraction, prompts, generation and validation. The model returns languages in the same response. The chat target comes from a bounded on-device hint. Only the language name and the attachment input go to the provider. |
| **Digest storage** | `digest_store.py` writes a complete record and its message link in one transaction. Cache keys distinguish file bytes, requested model, input type and chat language. The actual model and prompt are recorded for inspection. Failed generations leave prior links intact. |
| **MCP surface** | Tools and handshake instructions over stdio for local hosts and Streamable HTTP for cloud clients. |
| **HTTP extras** | OAuth 2.1 approval, signed content-addressed `/media/` URLs (streamed from disk with Range support), audit log, `/` · `/browse` · `/logs` · `/media` · `/errors`. |
| **Human UIs** | Plain HTML/CSS/JS in `src/whatsapp_mcp/static/`, served at `/static/*` and loaded by `ui_assets.py`. `/browse` runs tools through the MCP server (`call_tool_as`), so its calls are audited like agents'. |
| **Ops** | `install.sh` + LaunchAgents; remote via Cloudflare Tunnel (BYO account/token in `local/`); backups without touching WhatsApp. |

### Upload preparation and recovery

After a cache miss, `digest_upload.py` prepares temporary lossless copies where supported. The original hash identifies the cache entry. Binary uploads to the default model are checked against the provider’s encoded item limit before Base64 allocation. A local size skip is separate from a provider failure.

The same transaction that saves a current message link clears its retry delay and resolves earlier failures for that message and model. A cache read, one-off prompt or incomplete result cannot close a failure. A one-time migration splits old groups by message, retains each occurrence and resolves only those with a later, current, linked result. Manual closures and subsequent reopens remain in force across restarts.

### Tool output and audit capture

Each tool builds a JSON-compatible source object and renders it once in `renderers.py`. A private `CallToolResult` holds both the source and the outgoing blocks for the duration of that call. Browse consumes the source directly and uses its own media stream for the preview. `AuditedMCPServer.call_tool` removes the structured field at the public boundary, including when logging is disabled. The MCP resources keep independent formats. Home and `tools/list` share the input schema projection in `tool_schema.py`.

An audit event stores the source, exact ordered text blocks and renderer version in one insert. The two new columns are nullable for older records. Native images, audio and binary files have descriptors only. The byte count covers the actual UTF-8 text and decoded native block sizes. The source and text are retained in full, so the log can grow with long transcripts and extracted documents. They follow the same deletion and export rules as the event.

Activity log requests summaries first and loads the captured pair by event ID on expansion. Both viewers share `static/response.js`. It displays text literally and copies it without regenerating it from JSON. The source panel uses indentation for human readability. For tools with no historical text capture the viewer identifies the gap. It never applies a later renderer to an old response.

### Chat list reads

`list_chats` reads a page of sessions, active group members and candidate messages in one read transaction. The session date controls chat order. Message previews come from the message rows, with captions and current cached digests joined read-only. Only chats still missing qualifying messages need another batch. The table retains member JIDs alongside the member names, both known addresses for direct chats, and the message ID, sender JID, type and optional attachment description for each preview. The caption and saved description share a 400-character preview budget.

Renderer version 2 shares chat headings and message lines across tools. The contact cache reads `OwnJabberID` from the WhatsApp group preferences and resolves phone and LID aliases before counting members or taking the first ten. If the preference is missing, it keeps all members. For transcripts, media, recent activity and ranked search, a single roster query covers the requested groups. Search stores this data on each chat’s first hit, preserving the order of all hits. Each line includes its UTC timestamp and `#message_id`. The agent can use that ID with `get_media` or `get_message_context`. Browse and Activity log share the chat card renderer. Older audit records remain readable in their original format.

## Design constraints

- **Read-only trust model** — safe for cloud tokens; no draft/send.
- **Live-by-default** — no multi-hour archive lag (history = whatever Desktop still has).
- **Cloud media** — agents get permanent HMAC URLs instead of re-uploading base64 every turn.
- **Auditability** — `/logs` records who called which tools and which media was fetched/revoked.

## Related

- [comparison-wacrawl.md](./comparison-wacrawl.md) — how this stack differs from `wacrawl` + `wacrawl-mcp`
- [README.md](../README.md) — install, tools, and configuration
