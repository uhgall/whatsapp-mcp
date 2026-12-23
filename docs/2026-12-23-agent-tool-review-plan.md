# WhatsApp MCP review and implementation plan

23 December 2026 · Baseline `327b8cb` · Proposed work only

**Keep the nine tool names for now.** Fix pagination first, make search behavior easier to predict, then test whether agents can answer the same questions with fewer requests and less text. The strongest candidate for consolidation is a redundant search mode. The strongest candidate for a new capability is searching several alternative terms under one set of filters.

## Evidence and limits

I reviewed the server registrations, public schemas, instructions, repository queries, index refresh, digest enrichment, renderers, media handling, audit capture and local viewer paths. The connected WhatsApp tool inventory matches all nine registrations. The server also advertises chats, stats and raw media as resources. Browse has a separate manual digest action. Keep generation out of agent reads.

The existing suites passed in a temporary export of the commit using the project environment, with 124 Python tests and 8 Node tests. This was a source and recorded-behavior review. I did not exercise live WhatsApp, remote login, external uploads, backup restoration or the browser UI end to end. The edge cases below follow from code inspection unless identified as observed.

### Request population

Read-only snapshot of `local/audit_log.sqlite`, 2 December 03:08 through 23 December 04:24 UTC. The query below reproduces the population up to the cutoff. Keep raw arguments, content, credentials and identifiers local.

```sql
SELECT action, status, renderer_version, count(*) AS calls
FROM audit_events
WHERE agent_source = 'oauth' AND kind = 'tool'
  AND timestamp_iso <= '2026-12-23T04:24:58.066974Z'
GROUP BY action, status, renderer_version;
```

- 1,858 calls across nine OAuth identities, including 15 errors. Excluded 43 viewer calls and seven media fetches. No resource reads appeared in the log. Resource support by clients is uncertain.
- 1,574 successes have no renderer version, three use v1 and 266 use v2. Errors have no renderer version. All recorded errors predate v2. The v2 window starts 20 December at 11:26 UTC. One of four identities made 209 of 266 calls, including all 60 media calls. Identities can span multiple tasks or agents.
- The table counts attempts. Text size sums character lengths of decoded strings in `agent_texts_json` per v2 call. Medians and p95 use sorted index floor((n−1) × percentile). Durations are logged server milliseconds. Text excludes native media, transport and client processing. See the [earlier token study](2026-12-20-response-token-plan.md) for separate historical measurements.

| Tool | All | Errors | v2 | Median chars | p95 chars | Median / p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| search_messages | 752 | 9 | 106 | 1,862 | 19,902 | 53 / 386 |
| get_messages | 469 | 1 | 53 | 3,618 | 24,675 | 33 / 252 |
| get_media | 264 | 0 | 60 | 236 | 342 | 76 / 340 |
| list_chats | 137 | 0 | 15 | 1,348 | 6,415 | 49 / 97 |
| search_contacts | 72 | 0 | 5 | 104 | 540 | 31 / 35 |
| get_chat_info | 56 | 0 | 0 | — | — | — |
| get_message_context | 54 | 0 | 15 | 1,383 | 2,612 | 22 / 44 |
| get_recent_activity | 44 | 0 | 12 | 15,099 | 23,954 | 217 / 2,770 |
| get_stats | 2 | 0 | 0 | — | — | — |
| deep_search (retired) | 8 | 5 | 0 | — | — | — |

### How agents compose calls

For each call, take the next event from the same OAuth identity within 120 seconds in timestamp order. This yields 1,686 overlapping pairs overall and 221 within v2. Concurrent requests can interleave. A pair does not establish intent, dependency or wasted work.

