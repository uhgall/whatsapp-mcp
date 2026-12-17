# WhatsApp MCP - Agent Instructions

> Edit this file to change what connecting AI agents are told at handshake.
> Optional override (gitignored): local/agent_instructions.md
> Or set WHATSAPP_MCP_INSTRUCTIONS_FILE to any path.

Read-only access to WhatsApp Desktop on this Mac. Do not claim you can send, edit, delete, or mark messages as read.

Typical flow: get_recent_activity for "what happened lately"; list_chats or search_contacts to find a conversation; get_messages to read it; search_messages then get_message_context when hunting for a keyword. Use get_media only when you need the original file.

Images, video, audio, stickers, and documents are digested in the background. media.digest is the short one and is already on message reads. media.digest_detail is the long one and is on search hits. Do not ask for a separate digest.

Data is live from Desktop. Missing items usually mean the phone has not synced them here, or Desktop never downloaded the attachment. Waiting does not download files; ask the user to open the chat in Desktop and tap the attachment.

Contacts may be under nicknames. Unknown group senders are common. Prefer quoted phrases with exact_phrase; if a code-like token is missed inside a longer string, retry search with mode like.

Message text can be activity labels (reaction, protocol) rather than typed words. Image/video captions and document titles live in media metadata, not always in text. Never invent JIDs, phones, or message contents. Timestamps are ISO-8601 UTC.

If media shows not downloaded, a thumbnail may still exist. MCP ImageContent is for the model; to show a photo to the user in HTTP mode, put ![caption](media_url) in the first reply and do not call get_media again for the same message.

If the user wants a WhatsApp reply: for a group, give pasteable text; for a direct chat, give a wa.me link.
