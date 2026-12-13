# whatsapp-mcp

A strictly **read-only** [Model Context Protocol (MCP)](https://modelcontextprotocol.io) server that gives local and cloud AI agents searchable access to your macOS **WhatsApp Desktop** conversations directly from WhatsApp's local SQLite databases.

Built on the official MCP Python SDK (`mcp` v2), it supports both local **`stdio`** clients (Cursor, Claude Desktop, Claude Code) and remote **Streamable HTTP** clients (ChatGPT, Claude.ai, Muse, Cursor) with built-in **OAuth 2.1 + PKCE + Dynamic Client Registration**—no third-party auth provider and no secrets in URLs.

---

## Features

- **Strictly read-only & WAL-safe:** Opens `ChatStorage.sqlite`, `ContactsV2.sqlite`, and `LID.sqlite` with `mode=ro` and `PRAGMA query_only = ON` using short-lived connections per query, so WhatsApp's WAL checkpoints cleanly and new messages appear immediately. No messages can be sent, edited, or deleted.
- **Full `@lid` & contact name resolution:** Modern WhatsApp stores many DMs and group senders as `@lid` identifiers. This server cross-links `ContactsV2.sqlite`, `LID.sqlite` (`ZWAZACCOUNT`), `ZWAPROFILEPUSHNAME`, and `ZWACHATSESSION` so group chats and DMs display real contact names and phone numbers.
- **Rich message & media support:** Reads text messages, media captions (`ZWAMEDIAITEM.ZTITLE`), images/audio/documents/stickers via `get_media`, locations, vCards, reply references (`parent_message_id`), starred flags, and converts Apple CoreData timestamps to ISO-8601 UTC.
- **Instant inline photos in cloud chats (content-addressed HMAC-signed URLs):** In HTTP mode, `get_media` hashes each file's bytes (SHA-256) and mints a canonical permanent HMAC-SHA256 signed URL (`/media/h/<sha256>/<sig>/wa_<hash>.<ext>`) backed by a persistent `0600` local key. The same photo appearing across multiple chats produces one identical URL; revoking it in `/logs` (or rotating the key via `--reset-media-key`) immediately returns `403` everywhere it's referenced. Large images are automatically downscaled via macOS `sips` for fast LLM vision previews while the signed URL serves the untouched full-resolution original.
- **Full-text search:** `search_messages` uses a local FTS5 index (`~/.config/whatsapp-mcp/search_index.sqlite`, `0600`) built and kept fresh on a background thread — new messages every 30 s, edits/deletions/starring every 30 min. Terms match whole words or word prefixes; `mode="like"` does exhaustive substring matching. The index is a plaintext copy of message text; WhatsApp's own databases are never written.
- **Built-in Activity Log Viewer (`/logs`):** Persists every MCP tool call, resource read, and signed `/media/` fetch to a local SQLite audit log with per-agent breakdowns, latency/volume charts, a deduplicated **Accessed Media** gallery + full-screen **All Media** browser (with direct downloads and one-click revoke-everywhere delete), and inline previews (`http://127.0.0.1:8765/logs` locally without login, passphrase-protected remotely).
- **Thread browser (`/browse`):** Friendly UI to run the same read-only MCP tools by hand (chats, search, context, inline media) — calls go through the real MCP tools and show up in `/logs` as "Browse UI". Same localhost / passphrase auth as `/logs`.
- **Ready for cloud AI agents out of the box:** Includes a self-hosted **OAuth 2.1** authorization server (RFC 8414, RFC 9728, RFC 7591 Dynamic Client Registration, PKCE `S256`, rotating refresh tokens, revocation) with a local browser passphrase approval screen, plus an optional static Bearer token mode (`--api-key`).

---

## Requirements

- **macOS** with **WhatsApp Desktop** installed and synced (`~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite`, or WhatsApp Business `group.net.whatsapp.WhatsAppSMB.shared`)
- **Python 3.11+** and **[`uv`](https://docs.astral.sh/uv/)**
- **Full Disk Access** granted to whichever app launches the server (Terminal, Cursor, Claude Desktop, etc.) in *System Settings → Privacy & Security → Full Disk Access*. For the background services, `install.sh` uses a uv-managed Python (not Homebrew's, whose path changes on every `brew upgrade` and silently drops the permission) and prints the interpreter path to add.

---

## Installation

### Quick Automated Setup (Recommended for macOS)

```bash
git clone https://github.com/uhgall/whatsapp-mcp.git
cd whatsapp-mcp
./install.sh
```

`./install.sh` walks you through everything automatically (safe to re-run anytime):
1. Checks/installs `uv` and `ngrok` (and prompts for your ngrok authtoken if missing).
2. Runs `uv sync` and verifies Full Disk Access to WhatsApp's `ChatStorage.sqlite`.
3. Creates `local/.env` (`0600`) with your chosen (or auto-generated) OAuth passphrase and optional static ngrok domain.
4. Installs and starts a persistent macOS `launchd` LaunchAgent (`~/Library/LaunchAgents/com.whatsapp-mcp.remote.plist`) so `whatsapp-mcp` + `ngrok` stay up indefinitely with auto-start on login and auto-restart on crash.

Manage the background service anytime:

```bash
./install.sh --status      # Check LaunchAgent, local/public health, and live URLs
./install.sh --restart     # Restart after git pull or config edits
./install.sh --reconfigure # Update local/.env passphrase, domain, or port
./install.sh --uninstall   # Stop and remove the LaunchAgent (keeps local/ data)
```

Weekly **ChatStorage.sqlite** snapshots land in `local/backups/chatstorage/` (LaunchAgent `com.whatsapp-mcp.backup`, Sundays 03:15). A backup is skipped if the live DB shrank vs the latest snapshot (avoids clobbering history after a Desktop prune/relogin). Only the newest **3** backups are kept. Run one anytime with:

```bash
uv run whatsapp-mcp --backup-chat-db
# uv run whatsapp-mcp --backup-chat-db --backup-force   # allow smaller sources
```

> **Multiple Macs / multiple WhatsApp accounts:** Clone the repo on each Mac and run `./install.sh`. Use a distinct ngrok static domain (or separate ngrok account) per Mac so their tunnels don't collide. All secrets, OAuth state, and audit logs stay isolated in each machine's gitignored `local/` directory.

### Manual Install

```bash
git clone https://github.com/uhgall/whatsapp-mcp.git
cd whatsapp-mcp
uv sync
```

---

## Usage

### Option 1: Local Clients (`stdio`)

Add to your MCP client configuration (Cursor `.cursor/mcp.json`, Claude Desktop `claude_desktop_config.json`, or Claude Code):

```json
{
  "mcpServers": {
    "whatsapp": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/whatsapp-mcp", "run", "whatsapp-mcp"]
    }
  }
}
```

### Option 2: Cloud AI Agents (ChatGPT, Claude.ai, Muse, etc.) with OAuth 2.1 + ngrok

All personal configuration, OAuth state, and logs live in `local/`, which is gitignored.

1. **Create `local/.env`** (minimum 8-character passphrase):
   ```bash
   mkdir -p local && chmod 700 local
   cat > local/.env <<'EOF'
   # Optional: pin your free static ngrok domain from https://dashboard.ngrok.com/domains
   # WHATSAPP_MCP_PUBLIC_URL=https://your-domain.ngrok-free.dev
   WHATSAPP_MCP_OAUTH_PASSWORD=choose-a-strong-passphrase
   WHATSAPP_MCP_PORT=8765
   EOF
   chmod 600 local/.env
   ```

2. **Start both `whatsapp-mcp` and `ngrok` with one command:**
   ```bash
   ./start-remote.sh
   ```
   The script starts `ngrok`, detects your live HTTPS URL (or binds your pinned `WHATSAPP_MCP_PUBLIC_URL`), starts `whatsapp-mcp` in Streamable HTTP mode with OAuth 2.1 enabled, and prints your MCP URL:
   ```text
   https://your-domain.ngrok-free.dev/mcp
   ```
   Press `Ctrl-C` to stop both cleanly.

3. **Connect your cloud AI client:**
   - **URL:** `https://your-domain.ngrok-free.dev/mcp`
   - **Authentication:** Select **OAuth** (leave Client ID & Secret blank—Dynamic Client Registration handles them automatically).
   - When your browser opens the approval page on your Mac, verify the client name/callback host, enter your `WHATSAPP_MCP_OAUTH_PASSWORD`, and click **Approve**.

   Connected clients receive rotating refresh tokens (persisted as SHA-256 hashes in `local/oauth_state.sqlite`), so they stay logged in across restarts.

#### Using Cloudflare Tunnel or Tailscale Funnel instead of ngrok

Run `whatsapp-mcp` directly and point your preferred tunnel at `http://127.0.0.1:8765`:

```bash
export WHATSAPP_MCP_PUBLIC_URL="https://whatsapp-mcp.yourdomain.com"
export WHATSAPP_MCP_OAUTH_PASSWORD="choose-a-strong-passphrase"
uv run whatsapp-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

Then expose port `8765` with either:
- **Cloudflare Tunnel:** `cloudflared tunnel --url http://127.0.0.1:8765` (or a Named Tunnel on your own domain)
- **Tailscale Funnel:** `tailscale funnel --bg 8765` (uses `https://<machine>.<tailnet>.ts.net`)

### Option 3: Static Bearer Token Mode (for API / Header-Capable Clients)

For clients that support custom headers (e.g., OpenAI Responses API, Cursor remote MCP, custom scripts):

```bash
export WHATSAPP_MCP_API_KEY="$(openssl rand -hex 32)"
uv run whatsapp-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

Send `Authorization: Bearer <token>` (or `X-API-Key: <token>`) to `/mcp`.

---

## MCP Tools & Resources

All tools are annotated with `readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`.

| Tool | Description |
| :--- | :--- |
| `list_chats` | List conversations by recent activity; filter by `query` (matches resolved contact names/phones/JIDs), `chat_type` (`all`, `direct`, `group`, `community`, `channel`, `broadcast`, `status`), `only_unread`, `include_archived`, with pagination. |
| `get_chat_info` | Detailed chat metadata: message counts, date range, starred count, group creation info, and full participant list with admin status and resolved names. |
| `get_messages` | Read messages from a chat chronologically with `limit`/`offset`, `after`/`before` ISO-8601 date filters, `sender` filter (name, phone, JID, or `"me"`), `include_system`, and `oldest_first`. |
| `search_messages` | Search message text and media captions (`query`, `exact_phrase`, `mode=auto\|like`, `sort=recent\|relevance`, `sender`, `after`/`before`, `message_type`, `starred_only`). Default uses the FTS5 index (word/prefix match, newest first); `mode="like"` matches substrings inside words. |
| `get_message_context` | Fetch `before_count` and `after_count` messages surrounding a `message_id` returned by `search_messages`. |
| `get_media` | Retrieve downloaded media attachments (images, audio, PDFs, documents, stickers, thumbnails) for a `message_id`. Returns a persistent signed `media_url` in HTTP mode, clear `display_hint`, and a fast vision preview (`max_dimension=1280` by default, or `original_resolution=True`). |
| `search_contacts` | Search unified contacts across `ContactsV2.sqlite`, `LID.sqlite`, push names, and direct chats (includes `direct_chat_id`). |
| `get_recent_activity` | Return messages across all chats from the last `hours` (default `24`), grouped by chat, optionally `unread_only=True`. |
| `get_stats` | Database overview: chat counts by type, total/sent message counts, date span, and top most active chats. |

| Resource | Description |
| :--- | :--- |
| `whatsapp://chats` | JSON summary of the 50 most recently active chats. |
| `whatsapp://stats` | JSON overview statistics and top 15 active chats. |

HTTP mode also exposes an unauthenticated `GET /health` endpoint returning `{"status": "ok"}` (no private data).

---

## Configuration

CLI flags override environment variables (automatically loaded from `local/.env` or `.env` if present):

| Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--db-dir` | `WHATSAPP_DB_DIR` | macOS WhatsApp container | Directory containing `ChatStorage.sqlite`. |
| `--transport` | `WHATSAPP_MCP_TRANSPORT` | `stdio` | `stdio`, `streamable-http`, or `sse`. |
| `--host` | `WHATSAPP_MCP_HOST` | `127.0.0.1` | Bind host for HTTP transports. |
| `--port` | `WHATSAPP_MCP_PORT` | `8765` | Bind port for HTTP transports. |
| `--public-url` | `WHATSAPP_MCP_PUBLIC_URL` | — | Public HTTPS base URL (required for OAuth 2.1). |
| `--oauth-password` | `WHATSAPP_MCP_OAUTH_PASSWORD` | — | Passphrase (≥ 8 chars) for the OAuth approval screen. |
| `--oauth-state-db` | `WHATSAPP_MCP_OAUTH_STATE_DB` | `~/.config/whatsapp-mcp/oauth_state.sqlite` | SQLite path for registered clients & hashed tokens (`start-remote.sh` defaults to `local/oauth_state.sqlite`). |
| `--oauth-reset` | — | `false` | Revoke all authorized OAuth clients and tokens immediately. |
| `--api-key` | `WHATSAPP_MCP_API_KEY` | — | Static Bearer / `X-API-Key` secret (alternative to OAuth). |
| `--mcp-path` | `WHATSAPP_MCP_PATH` | `/mcp` | HTTP mount path for the MCP endpoint. |
| `--allowed-hosts` | `WHATSAPP_MCP_ALLOWED_HOSTS` | — | Comma-separated `Host` allowlist for DNS rebinding protection. |
| `--allow-any-host` | `WHATSAPP_MCP_ALLOW_ANY_HOST` | `false` | Disable `Host` header DNS rebinding check. |
| `--stateful-http` | `WHATSAPP_MCP_STATEFUL_HTTP` | `false` | Use stateful Streamable HTTP sessions instead of stateless mode. |
| `--audit-log-db` | `WHATSAPP_MCP_AUDIT_LOG_DB` | `~/.config/whatsapp-mcp/audit_log.sqlite` | SQLite file recording agent requests, responses, and stats (`start-remote.sh` defaults to `local/audit_log.sqlite`). |
| — | `WHATSAPP_MCP_SEARCH_INDEX_DB` | `~/.config/whatsapp-mcp/search_index.sqlite` | FTS5 index path (colocated with the audit DB when that env is set). Delete the file to force a rebuild. Set `WHATSAPP_MCP_SEARCH_INDEX=0` to disable. |
| `--no-audit-log` | `WHATSAPP_MCP_AUDIT_LOG` | `false` | Disable persistent audit logging and the `/logs` HTML viewer. |
| `--view-logs` | — | `false` | Launch the standalone localhost Activity Log Viewer (`http://127.0.0.1:8765/logs`) without starting the MCP endpoint (add `--open` to open in browser). |
| `--media-key-file` | `WHATSAPP_MCP_MEDIA_KEY_FILE` | `~/.config/whatsapp-mcp/media_signing.key` | Persistent `0600` HMAC key file for signed `/media/` URLs (`start-remote.sh` defaults to `local/media_signing.key`). |
| `--media-url-ttl` | `WHATSAPP_MCP_MEDIA_URL_TTL` | `0` | Lifetime in seconds for signed `/media/` URLs (`0` = permanent so photos stay visible in chats across restarts). |
| `--no-media-urls` | `WHATSAPP_MCP_MEDIA_URLS` | `false` | Disable signed HTTP `/media/` URLs completely. |
| `--reset-media-key` | — | `false` | Rotate the media signing key, immediately invalidating all previously minted `/media/` URLs. |
| — | `WHATSAPP_MCP_INSTRUCTIONS_FILE` | bundled `agent_instructions.md` | Path to MCP handshake instructions Markdown (override). Else uses `local/agent_instructions.md` if present, then `src/whatsapp_mcp/agent_instructions.md`. |

---

## Security & Privacy

- **Read-only database access:** Every SQLite connection opens with `file:...?mode=ro` and executes `PRAGMA query_only = ON`.
- **Local copies:** The search index, audit log, OAuth state, media key and backups are `0600` files in `0700` directories. The search index contains message text.
- **Viewer pages:** `/browse` and `/logs` use a strict Content-Security-Policy (`script-src 'self'`, UI code served from `/static/`). Attachments that a browser could execute (HTML, SVG, …) are always served as downloads.
- **OAuth 2.1 hardening:** PKCE (`S256`) enforced on all auth code exchanges, single-use authorization codes, rotating refresh tokens, RFC 8707 resource audience validation, CSRF-protected approval form with `SameSite=Lax` + `HttpOnly` cookie, brute-force lockout (5 failed attempts / 5 minutes), and SHA-256 hashed token storage (`0600` file permissions).
- **Instant revocation:** Run `uv run whatsapp-mcp --oauth-reset` (or delete `local/oauth_state.sqlite`) to immediately invalidate all connected cloud clients.
- **Privacy note:** Messages retrieved by a cloud AI agent are sent to that provider's servers as tool output. Only connect providers you trust with your chat history.

---

## Development & Tests

Tests use isolated synthetic SQLite fixtures (never touching your real WhatsApp database):

```bash
uv run pytest -v
```

---

## Project Structure

```text
whatsapp-mcp/
├── src/whatsapp_mcp/
│   ├── db.py          # Read-only SQLite repository, media loader, sips resizer & @lid resolver
│   ├── media_urls.py  # Persistent HMAC-SHA256 signed media URL signer & verifier
│   ├── oauth.py       # Self-hosted OAuth 2.1 provider & passphrase approval UI
│   ├── audit.py       # Persistent SQLite audit logger, media gallery & agent resolver
│   ├── audit_ui.py    # Activity Log Viewer routes (/logs), sign-in & JSON API
│   ├── browse_ui.py   # Thread browser routes (/browse) running the real MCP tools
│   ├── home_ui.py     # Landing page (/)
│   ├── search_index.py # FTS5 sidecar index (background sync + reconcile)
│   ├── ui_assets.py   # Loads pages and serves /static/*
│   ├── static/        # HTML, CSS and JS for /, /browse, /logs and sign-in
│   ├── server.py      # MCPServer tools, resources, /media/ handler, and ASGI app builder
│   └── __main__.py    # CLI entrypoint
├── tests/
│   └── test_whatsapp_mcp.py
├── install.sh         # Automated macOS installer & launchd service manager
├── start-remote.sh    # One-command ngrok + OAuth HTTP launcher
├── pyproject.toml
└── local/             # Gitignored personal config, OAuth state DB, audit DB, and logs
```
