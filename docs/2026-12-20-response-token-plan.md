# WhatsApp MCP response token plan

20 December 2026 · Text responses and tool discovery implemented for all nine WhatsApp MCP tools

**One structured result, one renderer per tool.** Keep the full result inside WhatsApp MCP. Send the agent concise text and any requested native media. In Browse and Activity log, let the user compare the exact text returned by the server with the source JSON for that same call.

[Compare synthetic examples for all nine tools](2026-12-20-response-preview.html) in the interactive preview. The examples use local data embedded in that file.

## Implementation and measurements

Each tool now uses its [server-side renderer](../src/whatsapp_mcp/renderers.py). See [the architecture notes](architecture.md#tool-output-and-audit-capture) for the MCP boundary and capture format. Every message uses `#N` for the `message_id` accepted by `get_media` and `get_message_context`. Group listings include the chat ID, available WhatsApp IDs and up to ten active members. Long search evidence and full group rosters remain available. The later proposals under “Large responses” are separate follow-up work.

Version 2 renders the nine synthetic examples in **1,163 tokens** versus **2,222** for their compact source JSON using `o200k_base`. These illustrative counts exclude native media. The historical measurements below cover version 1.

The compact discovery payload dropped from **3,670 to 1,496 tokens** (59.2%) using `o200k_base`. The handshake instructions dropped from 558 to 302. All 1,567 historical successful requests through 15:58 local time on 20 December passed a schema check after mapping two legacy arguments. The server accepts both older names. Discovery now lists `only_unread` consistently and `max_dimension=0` for an original image.

For a like-for-like replay, I used 1,133 historical responses with compatible source fields, without changing any audit records. Across that subset the renderer used **1,302,872 tokens** compared with **2,544,202** for compact JSON (48.8% fewer). The comparison excludes chat listings, native blocks, transport envelopes and the separate extracted text blocks that are identical in both formats. Of the 1,446 calls in the earlier benchmark, 280 older searches lacked mode or sort and 33 responses used a previous object format for descriptions. This measures server output on the compatible subset. Client token accounting can differ.

## One call, two views

1. Run the tool once, resolve names and attach existing digests. Freeze the resulting JSON-compatible object. Avoid serializing and parsing JSON between Python functions.
2. Pass the object to a deterministic renderer selected by tool name. Share helpers for dates, messages, replies, attachments and pagination. The renderer itself performs no lookups or model calls.
3. Build the MCP response from the rendered text. Keep tool inputs typed. Remove the public output schema for text-only results. Keep the full JSON inside the local service. Preserve the order of native media blocks and their accompanying text for `get_media`.
4. Capture the source object and the final text blocks together under the same call ID. Save them after formatting, including any deliberate limits. Record the renderer version, status and whether any content was omitted. Keep this capture per call so concurrent results cannot cross.
5. **Agent text** displays the stored text verbatim, including whitespace, with a copy action. **Source JSON** shows the object supplied to the renderer. **Compare** puts them side by side. Keep the existing readable cards and media controls. For Browse, label the text as a preview for its actual arguments. For Activity log, label it as the server response. A client may subsequently transform it.

The [audit serializer](../src/whatsapp_mcp/audit.py) keeps exact captures with the parent event, including responses larger than the old preview limit. [Activity log](../src/whatsapp_mcp/static/logs.js) loads the full pair on expansion. The captured text is the server’s output before any client transformations. The media source describes native content without embedding raw files.

### Example of agent text

```text
Group chat name: "Weekend" · chat_id=7 · 1000007@g.us
Alex (1001@lid), Sam (1003@lid)
2026-12-20T06:10:00Z #81 Alex: Can we meet at six?
2026-12-20T06:11:00Z #82 Me: Yes  [reply to #81]
2026-12-20T06:14:00Z #83 Sam: Here’s the map.
  Attached: Photo of: "A map of Willow Park showing the east entrance beside the lake." (short digest)
2026-12-20T06:15:00Z #84 Alex: See you by the lake!
```

The IDs let the agent request context or media. Each message has a UTC timestamp. Indentation keeps continuation lines within the message. The 400-character limit applies only to `list_chats` previews.

## Earlier design estimates

### Text compared with compact JSON

For 414 historical `get_messages` responses containing 19,353 messages, I counted 1,568,243 tokens in current compact JSON, 1,001,191 in the earlier lean JSON tables and **700,682 in a simulated transcript**. The transcript retained the same message bodies, used a date heading, implied ordinary text and outgoing messages from the layout, and included exceptional fields only where relevant. That is **30.0% below the lean table** and **55.3% below the original compact JSON**. It measures one tool and includes both formatting and field selection. It does not project the same savings onto other tools.

### Tool specifications are a separate cost

Before implementation, the nine tool definitions measured 3,670 tokens in a compact `tools/list` payload. Dropping the eight generic output schemas saved only 164 tokens (4.5%). Descriptions accounted for roughly 2,039 tokens including their fields. Review repeated instructions in `get_media` and `search_messages` first. Keep the argument schemas, meaningful constraints, search semantics, media display guidance and safety information. The separate server instructions measured 558 tokens. These are discovery costs. How often they reach a model depends on the client.

## Earlier JSON alternatives

The following table records the previous comparison for eight tools. The lean JSON column is a benchmark for the new text renderers.

I replayed 1,446 successful OAuth tool responses from 2–20 December, ending before the audit probes. I excluded viewer calls, failures, retired tools and `list_chats`. I used the local `o200k_base` tokenizer and compact UTF-8 JSON for every column below. For `get_media`, I counted the metadata text block once. I excluded images, audio, binary resources, transport wrappers, tool descriptions and the audit log’s own duplicate metadata.

| Tool | Calls | Current compact JSON | Same fields in tables | Lean JSON | Savings vs. compact |
| --- | ---: | ---: | ---: | ---: | ---: |
| `get_messages` | 414 | 1,568,243 | 1,298,699 | 1,001,191 | 36.2% |
| `search_messages` | 636 | 1,689,900 | 1,346,551 | 1,124,318 | 33.5% |
| `get_recent_activity` | 30 | 240,948 | 206,739 | 154,701 | 35.8% |
| `get_media` | 204 | 88,821 | 88,821 | 41,266 | 53.5% |
| `get_message_context` | 39 | 72,479 | 61,317 | 45,781 | 36.8% |
| `get_chat_info` | 56 | 28,431 | 24,872 | 21,036 | 26.0% |
| `search_contacts` | 65 | 10,112 | 9,093 | 5,470 | 45.9% |
| `get_stats` | 2 | 705 | 582 | 522 | 26.0% |
| **Total** | **1,446** | **3,699,639** | **3,036,674** | **2,394,285** | **35.3%** |

- **Same fields in tables** defines recurring keys once, stores search chat metadata once per chat and keeps optional fields in a sparse object. I reconstructed and checked the original message rows. This saved **17.9%** across the sample. Small tables sometimes cost more, especially for a single row.
- **Lean JSON** additionally leaves out internal IDs, machine paths, echoed inputs and repeated instructions where they are redundant. It keeps message bodies, timestamps, senders, replies, stars, all returned rows and the existing digest text. The estimate includes no savings from paging rosters or reducing search excerpts. It models the output shape, before any extra follow-up requests.
- The history spans multiple service versions. Only 11 historical search hits included a long digest. Current document searches need separate testing. The two stats calls are a weak basis for forecasting. These are estimates of text tokens, and actual client usage depends on the tokenizer and what the host puts into context.

### Does indentation count?

Only if it reaches the model. Before implementation, a connected `search_contacts` probe returned both a formatted text block and the same object in `structuredContent`. The example took 39 tokens as text and 28 when serialized compactly. The server cannot tell which representation a host sends to the model. Counting both would assume duplication without evidence.

Applying the installed SDK’s indented style to the historical objects produced 4,664,500 tokens. Removing that whitespace alone saved 20.7% in that scenario. **All savings in the table assume the client already removes whitespace.** The percentages are separate comparisons.

## Per-tool renderers

The [MCP boundary](../src/whatsapp_mcp/server.py) handles both audited and unaudited calls. [Browse](../src/whatsapp_mcp/browse_ui.py) uses the internal call result directly.

| Tool | What the agent reads |
| --- | --- |
| `list_chats` | One heading per chat with ID, type, archive status, up to ten other active members and a remaining count. Unread counts stay in source JSON and chat details. Keep the last substantive message and up to three earlier messages from the past hour. Honor directory-only mode. |
| `get_messages` | One chat header and chronological message lines. Include sender, timestamp, message ID, reply target, stars, attachment status, caption and short digest as applicable. Show how to continue when more rows exist. |
| `search_messages` | Keep the ranked order across chats. Include a chat reference, sender, date, message ID, the message text and available attachment evidence. Show the actual mode, sort and index fallback when relevant. |
| `get_message_context` | Reuse the transcript renderer. Mark the target once and keep all requested surrounding messages. |
| `get_recent_activity` | Give the time window and counts once, then one block per chat. Retain current ordering. Signal when the global limit cuts the window short. |
| `get_chat_info` | A short chat summary and a roster with names, roles, active state and available phone numbers. Distinguish active count from total roster. |
| `search_contacts` | One line per contact with name, distinct aliases, phone number and direct chat ID. Disambiguate identical names. Explicitly report no matches. |
| `get_stats` | Totals, time range, breakdown and top chats. Retain `top_chats=0` support. Local database paths stay in source JSON. |
| `get_media` | A short description with file type, size, availability, useful caption or digest, and a signed URL only when enabled. Preserve thumbnail versus original, revocation, display guidance and requested native content. Capture each returned text block in order. |

Support the same follow-up requests as before. Retain IDs used by other tools. Include conversation IDs, message IDs and available participant JIDs so the agent can follow up. Explain a missing-download remedy at most once per response. Include a continuation offset when another page is available. Empty results and failures should be short, specific and actionable.

## Large responses to address separately

**Search results from attachments.** [Search currently attaches long digests and ZIP member details](../src/whatsapp_mcp/digest.py#L131) even for a type-only filter. A 30-document search cost 32,152 tokens in compact JSON. The earlier lean table still cost 28,860. Keeping short summaries, detail availability and ZIP member counts reduced this example to **3,895**. No text query needed an excerpt in this test.

Keep full-text and substring matching over all indexed content. For a keyword hit in OCR, a transcript, a translation or an archive member, return the matching passage and its source. Include the member path where relevant. Use the actual match location, since a prefix of the document can hide the evidence. When no reliable passage is available, expose that limitation and a direct way to fetch the full saved text. Add a cached-digest option to `get_media` by message ID and a full-detail search option. Neither should generate a new digest or require another upload.

**Group rosters.** [`get_chat_info`](../src/whatsapp_mcp/db.py#L1555) returned 1,228 current and former participants in one local stress test. Compact JSON took 42,912 tokens, the complete participant table took 18,310 and the first 50 rows with a continuation took **883**. Return the active count, total roster count, names, roles, active status and available phone numbers. Page in stable order with active members first. Keep every participant accessible.

The session counter also disagreed with the locally stored count in 51 of 56 calls. Label the stored count clearly. Keep the session counter as a separate diagnostic only in full mode. Reuse the substantive preview logic from `list_chats` or omit the cached event preview.

## Verification

The HTTP round-trip test checks all nine tools against the source and text stored for their respective calls. It uses returned IDs to request a chat, a sender’s messages, an attachment and its context. Other tests cover multiple text blocks, native media, audit-disabled calls, concurrent requests, old rows and transcripts larger than the former capture limit.

Browser checks use synthetic WhatsApp fixtures at desktop and phone widths. They compare the viewer text and clipboard value with the response, verify literal markup handling and check previous, next and directory-only views. The [interactive examples](2026-12-20-response-preview.html) use the current Python renderers and synthetic data.
