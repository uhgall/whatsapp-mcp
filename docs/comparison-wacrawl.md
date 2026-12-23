# Comparison: `whatsapp-mcp` vs `wacrawl` + `wacrawl-mcp`

Reviewed 2026-12-08 against:

- [openclaw/wacrawl](https://github.com/openclaw/wacrawl) — Go archive/CLI/web/backup (~309★)
- [renzactus/wacrawl-mcp](https://github.com/renzactus/wacrawl-mcp) — Node MCP over that archive (+ live reads, drafts/sends, Whisper)

**Bottom line:** their **combo** is a local Claude Desktop product: durable archive + FTS + optional iPhone history + voice transcription + draft/send through the official app. **We** are a strictly read-only, agent-native MCP that queries WhatsApp live and can reach **cloud** agents (OAuth HTTP, signed media URLs, access audit). Overlap is “give AI WhatsApp context”; execution and trust models diverge hard.

---

## Architecture

```text
THEIR STACK
  WhatsApp Desktop ──sync (~6h, launchd)──► ~/.wacrawl/wacrawl.db (FTS5 archive)
        │                                      ▲
        │ live SQL (recent / attachments)      │ optional ~/.wacrawl/historico (iPhone)
        ▼                                      │
  wacrawl-mcp (stdio, server.js) ──► Claude Desktop
        │
        ├── Whisper → transcripciones.sqlite (searchable voice notes)
        └── draft / queue / send → WhatsApp.app (whatsapp:// + Accessibility)

OURS
  WhatsApp Desktop DBs ──live mode=ro──► whatsapp-mcp (stdio | Streamable HTTP + OAuth)
                                              │
                                              ├── FTS5 sidecar (~/.config/…/search_index.sqlite)
                                              ├── get_media + signed /media/h/<sha256>/…
                                              ├── /logs audit (who read what)
                                              └── /browse (manual MCP tool UI)
```

| | **whatsapp-mcp** | **wacrawl + wacrawl-mcp** |
| --- | --- | --- |
| Primary client | Any MCP client, local **or cloud** | Claude Desktop (stdio); other MCP clients possible |
| Freshness default | Always live | Archive ≤6h stale; `recent_messages` / attachment tools hybrid-live |
| History beyond Desktop | Only what’s on Mac now | Archive survives eviction; optional iPhone backup import |
| Search | FTS5 sidecar (prefix match) + `mode="like"` substring | FTS5 + `deep_search` substring; voice transcripts in search |
| Media for agents | MCP image/audio + signed URLs + OOXML extract | `sips` JPEG + `textutil` Word; export to disk; PDFs as first-page image |
| Voice notes | Metadata / audio bytes | Local Whisper (MLX), vocabulary, background + on-demand |
| Writing | Never | Draft / queue / opt-in send with rate limits + kill switch |
| Cloud remote | OAuth 2.1 + tunnel | Not built-in (“stays on your Mac”) |
| Agent access audit | `/logs` | None comparable |
| Install | `./install.sh` + LaunchAgent for HTTP | `curl \| bash` → wacrawl + sync agent + Claude register |
| Trust boundary | Read-only DB; cloud sees tool output | Read archive + can act as you in WhatsApp |

---

## What their combo does (MCP layer in detail)

`wacrawl-mcp` is one ~2300-line `server.js`, **no npm deps**, speaking MCP over stdio. Almost all archive reads go through `wacrawl sql` (they deliberately avoid `wacrawl chats|messages|search` because those can trigger multi-minute backfills and hit Claude’s timeout).

### Tools

| Tool | Source | Role |
| --- | --- | --- |
| `search_messages` | archive FTS (+ voice DB) | Default search |
| `deep_search` | archive `LIKE` | Substrings when FTS misses (ours: `search_messages(mode="like")`) |
| `list_chats` | archive | Recent / by volume / unread |
| `read_chat` | archive | Chronological thread |
| `recent_messages` | **live** ChatStorage | Seconds-fresh “did they reply?” |
| `view_attachments` | archive **+ live** | Images/PDFs via `sips`; Word via `textutil` |
| `export_attachments` | archive **+ live** | Copy to `~/Downloads` with original names |
| `transcribe_audio` | Whisper local | Fill gaps; search uses transcripts |
| `draft_message` | opens WhatsApp | Typed, unsent |
| `draft_queue` | WhatsApp + live poll | Multi-draft, advances when send detected |
| `send_message` | WhatsApp + live verify | Opt-in Enter + DB confirmation |

### Design choices worth noting

1. **Hybrid freshness, explicit to the model.** MCP `instructions` tell the agent: archive is up to 6h behind; use `recent_messages` for “just now”; attachment tools already merge live so “the doc they just sent” isn’t the wrong older file.
2. **Not-downloaded attachments are first-class.** Empty `ZMEDIALOCALPATH` returns `downloaded: false` + size + “open in Desktop and click” — stops the model inventing “wait for sync.”
3. **Blob hygiene.** They strip hash/hex/`IAA=`-style blobs from display (`looksLikeBlob`); captions prefer `media_title` for documents; group unknown senders stay anonymous rather than showing garbage.
4. **Server instructions as product.** Long handshake `instructions` encode search strategy, attachment lag myths, voice-note caveats, nickname handling — not left to the system prompt.
5. **Send safeguards in code + on disk.** Rate limits, anti-broadcast (same text → many people), group-link confirmation heuristic, frontmost-app check, `~/.wacrawl/STOP`, persisted counters in `borradores.jsonl`.
6. **Dedicated Node runtime** for Full Disk Access / Accessibility so Homebrew node upgrades don’t invalidate TCC, and random `npx` doesn’t inherit FDA.
7. **iPhone history as a second archive** (`historico/`) with a cutoff so counts don’t double-count the overlapping year.
8. **Whisper as a search multiplier.** Transcripts in a separate SQLite; FTS/deep search can hit “what was said in voice notes.”

---

## What we do better (vs the combo)

1. **Cloud agents.** Their stack is explicitly local/privacy-framed. We ship OAuth 2.1 Streamable HTTP, Cloudflare Tunnel/LaunchAgent, and content-addressed signed media URLs so ChatGPT/Claude.ai/Muse can render photos without re-uploading base64 every turn.
2. **Hard read-only.** No draft/send path, no Accessibility automation, no invite-link store. Safer default when a cloud model holds a token.
3. **True live-by-default.** No dual-source mental model, no 6h lag, no “use `recent_messages` or you’ll be wrong.”
4. **Access audit.** `/logs` answers “which agent pulled which chats/media?” Their combo has sync/transcribe logs, not per-agent request/response audit with revoke.
5. **Media for remote multimodal.** Permanent HMAC URLs, content-hash dedupe, revoke-everywhere, vision downscale + full-res original. Their `view_attachments` is local MCP image blocks / export-to-disk.
6. **`LID.sqlite` live resolution.** We cross-link `ZWAZACCOUNT` + ContactsV2 + push names. Their notes say `ZWAPHONENUMBERLIDPAIR` was empty for non-contacts; group strangers stay unnamed — same underlying WhatsApp limit, but we dig one more DB.
7. **Protocol preview sanitization for agents.** We map base64 reaction protobufs to `reaction ❤️` / `protocol`. They know reactions/hashes look like blobs and hide them in formatting; we also rewrite chat list previews at the source.
8. **Single coherent product.** One repo, one process model. Their MCP is a thin orchestrator over CLI SQL + side DBs + AppleScript — powerful, but a multi-moving-part ops surface (wacrawl version pins, sync restore, Whisper, TCC on a private node).

---

## What their combo does better

1. **Search quality & depth.** Portable FTS5 + substring fallback + voice-note corpus. Our live LIKE search loses on “find that invoice from 2023 across everything.”
2. **History beyond Desktop.** Archive retention + optional iPhone import. Desktop alone is ~1 year on link; we can’t invent older rows.
3. **Voice notes as text.** Local Whisper with vocabulary hints and searchable transcripts — huge for agent Q&A.
4. **Outcome-oriented UX.** Draft/queue/send (with real safeguards) turns “summarize and reply” into a closed loop. We’re read-only by choice; that loop needs another tool.
5. **Attachment workflows for humans.** `export_attachments` with original filenames; clear undownloaded handling; Word via `textutil`; PDF first page via `sips`.
6. **Agent guidance baked into MCP.** Their `instructions` measurably reduce wrong tool use (freshness, FTS vs deep, nickname, undownloaded).
7. **Installer polish for Claude Desktop.** One-liner, checksummed wacrawl, sync LaunchAgent, register script that refuses while Claude is open (config rewrite trap), dedicated runtime for TCC.
8. **Operational rediscovery docs.** `TECHNICAL-NOTES.md` is an outstanding failure catalog (duplicate `msg_id`, corrupt `last_message_at`, caption fields, group invite confirmation, etc.).
9. **Encrypted backups (wacrawl core).** age + Git — we have no message-history backup product.
10. **Human chat browser (wacrawl `web`).** We now ship `/browse` for manual MCP-tool testing (plus `/logs` for audit).

---

## Feature matrix

| Capability | us | them (combo) |
| --- | --- | --- |
| Live Desktop read | ✅ default | ✅ hybrid (`recent_*`, attachments) |
| Durable archive / FTS | ✅ sidecar FTS5 (live-fed; not a durable archive) | ✅ |
| iPhone history import | ❌ | ✅ optional |
| Voice transcription + search | ❌ | ✅ optional Whisper |
| MCP stdio | ✅ | ✅ |
| Remote OAuth HTTP | ✅ | ❌ |
| Signed media URLs / revoke | ✅ | ❌ |
| Agent activity audit UI | ✅ | ❌ |
| Draft / send via official app | ❌ | ✅ (send opt-in) |
| Export attachment to disk | partial (path in metadata) | ✅ first-class tool |
| OOXML / document text | ✅ (stdlib + paths) | ✅ `textutil` (Word); Excel export-only |
| PDF text extract | ❌ (we can serve bytes) | ❌ (render page 1) |
| Protocol blob → `reaction` label | ✅ | partial (hide blob) |
| Encrypted Git backup | ❌ | ✅ (wacrawl) |
| Strictly no write to WhatsApp | ✅ | ❌ (write path exists) |

---

## Ideas we can take (prioritized)

### P0 — high leverage, fits our read-only / agent DNA

1. **MCP `instructions` (server handshake guidance)**  
   Encode: search strategy, freshness expectations, caption vs filename, undownloaded media, nickname ambiguity, when to call `get_media` vs trust preview. Their biggest “product” win isn’t a tool — it’s teaching the model.

2. **Explicit undownloaded media status**  
   Return `downloaded: false`, size, and a clear remediation string when `ZMEDIALOCALPATH` is empty. Stop models from saying “wait for sync.”

3. **Stronger blob / hash hygiene everywhere**  
   Align with their `looksLikeBlob`: never show media file hashes, `IAA=`, or hex stubs as message text in `get_messages` / search hits (we already sanitize chat previews).

4. **Caption field rules documented in tool schemas**  
   Document/enforce: images/videos → caption from media title; documents → filename vs caption split. They burned real bugs on this; our code already partly does it — make it agent-obvious.

5. **`deep_search` or dual-mode search** — **Done** as `search_messages(mode="like")`; a separate `deep_search` tool was dropped as redundant.

6. **Export-to-folder tool (read-only)** — **Skip** (signed URLs / local paths cover it).

### P1 — bigger bets that close their main advantages without becoming them

7. **Optional sidecar FTS / mirror archive** — **Done** (incremental FTS5 sidecar; not a full durable archive / iPhone history).

8. **Local voice transcription (opt-in)** — **partial**  
   Voice notes use the configured OpenRouter model with a speech-to-text fallback. Completed transcripts are saved locally and indexed by `search_messages`. Generation runs through Browse or the optional background worker. On-device transcription remains open.

9. **Attachment finder that merges “just arrived”** — **TODO**  
   Even though we’re live-by-default, a dedicated `find_attachments(chat, type, contains, since)` with good ranking matches their “show me the PDF Laura sent” UX better than generic `search_messages` + `get_media`.

10. **PDF first-page preview via `sips`** — **Skip.** Agents can read PDF bytes / signed URLs; their Aug 2026 path was a Claude Desktop vision workaround.

11. **Local timestamps** — **TODO**  
    Tool timestamps are ISO-8601 UTC. The server should present them in the user's timezone automatically. Still need to decide the source of that zone (this Mac's local zone vs a configured zone) and how date filters (`after` / `before`) accept local times without shifting the wrong day.

12. **Stale / health hints in tool responses**  
    If ChatStorage mtime or newest message is odd, or FDA fails, return structured warnings in tool output (they warn when archive lags `wacrawl doctor`).

13. **Claude Desktop register helper**  
    Absolute paths, “quit Claude before editing config” guard, optional dedicated runtime note for FDA — reduce support friction even though we also do remote HTTP.

### P2 — only if product direction expands

13. **History import from iPhone backup** — powerful, heavy, macOS/Finder-specific; pairs with an archive mode.  
14. **Draft-only (not send) via `whatsapp://send`** — still a write-adjacent UX; keep far from default remote OAuth deployments.  
15. **age/Git encrypted backup** — better as a sibling tool or optional `wacrawl` interop than core MCP.  
16. **Human thread browser** — Done as `/browse` (tool playground UI; keep distinct from `/logs`).

### Explicitly do *not* copy blindly

- **Opt-in auto-send with Accessibility** — conflicts with our cloud-agent + read-only positioning; their own README warns about WhatsApp ToS / account risk.  
- **Depending on `wacrawl sql` as the query engine** — we’d inherit sync lag, version pins, and restore footguns. Prefer live + optional own index.  
- **6h sync as the default truth** — their hybrid exists because of that choice; our live default is a strength.

---

## Suggested near-term roadmap (from this review)

| # | Idea | Why | Status |
| --- | --- | --- | --- |
| 1 | Add MCP server `instructions` + richer tool descriptions | Cheap; immediately improves agent behavior | Done — editable `src/whatsapp_mcp/agent_instructions.md` (+ `local/` override) |
| 2 | `downloaded` / undownloaded media contract | Stops a common false explanation | Done — `downloaded` + `remediation` on messages/`get_media` |
| 3 | Harden blob filtering + caption/filename split in all message formatters | Parity with their display quality | Done — `looks_like_blob` + caption/filename rules |
| 4 | `export_media` tool | Unlocks “save the contract photo” without leaving MCP | Skip — signed `media_url` covers remote; local path in metadata |
| 5 | `find_attachments` | “Show me the PDF Laura sent” UX better than search → get_media | **TODO** |
| 6 | Whisper sidecar + searchable transcripts | Digests cover on-demand voice summary; searchable transcripts still open | **partial** |
| 7 | FTS mirror + substring mode | Closes the biggest retrieval gap | Done — sidecar FTS5 (`search_index.sqlite`, background sync + reconcile); `search_messages(mode=auto\|like, sort=recent\|relevance)` |
| 8 | PDF first-page `sips` preview | Vision workaround when clients can’t take PDF bytes | Skip — agents can read PDFs / signed URLs directly |
| 9 | Human thread browser | Manual MCP tool exercise with a friendly UI | Done — `/browse` (same auth as `/logs`) |
| 10 | Draft/send via WhatsApp.app | Closed reply loop | Won’t do — stay read-only |
| 11 | Claude Desktop installer polish | One-liner / FDA runtime | Not yet |
| 12 | Automatic timezone adjustment | Timestamps are UTC; agents and users think in local time. Decide zone source, then shift display and date filters | **TODO** |

---

## Sources

- https://github.com/openclaw/wacrawl (README, docs, `internal/whatsappdb`, `internal/store`)
- https://github.com/renzactus/wacrawl-mcp (`README.md`, `TECHNICAL-NOTES.md`, `CLAUDE.md`, `server.js`)
- This repository (`README.md`, `src/whatsapp_mcp/`)