- **Search is iterative.** Of 517 search-to-search pairs, 405 changed a nonempty query. In 233 pairs across seven identities the other supplied arguments were identical and offset was absent or zero. The corresponding v2 counts are 58, 47 and 32. Only one of the 517 pairs repeated the whole request. Caching identical requests would miss most of this pattern.
- **Empty results prompt further investigation.** 206 of 743 successful searches returned zero messages. Another search followed 141 of those within the window. In v2 all 26 empty searches used FTS and 17 were followed by another search. These counts cannot establish whether substring matching would have helped.
- **Reading several chats is common.** Only 73 of 301 consecutive chat reads shared an explicit chat ID. Across all calls, 90 reads and 85 searches used positive offsets. There were 81 search-to-read and 24 search-to-context pairs. In only six of those 24 did the requested target appear in the immediately preceding results. Avoid adding context to every hit.
- **Agents inspect images at several sizes.** Of 221 consecutive media pairs, only two shared an ID. Looking beyond adjacent requests, v2 had 43 distinct IDs in 60 calls. Eleven IDs recurred, including four with a 165 → 510 → 1,600 pixel sequence. Keep explicit sizing. The small text column hides image cost.
- **Large responses concentrate in three tools.** Search, chat reads and activity account for 559,946, 383,855 and 194,291 of 1,216,954 v2 characters respectively, together 93.5%. The largest search returned 78,057 characters. Saved long details occurred in 35 searches. Measure their contribution before shortening evidence. Agents supplied limits on 719 searches, 466 reads and 43 activity calls, so changing defaults alone has little reach.

## Implementation order

### 1. Make pagination reliable

