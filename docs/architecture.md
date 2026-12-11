# Architecture

High-level design of `whatsapp-mcp` as of v0.2.0.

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
                    │  │ ChatStorage│  │ (incremental)      │ │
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
    start-remote.sh → ngrok tunnel + HTTP server
    weekly ChatStorage backup → local/backups/ (size-gated, keep 3)
```

## Layers

| Layer | Role |
| --- | --- |
| **Source of truth** | WhatsApp Desktop DBs + media files on disk. We never write them. |
| **Repository (`db.py`)** | Short-lived `mode=ro` connections, JID/LID/name resolution, message formatting, media reads, blob sanitization. |
| **Search sidecar** | Optional FTS5 index fed from ChatStorage; `search_messages` prefers it, `deep_search` falls back to LIKE. |
| **MCP surface** | Tools + handshake instructions. Stdio for local hosts; Streamable HTTP for cloud. |
| **HTTP extras** | OAuth 2.1 approval, signed content-addressed `/media/` URLs, audit log, `/` · `/browse` · `/logs`. |
| **Ops** | `install.sh` + LaunchAgents; remote via ngrok; backups without touching WhatsApp. |

## Design constraints

- **Read-only trust model** — safe for cloud tokens; no draft/send.
- **Live-by-default** — no multi-hour archive lag (history = whatever Desktop still has).
- **Cloud media** — agents get permanent HMAC URLs instead of re-uploading base64 every turn.
- **Auditability** — `/logs` records who called which tools and which media was fetched/revoked.

## Related

- [comparison-wacrawl.md](./comparison-wacrawl.md) — how this stack differs from `wacrawl` + `wacrawl-mcp`
- [README.md](../README.md) — install, tools, and configuration
