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
- **Your own [Cloudflare](https://dash.cloudflare.com/) account** (for remote/cloud agents): a zone you control plus a named Cloudflare Tunnel. Connector tokens stay in gitignored `local/.env` — this repo never ships shared tunnel credentials.
- **Full Disk Access** once for the pinned runtime binary
  `~/.local/share/whatsapp-mcp/runtime/bin/whatsapp-mcp-python` (created by `install.sh` /
  `scripts/ensure-fda-python.sh`). That path does not change on `brew` / `uv` upgrades, so the
  grant sticks. Do **not** grant FDA to Homebrew’s `python3.11` or a versioned uv path — those
  move and the prompt comes back.

---

## Installation

### Quick Automated Setup (Recommended for macOS)

```bash
git clone https://github.com/uhgall/whatsapp-mcp.git
cd whatsapp-mcp
./install.sh
```

`./install.sh` walks you through everything automatically (safe to re-run anytime). **Bring your own Cloudflare account** — tunnel tokens, hostnames, and passphrases stay in gitignored `local/` and are never part of this repo.

1. Checks/installs `uv` and `cloudflared`.
2. Runs `uv sync` and verifies Full Disk Access to WhatsApp's `ChatStorage.sqlite`.
3. Prompts for your Cloudflare Tunnel connector token, public hostname, and OAuth passphrase; writes `local/.env` (`0600`).
4. Installs and starts a persistent macOS `launchd` LaunchAgent (`~/Library/LaunchAgents/com.whatsapp-mcp.remote.plist`) so `whatsapp-mcp` + `cloudflared` stay up indefinitely with auto-start on login and auto-restart on crash.

**Create the Cloudflare Tunnel first** (in *your* Cloudflare Zero Trust dashboard):

1. Open [Cloudflare Zero Trust](https://one.dash.cloudflare.com/) → **Networks** → **Tunnels** → **Create a tunnel** (cloudflared / remotely managed).
2. Copy the **connector token** shown in the install step.
3. Add a **public hostname** on a domain you control (e.g. `wa.example.com`) with service `http://127.0.0.1:8765`.
4. Paste the token and hostname when `./install.sh` asks (or put them in `local/.env` yourself).

Manage the background service anytime:

```bash
./install.sh --status      # Check LaunchAgent, local/public health, and live URLs
./install.sh --restart     # Restart after git pull or config edits
./install.sh --reconfigure # Update local/.env passphrase, tunnel, or port
./install.sh --uninstall   # Stop and remove the LaunchAgent (keeps local/ data)
```

Weekly **ChatStorage.sqlite** snapshots land in `local/backups/chatstorage/` (LaunchAgent `com.whatsapp-mcp.backup`, Sundays 03:15). A backup is skipped if the live DB shrank vs the latest snapshot (avoids clobbering history after a Desktop prune/relogin). Only the newest **3** backups are kept. Run one anytime with:

```bash
uv run whatsapp-mcp --backup-chat-db
# uv run whatsapp-mcp --backup-chat-db --backup-force   # allow smaller sources
```

> **Multiple Macs / multiple WhatsApp accounts:** Clone the repo on each Mac and run `./install.sh`. Use a distinct Cloudflare Tunnel (and hostname) per Mac. All secrets, OAuth state, and audit logs stay isolated in each machine's gitignored `local/` directory.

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

### Option 2: Cloud AI Agents (ChatGPT, Claude.ai, Muse, etc.) with OAuth 2.1 + Cloudflare Tunnel

All personal configuration, OAuth state, tunnel tokens, and logs live in `local/`, which is gitignored. Friends cloning this repo must use **their own** Cloudflare account and hostname.

1. **Create `local/.env`** (after creating a named Cloudflare Tunnel as above):
   ```bash
   mkdir -p local && chmod 700 local
   cat > local/.env <<'EOF'
   WHATSAPP_MCP_TUNNEL=cloudflare
   WHATSAPP_MCP_PUBLIC_URL=https://wa.example.com
   CLOUDFLARE_TUNNEL_TOKEN=eyJ...your-connector-token...
   WHATSAPP_MCP_OAUTH_PASSWORD=choose-a-strong-passphrase
   WHATSAPP_MCP_PORT=8765
   EOF
   chmod 600 local/.env
   ```

2. **Start both `whatsapp-mcp` and `cloudflared` with one command:**
   ```bash
   ./start-remote.sh
   ```
   The script runs your Cloudflare Tunnel with the token from `local/.env`, starts `whatsapp-mcp` in Streamable HTTP mode with OAuth 2.1 enabled, and prints your MCP URL:
   ```text
   https://wa.example.com/mcp
   ```
   Press `Ctrl-C` to stop both cleanly. Prefer `./install.sh` for a LaunchAgent that keeps this running across reboots.

3. **Connect your cloud AI client** (copy from the local dashboard — UIs are not on the tunnel):
   - Open **http://127.0.0.1:8765/** on the Mac (status, library stats, Browse / Activity log, and copy fields).
   - Copy **MCP name**, **MCP URL**, and **OAuth passphrase** from the “Connect a cloud agent” panel.
   - In the client: paste the URL, select **OAuth** (leave Client ID & Secret blank — Dynamic Client Registration handles them), then approve in the browser with your passphrase.

   Suggested values:

   | Field | Value |
   | :--- | :--- |
   | **MCP name** | `whatsapp` (any label is fine) |
   | **MCP URL** | `https://wa.example.com/mcp` |
   | **Auth** | OAuth (no client secret) |
   | **OAuth passphrase** | your `WHATSAPP_MCP_OAUTH_PASSWORD` |

   Connected clients receive rotating refresh tokens (persisted as SHA-256 hashes in `local/oauth_state.sqlite`), so they stay logged in across restarts.

#### Using ngrok or Tailscale Funnel instead

Set `WHATSAPP_MCP_TUNNEL=ngrok` in `local/.env` (and install `ngrok`) to use ngrok instead of Cloudflare. Or set `WHATSAPP_MCP_TUNNEL=none` and run your own tunnel pointing at `http://127.0.0.1:8765`:

```bash
# Tailscale Funnel example
export WHATSAPP_MCP_TUNNEL=none
export WHATSAPP_MCP_PUBLIC_URL="https://<machine>.<tailnet>.ts.net"
export WHATSAPP_MCP_OAUTH_PASSWORD="choose-a-strong-passphrase"
uv run whatsapp-mcp --transport streamable-http --host 127.0.0.1 --port 8765
# in another terminal:
tailscale funnel --bg 8765
```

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
| `search_messages` | Search message text, media captions, and stored digests (`query`, `exact_phrase`, `mode=auto\|like`, `sort=recent\|relevance`, `sender`, `after`/`before`, `message_type`, `starred_only`). A word that is only in the long digest (OCR or transcript) still matches. Default uses the FTS5 index (word/prefix match, newest first); `mode="like"` matches substrings inside words. |
| `get_message_context` | Fetch `before_count` and `after_count` messages surrounding a `message_id` returned by `search_messages`. |
| `get_media` | Retrieve downloaded media attachments (images, audio, PDFs, documents, stickers, thumbnails) for a `message_id`. Returns a persistent signed `media_url` in HTTP mode, clear `display_hint`, and a fast vision preview (`max_dimension` from `limits.py`, or `original_resolution=True`). |
| `search_contacts` | Search unified contacts across `ContactsV2.sqlite`, `LID.sqlite`, push names, and direct chats (includes `direct_chat_id`). |
| `get_recent_activity` | Return messages across all chats from the last `hours` (default `24`), grouped by chat, optionally `unread_only=True`. |
| `get_stats` | Database overview: chat counts by type, total/sent message counts, date span, and top most active chats. |

### Media digests

One model call stores two digests for each downloaded photo, video, voice note, sticker, GIF, or document. A zip with 20 files or fewer is opened, and each file is digested as its own attachment with a `from_zip` flag. A zip with more than 20 files is digested from the file list only.

The digest model first returns the chat's languages, main language first. Digestion uses that main language. If the chat has only media and no usable text, the language is English. Short is written in the chat language. Long keeps original text, signs, and speech, and adds a translation into the chat language when the original is in another language. The same file in chats of different languages is stored separately.

- **Short** (`media.digest`) is on `get_messages`, `get_message_context`, `get_recent_activity`, and `search_messages`. It is the summary text, and its length follows what is actually in the file. Each stored digest records the prompt version and model that produced it. The media page shows both.
- **Long** (`media.digest_detail`) is on `search_messages` only. For a document, a photo of a document, or audio, it is the whole text or transcript. For other images, video, and stickers, it is a more detailed description whose length follows the content. Reading a chat omits it so a thread of photos does not include every transcript.

Reads attach a digest only after the background pass has stored it. That pass covers the newest downloaded files of each type (10 for now; `DIGEST_BACKFILL_PER_TYPE` in `limits.py`) and checks every 30 seconds for files that appear later.

| Resource | Description |
| :--- | :--- |
| `whatsapp://chats` | JSON summary of the 50 most recently active chats. |
| `whatsapp://stats` | JSON overview statistics and top active chats. |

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
| — | `OPENROUTER_API_KEY` | — | Required for background attachment digests (same key AllAlong uses is fine). |
| — | `WHATSAPP_MCP_DIGEST_MODEL` | `qwen/qwen3.8-omni-flash` | OpenRouter model for attachment digests. |
| — | `WHATSAPP_MCP_DIGEST_SHORT_WORDS` | `100` | Stored with each digest for compatibility. The prompt does not treat this as a word target or ceiling; length follows the content. |
| — | `WHATSAPP_MCP_DIGEST_BACKGROUND` | `1` | Set `0` to stop automatic digests. |
| — | `WHATSAPP_MCP_DIGEST_MAX_BYTES` | `limits.py` `DIGEST_MAX_BYTES` | Largest source file uploaded for a digest. |
| — | `WHATSAPP_MCP_DIGEST_STT_MODEL` | `openai/whisper-1` | OpenRouter STT model used if native audio input is rejected. |
| — | `WHATSAPP_MCP_DIGEST_DB` | next to audit log / `~/.config/whatsapp-mcp/digests.sqlite` | Cache of digests keyed by content hash + model + chat language. Each row stores the prompt version that produced it. A new prompt version regenerates the digest. |

---

## Security & Privacy

- **Read-only database access:** Every SQLite connection opens with `file:...?mode=ro` and executes `PRAGMA query_only = ON`.
- **Local copies:** The search index, audit log, OAuth state, media key and backups are `0600` files in `0700` directories. The search index contains message text.
- **Viewer pages are localhost-only:** `/`, `/browse`, `/logs`, and `/static/*` are not published on the public tunnel (Cloudflare path rules + app middleware). Use `http://127.0.0.1:8765/` on the Mac to copy MCP name / URL / passphrase. The tunnel exposes MCP, OAuth, `/media/`, and `/health` only. Attachments that a browser could execute (HTML, SVG, …) are always served as downloads.
- **No shared tunnel secrets in git:** Cloudflare connector tokens, hostnames, and passphrases belong in `local/.env` on each Mac.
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
│   ├── home_ui.py     # Landing page (/) with copyable cloud-agent connection fields
│   ├── search_index.py # FTS5 sidecar index (background sync + reconcile)
│   ├── ui_assets.py   # Loads pages and serves /static/*
│   ├── static/        # HTML, CSS and JS for /, /browse, /logs and sign-in
│   ├── server.py      # MCPServer tools, resources, /media/ handler, and ASGI app builder
│   └── __main__.py    # CLI entrypoint
├── tests/
│   └── test_whatsapp_mcp.py
├── install.sh         # Automated macOS installer & launchd service manager
├── start-remote.sh    # One-command Cloudflare Tunnel (default) + OAuth HTTP launcher
├── pyproject.toml
└── local/             # Gitignored personal config, tunnel token, OAuth state, audit DB, logs
```
