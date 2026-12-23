"""Read-only SQLite access layer for macOS WhatsApp Desktop databases."""

from __future__ import annotations

import base64
import io
import json
import logging
import mimetypes
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from xml.parsers.expat import ExpatError
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from whatsapp_mcp.limits import (
    DIGEST_CHAT_LANGUAGE_MAX_CHARS,
    DIGEST_CHAT_LANGUAGE_SAMPLE,
    CHATS_DEFAULT,
    CHATS_MAX,
    CHATS_MIN,
    CHAT_MEMBER_LIMIT,
    CHAT_PREVIOUS_LIMIT,
    CHAT_PREVIOUS_MINUTES,
    CHAT_PREVIEW_CHARS,
    CONTACTS_DEFAULT,
    CONTACTS_MAX,
    CONTACTS_MIN,
    CONTEXT_DEFAULT,
    CONTEXT_MAX,
    CONTEXT_MIN,
    DIGEST_SCAN_LIMIT,
    DIGEST_SCAN_QUERY_CAP,
    MEDIA_HARD_MAX_BYTES,
    MEDIA_INLINE_MAX_BYTES,
    MEDIA_INLINE_MAX_DIMENSION,
    MEDIA_INLINE_MIN_BYTES,
    MEDIA_INLINE_RESIZE_MIN_BYTES,
    MEDIA_JPEG_QUALITY_MAX,
    MEDIA_JPEG_QUALITY_MIN,
    MEDIA_OOXML_MAX_UNCOMPRESSED_BYTES,
    MEDIA_TEXT_MAX_CHARS,
    MEDIA_VCARD_PREVIEW_CHARS,
    MESSAGES_DEFAULT,
    MESSAGES_MAX,
    MESSAGES_MIN,
    RECENT_HOURS_DEFAULT,
    RECENT_HOURS_MAX,
    RECENT_HOURS_MIN,
    RECENT_LIMIT_DEFAULT,
    RECENT_LIMIT_MAX,
    RECENT_LIMIT_MIN,
    SEARCH_DEFAULT,
    SEARCH_MAX,
    SEARCH_MIN,
    STATS_TOP_CHATS_DEFAULT,
    STATS_TOP_CHATS_MAX,
    STATS_TOP_CHATS_MIN,
)

logger = logging.getLogger(__name__)

# Apple CoreData epoch starts at 2001-01-01T00:00:00Z
APPLE_EPOCH_OFFSET = 978307200

# Ceiling for bytes held in memory and base64-inlined into MCP tool/resource responses
# (base64 adds ~33%). HTTP routes stream files from disk instead and are not bound by this.
# Numbers live in limits.py; these names stay for existing imports.
DEFAULT_MAX_MEDIA_BYTES = MEDIA_INLINE_MAX_BYTES
HARD_MAX_MEDIA_BYTES = MEDIA_HARD_MAX_BYTES
MAX_TEXT_MEDIA_CHARS = MEDIA_TEXT_MAX_CHARS
MAX_OOXML_UNCOMPRESSED_BYTES = MEDIA_OOXML_MAX_UNCOMPRESSED_BYTES
DEFAULT_INLINE_MAX_DIMENSION = MEDIA_INLINE_MAX_DIMENSION
INLINE_RESIZE_MIN_BYTES = MEDIA_INLINE_RESIZE_MIN_BYTES

INLINE_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
RESIZABLE_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})

EXTENSION_MIME_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".webm": "video/webm",
    ".3gp": "video/3gpp",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".doc": "application/msword",
    ".ppt": "application/vnd.ms-powerpoint",
    ".xls": "application/vnd.ms-excel",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".vcf": "text/vcard",
    ".zip": "application/zip",
}

OOXML_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}

DEFAULT_DB_CANDIDATES = (
    Path("~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared"),
    Path("~/Library/Group Containers/group.net.whatsapp.WhatsAppSMB.shared"),
)

SESSION_TYPES: dict[int, str] = {
    0: "direct",
    1: "group",
    2: "broadcast",
    3: "status",
    4: "community",
    5: "channel",
}

CHAT_TYPE_TO_SESSION_TYPES: dict[str, tuple[int, ...]] = {
    "direct": (0,),
    "group": (1, 4),
    "broadcast": (2,),
    "status": (3,),
    "community": (4,),
    "channel": (5,),
}

# WhatsApp iOS/macOS CoreData WAMessageType enum
MESSAGE_TYPES: dict[int, str] = {
    0: "text",
    1: "image",
    2: "video",
    3: "audio",
    4: "contact",
    5: "location",
    6: "system",
    7: "link",
    8: "document",
    10: "call",
    11: "gif",
    12: "system",
    13: "album",
    14: "deleted",
    15: "sticker",
    19: "system",
    28: "order",
    30: "live_location",
    31: "product",
    32: "group_invite",
    34: "ephemeral_notice",
    46: "poll",
    59: "call",
    66: "poll",
    71: "event",
}

MESSAGE_TYPE_TO_CODES: dict[str, tuple[int, ...]] = {
    "text": (0,),
    "image": (1,),
    "video": (2,),
    "audio": (3,),
    "contact": (4,),
    "location": (5, 30),
    "system": (6, 12, 19, 34),
    "link": (7,),
    "document": (8,),
    "call": (10, 59),
    "gif": (11,),
    "deleted": (14,),
    "sticker": (15,),
    "poll": (46, 66),
    "event": (71,),
}

SYSTEM_MESSAGE_TYPES = (6, 12, 19, 34)

# WhatsApp Desktop often stores reactions / protocol stubs as base64 protobuf in
# ZLASTMESSAGETEXT / ZTEXT. These must NOT be forwarded raw to agents.
_BASE64_BLOB_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_EMOJI_RE = re.compile(
    "(?:"
    "[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF"
    "\U00002600-\U000026FF\U00002700-\U000027BF"
    "\U0001F1E0-\U0001F1FF\u2764]"
    "[\uFE0F\u200D]*"
    ")+"
)


def _decode_protocol_blob(text: str) -> bytes | None:
    """Return decoded bytes if `text` is a compact base64 protobuf blob, else None."""
    s = text.strip()
    # Real chat text almost always has spaces/punctuation; protocol blobs never do.
    if len(s) < 64 or " " in s or "\n" in s or "\t" in s:
        return None
    if not _BASE64_BLOB_RE.fullmatch(s) or len(s) % 4 != 0:
        return None
    try:
        raw = base64.b64decode(s, validate=True)
    except Exception:
        return None
    if len(raw) < 16:
        return None
    # Protobuf stubs mix ASCII (JIDs/UUIDs) with NUL/control/high bytes.
    has_binary = any(b < 9 or 13 < b < 32 or b > 126 for b in raw)
    if not has_binary:
        return None
    return raw


def _extract_blob_emojis(raw: bytes) -> list[str]:
    decoded = raw.decode("utf-8", errors="ignore")
    emojis: list[str] = []
    for match in _EMOJI_RE.finditer(decoded):
        token = match.group()
        # Drop standalone variation selectors / ZWJ
        if token in {"\ufe0f", "\u200d"}:
            continue
        if token not in emojis:
            emojis.append(token)
    return emojis


def classify_protocol_blob(text: str | None) -> tuple[str, str | None] | None:
    """If `text` is a WhatsApp protocol blob, return `(kind, emoji_or_none)`.

    Kinds are single vocabulary words agents can interpret:
    - ``reaction`` — reaction stub (often includes the emoji)
    - ``poll`` — poll-related protocol payload
    - ``protocol`` — other binary/protocol stub
    """
    if not text or not isinstance(text, str):
        return None
    raw = _decode_protocol_blob(text)
    if raw is None:
        return None

    lowered = raw.lower()
    emojis = _extract_blob_emojis(raw)
    if emojis or b"@lid" in raw or b"reaction" in lowered:
        return ("reaction", emojis[0] if emojis else None)
    if b"poll" in lowered:
        return ("poll", None)
    return ("protocol", None)


_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{32,64}$")

# Message types that normally carry a file attachment in WhatsApp Desktop.
ATTACHMENT_MESSAGE_TYPE_CODES = frozenset({1, 2, 3, 7, 8, 11, 15})
# Types a background digest can actually summarize (files on disk, not link previews).
DIGESTABLE_MESSAGE_TYPE_CODES = (1, 2, 3, 8, 11, 15)

MEDIA_NOT_DOWNLOADED_REMEDIATION = (
    "Open this chat in WhatsApp Desktop and click/tap the attachment so Desktop downloads it. "
    "Waiting will not help — large files often do not auto-download."
)


def looks_like_blob(text: str | None) -> bool:
    """True for hashes, short base64 placeholders, or protocol stubs — not human message text."""
    if not text or not isinstance(text, str):
        return False
    s = text.strip()
    if not s:
        return False
    if classify_protocol_blob(s) is not None:
        return True
    if " " in s or "\n" in s or "\t" in s:
        return False
    if _HEX_HASH_RE.fullmatch(s):
        return True
    # Short base64 stubs WhatsApp uses for empty names / placeholders (e.g. ``IAA=``).
    if len(s) <= 24 and "=" in s and _BASE64_BLOB_RE.fullmatch(s):
        return True
    return False


def sanitize_whatsapp_text(text: str | None) -> str | None:
    """Replace protocol stubs / hashes with agent-readable labels, or drop opaque blobs.

    Examples: ``reaction``, ``reaction ❤️``, ``poll``, ``protocol``.
    File hashes and short base64 placeholders become ``None``.
    Normal human text is returned unchanged.
    """
    if text is None:
        return None
    classified = classify_protocol_blob(text)
    if classified is not None:
        kind, emoji = classified
        if kind == "reaction" and emoji:
            return f"{kind} {emoji}"
        return kind
    if looks_like_blob(text):
        return None
    return text


