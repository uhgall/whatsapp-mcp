# whatsapp-mcp

A strictly **read-only** [Model Context Protocol (MCP)](https://modelcontextprotocol.io) server that gives local and cloud AI agents searchable access to your macOS **WhatsApp Desktop** conversations directly from WhatsApp's local SQLite databases.

Built on the official MCP Python SDK (`mcp` v2), it supports both local **`stdio`** clients (Cursor, Claude Desktop, Claude Code) and remote **Streamable HTTP** clients (ChatGPT, Claude.ai, Muse, Cursor) with built-in **OAuth 2.1 + PKCE + Dynamic Client Registration**—no third-party auth provider and no secrets in URLs.

---

## Features

- **Strictly read-only & WAL-safe:** Opens `ChatStorage.sqlite`, `ContactsV2.sqlite`, and `LID.sqlite` with `mode=ro` and `PRAGMA query_only = ON` using short-lived connections per query, so WhatsApp's WAL checkpoints cleanly and new messages appear immediately. No messages can be sent, edited, or deleted.
- **Full `@lid` & contact name resolution:** Modern WhatsApp stores many DMs and group senders as `@lid` identifiers. This server cross-links `ContactsV2.sqlite`, `LID.sqlite` (`ZWAZACCOUNT`), `ZWAPROFILEPUSHNAME`, and `ZWACHATSESSION` so group chats and DMs display real contact names and phone numbers.
- **Rich message & media support:** Reads text messages, media captions (`ZWAMEDIAITEM.ZTITLE`), images/audio/documents/stickers via `get_media`, locations, vCards, reply references (`parent_message_id`), starred flags, and converts Apple CoreData timestamps to ISO-8601 UTC.
- **Media delivery** — `get_media` can return images, audio, extracted text and embedded files directly. Set `WHATSAPP_MCP_MEDIA_URLS=0` in `local/.env` and restart to disable public media links. This also disables serving earlier signed URLs. Re-enabling with the same signing key can make unexpired links work again. Revocation and key rotation cannot withdraw copies already saved by clients.
- **Full-text search:** `search_messages` uses a local FTS5 index (`~/.config/whatsapp-mcp/search_index.sqlite`, `0600`) built and kept fresh on a background thread — new messages every 30 s, edits/deletions/starring every 30 min. Terms match whole words or word prefixes; `mode="like"` does exhaustive substring matching. The index stores plaintext message bodies, captions and current digest text; WhatsApp's own databases are never written.
- **Built-in Activity Log Viewer (`/logs`):** Persists every MCP tool call, resource read, and signed `/media/` fetch to a local SQLite audit log with per-agent breakdowns, an activity timeline, inline media previews, and one-click revoke-everywhere delete (`http://127.0.0.1:8765/logs` on localhost).
- **Thread browser (`/browse`):** Friendly UI to run the same read-only MCP tools by hand (chats, search, context, inline media) — calls go through the real MCP tools and show up in `/logs` as "Browse UI". Same localhost / passphrase auth as `/logs`.
- **Ready for cloud AI agents out of the box:** Includes a self-hosted **OAuth 2.1** authorization server (RFC 8414, RFC 9728, RFC 7591 Dynamic Client Registration, PKCE `S256`, rotating refresh tokens, revocation) with a local browser passphrase approval screen, plus an optional static Bearer token mode (`--api-key`).

---

## Requirements

- **macOS** with **WhatsApp Desktop** installed and synced (`~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite`, or WhatsApp Business `group.net.whatsapp.WhatsAppSMB.shared`)
- **Python 3.11+** and **[`uv`](https://docs.astral.sh/uv/)**
- **Your own [Cloudflare](https://dash.cloudflare.com/) account** (for remote/cloud agents): a zone you control plus a named Cloudflare Tunnel. Connector tokens stay in gitignored `local/.env` — this repo never ships shared tunnel credentials.
- The server needs permission to read WhatsApp Desktop data. See [access across restarts](#access-across-restarts) for unattended use.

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
2. Installs dependencies into a virtual environment tied to a dedicated Python executable and shows how to give it persistent access.
3. Prompts for your Cloudflare Tunnel connector token, public hostname, and OAuth passphrase; writes `local/.env` (`0600`).
4. Installs and starts a persistent macOS `launchd` LaunchAgent (`~/Library/LaunchAgents/com.whatsapp-mcp.remote.plist`) so `whatsapp-mcp` + `cloudflared` stay up indefinitely with auto-start on login and auto-restart on crash.

**Create the Cloudflare Tunnel first** (in *your* Cloudflare Zero Trust dashboard):

1. Open [Cloudflare Zero Trust](https://one.dash.cloudflare.com/) → **Networks** → **Tunnels** → **Create a tunnel** (cloudflared / remotely managed).
2. Copy the **connector token** shown in the install step.
3. Add a **public hostname** on a domain you control (e.g. `wa.example.com`) with service `http://127.0.0.1:8765`.
4. Paste the token and hostname when `./install.sh` asks (or put them in `local/.env` yourself).

### Access across restarts

The macOS alert asking to access another app’s data grants access for the life of the process. A restart, crash or logout ends that grant. Terminal may also have its own access. A successful command in Terminal can therefore give a different result from the background service. [Apple explains the lifetime of this permission](https://developer.apple.com/videos/play/wwdc2023/10053/).

For unattended use on macOS Sequoia, you can give the dedicated interpreter Full Disk Access. **This grants access to protected data across the Mac to any code run by this interpreter.** Use it only for this project and trust the local checkout and dependencies before granting access. You can turn it off in System Settings at any time.

1. Run `./install.sh --permissions` on the host Mac. It opens Finder and the Full Disk Access pane without changing settings.
2. Add the selected `whatsapp-mcp-python` executable and turn it on. Authenticate if prompted. To select it manually, click **+**, press **⌘⇧G** and paste `~/.local/share/whatsapp-mcp/runtime/bin/whatsapp-mcp-python`. Use the path printed by the script if you customized the runtime directory.
3. Run `./install.sh --check-access`. It starts a temporary, independent LaunchAgent using the same interpreter, opens the WhatsApp database read-only and checks the schema. It leaves the running service alone. A successful check **without a prompt** verifies access for a new process. If an alert appears, recheck the selected executable and toggle. Clicking Allow only grants temporary access.
4. Run `./install.sh --restart` to reload the server. The status check verifies live database access at the localhost-only `/api/ready`. Public `/health` only checks that the process responds and the database file exists.

Reinstalling dependencies preserves the dedicated Python executable. **Python maintenance is separate.** To apply a new interpreter build, update the managed Python with uv, then run `./scripts/ensure-fda-python.sh --force`. Recheck access after replacing Python or moving the runtime. macOS may require adding the new binary again even at the same path.

### Service commands

```bash
./install.sh --status      # Check LaunchAgent, local/public health, and live URLs
./install.sh --restart     # Restart after git pull or config edits
./install.sh --reconfigure # Update local/.env passphrase, tunnel, or port
./install.sh --uninstall   # Stop and remove the LaunchAgent (keeps local/ data)
```

Weekly **ChatStorage.sqlite** snapshots land in `local/backups/chatstorage/` (LaunchAgent `com.whatsapp-mcp.backup`, Sundays 03:15). A backup is skipped if the live DB shrank vs the latest snapshot (avoids clobbering history after a Desktop prune/relogin). Only the newest **3** backups are kept. Run one anytime with:

```bash
.venv/bin/python -I -m whatsapp_mcp --backup-chat-db
# Add --backup-force to allow smaller sources.
```

> **Multiple Macs / multiple WhatsApp accounts:** Clone the repo on each Mac and run `./install.sh`. Use a distinct Cloudflare Tunnel (and hostname) per Mac. All secrets, OAuth state, and audit logs stay isolated in each machine's gitignored `local/` directory.

### Manual Install

```bash
git clone https://github.com/uhgall/whatsapp-mcp.git
cd whatsapp-mcp
./scripts/ensure-fda-python.sh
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
| `list_chats` | Browse conversations by recent activity. Filter by `query` (name, phone or JID), `chat_type`, `only_unread` or `include_archived`. Use `include_preview=false` for a directory without messages. |
| `get_chat_info` | Detailed chat metadata: message counts, date range, starred count, group creation info, and full participant list with admin status and resolved names. |
| `get_messages` | Read messages from a chat chronologically with `limit`/`offset`, `after`/`before` ISO-8601 date filters, `sender` filter (name, phone, JID, or `"me"`), `include_system`, and `oldest_first`. |
| `search_messages` | Search message text, media captions, and stored digests (`query`, `exact_phrase`, `mode=auto\|fts\|like`, `sort=recent\|relevance`, `sender`, `after`/`before`, `message_type`, `starred_only`). A word that is only in the long digest (OCR or transcript) still matches. Default uses the FTS5 index (word/prefix match, newest first); `mode="like"` matches substrings inside words. |
| `get_message_context` | Fetch `before_count` and `after_count` messages surrounding a `message_id` returned by `search_messages`. |
| `get_media` | Retrieve downloaded media attachments (images, audio, PDFs, documents, stickers, thumbnails) for a `message_id`. When signed links are enabled, HTTP responses can also include a Markdown link. Set `max_dimension=0` for the original image bytes. |
| `search_contacts` | Search unified contacts across `ContactsV2.sqlite`, `LID.sqlite`, push names, and direct chats (includes the direct conversation’s `chat_id` when known). |
| `get_recent_activity` | Return messages across all chats from the last `hours` (default `24`), grouped by chat, optionally `only_unread=True`. |
| `get_stats` | Database overview: chat counts by type, total/sent message counts, date span, and top most active chats. |

### Tool responses

The nine tools return plain text in MCP content blocks. `get_media` also returns the requested image, audio or embedded file and any extracted text. The public tool result omits `structuredContent` and `outputSchema`. Clients that parsed the former JSON tool output need to update. The `whatsapp://` resources retain their own formats. Older callers may still pass `original_resolution=true` for `max_dimension=0` and `unread_only` for `only_unread`.

Browse and Activity log offer **Readable**, **Agent text**, **Source JSON** and **Compare**. Browse previews the exact arguments it runs. It streams attachments separately. Activity log stores each text block when the call runs, alongside its source and any media descriptors. Copy works on individual blocks. Calls made before capture was added show **Exact text unavailable**. The source JSON can contain local paths and signed links. Keep audit exports private.

Use `chat_id` to open a conversation. A reference such as `#81` means `message_id=81`. Pass that number to `get_message_context` or `get_media`. WhatsApp identifiers such as `1001@lid` can be used for a sender filter. See the [interactive examples for all nine tools](docs/2026-12-20-response-preview.html).

### Chat list

`list_chats` orders chats by recent activity. When `next_offset` appears, pass it as `offset` with the same filters. The last page omits the continuation line.

```text
Group chat name: "Weekend" · chat_id=7 · 1000007@g.us
Alex (1001@lid), Sam (1003@lid)
2026-12-20T06:10:00Z #81 Alex: Can we meet at six?
2026-12-20T06:11:00Z #82 Me: Yes
2026-12-20T06:14:00Z #83 Sam: Here’s the map.
  Attached: Photo of: "A map of Willow Park showing the east entrance beside the lake." (short digest)
2026-12-20T06:15:00Z #84 Alex: See you by the lake!

Chat with Mia (2001@lid) chat_id=8 · 12025550123@s.whatsapp.net
2026-12-20T05:02:00Z #80 Mia: See you on Monday.
```

- Timestamps are UTC. The latest readable message may be older than the latest activity.
- Direct chat names identify the other person. Groups and communities show the first 10 other active members with available JIDs, admins first, plus a remaining count. Your account is omitted when WhatsApp identifies it. Your own messages still say `Me`. Use `get_chat_info` for the roster.
- Each chat shows its latest substantive message of any age and up to three previous messages sent in the last 60 minutes, oldest first. Previews are capped at 400 characters each. Use `get_messages` for the full conversation.
- Reactions, standalone likes, calls, deleted messages and system notices are skipped. Listing keeps the caption and a saved description on separate lines without opening attachments or generating digests. Set `include_preview=false` to skip message lookups.

### Media digests

**Background uploads are opt-in.** Set `OPENROUTER_API_KEY` and `WHATSAPP_MCP_DIGEST_BACKGROUND=1` in `local/.env` and restart to enable them. An API key alone allows manual digestion from Browse. Reading or searching messages only uses completed local digests. Generating a digest sends the selected file or its extracted content and file metadata to OpenRouter and can incur charges.

The summarizer identifies the languages present as part of its regular reply. A local language detector gives it a target language for the chat. Only the language name goes into the prompt. The on-device hint uses up to five recent typed messages, with at most 512 characters passed to the detector. No chat excerpts or captions are sent for language detection. A chat without usable text defaults to English. The hint can be wrong in short or multilingual conversations.

- **Short** (`media.digest`) is a concise description in the chat language. It is attached to message reads, search hits, context and recent activity. The default upper bound is 100 words and 600 characters.
- **Long** (`media.digest_detail`) accompanies search hits. It preserves original text or speech and labels any translation. Native text, Office content, text-based PDFs and fallback speech transcripts are kept locally as extracted. For photos, scans, audio and video the model supplies OCR, transcription or descriptive details. Check the original for important details.
- **Search** indexes message bodies, captions, short summaries, original content and translations together. Only the current model, prompt version and message association participate. Substring search and unsupported full-text queries use the same fields.
- **Archives** with up to 20 eligible files are processed individually. Larger archives send the file listing only. Nested archives also use listings. Long extracted documents use chunks of up to 16,000 characters. A digest is published only after every required chunk succeeds.
- **Background scans** check the newest ten downloaded files per type and wait 30 seconds between passes. Removed chats and status updates are excluded. Repeated content reuses the cache for the same input type, model and target language. A focused request or custom word budget leaves the shared result unchanged.
- **Lossless upload copies** are prepared before the first model call. Eligible PCM WAVs of any size use FLAC. The worker also tries lossless JPEG optimization, static 8-bit PNG conversion to WebP and stream compression for scanned PDFs. It sends a converted copy only if smaller. Animated PNGs, already compressed audio and videos keep their original encoding. The original file and cache key stay unchanged.
- **Local encoders** are optional. The worker looks for `flac`, `jpegtran`, `cwebp` and `qpdf` on PATH and in the usual Homebrew locations. WAV conversion can fall back to the built-in macOS `afconvert`. If conversion fails, the original remains eligible for upload.
- **Size limits** apply at two stages. The original must fit `WHATSAPP_MCP_DIGEST_MAX_BYTES` (48 MiB by default). For the default Qwen model, the prepared file must also fit the provider’s 50 MiB per-item limit after Base64 encoding. An oversized upload is skipped locally and checked again after 24 hours. Extracted document text uses the separate text limits.

Open `/media` to see the prompt, language, provider model and any optimized upload format. Click **Refresh** to see new results. The viewer explains skipped uploads and failed attempts waiting for a retry. Media events in `/logs` offer signed link revocation and undo.

Open `/errors` to review failures. Repeated attempts are grouped by message, source, model and failure. Saving a current digest or linking an existing digest to a new message automatically moves matching failures to **Handled**. The history shows when the digest was saved. You can mark a group handled or reopen it. Reading a cached result preserves that choice. A new failure after recovery opens a new group.

**Upgrading to prompts v8** keeps the old SQLite tables intact. If a downloaded attachment has only an older summary, Media shows it inline as **Earlier digest**. The page counts each file once. Earlier digests may be incomplete, so search and agent replies exclude them. Choose **Update digest** to create a current result for one attachment, or **Generate digest** for a file with no summary. Both actions ask before sending content to OpenRouter. The background worker can also generate current results when enabled.

| Resource | Description |
| :--- | :--- |
| `whatsapp://chats` | JSON table of the 50 most recently active conversations. Pair `rows` with `columns`, nested previews with `message_columns` and member names with `member_jids`. |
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
| `--no-media-urls` | `WHATSAPP_MCP_MEDIA_URLS` | flag off, env `1` | Pass the flag or set the environment variable to `0` to disable signed HTTP `/media/` URLs. |
| `--reset-media-key` | — | `false` | Rotate the media signing key, immediately invalidating all previously minted `/media/` URLs. |
| — | `WHATSAPP_MCP_INSTRUCTIONS_FILE` | bundled `agent_instructions.md` | Path to MCP handshake instructions Markdown (override). Else uses `local/agent_instructions.md` if present, then `src/whatsapp_mcp/agent_instructions.md`. |
| — | `OPENROUTER_API_KEY` | — | Required to generate digests manually or automatically. |
| — | `WHATSAPP_MCP_DIGEST_MODEL` | `qwen/qwen3.8-omni-flash` | OpenRouter model for attachment digests. |
| — | `WHATSAPP_MCP_DIGEST_SHORT_WORDS` | `100` | Maximum words in a short summary, subject to the 600-character cap. |
| — | `WHATSAPP_MCP_DIGEST_BACKGROUND` | `0` | Set `1` to enable automatic uploads of recent attachments for digestion. |
| — | `WHATSAPP_MCP_DIGEST_MAX_BYTES` | `limits.py` `DIGEST_MAX_BYTES` | Largest original file eligible for a digest, before upload optimization. |
| — | `WHATSAPP_MCP_DIGEST_STT_MODEL` | `openai/whisper-1` | OpenRouter STT model used if native audio input is rejected. |
| — | `WHATSAPP_MCP_DIGEST_DB` | next to audit log / `~/.config/whatsapp-mcp/digests.sqlite` | Local cache keyed by file content, input type, requested model and chat language. A prompt version change invalidates older entries. |

---

## Security & Privacy

- **Read-only database access:** Every SQLite connection opens with `file:...?mode=ro` and executes `PRAGMA query_only = ON`.
- **Local copies:** The search index, audit log, OAuth state, media key and backups are `0600` files in `0700` directories. The search index contains message text.
- **Viewer pages are localhost-only:** `/`, `/browse`, `/logs`, `/media`, `/errors` and `/static/*` are not published on the public tunnel (Cloudflare path rules + app middleware). Use `http://127.0.0.1:8765/` on the Mac to copy MCP name / URL / passphrase. The tunnel exposes MCP, OAuth, `/media/`, and `/health` only. Attachments that a browser could execute (HTML, SVG, …) are always served as downloads.
- **No shared tunnel secrets in git:** Cloudflare connector tokens, hostnames, and passphrases belong in `local/.env` on each Mac.
- **OAuth 2.1 hardening:** PKCE (`S256`) enforced on all auth code exchanges, single-use authorization codes, rotating refresh tokens, RFC 8707 resource audience validation, CSRF-protected approval form with `SameSite=Lax` + `HttpOnly` cookie, brute-force lockout (5 failed attempts / 5 minutes), and SHA-256 hashed token storage (`0600` file permissions).
- **Instant revocation:** Run `uv run whatsapp-mcp --oauth-reset` (or delete `local/oauth_state.sqlite`) to immediately invalidate all connected cloud clients.
- **Privacy note:** Messages retrieved by a cloud AI agent are sent to that provider's servers as tool output. Only connect providers you trust with your chat history.

---

## Development & Tests

The test suite uses isolated SQLite databases and synthetic attachments. Run it locally with the following command.

```bash
uv run pytest -v
node --test tests/media_viewer.test.cjs
```

The media evaluation cases in `tests/test_digest.py` use synthetic model responses for multilingual receipts, signage, screenshots, voice notes with inaudible words, video and stickers. They check exact source retention, separate translations, search recall, length limits, request counts and reported cost. The suite also generates a native PDF, spreadsheets, long text and ZIP files. These tests cover application behavior. To evaluate a model itself, compare its actual responses on non-sensitive examples with the expected text and inspect the prompt and cost under Media.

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
│   ├── digest.py      # Attachment processing, fallback and chunk orchestration
│   ├── digest_extract.py # Local file and archive extraction
│   ├── digest_prompts.py # Language hints, prompts and response validation
│   ├── digest_store.py # Completed results, links, skips and error groups
│   ├── digest_upload.py # Lossless upload preparation and encoded size checks
│   ├── digest_worker.py # Optional scanning and duplicate suppression
│   ├── media_ui.py    # Local media and error review
│   ├── search_index.py # FTS5 sidecar index (background sync + reconcile)
│   ├── ui_assets.py   # Loads pages and serves /static/*
│   ├── static/        # HTML, CSS and JS for /, /browse, /logs and sign-in
│   ├── renderers.py   # Agent text for each tool
│   ├── tool_schema.py # Compact input schemas shared by MCP and Home
│   ├── server.py      # MCPServer tools, resources, /media/ handler, and ASGI app builder
│   └── __main__.py    # CLI entrypoint
├── tests/
│   ├── media_viewer.test.cjs
│   ├── test_macos_runtime.py
│   ├── test_digest.py
│   └── test_whatsapp_mcp.py
├── install.sh         # Automated macOS installer & launchd service manager
├── start-remote.sh    # One-command Cloudflare Tunnel (default) + OAuth HTTP launcher
├── pyproject.toml
└── local/             # Gitignored personal config, tunnel token, OAuth state, audit DB, logs
```
