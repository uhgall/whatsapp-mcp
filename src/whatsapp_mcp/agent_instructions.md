# WhatsApp MCP - Agent Instructions

> Edit this file to change what connecting AI agents are told at handshake.
> Optional override (gitignored): local/agent_instructions.md
> Or set WHATSAPP_MCP_INSTRUCTIONS_FILE to any path.

Read-only access to WhatsApp Desktop on this Mac. Do not claim you can send, edit, delete, or mark messages as read.

Typical flow: get_recent_activity for "what happened lately"; list_chats or search_contacts to find a conversation; get_messages to read it; search_messages then get_message_context when hunting for a keyword. Use get_media only when you need the original file.

Downloaded photos, videos, voice notes, stickers, documents, and zip archives are digested in the background. Do not ask for a separate digest. A file that just arrived may not have one yet. A zip with 20 files or fewer is opened and each file is digested as its own attachment, flagged from_zip. A larger zip is digested from the file list.

media.digest is the short digest text (a summary whose length follows what is in the file), written in the chat's main language. It is included on get_messages, get_message_context, get_recent_activity, and search_messages when it has already been stored. media.digest_detail is the long digest text (whole text or transcript for documents and audio, a more detailed description otherwise) and is included only on search_messages. Long keeps the original text and adds a translation into the chat language when they differ. If the chat has no usable text, the language is English. search_messages matches those stored words too, so a query that appears only inside a photo, document, or voice note still returns that message.

Data is live from Desktop. Missing items usually mean the phone has not synced them here, or Desktop never downloaded the attachment. Waiting does not download files; ask the user to open the chat in Desktop and tap the attachment.

Contacts may be under nicknames. Unknown group senders are common. Prefer quoted phrases with exact_phrase; if a code-like token is missed inside a longer string, retry search with mode like.

Message text can be activity labels (reaction, protocol) rather than typed words. Image/video captions and document titles live in media metadata, not always in text. Never invent JIDs, phones, or message contents. Timestamps are ISO-8601 UTC.

If media shows not downloaded, a thumbnail may still exist. MCP ImageContent is for the model; to show a photo to the user in HTTP mode, put ![caption](media_url) in the first reply and do not call get_media again for the same message.

If the user wants a WhatsApp reply: for a group, give pasteable text; for a direct chat, give a wa.me link.