**Fix index pagination first.** [Search hydration](../src/whatsapp_mcp/db.py#L1952) pages indexed IDs, then drops missing or removed rows. [The renderer](../src/whatsapp_mcp/renderers.py#L134) advances by displayed rows. With indexed IDs A, B, C, limit two and A deleted before reconciliation, page one shows B and offset one returns B again. An entirely stale page can return its starting offset. No zero-progress page appeared in v2.

- Track the number of index positions consumed, excluding the lookahead. Fill from subsequent candidates within a bounded scan or supply an advancing continuation even for an empty page. Preserve ranking. Return an explicit next offset from the repository and consume it in MCP and Browse. Keep older captured results readable.
- [Browse](../src/whatsapp_mcp/static/browse.js#L242) stores the requested limit and adds it in `loadOlder`. A request for 300 is capped at 200, so the next request skips 100. Use the server continuation. Add a search Next control and a Load newer control for oldest-first reads. Today search has a manual offset field and the thread toolbar hides paging in oldest-first mode.
- Test deleted hits, removed chats, tied dates, relevance order, over-limit inputs and both read directions. On a fixed dataset, concatenated pages must contain each eligible ID once and terminate. Test for forward progress during reconciliation separately. Offset paging cannot guarantee a snapshot across live inserts.

**Cover activity overflow.** [Recent activity](../src/whatsapp_mcp/db.py#L2245) limits globally before grouping. Two of 12 v2 responses had more results. At 500 messages the current advice to increase the limit or narrow the window cannot recover older rows in a busy interval. Add a continuation retaining the original cutoff and last global timestamp plus ID before grouping. Keep unread-chat and system filters stable. Test 501 messages, equal timestamps and a new arrival. Label counts as page counts.

### 2. Simplify discovery and recovery without breaking callers

| Tool | Proposed decision and rationale |
|---|---|
| search_messages | Advertise automatic prefix search and explicit substring search via `like`. [Both auto and fts take the same path](../src/whatsapp_mcp/db.py#L1921). Keep accepting `fts` for existing callers. All nine search errors supplied `substring` from one identity. Accept it as an alias where validation permits, otherwise give the exact retry argument. Preserve filter-only searches (89 calls without a nonempty query), sender, date, type, phrase, starred and relevance controls. |
| get_messages | Keep chronological reading separate from ranked search. Make the chat ID or JID requirement clear in discovery and return a lookup suggestion when missing. The single failed read supplied only a limit. Keep oldest-first (69 true) and date ranges. |
| get_message_context | Keep independent before and after counts. Only 17 of 54 calls supplied equal values and none of the 15 v2 calls did. Preserve zero on either side. |
| list_chats | Lead with this for conversation discovery. 121 of 137 calls supplied a query. Explain that `include_preview=false` is available for ID lookup. Measure adoption before changing the default. |
| search_contacts | Retain alias, phone, LID and contact-only results. All 72 calls supplied a query. Route person lookups here when a chat name fails. Merging with chat results risks confusing people without a direct chat with groups. |
| get_chat_info | Keep full roster and stored counts on demand. Avoid adding full rosters to ordinary reads. |
| get_recent_activity | Keep grouped catch-up and fractional hours. Nine of 12 v2 calls requested 3.5 or 7.5 hours. Profile the slow calls before changing limits. |
| get_media | Keep single-ID fetch, original size and thumbnail fallback. Describe the common path first. Preserve advanced byte controls and the hidden legacy resolution flag. Separate media availability from tool success in reports. Across 264 successful executions, 245 returned ok, 16 no_media and three too_large. |
| get_stats | Lowest-use candidate for optional discovery. Retain by default until a resource-capable client can demonstrate equivalent filtered statistics. The existing stats resource has fixed arguments. |
| deep_search | Leave retired. Five failures reported an unknown tool. Check stale client instructions and route historical examples to search_messages. |

[The index](../src/whatsapp_mcp/search_index.py#L475) returns an empty list for a valid zero-hit query. Only an unavailable or unsuitable FTS path falls back to LIKE, including sender-filtered searches. Clarify this in [tool descriptions](../src/whatsapp_mcp/server.py#L790) and [instructions](../src/whatsapp_mcp/agent_instructions.md). On an empty first FTS page suggest `mode="like"` for infixes. If relevance falls back to recent order, explain why. Avoid automatically running a second, potentially expensive scan.

Test discovery and actual calls through the SDK, including client-side enum validation, hidden aliases, missing identifiers and conflicting ID/JID values. Keep Home, Browse, README and public schema aligned. Replay argument shapes from successful current tools offline with synthetic values. Require no newly rejected requests before narrowing discovery.

### 3. Address app behavior alongside the tool contract

- **Health reporting.** [Health](../src/whatsapp_mcp/server.py#L435) checks file existence while [Home](../src/whatsapp_mcp/home_ui.py#L114) probes the schema. An existing unreadable or incompatible file can appear healthy. Preserve liveness semantics for existing monitors and add a readiness check using the same read-only probe. Verify missing, denied, wrong-schema and healthy fixtures. Return no paths or message data.
- **Browse media cost.** [Browse](../src/whatsapp_mcp/browse_ui.py#L269) disables image and binary resource output and streams previews separately. [Audio](../src/whatsapp_mcp/server.py#L1031) still gets base64-encoded and discarded by Browse. Suppress native audio for viewer previews internally. Test that MCP audio still arrives, the viewer streams once and Activity log reflects actual returned blocks.
- **Profile activity and search.** Time SQL, name and roster resolution, digest lookup, rendering and audit writing separately on synthetic busy groups. Compare cold and warm runs. Twelve activity observations cannot establish a cause. Verify cached digests remain searchable after refresh and ordinary reads trigger no model calls.
- **Preserve local reviewability.** Compare rendered text, source JSON and Activity log for the same call, including empty pages, errors and omitted media. Test concurrent requests. Keep analytics aggregate-only and avoid copying message bodies or signed links into fixtures.

### 4. Run one experiment at a time

1. **Alternative terms.** Prototype a bounded any-of option inside search for up to five alternative queries sharing filters. Maintain all-prefix matching within each alternative, deduplicate by message ID, indicate matching alternatives and apply one stable global page. Compare with independent searches on synthetic spelling variants, multilingual terms and unrelated topics. Include cases where one common term crowds out a rare hit. The 233 pairs are candidates for study, not a savings estimate.
2. **Short search evidence.** Compare full responses with opt-in matched excerpts that retain IDs, timestamps, captions, OCR or transcript evidence and explicit omission markers. Establish a way to retrieve the full saved detail by ID before offering excerpts. Context currently attaches only short digests. Score total text including follow-ups and verify exact evidence recovery.
3. **Media previews.** Only if the pattern persists across clients, test a small batch of low-resolution previews with per-ID status, total byte cap and ordered attribution. Compare native bytes, latency and correct image selection against individual fetches. Keep full-resolution retrieval explicit.

**Release gate.** Start with pagination and regression tests, then ship guidance independently. For experiments, compare identical scripted tasks per client with the current nine tools. Record task completion, missed relevant IDs, calls, text characters, native bytes, p95 latency and discovery size. Require no lost target evidence or compatibility failures and a measurable decrease in total calls or payload before enabling an experiment by default. Recheck the next two weeks of aggregate traffic by identity. Keep flags reversible and retain the original single-query and single-media paths if gains disappear.
