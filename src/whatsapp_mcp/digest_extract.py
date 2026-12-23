"""Local attachment inspection and bounded archive extraction."""

from __future__ import annotations

import io
import logging
import subprocess
import zipfile
from pathlib import Path
from typing import Any

from whatsapp_mcp.db import (
    EXTENSION_MIME_TYPES,
    OOXML_MIME_TYPES,
    _extract_ooxml_text,
    is_text_mime,
)
from whatsapp_mcp.limits import (
    DIGEST_MAX_BYTES,
    DIGEST_ZIP_MAX_UNCOMPRESSED_BYTES,
    DIGEST_ZIP_MEMBER_LIMIT,
)

logger = logging.getLogger(__name__)

_IMAGE_MIMES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/heic",
}
_VIDEO_MIMES = {"video/mp4", "video/quicktime"}
_AUDIO_MIMES = {
    "audio/ogg",
    "audio/opus",
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/m4a",
    "audio/wav",
    "audio/x-wav",
    "audio/aac",
    "audio/flac",
    "audio/webm",
}
_PDF_MIMES = {"application/pdf"}
_ZIP_MIMES = {"application/zip", "application/x-zip-compressed"}
_TEXT_SUFFIXES = (
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".html",
    ".vcf",
    ".conf",
    ".js",
    ".css",
    ".xml",
    ".yml",
    ".yaml",
    ".ini",
    ".toml",
    ".py",
    ".sh",
    ".log",
    ".tsv",
)
_OFFICE_MIMES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

DigestKind = str  # text | image | video | audio | pdf | document | sticker | other
# WhatsApp stores clip length in whole seconds. A 1-second GIF is too short for the video model.
_STILL_FRAME_SECONDS = 1.0


def classify_attachment(*, mime: str | None, filename: str | None, message_type: str | None) -> DigestKind:
    m = (mime or "").split(";", 1)[0].strip().lower()
    name = (filename or "").lower()
    mt = (message_type or "").lower()
    # Stickers are a small graphic plus a word or two. They are not photos.
    if mt == "sticker":
        return "sticker"
    # WhatsApp GIFs are often mp4. A video file has to be sent as video; the gif label alone is not an image.
    if m in _VIDEO_MIMES or mt == "video" or name.endswith((".mp4", ".mov")):
        return "video"
    if (
        m in _IMAGE_MIMES
        or mt in {"image", "sticker", "gif"}
        or name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic"))
    ):
        return "image"
    if (
        m.startswith("audio/")
        or m in _AUDIO_MIMES
        or mt == "audio"
        or name.endswith((".ogg", ".opus", ".m4a", ".mp3", ".wav", ".aac", ".flac"))
    ):
        return "audio"
    if m in _PDF_MIMES or name.endswith(".pdf"):
        return "pdf"
    if m in _OFFICE_MIMES or name.endswith((".docx", ".pptx", ".xlsx")):
        return "document"
    if is_text_mime(m) or name.endswith(_TEXT_SUFFIXES):
        return "text"
    # Office files are zips internally. Only a real .zip attachment is opened as an archive.
    if m in _ZIP_MIMES or name.endswith(".zip"):
        return "zip"
    return "other"


def _safe_zip_member_name(name: str) -> str | None:
    """Return a relative zip path, or None if the entry should be skipped."""
    raw = (name or "").replace("\\", "/").strip()
    if not raw or raw.endswith("/"):
        return None
    if raw.startswith("/") or raw == ".." or raw.startswith("../") or "/../" in f"/{raw}/":
        return None
    if raw.startswith("__MACOSX/") or Path(raw).name in {".DS_Store", "Thumbs.db"}:
        return None
    return raw


