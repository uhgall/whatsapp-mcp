# WhatsApp MCP — Agent Instructions

> Edit this file to change what connecting AI agents are told at handshake.
> Optional override (gitignored): `local/agent_instructions.md`
> Or set `WHATSAPP_MCP_INSTRUCTIONS_FILE` to any path.

You have **read-only** access to the user's local macOS WhatsApp Desktop databases
(`ChatStorage.sqlite`, `ContactsV2.sqlite`, `LID.sqlite`). You cannot send, edit,
delete, or mark messages as read.

## Recommended workflow

1. `list_chats` (optional `query`) or `search_contacts` → get `chat_id` / `jid`.
2. `get_messages` with `chat_id` or `jid` → read a thread (`after` / `before`, pagination).
3. `search_messages` for keywords across chats → `get_message_context(message_id)` for surrounding turns.
4. `get_recent_activity` for a cross-chat summary of the last N hours.
5. `get_media(message_id)` for images, voice notes, documents, stickers, or thumbnails.

## Freshness

Data is read **live** from WhatsApp Desktop on this Mac. New messages appear as soon as
Desktop has them — there is no multi-hour archive lag. If something is missing, it is
usually not on this Mac yet (not synced from the phone, or the attachment was never
downloaded by Desktop).

## Search & names

- `search_messages` uses a local full-text index by default: every term must match a whole word or
  the start of a word (`invoic` finds "invoice"), newest results first. Pass `sort="relevance"`
  to rank by match quality instead.
- If a search misses something that sits *inside* a word or code (order numbers, partial IDs,
  hyphenated names), retry with `mode="like"` — exhaustive substring matching, slower.
- Prefer exact phrases with `exact_phrase=true` when the user quotes wording.
- `index_status: "building"` in a result means the index is still being built; that search already
  used substring matching, so results are complete.
- Contacts and group senders may be saved under nicknames. If a name lookup fails, try
  `list_chats(query=…)` / `search_contacts`, or ask how the person is saved in WhatsApp.
- Modern WhatsApp uses `@lid` IDs; this server resolves them to names/phones when possible.
  People who are not in the user's contacts may still show as unknown in groups.

## Message text quirks

- `last_message_preview` / `text` may be labels like `reaction ❤️` or `protocol` instead of
  raw binary stubs — treat those as the activity type, not as user-typed text.
- For **images / video / GIFs**, the caption lives in media metadata (`media.title` / get_media
  `caption`); do not assume `text` always holds it.
- For **documents**, `text` is often the **filename**; the optional caption is `media.title`.
- Never invent message contents, JIDs, or phone numbers that tools did not return.

## Media & attachments

- `media.downloaded` / `full_media_downloaded: false` means the message exists but the file is
  **not on disk**. Waiting does not help. Tell the user to open that chat in WhatsApp Desktop
  and tap/click the attachment so Desktop downloads it (large files often do not auto-download).
- If a thumbnail is available, `get_media(..., thumbnail=True)` or default thumbnail fallback
  may still show a preview while the full file is missing.
- **Showing photos to the user:** MCP `ImageContent` is for *you* (vision). Most chat UIs do
  **not** auto-render it to the user. When a `media_url` is present (HTTP mode), embed it in
  Markdown on the **first** reply: `![caption](media_url)`. Do not call `get_media` twice for
  the same message. Locally (stdio), use `local_path` or attach the returned image once.

## Privacy & safety

- Only fetch what you need to answer the user. Prefer narrow `chat_id` / date filters over
  dumping entire histories.
- All timestamps from tools are ISO-8601 UTC unless noted otherwise.
- This server never sends WhatsApp messages. If the user asks you to reply on WhatsApp, draft
  text for them to copy — do not claim you sent it.
