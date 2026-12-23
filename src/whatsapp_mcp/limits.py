"""Defaults and ceilings for what this server returns.

Change a number here. Tool signatures, database clamps, digests, and the
Browse form all read this module. Do not copy these values into other files.

Auth token lifetimes and login lockouts stay in oauth.py / audit_ui.py.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# list_chats
# ---------------------------------------------------------------------------
CHATS_DEFAULT = 25
CHATS_MIN = 1
CHATS_MAX = 200
CHAT_MEMBER_LIMIT = 10
CHAT_PREVIOUS_LIMIT = 3
CHAT_PREVIOUS_MINUTES = 60
CHAT_PREVIEW_CHARS = 400
# Browse "Chats" form starts higher than the MCP default so a human sees more.
BROWSE_CHATS_DEFAULT = 40

# whatsapp://chats resource
RESOURCE_CHATS_LIMIT = 50

# ---------------------------------------------------------------------------
# get_messages
# ---------------------------------------------------------------------------
MESSAGES_DEFAULT = 50
MESSAGES_MIN = 1
MESSAGES_MAX = 200

# ---------------------------------------------------------------------------
# search_messages
# ---------------------------------------------------------------------------
SEARCH_DEFAULT = 30
SEARCH_MIN = 1
SEARCH_MAX = 200

# ---------------------------------------------------------------------------
# get_message_context
# ---------------------------------------------------------------------------
CONTEXT_DEFAULT = 10
CONTEXT_MIN = 0
CONTEXT_MAX = 100

# ---------------------------------------------------------------------------
# search_contacts
# ---------------------------------------------------------------------------
CONTACTS_DEFAULT = 25
CONTACTS_MIN = 1
CONTACTS_MAX = 500

# ---------------------------------------------------------------------------
# get_recent_activity
# ---------------------------------------------------------------------------
RECENT_HOURS_DEFAULT = 24.0
RECENT_HOURS_MIN = 0.1
RECENT_HOURS_MAX = 4000 # about 6 months
RECENT_LIMIT_DEFAULT = 100
RECENT_LIMIT_MIN = 1
RECENT_LIMIT_MAX = 500

# ---------------------------------------------------------------------------
# get_stats
# ---------------------------------------------------------------------------
STATS_TOP_CHATS_DEFAULT = 10
STATS_TOP_CHATS_MIN = 0
STATS_TOP_CHATS_MAX = 50
RESOURCE_STATS_TOP_CHATS = 15

# ---------------------------------------------------------------------------
# Media returned to agents (get_media)
# ---------------------------------------------------------------------------
MEDIA_INLINE_MAX_BYTES = 16 * 1024 * 1024  # base64 inline default
MEDIA_INLINE_MIN_BYTES = 1024  # smallest max_bytes a caller may request
MEDIA_HARD_MAX_BYTES = 48 * 1024 * 1024  # absolute inline / resource ceiling
MEDIA_TEXT_MAX_CHARS = 1_000_000  # decoded text and vCard body
MEDIA_VCARD_PREVIEW_CHARS = 2_000  # vCard snippet on a message listing
MEDIA_INLINE_MAX_DIMENSION = 2048  # vision preview, longest side in px
MEDIA_INLINE_RESIZE_MIN_BYTES = 1_000_000  # compress even small-dimension images above this
MEDIA_JPEG_QUALITY_MIN = 60
MEDIA_JPEG_QUALITY_MAX = 95
MEDIA_OOXML_MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024  # docx/pptx/xlsx extract budget
BROWSE_TEXT_PREVIEW_CHARS = 100_000
ALT_TEXT_MAX_CHARS = 160

# ---------------------------------------------------------------------------
# Attachment digests (one model call stores both)
#
# Short digest — media.digest. A summary whose length follows the content.
#   On get_messages, get_message_context, get_recent_activity, and search_messages.
# Long digest — media.digest_detail. Full text, transcript, or a more detailed description.
#   On search_messages only, beside the short one.
#   DIGEST_LONG_MAX_TOKENS is a ceiling, not a target.
# Ordinary reads omit the long one so a chat full of photos does not dump every
# transcript into the tool result. A read never calls the model. It attaches a
# digest only when the background pass has already stored one.
#
# The background pass keeps digests for the DIGEST_BACKFILL_PER_TYPE newest
# downloaded files of each type (image, video, audio, document, gif, sticker).
# Raise that number for a larger backfill. Every DIGEST_SCAN_INTERVAL_S it
# looks again, so a file that lands later is picked up on the next check.
# ---------------------------------------------------------------------------
DIGEST_SHORT_WORDS_DEFAULT = 100
DIGEST_SHORT_WORDS_MIN = 40
DIGEST_SHORT_WORDS_MAX = 500
# Largest source file uploaded to the model. Not the length of the digest text.
# Bigger videos and PDFs are skipped until this is raised.
DIGEST_MAX_BYTES = 48 * 1024 * 1024
# The default Qwen provider applies a separate limit to each encoded attachment.
DIGEST_DATA_URI_MAX_BYTES = 50 * 1024 * 1024
DIGEST_UPLOAD_RECHECK_S = 24 * 60 * 60
DIGEST_COMPRESSION_TIMEOUT_S = 60
DIGEST_WEBP_MAX_PIXELS = 16_000_000
DIGEST_MIN_BYTES = 64 * 1024
DIGEST_TEXT_MAX_CHARS = 800_000  # total extracted characters per document, never silently truncated
DIGEST_TEXT_CHUNK_CHARS = 16_000
DIGEST_SHORT_MAX_CHARS = 600
# Completion budget for the whole reply (short JSON + long JSON).
# A ceiling, not a target. The model stops when the content is fully recorded.
# qwen3.8-omni-flash can emit up to 131072 tokens; 100k leaves room for a long document.
DIGEST_LONG_MAX_TOKENS = 100_000
# Stickers now return both a short meaning and a longer description.
DIGEST_STICKER_MAX_TOKENS = 4_000
DIGEST_TIMEOUT_S_DEFAULT = 180.0
DIGEST_TIMEOUT_S_MIN = 15.0
DIGEST_IMAGE_TIMEOUT_S = 240.0
# Audio and video uploads can take several minutes on a slow connection.
# Documents and transcripts can take as long to translate.
DIGEST_LONG_TIMEOUT_S = 600.0
DIGEST_SCAN_LIMIT = 80  # gallery page window, not the backfill
DIGEST_SCAN_QUERY_CAP = 500
DIGEST_SCAN_INTERVAL_S = 30.0
DIGEST_START_DELAY_S = 5.0
DIGEST_FAIL_BACKOFF_S = 900
DIGEST_RETRY_BACKOFF_S = 120
# Newest downloaded files of each digestable type to keep digested.
# 10 is a prompt-review sample. Raise it to cover more of the library.
DIGEST_BACKFILL_PER_TYPE = 10
# Model calls in flight during one backfill pass.
DIGEST_BACKFILL_PARALLEL = 4
# A zip with this many files or fewer is opened, and each file is digested as
# its own attachment with a from-zip flag. A larger zip is digested from the
# file list only, so one archive cannot spawn hundreds of model calls.
DIGEST_ZIP_MEMBER_LIMIT = 20
# Uncompressed bytes read out of one zip. A zip bomb stops here.
DIGEST_ZIP_MAX_UNCOMPRESSED_BYTES = 48 * 1024 * 1024
# These limits apply to on-device language hints. No message text goes into the request.
DIGEST_CHAT_LANGUAGE_DEFAULT = "English"
DIGEST_CHAT_LANGUAGE_MAX_CHARS = 512
DIGEST_CHAT_LANGUAGE_SAMPLE = 5

# ---------------------------------------------------------------------------
# Search index (background)
# ---------------------------------------------------------------------------
SEARCH_INDEX_BATCH = 5_000
SEARCH_INDEX_REFRESH_S = 30.0
SEARCH_INDEX_RECONCILE_S = 30 * 60.0

# ---------------------------------------------------------------------------
# Activity log (how much of the audit DB a viewer request can pull)
# ---------------------------------------------------------------------------
AUDIT_LIST_DEFAULT = 50
AUDIT_LIST_MAX = 250
AUDIT_EXPORT_DEFAULT = 5_000
AUDIT_EXPORT_MAX = 20_000
AUDIT_STORED_RESPONSE_CHARS = 131_072  # 128 KiB of JSON kept per event
AUDIT_GALLERY_DEFAULT = 24
AUDIT_GALLERY_MAX = 500