def list_zip_members(data: bytes, *, listing_only: bool = False) -> list[dict[str, Any]]:
    """Count eligible entries before decompressing any of them."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Not a readable zip file: {exc}") from exc
    with zf:
        entries = [
            (info, path)
            for info in zf.infolist()
            if (path := _safe_zip_member_name(info.filename)) is not None
        ]
        listing_only = listing_only or len(entries) > DIGEST_ZIP_MEMBER_LIMIT
        budget = DIGEST_ZIP_MAX_UNCOMPRESSED_BYTES
        members: list[dict[str, Any]] = []
        for info, path in entries:
            member: dict[str, Any] = {"path": path, "size_bytes": info.file_size}
            members.append(member)
            if info.flag_bits & 1:
                member["skipped"] = "encrypted"
            elif listing_only:
                continue
            elif info.file_size > min(budget, DIGEST_MAX_BYTES):
                member["skipped"] = "too_large"
            else:
                try:
                    member["data"] = zf.read(info)
                    budget -= len(member["data"])
                except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError) as exc:
                    member["skipped"] = str(exc)
        return members


def extract_pdf_text(data: bytes) -> str | None:
    """Use native text when every page has text. For scans, keep the PDF OCR path."""
    from pypdf import PdfReader

    try:
        pdf = PdfReader(io.BytesIO(data))
        if pdf.is_encrypted:
            return None
        pages = []
        for page in pdf.pages:
            text = page.extract_text()
            if not text or not text.strip():
                return None
            pages.append(text)
        return "\n\f\n".join(pages) or None
    except Exception:
        logger.info("Native PDF extraction unavailable, using OCR")
        return None


def zip_listing_text(members: list[dict[str, Any]]) -> str:
    lines = [f"{len(members)} files in this zip:"]
    for member in members:
        skip = member.get("skipped")
        extra = f" ({skip})" if skip else ""
        lines.append(f"- {member['path']}  {int(member.get('size_bytes') or 0)} bytes{extra}")
    return "\n".join(lines)


def mime_for_zip_member(path: str, data: bytes) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in EXTENSION_MIME_TYPES:
        return EXTENSION_MIME_TYPES[suffix]
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    return "application/octet-stream"


def text_for_zip_member(path: str, mime: str, data: bytes) -> str | None:
    if is_text_mime(mime) or path.lower().endswith(_TEXT_SUFFIXES):
        return data.decode("utf-8", errors="replace")
    if mime in OOXML_MIME_TYPES:
        return _extract_ooxml_text(data, mime)
    return None


def audio_format_from_mime(mime: str | None, filename: str | None) -> str:
    m = (mime or "").split(";", 1)[0].strip().lower()
    name = (filename or "").lower()
    if "mpeg" in m or "mp3" in m or name.endswith(".mp3"):
        return "mp3"
    if "wav" in m or name.endswith(".wav"):
        return "wav"
    if "flac" in m or name.endswith(".flac"):
        return "flac"
    if "aac" in m or name.endswith(".aac"):
        return "aac"
    if "webm" in m or name.endswith(".webm"):
        return "webm"
    if "mp4" in m or "m4a" in m or name.endswith((".m4a", ".mp4")):
        return "m4a"
    return "ogg"


def clip_is_one_second(duration_seconds: float | None) -> bool:
    """True for a clip whose stored length is one second or less, and not zero."""
    if duration_seconds is None:
        return False
    try:
        duration = float(duration_seconds)
    except (TypeError, ValueError):
        return False
    return 0 < duration <= _STILL_FRAME_SECONDS


_FRAME_GRABBER_SRC = """
import AVFoundation
import AppKit
import Foundation

let path = CommandLine.arguments[1]
let asset = AVURLAsset(url: URL(fileURLWithPath: path))
let gen = AVAssetImageGenerator(asset: asset)
gen.appliesPreferredTrackTransform = true
let time = CMTime(seconds: 0, preferredTimescale: 600)
var actual = CMTime.zero
let image: CGImage
do {
    image = try gen.copyCGImage(at: time, actualTime: &actual)
} catch {
    fputs("frame grab failed: \\(error)\\n", stderr)
    exit(1)
}
let rep = NSBitmapImageRep(cgImage: image)
guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.85]) else {
    fputs("jpeg encode failed\\n", stderr)
    exit(1)
}
FileHandle.standardOutput.write(data)
"""


def _frame_grabber() -> Path:
    """Compile a tiny AVFoundation helper once. ffmpeg on this Mac can be missing a library."""
    binary = Path(__file__).resolve().parents[2] / "local" / "frame-grabber"
    if binary.is_file():
        return binary
    binary.parent.mkdir(parents=True, exist_ok=True)
    source = binary.with_suffix(".swift")
    source.write_text(_FRAME_GRABBER_SRC, encoding="utf-8")
    proc = subprocess.run(
        ["swiftc", "-O", "-o", str(binary), str(source)],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0 or not binary.is_file():
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"Could not build the frame grabber. {err}".strip())
    return binary


def extract_video_frame(path: Path) -> bytes:
    """First frame of a clip, as JPEG. Used when the file is too short to send as video."""
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                "0",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout:
        return proc.stdout
    grabber = _frame_grabber()
    try:
        grabbed = subprocess.run(
            [str(grabber), str(path)],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not read a frame from this video: {exc}") from exc
    if grabbed.returncode != 0 or not grabbed.stdout:
        err = grabbed.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"Could not read a frame from this video. {err}".strip())
    return grabbed.stdout
