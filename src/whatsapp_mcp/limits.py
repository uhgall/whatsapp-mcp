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
# Attachment digests (background worker + Browse Digest button)
# One model call stores both the short and the long digest.
# ---------------------------------------------------------------------------
DIGEST_SHORT_WORDS_DEFAULT = 100
DIGEST_SHORT_WORDS_MIN = 40
DIGEST_SHORT_WORDS_MAX = 500
# Largest source file uploaded to the model. Not the length of the digest text.
# Bigger videos and PDFs are skipped until this is raised.
DIGEST_MAX_BYTES = 48 * 1024 * 1024
DIGEST_MIN_BYTES = 64 * 1024
DIGEST_TEXT_MAX_CHARS = 800_000  # document text sent to the model
# Completion budget for the whole reply (short JSON + long JSON).
# The long digest has no word cap; this is what stops it.
DIGEST_LONG_MAX_TOKENS = 16_000
DIGEST_LOOKBACK_HOURS_DEFAULT = 48.0
DIGEST_LOOKBACK_HOURS_MIN = 1.0
DIGEST_LOOKBACK_HOURS_MAX = 24.0 * 14  # 14 days
DIGEST_TIMEOUT_S_DEFAULT = 180.0
DIGEST_TIMEOUT_S_MIN = 15.0
DIGEST_AUDIO_TIMEOUT_S = 240.0
DIGEST_SCAN_LIMIT = 80  # newest local files considered per tick
DIGEST_SCAN_QUERY_CAP = 500
DIGEST_SCAN_INTERVAL_S = 20.0
DIGEST_START_DELAY_S = 5.0
DIGEST_FAIL_BACKOFF_S = 900
DIGEST_RETRY_BACKOFF_S = 120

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
