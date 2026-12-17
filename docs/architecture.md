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
| **Search sidecar** | FTS5 index fed from ChatStorage on a background thread (appends new rows every 30 s, reconciles edits/deletions/stars every 30 min, rebuilds if ChatStorage is restored or the schema changes). `search_messages` uses it once built, LIKE before that or with `mode="like"`. |
| **Attachment digests** | A background thread watches the last `WHATSAPP_MCP_DIGEST_LOOKBACK_HOURS` (default 48) for image, video, audio, sticker, and document files that Desktop has saved. One OpenRouter call (`meta/muse-ember-1.1:free` by default) stores **short** (~100 words) and **long** (detailed) together. `media.digest` is attached on message tools; `media.digest_detail` is attached on `search_messages`. Agents do not call a digest tool. The Browse **Digest** button can still force one. |
| **MCP surface** | Tools + handshake instructions. Stdio for local hosts; Streamable HTTP for cloud. |
| **HTTP extras** | OAuth 2.1 approval, signed content-addressed `/media/` URLs (streamed from disk with Range support), audit log, `/` · `/browse` · `/logs`. |
| **Human UIs** | Plain HTML/CSS/JS in `src/whatsapp_mcp/static/`, served at `/static/*` and loaded by `ui_assets.py`. `/browse` runs tools through the MCP server (`call_tool_as`), so its calls are audited like agents'. |
| **Ops** | `install.sh` + LaunchAgents; remote via Cloudflare Tunnel (BYO account/token in `local/`); backups without touching WhatsApp. |

## Design constraints

- **Read-only trust model** — safe for cloud tokens; no draft/send.
- **Live-by-default** — no multi-hour archive lag (history = whatever Desktop still has).
- **Cloud media** — agents get permanent HMAC URLs instead of re-uploading base64 every turn.
- **Auditability** — `/logs` records who called which tools and which media was fetched/revoked.

## Related

- [comparison-wacrawl.md](./comparison-wacrawl.md) — how this stack differs from `wacrawl` + `wacrawl-mcp`
- [README.md](../README.md) — install, tools, and configuration