def apple_ts_to_iso(ts: float | int | None) -> str | None:
    """Convert an Apple CoreData timestamp (seconds since 2001-01-01 UTC) to ISO-8601 UTC."""
    if ts is None:
        return None
    try:
        dt = datetime.fromtimestamp(float(ts) + APPLE_EPOCH_OFFSET, tz=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


_PREVIEW_MESSAGE_CODES = tuple(
    code for code, kind in MESSAGE_TYPES.items() if kind not in {"system", "ephemeral_notice", "call", "deleted"}
)
_ACKNOWLEDGEMENT = re.compile(
    r"(?:like|reaction|protocol|(?:reaction\s*)?[👍👎❤♥👌👏🙏🙌💯✅🤝🔥😂🤣😍🥰\ufe0f\U0001f3fb-\U0001f3ff\s]+)",
    re.IGNORECASE,
)
_PREVIEW_MEDIA_CODES = {1, 2, 3, 8, 11, 15}


def _chat_preview(row: sqlite3.Row) -> tuple[str, str | None] | None:
    """Keep the sender's words and the cached description separate within one preview budget."""

    def clip(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

    def useful(value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        value = value.strip()
        if not value or looks_like_blob(value) or _ACKNOWLEDGEMENT.fullmatch(value):
            return ""
        return " ".join(value.split())

    kind = row["ZMESSAGETYPE"]
    digest = ""
    if kind in _PREVIEW_MEDIA_CODES:
        # A document's ZTEXT is normally its filename. Prefer the caption and saved description.
        digest = useful(row["digest"])
        text = useful(row["ZTITLE"])
        if not text and (kind != 8 or not digest):
            text = useful(row["ZTEXT"])
    else:
        text = useful(row["ZTEXT"]) or useful(row["ZTITLE"])
    if not text and not digest:
        return None
    text = clip(text, CHAT_PREVIEW_CHARS)
    remaining = CHAT_PREVIEW_CHARS - len(text)
    description = clip(digest, remaining) if digest and remaining > 1 else None
    return text, description


def iso_to_apple_ts(value: str, *, end_of_day_if_date_only: bool = False) -> float:
    """Parse an ISO-8601 date or datetime string into an Apple CoreData timestamp."""
    raw = value.strip()
    if not raw:
        raise ValueError("Timestamp string cannot be empty")

    # Date-only format YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day_if_date_only:
            dt = dt + timedelta(days=1) - timedelta(microseconds=1)
        return dt.timestamp() - APPLE_EPOCH_OFFSET

    normalized = raw.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp() - APPLE_EPOCH_OFFSET


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _digits_only(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\D", "", value)


def _format_phone_from_jid(jid: str | None) -> str | None:
    if not jid:
        return None
    if jid.endswith("@s.whatsapp.net"):
        user = jid.split("@", 1)[0]
        if user.isdigit():
            return f"+{user}"
    return None


@dataclass(frozen=True)
class ContactRecord:
    jid: str
    lid: str | None = None
    name: str | None = None
    business_name: str | None = None
    push_name: str | None = None
    phone_number: str | None = None

    @property
    def display_name(self) -> str:
        return (
            self.name
            or self.business_name
            or self.push_name
            or self.phone_number
            or _format_phone_from_jid(self.jid)
            or self.jid
        )


def is_text_mime(mime_type: str | None) -> bool:
    """Return True if a MIME type represents UTF-8 readable text."""
    if not mime_type:
        return False
    mt = mime_type.lower().split(";", 1)[0].strip()
    if mt.startswith("text/"):
        return True
    if mt in {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/javascript",
        "application/csv",
    }:
        return True
    return mt.endswith(("+json", "+xml"))


def resize_image_for_preview(
    data: bytes,
    mime_type: str,
    *,
    max_dimension: int = DEFAULT_INLINE_MAX_DIMENSION,
    quality: int = 82,
) -> tuple[bytes, str, bool]:
    """Downscale/compress large images for fast inline MCP ImageContent previews using macOS sips.

    Returns (output_bytes, output_mime_type, was_resized). Always falls back cleanly to
    the original bytes if sips is unavailable, the image is already small, or the output
    isn't smaller than the input.
    """
    mt = mime_type.lower().split(";", 1)[0].strip()
    if max_dimension <= 0 or mt not in RESIZABLE_IMAGE_MIME_TYPES:
        return data, mime_type, False

    sips_bin = shutil.which("sips")
    if not sips_bin:
        return data, mime_type, False

    ext_map = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
    in_ext = ext_map.get(mt, ".img")

    try:
        with tempfile.TemporaryDirectory(prefix="wa_mcp_img_") as tmpdir:
            in_path = Path(tmpdir) / f"in{in_ext}"
            out_path = Path(tmpdir) / "out.jpg"
            in_path.write_bytes(data)

            probe = subprocess.run(
                [sips_bin, "-g", "pixelWidth", "-g", "pixelHeight", str(in_path)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            w_match = re.search(r"pixelWidth:\s*(\d+)", probe.stdout)
            h_match = re.search(r"pixelHeight:\s*(\d+)", probe.stdout)
            width = int(w_match.group(1)) if w_match else 0
            height = int(h_match.group(1)) if h_match else 0
            needs_resample = max(width, height) > max_dimension
            needs_compress = len(data) > INLINE_RESIZE_MIN_BYTES

            if not needs_resample and not needs_compress:
                return data, mime_type, False

            cmd = [sips_bin]
            if needs_resample:
                cmd.extend(["--resampleHeightWidthMax", str(max_dimension)])
            cmd.extend(
                [
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    str(max(MEDIA_JPEG_QUALITY_MIN, min(quality, MEDIA_JPEG_QUALITY_MAX))),
                    str(in_path),
                    "--out",
                    str(out_path),
                ]
            )
            res = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
            if res.returncode != 0 or not out_path.is_file():
                return data, mime_type, False

            out_bytes = out_path.read_bytes()
            if out_bytes and len(out_bytes) < len(data):
                return out_bytes, "image/jpeg", True
    except Exception:
        return data, mime_type, False

    return data, mime_type, False


def _sniff_mime_type(header: bytes) -> str | None:
    """Detect common media MIME types from magic bytes."""
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(header) >= 12 and header[:4] == b"RIFF":
        if header[8:12] == b"WEBP":
            return "image/webp"
        if header[8:12] == b"WAVE":
            return "audio/wav"
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in {b"heic", b"heix", b"mif1", b"msf1"}:
            return "image/heic"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand == b"M4A ":
            return "audio/mp4"
        return "video/mp4"
    return None


def _detect_mime_type(path: Path, header: bytes) -> str:
    """Determine the MIME type for a media file using magic bytes and extension."""
    sniffed = _sniff_mime_type(header)
    # Trust exact image/PDF magic bytes over extension so multimodal clients never
    # receive mismatched Content-Type / byte headers (e.g. JPEG thumbnails with .thumb).
    if sniffed in INLINE_IMAGE_MIME_TYPES or sniffed == "application/pdf":
        return sniffed

    ext = path.suffix.lower()
    if ext in EXTENSION_MIME_TYPES:
        return EXTENSION_MIME_TYPES[ext]

    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        return guessed

    if sniffed:
        return sniffed

    return "application/octet-stream"


def _read_zip_xml_safe(zf: zipfile.ZipFile, name: str, remaining_budget: list[int]) -> ET.Element | None:
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > remaining_budget[0]:
        return None
    remaining_budget[0] -= info.file_size
    try:
        raw = zf.read(info)
        return ET.fromstring(raw)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError):
        return None


def _extract_ooxml_text(data: bytes, mime_type: str) -> str | None:
    """Best-effort plain-text extraction from .docx, .pptx, and .xlsx using stdlib only."""
    kind = OOXML_MIME_TYPES.get(mime_type)
    if not kind:
        return None
    budget = [MAX_OOXML_UNCOMPRESSED_BYTES]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if kind == "docx":
                root = _read_zip_xml_safe(zf, "word/document.xml", budget)
                if root is None:
                    return None

                def paragraph_text(node: ET.Element) -> str:
                    return "".join(t.text for t in node.iter() if t.tag.split("}")[-1] == "t" and t.text)

                paragraphs = []
                body = next((n for n in root.iter() if n.tag.split("}")[-1] == "body"), root)
                for block in body:
                    if block.tag.split("}")[-1] == "tbl":
                        for row in block:
                            if row.tag.split("}")[-1] == "tr":
                                cells = [
                                    " ".join(paragraph_text(p) for p in cell.iter() if p.tag.split("}")[-1] == "p")
                                    for cell in row
                                    if cell.tag.split("}")[-1] == "tc"
                                ]
                                paragraphs.append("\t".join(cells))
                    elif text := paragraph_text(block):
                        paragraphs.append(text)
                return "\n".join(paragraphs) or None

            if kind == "pptx":
                slide_names = sorted(
                    (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)", Path(n).stem).group(1)),  # type: ignore[union-attr]
                )
                slides: list[str] = []
                for idx, name in enumerate(slide_names, start=1):
                    root = _read_zip_xml_safe(zf, name, budget)
                    if root is None:
                        return None
                    texts = [
                        t.text.strip()
                        for t in root.iter()
                        if (t.tag.endswith("}t") or t.tag == "t") and t.text and t.text.strip()
                    ]
                    if texts:
                        slides.append(f"--- Slide {idx} ---\n" + "\n".join(texts))
                return "\n\n".join(slides) or None

            if kind == "xlsx":
                shared: list[str] = []
                ss_root = _read_zip_xml_safe(zf, "xl/sharedStrings.xml", budget)
                if ss_root is not None:
                    for si in ss_root.iter():
                        if si.tag.endswith("}si") or si.tag == "si":
                            parts = [
                                t.text for t in si.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text
                            ]
                            shared.append("".join(parts))
                sheet_names = sorted(
                    (n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)", Path(n).stem).group(1)),  # type: ignore[union-attr]
                )
                workbook = _read_zip_xml_safe(zf, "xl/workbook.xml", budget)
                rels = _read_zip_xml_safe(zf, "xl/_rels/workbook.xml.rels", budget)
                labels = {}
                if workbook is not None and rels is not None:
                    targets = {
                        rel.get("Id"): rel.get("Target", "").removeprefix("/").removeprefix("xl/") for rel in rels
                    }
                    for sheet in workbook.iter():
                        if sheet.tag.split("}")[-1] == "sheet":
                            rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
                            if rid in targets and sheet.get("name"):
                                labels["xl/" + targets[rid]] = sheet.get("name")
                sheets_out: list[str] = []
                for idx, name in enumerate(sheet_names, start=1):
                    root = _read_zip_xml_safe(zf, name, budget)
                    if root is None:
                        return None
                    rows_out: list[str] = []
                    for row_el in root.iter():
                        if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                            continue
                        cells: list[str] = []
                        for c_el in row_el:
                            if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                                continue
                            c_type = c_el.attrib.get("t", "")
                            val = ""
                            if c_type == "inlineStr":
                                val = "".join(
                                    t.text
                                    for t in c_el.iter()
                                    if (t.tag.endswith("}t") or t.tag == "t") and t.text
                                )
                            else:
                                v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                                if v_el is not None and v_el.text is not None:
                                    if c_type == "s" and v_el.text.isdigit():
                                        s_idx = int(v_el.text)
                                        val = shared[s_idx] if s_idx < len(shared) else v_el.text
                                    else:
                                        val = v_el.text
                            ref = c_el.get("r")
                            cells.append(f"{ref}={val}" if ref else val)
                        if any(cells):
                            rows_out.append("\t".join(cells))
                    if rows_out:
                        sheets_out.append(f"--- Sheet {labels.get(name,idx)} ---\n" + "\n".join(rows_out))
                return "\n\n".join(sheets_out) or None
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    return None


@dataclass(frozen=True)
class MediaAttachment:
    message_id: int
    chat_id: int
    chat_name: str
    message_type: str
    timestamp: str | None
    sender_name: str
    caption: str | None
    status: str  # "ok" | "too_large" | "not_downloaded" | "no_media"
    mime_type: str | None = None
    filename: str | None = None
    local_path: str | None = None
    size_bytes: int | None = None
    max_bytes: int = DEFAULT_MAX_MEDIA_BYTES
    is_thumbnail: bool = False
    full_media_downloaded: bool = False
    has_thumbnail: bool = False
    data: bytes | None = None
    text_content: str | None = None
    text_truncated: bool = False
    note: str | None = None
    duration_seconds: float | None = None
    chat_jid: str | None = None
    chat_type: str | None = None
    sender_jid: str | None = None

    def to_metadata_dict(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "message_id": self.message_id,
            "chat_id": self.chat_id,
            "chat_name": self.chat_name,
            "message_type": self.message_type,
            "timestamp": self.timestamp,
            "sender_name": self.sender_name,
            "status": self.status,
            "is_thumbnail": self.is_thumbnail,
            "full_media_downloaded": self.full_media_downloaded,
            "has_thumbnail": self.has_thumbnail,
        }
        if self.chat_jid:
            meta["chat_jid"] = self.chat_jid
        if self.chat_type:
            meta["chat_type"] = self.chat_type
        if self.sender_jid:
            meta["sender_jid"] = self.sender_jid
        if self.caption:
            meta["caption"] = self.caption
        if self.mime_type:
            meta["mime_type"] = self.mime_type
        if self.filename:
            meta["filename"] = self.filename
        if self.local_path:
            meta["local_path"] = self.local_path
        if self.size_bytes is not None:
            meta["size_bytes"] = self.size_bytes
        if self.status == "too_large":
            meta["max_bytes"] = self.max_bytes
        # Explicit boolean agents can branch on (alias of full_media_downloaded).
        meta["downloaded"] = bool(self.full_media_downloaded)
        if self.status in {"not_downloaded", "no_media"}:
            meta["downloaded"] = False
        if self.status == "ok":
            meta["resource_uri"] = f"whatsapp://media/{self.message_id}"
        if self.text_truncated:
            meta["text_truncated"] = True
        if self.note:
            meta["note"] = self.note
        if self.status == "not_downloaded":
            meta["remediation"] = MEDIA_NOT_DOWNLOADED_REMEDIATION
        return meta


def resolve_db_dir(db_dir: str | Path | None = None) -> Path:
    """Locate the WhatsApp Desktop shared container directory containing ChatStorage.sqlite."""
    explicit = db_dir or os.environ.get("WHATSAPP_DB_DIR")
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if path.is_file() and path.name.endswith(".sqlite"):
            return path.parent
        return path

    for candidate in DEFAULT_DB_CANDIDATES:
        expanded = candidate.expanduser()
        if (expanded / "ChatStorage.sqlite").exists():
            return expanded

    return DEFAULT_DB_CANDIDATES[0].expanduser()


def probe_chat_storage(db: Path) -> str:
    """Check access to the schema without reading any messages or changing the database."""
    try:
        if not db.is_file():
            return "missing"
        with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            conn.execute("PRAGMA query_only = ON")
            # Validate the schema without reading any chat data.
            conn.execute("SELECT 1 FROM ZWACHATSESSION LIMIT 0")
    except (PermissionError, sqlite3.OperationalError) as exc:
        if isinstance(exc, PermissionError) or getattr(exc, "sqlite_errorcode", None) in (
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_PERM,
            sqlite3.SQLITE_READONLY,
        ):
            return "denied"
        return "database_error"
    except (OSError, sqlite3.DatabaseError):
        return "database_error"
    return "ok"


class WhatsAppDBError(RuntimeError):
    """Raised when the WhatsApp SQLite database cannot be opened or queried."""


class WhatsAppRepository:
    """Strictly read-only repository over macOS WhatsApp SQLite databases."""

    def __init__(
        self,
        db_dir: str | Path | None = None,
        *,
        cache_ttl_seconds: float = 30.0,
        search_index: Any | None = None,
        digests: Any | None = None,
    ) -> None:
        self.db_dir = resolve_db_dir(db_dir)
        self.chat_db_path = self.db_dir / "ChatStorage.sqlite"
        self.contacts_db_path = self.db_dir / "ContactsV2.sqlite"
        self.lid_db_path = self.db_dir / "LID.sqlite"
        self.media_base_dir = self.db_dir / "Message"
        bundle = next((p.name for p in DEFAULT_DB_CANDIDATES if p.name == self.db_dir.name), DEFAULT_DB_CANDIDATES[0].name)
        self._preferences_path = self.db_dir / "Library" / "Preferences" / f"{bundle}.plist"
        self._own_jid: str | None = None
        self._cache_ttl = cache_ttl_seconds
        self._contact_cache_loaded_at: float = 0.0
        self._contact_cache_sig: tuple[tuple[str, float], ...] = ()
        self._contacts_by_jid: dict[str, ContactRecord] = {}
        self._lid_to_phone_jid: dict[str, str] = {}
        self._phone_jid_to_lid: dict[str, str] = {}
        self._media_item_cols: set[str] | None = None
        self.search_index = search_index
        self.digests = digests or getattr(search_index, "digests", None)

    def _media_item_columns(self, conn: sqlite3.Connection) -> set[str]:
        if self._media_item_cols is None:
            try:
                self._media_item_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(ZWAMEDIAITEM)").fetchall()
                }
            except sqlite3.DatabaseError:
                self._media_item_cols = set()
        return self._media_item_cols

    def _resolve_media_path(self, relative_path: str | None) -> Path | None:
        """Resolve a ZWAMEDIAITEM relative path strictly within self.media_base_dir."""
        if not relative_path:
            return None
        rel = relative_path.strip()
        if not rel:
            return None
        rel_path = Path(rel)
        if rel_path.is_absolute():
            return None
        base = self.media_base_dir.resolve()
        try:
            candidate = (base / rel_path).resolve()
        except OSError:
            return None
        if not candidate.is_relative_to(base):
            return None
        return candidate

    def _find_thumbnail_path(self, row: sqlite3.Row) -> Path | None:
        for col in ("MI_THUMBNAILLOCALPATH", "MI_XMPPTHUMBPATH"):
            try:
                raw = row[col]
            except (IndexError, KeyError):
                continue
            resolved = self._resolve_media_path(raw)
            if resolved is not None and resolved.is_file():
                return resolved
        return None

    @contextmanager
    def _connect(self, path: Path) -> Iterator[sqlite3.Connection]:
        if not path.exists():
            raise WhatsAppDBError(
                f"WhatsApp database not found at '{path}'. "
                "Ensure WhatsApp Desktop for macOS is installed and synced, or set WHATSAPP_DB_DIR."
            )
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
        except (PermissionError, sqlite3.OperationalError) as exc:
            raise WhatsAppDBError(
                f"Unable to open '{path}' in read-only mode: {exc}. "
                "For the macOS background service, run ./install.sh --permissions and "
                "./install.sh --check-access on the host Mac."
            ) from exc
        try:
            yield conn
        finally:
            conn.close()

    def _files_signature(self) -> tuple[tuple[str, float], ...]:
        sig: list[tuple[str, float]] = []
        for base in (self.chat_db_path, self.contacts_db_path, self.lid_db_path, self._preferences_path):
            for suffix in ("", "-wal") if base.suffix == ".sqlite" else ("",):
                p = Path(f"{base}{suffix}")
                try:
                    sig.append((str(p), p.stat().st_mtime))
                except OSError:
                    continue
        return tuple(sig)

    def _read_own_jid(self) -> str | None:
        # Never guess based on display name or activity. Database exports can lack preferences.
        try:
            with self._preferences_path.open("rb") as file:
                prefs = plistlib.load(file)
        except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
            return None
        jid = prefs.get("OwnJabberID") if isinstance(prefs, dict) else None
        if isinstance(jid, str) and jid:
            return self._lid_to_phone_jid.get(jid, jid)
        return None

    def _ensure_contact_cache(self) -> None:
        now = time.monotonic()
        if self._contacts_by_jid and (now - self._contact_cache_loaded_at) < self._cache_ttl:
            return
        sig = self._files_signature()
        if self._contacts_by_jid and sig == self._contact_cache_sig:
            self._contact_cache_loaded_at = now
            return

        by_jid: dict[str, dict[str, Any]] = {}
        lid_to_phone: dict[str, str] = {}
        phone_to_lid: dict[str, str] = {}

        def _merge(jid: str | None, **fields: str | None) -> None:
            if not jid:
                return
            entry = by_jid.setdefault(
                jid,
                {
                    "jid": jid,
                    "lid": jid if jid.endswith("@lid") else None,
                    "name": None,
                    "business_name": None,
                    "push_name": None,
                    "phone_number": _format_phone_from_jid(jid),
                },
            )
            for key, val in fields.items():
                if val and not entry.get(key):
                    entry[key] = val

        # 1. ContactsV2.sqlite (highest trust: user's address book)
        if self.contacts_db_path.exists():
            try:
                with self._connect(self.contacts_db_path) as conn:
                    rows = conn.execute(
                        """
                        SELECT ZWHATSAPPID, ZLID, ZFULLNAME, ZGIVENNAME, ZLASTNAME,
                               ZBUSINESSNAME, ZPHONENUMBER, ZLOCALIZEDPHONENUMBER
                        FROM ZWAADDRESSBOOKCONTACT
                        """
                    ).fetchall()
                    for row in rows:
                        wa_id = (row["ZWHATSAPPID"] or "").strip() or None
                        lid = (row["ZLID"] or "").strip() or None
                        full_name = (row["ZFULLNAME"] or "").strip() or None
                        if not full_name:
                            parts = [p.strip() for p in (row["ZGIVENNAME"] or "", row["ZLASTNAME"] or "") if p.strip()]
                            full_name = " ".join(parts) or None
                        biz_name = (row["ZBUSINESSNAME"] or "").strip() or None
                        phone = (row["ZLOCALIZEDPHONENUMBER"] or row["ZPHONENUMBER"] or "").strip() or None
                        if not phone and wa_id:
                            phone = _format_phone_from_jid(wa_id)

                        if wa_id and lid:
                            lid_to_phone[lid] = wa_id
                            phone_to_lid[wa_id] = lid

                        for key_jid in (wa_id, lid):
                            if key_jid:
                                _merge(
                                    key_jid,
                                    lid=lid,
                                    name=full_name,
                                    business_name=biz_name,
                                    phone_number=phone,
                                )
            except (WhatsAppDBError, sqlite3.DatabaseError):
                pass

        # 2. LID.sqlite (maps @lid -> phone number / display name)
        if self.lid_db_path.exists():
            try:
                with self._connect(self.lid_db_path) as conn:
                    tables = {
                        r[0]
                        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "ZWAZACCOUNT" in tables:
                        for row in conn.execute(
                            "SELECT ZIDENTIFIER, ZPHONENUMBER, ZDISPLAYNAME, ZUSERNAME FROM ZWAZACCOUNT"
                        ).fetchall():
                            lid = (row["ZIDENTIFIER"] or "").strip() or None
                            digits = _digits_only(row["ZPHONENUMBER"])
                            phone = f"+{digits}" if digits else None
                            phone_jid = f"{digits}@s.whatsapp.net" if digits else None
                            display = (row["ZDISPLAYNAME"] or row["ZUSERNAME"] or "").strip() or None

                            if lid and phone_jid:
                                lid_to_phone.setdefault(lid, phone_jid)
                                phone_to_lid.setdefault(phone_jid, lid)

                            if lid:
                                _merge(lid, lid=lid, push_name=display, phone_number=phone)
                            if phone_jid:
                                _merge(phone_jid, lid=lid, push_name=display, phone_number=phone)

                    if "ZWAPHONENUMBERLIDPAIR" in tables:
                        for row in conn.execute("SELECT ZLID, ZPHONENUMBER FROM ZWAPHONENUMBERLIDPAIR").fetchall():
                            raw_lid = (row["ZLID"] or "").strip()
                            digits = _digits_only(row["ZPHONENUMBER"])
                            if raw_lid and digits:
                                lid = raw_lid if "@" in raw_lid else f"{raw_lid}@lid"
                                phone_jid = f"{digits}@s.whatsapp.net"
                                lid_to_phone.setdefault(lid, phone_jid)
                                phone_to_lid.setdefault(phone_jid, lid)
                                _merge(lid, lid=lid, phone_number=f"+{digits}")
                                _merge(phone_jid, lid=lid, phone_number=f"+{digits}")
            except (WhatsAppDBError, sqlite3.DatabaseError):
                pass

        # 3. ChatStorage.sqlite: ZWAPROFILEPUSHNAME & direct chat ZPARTNERNAME
        with self._connect(self.chat_db_path) as conn:
            try:
                for row in conn.execute(
                    "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZJID IS NOT NULL"
                ).fetchall():
                    jid = (row["ZJID"] or "").strip()
                    push = (row["ZPUSHNAME"] or "").strip() or None
                    if jid and push:
                        _merge(jid, push_name=push)
            except sqlite3.DatabaseError:
                pass

            for row in conn.execute(
                """
                SELECT ZCONTACTJID, ZPARTNERNAME
                FROM ZWACHATSESSION
                WHERE ZSESSIONTYPE = 0 AND ZCONTACTJID IS NOT NULL
                """
            ).fetchall():
                jid = (row["ZCONTACTJID"] or "").strip()
                partner = (row["ZPARTNERNAME"] or "").strip() or None
                if jid and partner:
                    # Only use ZPARTNERNAME as name if it's not merely a raw phone number
                    if _digits_only(partner) == _digits_only(jid.split("@", 1)[0]) and _digits_only(partner):
                        _merge(jid, phone_number=partner)
                    else:
                        _merge(jid, push_name=partner)

        # 4. Cross-propagate linked @lid <-> @s.whatsapp.net records
        for lid, phone_jid in lid_to_phone.items():
            lid_entry = by_jid.get(lid)
            phone_entry = by_jid.get(phone_jid)
            if lid_entry and phone_entry:
                for field in ("name", "business_name", "push_name", "phone_number"):
                    if not lid_entry.get(field) and phone_entry.get(field):
                        lid_entry[field] = phone_entry[field]
                    elif not phone_entry.get(field) and lid_entry.get(field):
                        phone_entry[field] = lid_entry[field]
                lid_entry["lid"] = lid
                phone_entry["lid"] = lid
            elif lid_entry and not phone_entry:
                by_jid[phone_jid] = {**lid_entry, "jid": phone_jid, "lid": lid}
            elif phone_entry and not lid_entry:
                by_jid[lid] = {**phone_entry, "jid": lid, "lid": lid}

        self._contacts_by_jid = {
            jid: ContactRecord(
                jid=entry["jid"],
                lid=entry["lid"],
                name=entry["name"],
                business_name=entry["business_name"],
                push_name=entry["push_name"],
                phone_number=entry["phone_number"],
            )
            for jid, entry in by_jid.items()
        }
        self._lid_to_phone_jid = lid_to_phone
        self._phone_jid_to_lid = phone_to_lid
        self._own_jid = self._read_own_jid()
        self._contact_cache_sig = sig
        self._contact_cache_loaded_at = now

    def resolve_jid_name(self, jid: str | None, fallback: str | None = None) -> str:
        if not jid:
            return fallback or "Unknown"
        self._ensure_contact_cache()
        rec = self._contacts_by_jid.get(jid)
        if rec:
            return rec.display_name
        return fallback or _format_phone_from_jid(jid) or jid

    def resolve_phone(self, jid: str | None) -> str | None:
        if not jid:
            return None
        self._ensure_contact_cache()
        rec = self._contacts_by_jid.get(jid)
        if rec and rec.phone_number:
            return rec.phone_number
        return _format_phone_from_jid(jid)

    def _find_matching_jids(self, sender_query: str) -> set[str]:
        """Find all JIDs (both @s.whatsapp.net and @lid) matching a name, phone number, or JID fragment."""
        self._ensure_contact_cache()
        q = sender_query.strip().lower()
        q_digits = _digits_only(q)
        matches: set[str] = set()

        for jid, rec in self._contacts_by_jid.items():
            haystacks = [
                jid.lower(),
                (rec.lid or "").lower(),
                (rec.name or "").lower(),
                (rec.business_name or "").lower(),
                (rec.push_name or "").lower(),
                (rec.phone_number or "").lower(),
            ]
            if any(q in h for h in haystacks if h):
                matches.add(jid)
                if rec.lid:
                    matches.add(rec.lid)
                if jid in self._lid_to_phone_jid:
                    matches.add(self._lid_to_phone_jid[jid])
                if jid in self._phone_jid_to_lid:
                    matches.add(self._phone_jid_to_lid[jid])
            elif len(q_digits) >= 4:
                rec_digits = _digits_only(rec.phone_number) or _digits_only(jid.split("@", 1)[0])
                if rec_digits and q_digits in rec_digits:
                    matches.add(jid)
                    if rec.lid:
                        matches.add(rec.lid)
                    if jid in self._lid_to_phone_jid:
                        matches.add(self._lid_to_phone_jid[jid])
                    if jid in self._phone_jid_to_lid:
                        matches.add(self._phone_jid_to_lid[jid])
        return matches

    def _resolve_chat_row(
        self, conn: sqlite3.Connection, *, chat_id: int | None = None, jid: str | None = None
    ) -> sqlite3.Row:
        if chat_id is None and not jid:
            raise ValueError("Either chat_id or jid must be provided.")
        if chat_id is not None:
            row = conn.execute(
                "SELECT * FROM ZWACHATSESSION WHERE Z_PK = ?", (chat_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Chat with chat_id={chat_id} not found.")
            return row

        assert jid is not None
        row = conn.execute(
            "SELECT * FROM ZWACHATSESSION WHERE ZCONTACTJID = ?", (jid,)
        ).fetchone()
        if row is None:
            # Try linked JID (@lid <-> @s.whatsapp.net)
            self._ensure_contact_cache()
            alt = self._lid_to_phone_jid.get(jid) or self._phone_jid_to_lid.get(jid)
            if alt:
                row = conn.execute(
                    "SELECT * FROM ZWACHATSESSION WHERE ZCONTACTJID = ?", (alt,)
                ).fetchone()
        if row is None:
            raise ValueError(f"Chat with jid='{jid}' not found.")
        return row

    def _add_contact_alias(self, chat: dict[str, Any]) -> None:
        """Preserve the stored address and add its counterpart when known."""
        jid = chat.get("chat_jid") or chat.get("jid")
        if jid in self._phone_jid_to_lid:
            chat["contact_lid"] = self._phone_jid_to_lid[jid]
        elif jid in self._lid_to_phone_jid:
            chat["contact_jid"] = self._lid_to_phone_jid[jid]

    def _format_chat(self, row: sqlite3.Row) -> dict[str, Any]:
        jid = row["ZCONTACTJID"] or ""
        session_type = row["ZSESSIONTYPE"]
        chat_type = SESSION_TYPES.get(session_type, f"unknown({session_type})")
        partner_name = (row["ZPARTNERNAME"] or "").strip() or None

        if session_type == 0:
            name = self.resolve_jid_name(jid, fallback=partner_name)
            phone = self.resolve_phone(jid)
        else:
            name = partner_name or jid
            phone = None

        result: dict[str, Any] = {
            "chat_id": row["Z_PK"],
            "jid": jid,
            "name": name,
            "chat_type": chat_type,
            "last_message_date": apple_ts_to_iso(row["ZLASTMESSAGEDATE"]),
            "last_message_preview": sanitize_whatsapp_text(row["ZLASTMESSAGETEXT"]),
            "message_count": row["ZMESSAGECOUNTER"] or 0,
            "unread_count": row["ZUNREADCOUNT"] or 0,
            "archived": bool(row["ZARCHIVED"]),
        }
        if phone:
            result["phone_number"] = phone
        if session_type == 0:
            self._add_contact_alias(result)
        return result

    def _format_message(self, row: sqlite3.Row, *, include_chat: bool = False) -> dict[str, Any]:
        msg_type_code = row["ZMESSAGETYPE"]
        msg_type = MESSAGE_TYPES.get(msg_type_code, f"type_{msg_type_code}")
        from_me = bool(row["ZISFROMME"])
        session_type = row["CHAT_SESSION_TYPE"]

        if from_me:
            sender_jid = None
            sender_name = "Me"
        else:
            if session_type in (1, 4):  # Group / Community
                sender_jid = row["GM_MEMBERJID"] or row["ZFROMJID"]
                gm_fallback = row["GM_CONTACTNAME"] or row["GM_FIRSTNAME"]
                sender_name = self.resolve_jid_name(sender_jid, fallback=gm_fallback)
            else:
                sender_jid = row["ZFROMJID"] or row["CHAT_JID"]
                sender_name = self.resolve_jid_name(sender_jid, fallback=row["CHAT_PARTNERNAME"])

        text = row["ZTEXT"]
        media_title = row["MI_TITLE"]
        # Captions for images/videos/GIFs/links live in ZWAMEDIAITEM.ZTITLE.
        # For documents, ZTEXT is usually the filename and ZTITLE is the optional caption —
        # do not overwrite the filename with the caption.
        if (
            not text
            and media_title
            and msg_type_code in (1, 2, 7, 11)
            and not looks_like_blob(media_title)
        ):
            text = media_title

        # Protocol stubs → vocabulary words; hashes / short base64 placeholders → drop.
        classified = classify_protocol_blob(text if isinstance(text, str) else None)
        if classified is not None:
            kind, emoji = classified
            text = f"{kind} {emoji}" if kind == "reaction" and emoji else kind
            if msg_type.startswith("type_") or msg_type in {"text", "link", "system"}:
                msg_type = kind
        elif looks_like_blob(text if isinstance(text, str) else None):
            text = None

        if looks_like_blob(sender_name):
            sender_name = (
                self.resolve_jid_name(sender_jid, fallback="Unknown")
                if sender_jid
                else "Unknown"
            )

        clean_media_title = (
            None
            if media_title is None or looks_like_blob(str(media_title))
            else str(media_title).strip() or None
        )

        item: dict[str, Any] = {
            "message_id": row["Z_PK"],
            "timestamp": apple_ts_to_iso(row["ZMESSAGEDATE"]),
            "from_me": from_me,
            "sender_name": sender_name,
            "message_type": msg_type,
            "text": text,
        }
        if sender_jid:
            item["sender_jid"] = sender_jid
        if row["ZSTARRED"]:
            item["starred"] = True
        if row["ZPARENTMESSAGE"]:
            item["parent_message_id"] = row["ZPARENTMESSAGE"]

        if include_chat:
            chat_jid = row["CHAT_JID"] or ""
            chat_name = (
                self.resolve_jid_name(chat_jid, fallback=row["CHAT_PARTNERNAME"])
                if session_type == 0
                else (row["CHAT_PARTNERNAME"] or chat_jid)
            )
            item["chat_id"] = row["ZCHATSESSION"]
            item["chat_name"] = chat_name
            item["chat_jid"] = chat_jid
            item["chat_type"] = SESSION_TYPES.get(session_type, f"unknown({session_type})")

        # Attach compact media metadata only when relevant
        media: dict[str, Any] = {}
        local_path = (row["MI_LOCALPATH"] or "").strip()
        downloaded = False
        if local_path:
            full_media_path = self._resolve_media_path(local_path)
            if full_media_path is not None:
                media["local_path"] = str(full_media_path)
                downloaded = full_media_path.is_file()
            media["downloaded"] = downloaded
        elif msg_type_code in ATTACHMENT_MESSAGE_TYPE_CODES or row["MI_FILESIZE"]:
            # Message references an attachment that Desktop never stored locally.
            media["downloaded"] = False
        if self._find_thumbnail_path(row) is not None:
            media["has_thumbnail"] = True
        if clean_media_title and clean_media_title != text:
            media["title"] = clean_media_title
        if row["MI_FILESIZE"]:
            media["file_size_bytes"] = row["MI_FILESIZE"]
        if row["MI_DURATION"] and msg_type_code in (2, 3, 11):
            media["duration_seconds"] = row["MI_DURATION"]
        if msg_type_code in (5, 30) and (row["MI_LAT"] or row["MI_LON"]):
            media["latitude"] = row["MI_LAT"]
            media["longitude"] = row["MI_LON"]
        if msg_type_code == 4 and (row["MI_VCARDNAME"] or row["MI_VCARDSTRING"]):
            media["vcard_name"] = row["MI_VCARDNAME"]
            if row["MI_VCARDSTRING"]:
                media["vcard"] = row["MI_VCARDSTRING"][:MEDIA_VCARD_PREVIEW_CHARS]
        if row["MI_URL"] and msg_type_code in (7,):
            media["url"] = row["MI_URL"]
        if media.get("downloaded") is False and msg_type_code in ATTACHMENT_MESSAGE_TYPE_CODES:
            media["remediation"] = MEDIA_NOT_DOWNLOADED_REMEDIATION
        if media:
            item["media"] = media

        return item

    def _list_name(self, jid: str | None, fallback: str | None) -> str:
        """Keep opaque IDs out of the directory even for unresolved or former contacts."""
        for name in (self.resolve_jid_name(jid), fallback):
            name = (name or "").strip()
            if not name or name == "Unknown" or name == jid or name.endswith(("@lid", "@s.whatsapp.net", "@g.us")):
                continue
            if not looks_like_blob(name) and not re.fullmatch(r"[+\d ()-]{7,}", name):
                return name
        return "Unknown"

    def _list_members(
        self, conn: sqlite3.Connection, group_ids: list[int]
    ) -> dict[int, tuple[list[str], list[str | None], int]]:
        """Read active members in get_chat_info order, resolving names only for the first ten."""
        if not group_ids:
            return {}
        rows = conn.execute(
            """
            SELECT Z_PK, ZCHATSESSION, ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME
            FROM ZWAGROUPMEMBER
            WHERE ZISACTIVE=1 AND ZCHATSESSION IN (SELECT value FROM json_each(?))
            ORDER BY ZCHATSESSION, ZISADMIN DESC, Z_PK
            """,
            (json.dumps(group_ids),),
        )
        names: dict[int, list[str]] = {}
        jids: dict[int, list[str | None]] = {}
        seen: dict[int, set[str | int]] = {}
        for row in rows:
            cid, jid = row["ZCHATSESSION"], row["ZMEMBERJID"]
            # Keep active members with only a local name while merging phone/LID aliases.
            key = self._lid_to_phone_jid.get(jid, jid) or row["Z_PK"]
            members = seen.setdefault(cid, set())
            if key == self._own_jid or key in members:
                continue
            members.add(key)
            if len(members) <= CHAT_MEMBER_LIMIT:
                name = self._list_name(jid, row["ZCONTACTNAME"] or row["ZFIRSTNAME"])
                names.setdefault(cid, []).append(name)
                jids.setdefault(cid, []).append(jid or None)
        return {cid: (items, jids[cid], len(seen[cid]) - len(items)) for cid, items in names.items()}

    def add_chat_headers(self, chats: list[dict[str, Any]]) -> None:
        """Enrich the first row per chat with one batched roster read, including ranked search hits."""
        headers: dict[int, dict[str, Any]] = {}
        for chat in chats:
            headers.setdefault(chat["chat_id"], chat)
        groups = []
        for cid, chat in headers.items():
            if chat.get("chat_type") in ("group", "community"):
                groups.append(cid)
            elif chat.get("chat_type") == "direct":
                self._add_contact_alias(chat)
        if groups:
            with self._connect(self.chat_db_path) as conn:
                rosters = self._list_members(conn, groups)
            for cid, (names, jids, more) in rosters.items():
                headers[cid]["other_members"] = [
                    {"name": name, "jid": jid} for name, jid in zip(names, jids, strict=True)
                ]
                if more:
                    headers[cid]["more_members"] = more

    def _list_previews(
        self, conn: sqlite3.Connection, chats: dict[int, str], now: float
    ) -> dict[int, list[list[Any]]]:
        """Read small batches for the requested page. Go deeper only for chats still missing context."""
        messages: dict[int, list[list[Any]]] = {cid: [] for cid in chats}
        if not chats:
            return messages
        digest_field, digest_join = "NULL", ""
        if self.digests:
            self.digests.attach(conn)
            digest_field, digest_join = "dc.short", self.digests.join

        # Select just the latest IDs per chat before joining captions, people and stored digests.
        # Exclude calls, tombstones and notices. Check the text for encoded events in Python.
        sql = f"""
            SELECT m.Z_PK AS message_id, m.ZCHATSESSION, m.ZMESSAGEDATE, m.ZISFROMME, m.ZMESSAGETYPE, m.ZTEXT, m.ZFROMJID,
                   gm.ZMEMBERJID, gm.ZCONTACTNAME, gm.ZFIRSTNAME, mi.ZTITLE, {digest_field} AS digest
            FROM json_each(?) ids JOIN ZWAMESSAGE m ON m.Z_PK IN (
                SELECT w.Z_PK FROM ZWAMESSAGE w
                WHERE w.ZCHATSESSION=ids.value
                  AND w.ZMESSAGETYPE IN {_PREVIEW_MESSAGE_CODES}
                ORDER BY w.ZMESSAGEDATE DESC, w.ZSORT DESC, w.Z_PK DESC LIMIT ? OFFSET ?
            )
            LEFT JOIN ZWAGROUPMEMBER gm ON gm.Z_PK=m.ZGROUPMEMBER
            LEFT JOIN ZWAMEDIAITEM mi ON mi.Z_PK=m.ZMEDIAITEM
            {digest_join}
            ORDER BY m.ZCHATSESSION, m.ZMESSAGEDATE DESC, m.ZSORT DESC, m.Z_PK DESC
        """
        cutoff = now - CHAT_PREVIOUS_MINUTES * 60
        pending = list(chats)
        offset, batch = 0, 8
        while pending:
            scanned = dict.fromkeys(pending, 0)
            for row in conn.execute(sql, (json.dumps(pending), batch, offset)):
                cid = row["ZCHATSESSION"]
                if cid not in scanned:
                    continue
                scanned[cid] += 1
                items = messages[cid]
                when = row["ZMESSAGEDATE"]
                if items and (when is None or when < cutoff):
                    del scanned[cid]
                    continue
                if items and when > now:
                    continue
                preview = _chat_preview(row)
                if preview is None:
                    continue
                text, description = preview
                if row["ZISFROMME"]:
                    sender = "Me"
                elif chats[cid]:
                    sender = chats[cid]
                else:
                    sender = self._list_name(
                        row["ZMEMBERJID"] or row["ZFROMJID"], row["ZCONTACTNAME"] or row["ZFIRSTNAME"]
                    )
                sender_jid = None if row["ZISFROMME"] else row["ZMEMBERJID"] or row["ZFROMJID"]
                items.append([
                    apple_ts_to_iso(when), sender, text, row["message_id"], sender_jid,
                    MESSAGE_TYPES[row["ZMESSAGETYPE"]], description,
                ])
                if len(items) == CHAT_PREVIOUS_LIMIT + 1:
                    del scanned[cid]
            pending = [cid for cid, count in scanned.items() if count == batch]
            offset += batch
            batch = min(batch * 2, 256)
        for items in messages.values():
            items.reverse()
        return messages

    def list_chats(
        self,
        *,
        query: str | None = None,
        chat_type: str = "all",
        include_archived: bool = True,
        include_hidden: bool = False,
        only_unread: bool = False,
        include_preview: bool = True,
        limit: int = CHATS_DEFAULT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One compact page ordered by WhatsApp activity, with independently dated message previews."""
        now = time.time() - APPLE_EPOCH_OFFSET
        self._ensure_contact_cache()
        limit = max(CHATS_MIN, min(limit, CHATS_MAX))
        offset = max(0, offset)

        where: list[str] = ["ZREMOVED = 0"]
        params: list[Any] = []

        if not include_hidden:
            where.append("ZHIDDEN = 0")
        if not include_archived:
            where.append("ZARCHIVED = 0")
        if only_unread:
            where.append("ZUNREADCOUNT > 0")

        ct = chat_type.strip().lower()
        if ct == "all":
            # Exclude WhatsApp Status updates (session type 3) by default
            where.append("ZSESSIONTYPE != 3")
        elif ct in CHAT_TYPE_TO_SESSION_TYPES:
            codes = CHAT_TYPE_TO_SESSION_TYPES[ct]
            placeholders = ",".join("?" for _ in codes)
            where.append(f"ZSESSIONTYPE IN ({placeholders})")
            params.extend(codes)
        else:
            raise ValueError(
                f"Invalid chat_type '{chat_type}'. Choose from: all, direct, group, community, channel, broadcast, status."
            )

        if query and query.strip():
            q_clean = query.strip()
            like = f"%{_escape_like(q_clean)}%"
            matched_jids = self._find_matching_jids(q_clean)
            if matched_jids:
                jid_placeholders = ",".join("?" for _ in matched_jids)
                where.append(
                    f"(ZPARTNERNAME LIKE ? ESCAPE '\\' OR ZCONTACTJID LIKE ? ESCAPE '\\' "
                    f"OR ZCONTACTJID IN ({jid_placeholders}))"
                )
                params.extend([like, like, *sorted(matched_jids)])
            else:
                where.append("(ZPARTNERNAME LIKE ? ESCAPE '\\' OR ZCONTACTJID LIKE ? ESCAPE '\\')")
                params.extend([like, like])

        where_sql = " AND ".join(where)
        with self._connect(self.chat_db_path) as conn:
            conn.execute("BEGIN")  # Keep counts and preview batches on the same read snapshot.
            total = conn.execute(
                f"SELECT COUNT(*) FROM ZWACHATSESSION WHERE {where_sql}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZLASTMESSAGEDATE,
                       ZUNREADCOUNT, ZARCHIVED
                FROM ZWACHATSESSION
                WHERE {where_sql}
                ORDER BY COALESCE(ZLASTMESSAGEDATE, 0) DESC, Z_PK DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            groups = [row["Z_PK"] for row in rows if row["ZSESSIONTYPE"] in (1, 4)]
            members = self._list_members(conn, groups)
            names = {
                row["Z_PK"]: self._list_name(row["ZCONTACTJID"], row["ZPARTNERNAME"])
                if row["ZSESSIONTYPE"] == 0 else (row["ZPARTNERNAME"] or "Unnamed chat")
                for row in rows
            }
            if include_preview:
                # A direct chat's incoming sender is the other person. Groups need per-message names.
                direct = {r["Z_PK"]: names[r["Z_PK"]] if r["ZSESSIONTYPE"] == 0 else "" for r in rows}
                messages = self._list_previews(conn, direct, now)

        columns = ["chat_id", "name", "chat_type", "last_activity", "unread_count", "members", "more_members",
                   "member_jids", "chat_jid", "contact_lid", "contact_jid"]
        table = []
        for row in rows:
            cid, kind = row["Z_PK"], row["ZSESSIONTYPE"]
            people, jids, more = members.get(cid, ([], [], 0))
            jid = row["ZCONTACTJID"]
            values = [
                cid, names[cid], SESSION_TYPES.get(kind, f"unknown({kind})"),
                apple_ts_to_iso(row["ZLASTMESSAGEDATE"]), row["ZUNREADCOUNT"] or 0, people, more,
                jids, jid, self._phone_jid_to_lid.get(jid), self._lid_to_phone_jid.get(jid),
            ]
            if include_preview:
                values.append(messages[cid])
            table.append(values)
        end = offset + len(rows)
        result: dict[str, Any] = {"total": total, "next_offset": end if end < total else None, "columns": columns}
        if include_preview:
            columns.append("messages")
            result["message_columns"] = [
                "timestamp", "sender", "text", "message_id", "sender_jid", "message_type", "attachment_description",
            ]
        archived = [r["Z_PK"] for r in rows if r["ZARCHIVED"]]
        if archived:
            result["archived_ids"] = archived
        result["rows"] = table
        return result

    def get_chat_info(self, *, chat_id: int | None = None, jid: str | None = None) -> dict[str, Any]:
        """Return detailed metadata and (for groups) participant list for a chat."""
        self._ensure_contact_cache()
        with self._connect(self.chat_db_path) as conn:
            chat_row = self._resolve_chat_row(conn, chat_id=chat_id, jid=jid)
            info = self._format_chat(chat_row)
            pk = chat_row["Z_PK"]

            agg = conn.execute(
                """
                SELECT COUNT(*) AS actual_count,
                       MIN(ZMESSAGEDATE) AS first_date,
                       MAX(ZMESSAGEDATE) AS last_date,
                       SUM(CASE WHEN ZSTARRED = 1 THEN 1 ELSE 0 END) AS starred_count,
                       SUM(CASE WHEN ZISFROMME = 1 THEN 1 ELSE 0 END) AS sent_by_me_count
                FROM ZWAMESSAGE
                WHERE ZCHATSESSION = ?
                """,
                (pk,),
            ).fetchone()
            info["stored_message_count"] = agg["actual_count"] or 0
            info["sent_by_me_count"] = agg["sent_by_me_count"] or 0
            info["starred_count"] = agg["starred_count"] or 0
            info["first_message_date"] = apple_ts_to_iso(agg["first_date"])
            if agg["last_date"] is not None:
                info["last_message_date"] = apple_ts_to_iso(agg["last_date"])

            if chat_row["ZGROUPINFO"]:
                gi = conn.execute(
                    "SELECT ZCREATIONDATE, ZCREATORJID, ZOWNERJID FROM ZWAGROUPINFO WHERE Z_PK = ?",
                    (chat_row["ZGROUPINFO"],),
                ).fetchone()
                if gi:
                    info["group_created_at"] = apple_ts_to_iso(gi["ZCREATIONDATE"])
                    if gi["ZCREATORJID"]:
                        info["group_creator"] = self.resolve_jid_name(gi["ZCREATORJID"])
                        info["group_creator_jid"] = gi["ZCREATORJID"]

            if chat_row["ZSESSIONTYPE"] in (1, 4):
                members = conn.execute(
                    """
                    SELECT ZMEMBERJID, ZISADMIN, ZISACTIVE, ZCONTACTNAME, ZFIRSTNAME
                    FROM ZWAGROUPMEMBER
                    WHERE ZCHATSESSION = ?
                    ORDER BY ZISACTIVE DESC, ZISADMIN DESC, Z_PK ASC
                    """,
                    (pk,),
                ).fetchall()
                participants: list[dict[str, Any]] = []
                seen: set[str] = set()
                own_active = False
                for m in members:
                    m_jid = m["ZMEMBERJID"] or ""
                    key = self._lid_to_phone_jid.get(m_jid, m_jid)
                    if key and key in seen:
                        continue
                    seen.add(key)
                    if key == self._own_jid:
                        own_active = bool(m["ZISACTIVE"])
                        continue
                    p: dict[str, Any] = {
                        "jid": m_jid,
                        "name": self.resolve_jid_name(m_jid, fallback=m["ZCONTACTNAME"] or m["ZFIRSTNAME"]),
                        "is_admin": bool(m["ZISADMIN"]),
                        "is_active": bool(m["ZISACTIVE"]),
                    }
                    phone = self.resolve_phone(m_jid)
                    if phone:
                        p["phone_number"] = phone
                    participants.append(p)
                count = sum(p["is_active"] for p in participants)
                info["participant_count"] = count + own_active
                if self._own_jid:
                    info["other_active_members"] = count
                info["participants"] = participants

        return info

    def _base_message_select(self, conn: sqlite3.Connection) -> str:
        media_cols = self._media_item_columns(conn)
        thumb_local = (
            "mi.ZTHUMBNAILLOCALPATH AS MI_THUMBNAILLOCALPATH"
            if "ZTHUMBNAILLOCALPATH" in media_cols
            else "NULL AS MI_THUMBNAILLOCALPATH"
        )
        xmpp_thumb = (
            "mi.ZXMPPTHUMBPATH AS MI_XMPPTHUMBPATH"
            if "ZXMPPTHUMBPATH" in media_cols
            else "NULL AS MI_XMPPTHUMBPATH"
        )
        return f"""
            SELECT m.Z_PK, m.ZCHATSESSION, m.ZMESSAGEDATE, m.ZISFROMME, m.ZMESSAGETYPE,
                   m.ZTEXT, m.ZFROMJID, m.ZSTARRED, m.ZPARENTMESSAGE, m.ZSORT,
                   cs.ZCONTACTJID AS CHAT_JID, cs.ZPARTNERNAME AS CHAT_PARTNERNAME,
                   cs.ZSESSIONTYPE AS CHAT_SESSION_TYPE,
                   gm.ZMEMBERJID AS GM_MEMBERJID, gm.ZCONTACTNAME AS GM_CONTACTNAME,
                   gm.ZFIRSTNAME AS GM_FIRSTNAME,
                   mi.ZMEDIALOCALPATH AS MI_LOCALPATH, mi.ZTITLE AS MI_TITLE,
                   mi.ZFILESIZE AS MI_FILESIZE, mi.ZMOVIEDURATION AS MI_DURATION,
                   mi.ZLATITUDE AS MI_LAT, mi.ZLONGITUDE AS MI_LON,
                   mi.ZVCARDNAME AS MI_VCARDNAME, mi.ZVCARDSTRING AS MI_VCARDSTRING,
                   mi.ZMEDIAURL AS MI_URL,
                   {thumb_local}, {xmpp_thumb}
            FROM ZWAMESSAGE m
            JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
            LEFT JOIN ZWAGROUPMEMBER gm ON m.ZGROUPMEMBER = gm.Z_PK
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
        """

    def _apply_sender_filter(
        self, sender: str, where: list[str], params: list[Any]
    ) -> None:
        s = sender.strip()
        if not s:
            return
        if s.lower() == "me":
            where.append("m.ZISFROMME = 1")
            return
        matched_jids = self._find_matching_jids(s)
        like = f"%{_escape_like(s)}%"
        if matched_jids:
            placeholders = ",".join("?" for _ in matched_jids)
            where.append(
                f"(m.ZISFROMME = 0 AND ("
                f"gm.ZMEMBERJID IN ({placeholders}) OR "
                f"m.ZFROMJID IN ({placeholders}) OR "
                f"(cs.ZSESSIONTYPE = 0 AND cs.ZCONTACTJID IN ({placeholders}))"
                f"))"
            )
            sorted_jids = sorted(matched_jids)
            params.extend(sorted_jids)
            params.extend(sorted_jids)
            params.extend(sorted_jids)
        else:
            where.append(
                "(m.ZISFROMME = 0 AND ("
                "gm.ZMEMBERJID LIKE ? ESCAPE '\\' OR "
                "m.ZFROMJID LIKE ? ESCAPE '\\' OR "
                "(cs.ZSESSIONTYPE = 0 AND (cs.ZPARTNERNAME LIKE ? ESCAPE '\\' OR cs.ZCONTACTJID LIKE ? ESCAPE '\\'))"
                "))"
            )
            params.extend([like, like, like, like])

    def get_messages(
        self,
        *,
        chat_id: int | None = None,
        jid: str | None = None,
        limit: int = MESSAGES_DEFAULT,
        offset: int = 0,
        after: str | None = None,
        before: str | None = None,
        sender: str | None = None,
        include_system: bool = False,
        oldest_first: bool = False,
    ) -> dict[str, Any]:
        """Fetch messages from a specific chat, returned in chronological order."""
        self._ensure_contact_cache()
        limit = max(MESSAGES_MIN, min(limit, MESSAGES_MAX))
        offset = max(0, offset)

        with self._connect(self.chat_db_path) as conn:
            chat_row = self._resolve_chat_row(conn, chat_id=chat_id, jid=jid)
            chat_info = self._format_chat(chat_row)
            pk = chat_row["Z_PK"]

            where: list[str] = ["m.ZCHATSESSION = ?"]
            params: list[Any] = [pk]

            if not include_system:
                placeholders = ",".join("?" for _ in SYSTEM_MESSAGE_TYPES)
                where.append(f"m.ZMESSAGETYPE NOT IN ({placeholders})")
                params.extend(SYSTEM_MESSAGE_TYPES)

            if after:
                where.append("m.ZMESSAGEDATE >= ?")
                params.append(iso_to_apple_ts(after, end_of_day_if_date_only=False))
            if before:
                where.append("m.ZMESSAGEDATE <= ?")
                params.append(iso_to_apple_ts(before, end_of_day_if_date_only=True))
            if sender:
                self._apply_sender_filter(sender, where, params)

            where_sql = " AND ".join(where)
            total = conn.execute(
                f"""
                SELECT COUNT(*)
                FROM ZWAMESSAGE m
                JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                LEFT JOIN ZWAGROUPMEMBER gm ON m.ZGROUPMEMBER = gm.Z_PK
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]

            order_dir = "ASC" if oldest_first else "DESC"
            rows = conn.execute(
                f"""
                {self._base_message_select(conn)}
                WHERE {where_sql}
                ORDER BY COALESCE(m.ZMESSAGEDATE, 0) {order_dir}, m.ZSORT {order_dir}, m.Z_PK {order_dir}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        if not oldest_first:
            rows = list(reversed(rows))

        return {
            "chat": {
                "chat_id": chat_info["chat_id"],
                "jid": chat_info["jid"],
                "name": chat_info["name"],
                "chat_type": chat_info["chat_type"],
            },
            "total_matching": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(rows)) < total,
            "messages": [self._format_message(r, include_chat=False) for r in rows],
        }

    def chat_language_hint(self, chat_id: int) -> str:
        """Only the language name leaves this local lookup. Never sample for a remote call."""
        from whatsapp_mcp.digest_prompts import local_language_hint

        with self._connect(self.chat_db_path) as conn:
            rows = conn.execute(
                """
                SELECT substr(m.ZTEXT, 1, ?) AS body
                FROM ZWAMESSAGE m JOIN ZWACHATSESSION cs ON cs.Z_PK=m.ZCHATSESSION
                WHERE m.ZCHATSESSION=? AND cs.ZREMOVED=0 AND cs.ZSESSIONTYPE!=3
                    AND m.ZMESSAGETYPE=0 AND length(trim(m.ZTEXT))>0
                ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC LIMIT ?
                """,
                (DIGEST_CHAT_LANGUAGE_MAX_CHARS, int(chat_id), DIGEST_CHAT_LANGUAGE_SAMPLE),
            )
            text = " ".join(
                r["body"] for r in rows if isinstance(r["body"], str) and not looks_like_blob(r["body"])
            )
        return local_language_hint(text[:DIGEST_CHAT_LANGUAGE_MAX_CHARS])

    def search_messages(
        self,
        *,
        query: str | None = None,
        chat_id: int | None = None,
        jid: str | None = None,
        sender: str | None = None,
        after: str | None = None,
        before: str | None = None,
        message_type: str | None = None,
        starred_only: bool = False,
        exact_phrase: bool = False,
        mode: str = "auto",
        sort: str = "recent",
        limit: int = SEARCH_DEFAULT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search messages across all chats or within a specific chat.

        Active short summaries, originals and translations participate in the same search.

        ``mode``:
          - ``auto`` (default): FTS5 sidecar once its initial build is done, else LIKE
          - ``fts``: same as auto (kept for explicitness)
          - ``like``: SQL LIKE substring match per term (exhaustive, slower)

        ``sort``: ``recent`` (newest first, default) or ``relevance`` (BM25; FTS only).
        """
        self._ensure_contact_cache()
        limit = max(SEARCH_MIN, min(limit, SEARCH_MAX))
        offset = max(0, offset)
        mode_norm = (mode or "auto").strip().lower()
        if mode_norm not in {"auto", "fts", "like"}:
            raise ValueError("Invalid mode. Use 'auto', 'fts', or 'like'.")
        sort_norm = (sort or "recent").strip().lower()
        if sort_norm not in {"recent", "relevance"}:
            raise ValueError("Invalid sort. Use 'recent' or 'relevance'.")

        type_codes: tuple[int, ...] | None = None
        if message_type:
            mt = message_type.strip().lower()
            if mt not in MESSAGE_TYPE_TO_CODES:
                valid = ", ".join(sorted(MESSAGE_TYPE_TO_CODES))
                raise ValueError(f"Invalid message_type '{message_type}'. Valid types: {valid}")
            type_codes = MESSAGE_TYPE_TO_CODES[mt]

        resolved_chat_id: int | None = None
        after_apple = iso_to_apple_ts(after, end_of_day_if_date_only=False) if after else None
        before_apple = iso_to_apple_ts(before, end_of_day_if_date_only=True) if before else None

        fts_ids: list[int] | None = None
        index_status: str | None = None
        index = self.search_index
        want_fts = mode_norm != "like" and bool(query and query.strip()) and not sender
        if want_fts and index is not None:
            try:
                if not index.ready:
                    index_status = "building"
                else:
                    if chat_id is not None or jid:
                        with self._connect(self.chat_db_path) as conn:
                            chat_row = self._resolve_chat_row(conn, chat_id=chat_id, jid=jid)
                            resolved_chat_id = int(chat_row["Z_PK"])
                    # Pick up messages that arrived since the last background refresh.
                    index.sync(self.chat_db_path, max_batches=2, blocking=False)
                    fts_ids = index.search_ids(
                        query.strip(),
                        exact_phrase=exact_phrase,
                        sort=sort_norm,
                        chat_id=resolved_chat_id,
                        after_apple=after_apple,
                        before_apple=before_apple,
                        message_type_codes=type_codes,
                        starred_only=starred_only,
                        limit=limit + 1,
                        offset=offset,
                    )
            except ValueError:
                raise
            except Exception:
                logger.warning("FTS search failed; falling back to LIKE", exc_info=True)
                fts_ids = None

        if fts_ids is not None:
            has_more = len(fts_ids) > limit
            id_page = fts_ids[:limit]
            rows_by_id: dict[int, sqlite3.Row] = {}
            if id_page:
                with self._connect(self.chat_db_path) as conn:
                    placeholders = ",".join("?" for _ in id_page)
                    fetched = conn.execute(
                        f"""
                        {self._base_message_select(conn)}
                        WHERE cs.ZREMOVED=0 AND cs.ZSESSIONTYPE!=3 AND m.Z_PK IN ({placeholders})
                        """,
                        id_page,
                    ).fetchall()
                    rows_by_id = {int(r["Z_PK"]): r for r in fetched}
            rows = [rows_by_id[i] for i in id_page if i in rows_by_id]
            return {
                "query": query,
                "mode": "fts",
                "sort": sort_norm,
                "limit": limit,
                "offset": offset,
                "has_more": has_more,
                "count": len(rows),
                "messages": [self._format_message(r, include_chat=True) for r in rows],
            }

        # LIKE path (explicit, or FTS unavailable / sender filter needs join logic)
        with self._connect(self.chat_db_path) as conn:
            join = ""
            where: list[str] = ["cs.ZREMOVED = 0", "cs.ZSESSIONTYPE != 3"]
            params: list[Any] = []

            if chat_id is not None or jid:
                chat_row = self._resolve_chat_row(conn, chat_id=chat_id, jid=jid)
                where.append("m.ZCHATSESSION = ?")
                params.append(chat_row["Z_PK"])

            if query and query.strip():
                q_clean = query.strip()
                terms = [q_clean] if exact_phrase else [t for t in q_clean.split() if t]
                columns = ["m.ZTEXT", "mi.ZTITLE"]
                if self.digests:
                    self.digests.attach(conn)
                    join = self.digests.join
                    columns += ["dc.short", "dc.original", "dc.translation"]
                for term in terms:
                    where.append("(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ")")
                    params.extend([f"%{_escape_like(term)}%"] * len(columns))

            if sender:
                self._apply_sender_filter(sender, where, params)

            if after_apple is not None:
                where.append("m.ZMESSAGEDATE >= ?")
                params.append(after_apple)
            if before_apple is not None:
                where.append("m.ZMESSAGEDATE <= ?")
                params.append(before_apple)

            if type_codes is not None:
                placeholders = ",".join("?" for _ in type_codes)
                where.append(f"m.ZMESSAGETYPE IN ({placeholders})")
                params.extend(type_codes)

            if starred_only:
                where.append("m.ZSTARRED = 1")

            where_sql = " AND ".join(where)
            rows = conn.execute(
                f"""
                {self._base_message_select(conn)}
                {join}
                WHERE {where_sql}
                ORDER BY COALESCE(m.ZMESSAGEDATE, 0) DESC, m.Z_PK DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit + 1, offset],
            ).fetchall()

        has_more = len(rows) > limit
        rows = rows[:limit]

        result = {
            "query": query,
            "mode": "like",
            "sort": "recent",
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "count": len(rows),
            "messages": [self._format_message(r, include_chat=True) for r in rows],
        }
        if index_status:
            result["index_status"] = index_status
        return result

    def get_message_context(
        self,
        *,
        message_id: int,
        before_count: int = CONTEXT_DEFAULT,
        after_count: int = CONTEXT_DEFAULT,
        include_system: bool = False,
    ) -> dict[str, Any]:
        """Retrieve surrounding messages before and after a specific message_id."""
        self._ensure_contact_cache()
        before_count = max(CONTEXT_MIN, min(before_count, CONTEXT_MAX))
        after_count = max(CONTEXT_MIN, min(after_count, CONTEXT_MAX))

        with self._connect(self.chat_db_path) as conn:
            target = conn.execute(
                f"{self._base_message_select(conn)} WHERE m.Z_PK = ?",
                (message_id,),
            ).fetchone()
            if target is None:
                raise ValueError(f"Message with message_id={message_id} not found.")

            chat_pk = target["ZCHATSESSION"]
            target_sort = target["ZSORT"]
            target_date = target["ZMESSAGEDATE"] or 0

            sys_clause = ""
            sys_params: list[Any] = []
            if not include_system:
                placeholders = ",".join("?" for _ in SYSTEM_MESSAGE_TYPES)
                sys_clause = f"AND m.ZMESSAGETYPE NOT IN ({placeholders})"
                sys_params = list(SYSTEM_MESSAGE_TYPES)

            before_rows: list[sqlite3.Row] = []
            if before_count > 0:
                if target_sort is not None:
                    before_rows = conn.execute(
                        f"""
                        {self._base_message_select(conn)}
                        WHERE m.ZCHATSESSION = ? {sys_clause}
                          AND (m.ZSORT < ? OR (m.ZSORT = ? AND m.Z_PK < ?))
                        ORDER BY m.ZSORT DESC, m.Z_PK DESC
                        LIMIT ?
                        """,
                        [chat_pk, *sys_params, target_sort, target_sort, message_id, before_count],
                    ).fetchall()
                else:
                    before_rows = conn.execute(
                        f"""
                        {self._base_message_select(conn)}
                        WHERE m.ZCHATSESSION = ? {sys_clause}
                          AND (COALESCE(m.ZMESSAGEDATE, 0) < ? OR (COALESCE(m.ZMESSAGEDATE, 0) = ? AND m.Z_PK < ?))
                        ORDER BY COALESCE(m.ZMESSAGEDATE, 0) DESC, m.Z_PK DESC
                        LIMIT ?
                        """,
                        [chat_pk, *sys_params, target_date, target_date, message_id, before_count],
                    ).fetchall()
                before_rows.reverse()

            after_rows: list[sqlite3.Row] = []
            if after_count > 0:
                if target_sort is not None:
                    after_rows = conn.execute(
                        f"""
                        {self._base_message_select(conn)}
                        WHERE m.ZCHATSESSION = ? {sys_clause}
                          AND (m.ZSORT > ? OR (m.ZSORT = ? AND m.Z_PK > ?))
                        ORDER BY m.ZSORT ASC, m.Z_PK ASC
                        LIMIT ?
                        """,
                        [chat_pk, *sys_params, target_sort, target_sort, message_id, after_count],
                    ).fetchall()
                else:
                    after_rows = conn.execute(
                        f"""
                        {self._base_message_select(conn)}
                        WHERE m.ZCHATSESSION = ? {sys_clause}
                          AND (COALESCE(m.ZMESSAGEDATE, 0) > ? OR (COALESCE(m.ZMESSAGEDATE, 0) = ? AND m.Z_PK > ?))
                        ORDER BY COALESCE(m.ZMESSAGEDATE, 0) ASC, m.Z_PK ASC
                        LIMIT ?
                        """,
                        [chat_pk, *sys_params, target_date, target_date, message_id, after_count],
                    ).fetchall()

        target_formatted = self._format_message(target, include_chat=True)
        chat_meta = {
            "chat_id": target_formatted.pop("chat_id"),
            "chat_name": target_formatted.pop("chat_name"),
            "chat_jid": target_formatted.pop("chat_jid"),
            "chat_type": target_formatted.pop("chat_type"),
        }
        target_formatted["is_target"] = True

        messages = [
            *[self._format_message(r, include_chat=False) for r in before_rows],
            target_formatted,
            *[self._format_message(r, include_chat=False) for r in after_rows],
        ]

        return {
            "chat": chat_meta,
            "target_message_id": message_id,
            "messages": messages,
        }

    def search_contacts(self, *, query: str = "", limit: int = CONTACTS_DEFAULT) -> dict[str, Any]:
        """Search contacts across ContactsV2, LID accounts, push names, and direct chats."""
        self._ensure_contact_cache()
        limit = max(CONTACTS_MIN, min(limit, CONTACTS_MAX))
        q = query.strip().lower()
        q_digits = _digits_only(q)

        # Deduplicate linked @lid and @s.whatsapp.net contacts into one canonical entry
        seen_keys: set[str] = set()
        candidates: list[ContactRecord] = []

        for jid, rec in self._contacts_by_jid.items():
            # Prefer the @s.whatsapp.net JID as canonical if linked
            canonical = self._lid_to_phone_jid.get(jid, jid)
            if canonical in seen_keys:
                continue
            canonical_rec = self._contacts_by_jid.get(canonical, rec)
            seen_keys.add(canonical)
            if canonical_rec.lid:
                seen_keys.add(canonical_rec.lid)

            if q:
                haystacks = [
                    canonical_rec.jid.lower(),
                    (canonical_rec.lid or "").lower(),
                    (canonical_rec.name or "").lower(),
                    (canonical_rec.business_name or "").lower(),
                    (canonical_rec.push_name or "").lower(),
                    (canonical_rec.phone_number or "").lower(),
                ]
                text_hit = any(q in h for h in haystacks if h)
                digit_hit = len(q_digits) >= 3 and (
                    q_digits in _digits_only(canonical_rec.phone_number)
                    or q_digits in _digits_only(canonical_rec.jid.split("@", 1)[0])
                )
                if not (text_hit or digit_hit):
                    continue
            candidates.append(canonical_rec)

        # Enrich with direct chat IDs from ChatStorage.sqlite
        with self._connect(self.chat_db_path) as conn:
            direct_chats = {
                row["ZCONTACTJID"]: row["Z_PK"]
                for row in conn.execute(
                    "SELECT Z_PK, ZCONTACTJID FROM ZWACHATSESSION WHERE ZSESSIONTYPE = 0 AND ZREMOVED = 0"
                ).fetchall()
            }

        def _sort_key(c: ContactRecord) -> tuple[int, int, str]:
            has_chat = 0 if (c.jid in direct_chats or (c.lid and c.lid in direct_chats)) else 1
            has_name = 0 if (c.name or c.business_name) else 1
            return (has_chat, has_name, c.display_name.lower())

        candidates.sort(key=_sort_key)
        total = len(candidates)
        results: list[dict[str, Any]] = []
        for c in candidates[:limit]:
            entry: dict[str, Any] = {
                "name": c.display_name,
                "jid": c.jid,
            }
            if c.lid and c.lid != c.jid:
                entry["lid"] = c.lid
            if c.phone_number:
                entry["phone_number"] = c.phone_number
            if c.business_name:
                entry["business_name"] = c.business_name
            if c.push_name and c.push_name != c.display_name:
                entry["push_name"] = c.push_name
            dc_id = direct_chats.get(c.jid) or (direct_chats.get(c.lid) if c.lid else None)
            if dc_id is not None:
                entry["direct_chat_id"] = dc_id
            results.append(entry)

        return {
            "query": query,
            "total": total,
            "limit": limit,
            "contacts": results,
        }

    def get_recent_activity(
        self,
        *,
        hours: float = RECENT_HOURS_DEFAULT,
        unread_only: bool = False,
        include_system: bool = False,
        limit: int = RECENT_LIMIT_DEFAULT,
    ) -> dict[str, Any]:
        """Get recent messages across all chats within the past N hours, grouped by chat."""
        self._ensure_contact_cache()
        hours = max(RECENT_HOURS_MIN, min(hours, RECENT_HOURS_MAX))
        limit = max(RECENT_LIMIT_MIN, min(limit, RECENT_LIMIT_MAX))

        cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=hours)
        cutoff_apple = cutoff_dt.timestamp() - APPLE_EPOCH_OFFSET

        where: list[str] = [
            "cs.ZREMOVED = 0",
            "cs.ZSESSIONTYPE != 3",
            "m.ZMESSAGEDATE >= ?",
        ]
        params: list[Any] = [cutoff_apple]

        if unread_only:
            where.append("cs.ZUNREADCOUNT > 0")
        if not include_system:
            placeholders = ",".join("?" for _ in SYSTEM_MESSAGE_TYPES)
            where.append(f"m.ZMESSAGETYPE NOT IN ({placeholders})")
            params.extend(SYSTEM_MESSAGE_TYPES)

        where_sql = " AND ".join(where)
        with self._connect(self.chat_db_path) as conn:
            rows = conn.execute(
                f"""
                {self._base_message_select(conn)}
                WHERE {where_sql}
                ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC
                LIMIT ?
                """,
                [*params, limit + 1],
            ).fetchall()

        has_more = len(rows) > limit
        rows = rows[:limit]
        grouped: dict[int, dict[str, Any]] = {}
        for row in reversed(rows):
            msg = self._format_message(row, include_chat=True)
            cid = msg.pop("chat_id")
            cname = msg.pop("chat_name")
            cjid = msg.pop("chat_jid")
            ctype = msg.pop("chat_type")
            bucket = grouped.setdefault(
                cid,
                {
                    "chat_id": cid,
                    "chat_name": cname,
                    "chat_jid": cjid,
                    "chat_type": ctype,
                    "messages": [],
                },
            )
            bucket["messages"].append(msg)

        # Sort chats by their latest message timestamp descending
        chats_list = sorted(
            grouped.values(),
            key=lambda c: c["messages"][-1]["timestamp"] or "",
            reverse=True,
        )

        return {
            "since": cutoff_dt.isoformat().replace("+00:00", "Z"),
            "hours": hours,
            "total_messages_returned": len(rows),
            "has_more": has_more,
            "active_chat_count": len(chats_list),
            "chats": chats_list,
        }

    def get_stats(
        self,
        *,
        top_chats: int = STATS_TOP_CHATS_DEFAULT,
        after: str | None = None,
        before: str | None = None,
    ) -> dict[str, Any]:
        """Return high-level statistics about the WhatsApp database and top active chats."""
        self._ensure_contact_cache()
        top_chats = max(STATS_TOP_CHATS_MIN, min(top_chats, STATS_TOP_CHATS_MAX))

        with self._connect(self.chat_db_path) as conn:
            chat_counts = {
                SESSION_TYPES.get(r[0], f"unknown({r[0]})"): r[1]
                for r in conn.execute(
                    "SELECT ZSESSIONTYPE, COUNT(*) FROM ZWACHATSESSION WHERE ZREMOVED = 0 GROUP BY ZSESSIONTYPE"
                ).fetchall()
            }

            msg_where: list[str] = ["cs.ZREMOVED = 0", "cs.ZSESSIONTYPE != 3"]
            msg_params: list[Any] = []
            if after:
                msg_where.append("m.ZMESSAGEDATE >= ?")
                msg_params.append(iso_to_apple_ts(after, end_of_day_if_date_only=False))
            if before:
                msg_where.append("m.ZMESSAGEDATE <= ?")
                msg_params.append(iso_to_apple_ts(before, end_of_day_if_date_only=True))
            msg_where_sql = " AND ".join(msg_where)

            agg = conn.execute(
                f"""
                SELECT COUNT(*) AS total_messages,
                       SUM(CASE WHEN m.ZISFROMME = 1 THEN 1 ELSE 0 END) AS sent_by_me,
                       MIN(m.ZMESSAGEDATE) AS earliest,
                       MAX(m.ZMESSAGEDATE) AS latest
                FROM ZWAMESSAGE m
                JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                WHERE {msg_where_sql}
                """,
                msg_params,
            ).fetchone()

            top: list[dict[str, Any]] = []
            if top_chats > 0:
                top_rows = conn.execute(
                    f"""
                    SELECT cs.Z_PK, cs.ZCONTACTJID, cs.ZPARTNERNAME, cs.ZSESSIONTYPE,
                           COUNT(*) AS msg_count, MAX(m.ZMESSAGEDATE) AS last_date
                    FROM ZWAMESSAGE m
                    JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                    WHERE {msg_where_sql}
                    GROUP BY cs.Z_PK
                    ORDER BY msg_count DESC
                    LIMIT ?
                    """,
                    [*msg_params, top_chats],
                ).fetchall()
                for r in top_rows:
                    jid = r["ZCONTACTJID"] or ""
                    st = r["ZSESSIONTYPE"]
                    name = (
                        self.resolve_jid_name(jid, fallback=r["ZPARTNERNAME"])
                        if st == 0
                        else (r["ZPARTNERNAME"] or jid)
                    )
                    top.append(
                        {
                            "chat_id": r["Z_PK"],
                            "name": name,
                            "chat_jid": jid,
                            "chat_type": SESSION_TYPES.get(st, f"unknown({st})"),
                            "message_count": r["msg_count"],
                            "last_message_date": apple_ts_to_iso(r["last_date"]),
                        }
                    )

        for chat in top:
            if chat["chat_type"] == "direct":
                self._add_contact_alias(chat)

        db_mtime = None
        try:
            # Check WAL mtime too since recent writes may still be in WAL
            mtimes = [self.chat_db_path.stat().st_mtime]
            wal = Path(f"{self.chat_db_path}-wal")
            if wal.exists():
                mtimes.append(wal.stat().st_mtime)
            db_mtime = datetime.fromtimestamp(max(mtimes), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except OSError:
            pass

        return {
            "database_path": str(self.chat_db_path),
            "database_last_modified": db_mtime,
            "chats_by_type": chat_counts,
            "total_messages": agg["total_messages"] or 0,
            "sent_by_me": agg["sent_by_me"] or 0,
            "earliest_message_date": apple_ts_to_iso(agg["earliest"]),
            "latest_message_date": apple_ts_to_iso(agg["latest"]),
            "top_chats": top,
        }

    def list_local_media_message_ids(
        self,
        *,
        after_apple: float | None = None,
        limit: int = DIGEST_SCAN_LIMIT,
        offset: int = 0,
        message_type_codes: tuple[int, ...] | None = None,
    ) -> list[int]:
        """Newest message ids whose attachment file is already on disk.

        Used by the background digester. Undownloaded rows are omitted so they can be
        picked up on a later scan once WhatsApp Desktop writes the file.
        ``message_type_codes`` restricts the scan to one type (image, video, …).
        """
        limit = max(1, min(int(limit), DIGEST_SCAN_QUERY_CAP))
        codes = message_type_codes or DIGESTABLE_MESSAGE_TYPE_CODES
        placeholders = ",".join("?" for _ in codes)
        where = [
            "cs.ZREMOVED = 0",
            "cs.ZSESSIONTYPE != 3",
            "mi.ZMEDIALOCALPATH IS NOT NULL",
            "TRIM(mi.ZMEDIALOCALPATH) != ''",
            f"m.ZMESSAGETYPE IN ({placeholders})",
        ]
        params: list[Any] = list(codes)
        if after_apple is not None:
            where.append("m.ZMESSAGEDATE >= ?")
            params.append(after_apple)
        with self._connect(self.chat_db_path) as conn:
            rows = conn.execute(
                f"""
                SELECT m.Z_PK AS message_id, mi.ZMEDIALOCALPATH AS local_path
                FROM ZWAMESSAGE m
                JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
                JOIN ZWACHATSESSION cs ON cs.Z_PK = m.ZCHATSESSION
                WHERE {" AND ".join(where)}
                ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC
                """,
                params,
            )
            found: list[int] = []
            for row in rows:
                path = self._resolve_media_path(row["local_path"])
                try:
                    if path is None or not path.is_file() or path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                if offset > 0:
                    offset -= 1
                    continue
                found.append(int(row["message_id"]))
                if len(found) >= limit:
                    break
        return found

    def get_media(
        self,
        *,
        message_id: int,
        thumbnail: bool = False,
        allow_thumbnail_fallback: bool = True,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        hard_max_bytes: int = HARD_MAX_MEDIA_BYTES,
        read_data: bool = True,
    ) -> MediaAttachment:
        """Read a locally stored WhatsApp media attachment or thumbnail for a message_id.

        With ``read_data=False`` the file is located but not read: status is ``ok`` with
        ``local_path`` set and ``data`` None (for HTTP streaming). Inline items such as
        shared contact cards still come back with ``data``.
        """
        self._ensure_contact_cache()
        effective_max = max(MEDIA_INLINE_MIN_BYTES, min(int(max_bytes), int(hard_max_bytes)))

        with self._connect(self.chat_db_path) as conn:
            row = conn.execute(
                f"{self._base_message_select(conn)} WHERE m.Z_PK = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Message with message_id={message_id} not found.")

        formatted = self._format_message(row, include_chat=True)
        chat_id = formatted["chat_id"]
        chat_name = formatted["chat_name"]
        msg_type = formatted["message_type"]
        timestamp = formatted["timestamp"]
        sender_name = formatted["sender_name"]
        raw_caption = row["MI_TITLE"] or formatted.get("text")
        caption = None if looks_like_blob(raw_caption if isinstance(raw_caption, str) else None) else raw_caption

        raw_local = (row["MI_LOCALPATH"] or "").strip()
        full_path = self._resolve_media_path(raw_local)
        full_exists = full_path is not None and full_path.is_file()

        thumb_path = self._find_thumbnail_path(row)
        thumb_exists = thumb_path is not None

        base_kwargs: dict[str, Any] = {
            "message_id": message_id,
            "chat_id": chat_id,
            "chat_name": chat_name,
            "chat_jid": formatted["chat_jid"],
            "chat_type": formatted["chat_type"],
            "sender_jid": formatted.get("sender_jid"),
            "message_type": msg_type,
            "timestamp": timestamp,
            "sender_name": sender_name,
            "caption": caption,
            "max_bytes": effective_max,
            "full_media_downloaded": full_exists,
            "has_thumbnail": thumb_exists,
        }
        raw_duration = row["MI_DURATION"]
        if isinstance(raw_duration, (int, float)) and raw_duration > 0:
            base_kwargs["duration_seconds"] = float(raw_duration)

        # Shared contact cards live inline in ZWAMEDIAITEM.ZVCARDSTRING rather than as files on disk.
        if not full_exists and not thumb_exists and msg_type == "contact" and row["MI_VCARDSTRING"]:
            vcard = str(row["MI_VCARDSTRING"])
            vcard_bytes = vcard.encode("utf-8")
            truncated = len(vcard) > MAX_TEXT_MEDIA_CHARS
            vcard_text = vcard[:MAX_TEXT_MEDIA_CHARS] if truncated else vcard
            vcard_name = (row["MI_VCARDNAME"] or "contact").strip() or "contact"
            return MediaAttachment(
                **base_kwargs,
                status="ok",
                mime_type="text/vcard",
                filename=f"{vcard_name}.vcf",
                size_bytes=len(vcard_bytes),
                data=vcard_bytes,
                text_content=vcard_text,
                text_truncated=truncated,
            )

        if not raw_local and not thumb_exists:
            return MediaAttachment(
                **base_kwargs,
                status="no_media",
                note="This message does not have a media attachment.",
            )

        target_path: Path | None = None
        is_thumbnail = False
        note: str | None = None

        if thumbnail:
            if thumb_exists:
                target_path = thumb_path
                is_thumbnail = True
            else:
                hint = (
                    " The full attachment is downloaded locally; call get_media with thumbnail=False to read it."
                    if full_exists
                    else ""
                )
                return MediaAttachment(
                    **base_kwargs,
                    status="not_downloaded",
                    local_path=str(full_path) if full_path else None,
                    size_bytes=row["MI_FILESIZE"] or None,
                    note=f"No local thumbnail preview is available for this message.{hint}",
                )
        else:
            if full_exists:
                target_path = full_path
                is_thumbnail = False
            elif allow_thumbnail_fallback and thumb_exists:
                target_path = thumb_path
                is_thumbnail = True
                note = (
                    "Full media file is not downloaded in WhatsApp Desktop yet; "
                    "returning the local thumbnail preview instead."
                )
            else:
                if raw_local and full_path is None:
                    reason = (
                        "Media path is outside the WhatsApp Message container and was rejected."
                    )
                else:
                    reason = (
                        "Media file is not downloaded locally on this Mac. "
                        f"{MEDIA_NOT_DOWNLOADED_REMEDIATION}"
                    )
                    if thumb_exists:
                        reason += (
                            " A local thumbnail preview is available; "
                            "call get_media with thumbnail=True to view it."
                        )
                return MediaAttachment(
                    **base_kwargs,
                    status="not_downloaded",
                    local_path=str(full_path) if full_path else None,
                    size_bytes=row["MI_FILESIZE"] or None,
                    note=reason,
                )

        assert target_path is not None
        try:
            stat = target_path.stat()
            with target_path.open("rb") as fh:
                header = fh.read(32)
        except PermissionError as exc:
            raise WhatsAppDBError(
                f"Unable to read media file '{target_path}': {exc}. "
                "For the macOS background service, check ./install.sh --permissions on the host Mac."
            ) from exc
        except OSError as exc:
            raise WhatsAppDBError(f"Unable to read media file '{target_path}': {exc}") from exc

        size_bytes = stat.st_size
        mime_type = _detect_mime_type(target_path, header)

        if not read_data:
            return MediaAttachment(
                **base_kwargs,
                status="ok",
                mime_type=mime_type,
                filename=target_path.name,
                local_path=str(target_path),
                size_bytes=size_bytes,
                is_thumbnail=is_thumbnail,
                note=note,
            )

        if size_bytes > effective_max:
            hints: list[str] = []
            if effective_max < HARD_MAX_MEDIA_BYTES and size_bytes <= HARD_MAX_MEDIA_BYTES:
                hints.append(f"Pass max_bytes={size_bytes} (up to {HARD_MAX_MEDIA_BYTES}) to fetch it.")
            if not is_thumbnail and thumb_exists:
                hints.append("Pass thumbnail=True to fetch the local thumbnail preview instead.")
            hint_text = (" " + " ".join(hints)) if hints else ""
            return MediaAttachment(
                **base_kwargs,
                status="too_large",
                mime_type=mime_type,
                filename=target_path.name,
                local_path=str(target_path),
                size_bytes=size_bytes,
                is_thumbnail=is_thumbnail,
                note=(
                    f"Attachment size ({size_bytes:,} bytes) exceeds max_bytes ({effective_max:,} bytes)."
                    f"{hint_text}"
                ),
            )

        try:
            with target_path.open("rb") as fh:
                raw_bytes = fh.read(effective_max + 1)
        except OSError as exc:
            raise WhatsAppDBError(f"Unable to read media file '{target_path}': {exc}") from exc

        if len(raw_bytes) > effective_max:
            return MediaAttachment(
                **base_kwargs,
                status="too_large",
                mime_type=mime_type,
                filename=target_path.name,
                local_path=str(target_path),
                size_bytes=len(raw_bytes),
                is_thumbnail=is_thumbnail,
                note=f"Attachment size exceeds max_bytes ({effective_max:,} bytes).",
            )

        text_content: str | None = None
        text_truncated = False
        if is_text_mime(mime_type):
            decoded = raw_bytes.decode("utf-8", errors="replace")
            if len(decoded) > MAX_TEXT_MEDIA_CHARS:
                text_content = decoded[:MAX_TEXT_MEDIA_CHARS]
                text_truncated = True
            else:
                text_content = decoded
        elif mime_type in OOXML_MIME_TYPES:
            extracted = _extract_ooxml_text(raw_bytes, mime_type)
            if extracted is not None:
                if len(extracted) > MAX_TEXT_MEDIA_CHARS:
                    text_content = extracted[:MAX_TEXT_MEDIA_CHARS]
                    text_truncated = True
                else:
                    text_content = extracted

        return MediaAttachment(
            **base_kwargs,
            status="ok",
            mime_type=mime_type,
            filename=target_path.name,
            local_path=str(target_path),
            size_bytes=len(raw_bytes),
            is_thumbnail=is_thumbnail,
            data=raw_bytes,
            text_content=text_content,
            text_truncated=text_truncated,
            note=note,
        )
