"""Lossless, upload-only media preparation after the original file's cache lookup."""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

from whatsapp_mcp.limits import (
    DIGEST_COMPRESSION_TIMEOUT_S,
    DIGEST_DATA_URI_MAX_BYTES,
    DIGEST_WEBP_MAX_PIXELS,
)
from whatsapp_mcp.openrouter import DEFAULT_DIGEST_MODEL

logger = logging.getLogger(__name__)


class UploadTooLarge(ValueError):
    """The prepared binary would exceed the provider's per-item limit."""


def check_upload_size(model: str, mime: str, size: int) -> None:
    """Check the encoded size before allocating the base64 string or contacting the provider."""
    if model.partition(":")[0] != DEFAULT_DIGEST_MODEL:
        return
    encoded = len(f"data:{mime};base64,".encode()) + 4 * ((size + 2) // 3)
    if encoded > DIGEST_DATA_URI_MAX_BYTES:
        raise UploadTooLarge(
            f"Encoded attachment would use {encoded:,} bytes. The provider allows "
            f"{DIGEST_DATA_URI_MAX_BYTES:,} bytes per item. No upload was attempted for this file."
        )


def _tool(name: str) -> str | None:
    # launchd typically omits both Homebrew paths.
    return shutil.which(name) or shutil.which(name, path="/opt/homebrew/bin:/usr/local/bin")


def _pcm_wav(data: bytes) -> bool:
    if not data.startswith(b"RIFF") or data[8:12] != b"WAVE":
        return False
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            return wav.getcomptype() == "NONE" and wav.getsampwidth() in (1, 2, 3)
    except (wave.Error, EOFError):
        return False


def _static_png(data: bytes) -> bool:
    # Never flatten animation, reduce sample depth or drop transparent RGB values.
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) < 33 or b"acTL" in data:
        return False
    pixels = int.from_bytes(data[16:20], "big") * int.from_bytes(data[20:24], "big")
    return data[24] == 8 and 0 < pixels <= DIGEST_WEBP_MAX_PIXELS


def prepare_upload(data: bytes, kind: str, mime: str) -> tuple[bytes, str]:
    """Use a smaller representation only when a compatible lossless encoder succeeds."""
    if kind == "audio" and _pcm_wav(data):
        src, dst, target_mime, signature = "wav", "flac", "audio/flac", b"fLaC"
        commands = [
            ("flac", "--silent", "--best", "--verify", "--no-padding", "--no-seektable", "-o", "out.flac", "in.wav"),
            ("/usr/bin/afconvert", "-f", "flac", "-d", "flac", "in.wav", "out.flac"),
        ]
    elif kind in {"image", "sticker"} and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        if b"MPF\x00" in data:  # A multi-picture JPEG can contain additional images.
            return data, mime
        src, dst, target_mime, signature = "jpg", "jpg", "image/jpeg", b"\xff\xd8\xff"
        commands = [("jpegtran", "-copy", "all", "-optimize", "-outfile", "out.jpg", "in.jpg")]
    elif kind in {"image", "sticker"} and _static_png(data):
        src, dst, target_mime, signature = "png", "webp", "image/webp", b"RIFF"
        commands = [("cwebp", "-quiet", "-lossless", "-exact", "-metadata", "all", "in.png", "-o", "out.webp")]
    elif kind == "pdf" and data.startswith(b"%PDF-"):
        # Only scanned PDFs reach here. Repack streams without resampling images.
        src, dst, target_mime, signature = "pdf", "pdf", "application/pdf", b"%PDF-"
        commands = [("qpdf", "--recompress-flate", "--compression-level=9", "in.pdf", "out.pdf")]
    else:
        return data, mime
    for tool, *args in commands:
        binary = _tool(tool)
        if not binary:
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="whatsapp-mcp-upload-") as directory:
                source = Path(directory) / f"in.{src}"
                target = Path(directory) / f"out.{dst}"
                source.write_bytes(data)
                subprocess.run(
                    [binary, *args], cwd=directory, timeout=DIGEST_COMPRESSION_TIMEOUT_S,
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if not 0 < target.stat().st_size < len(data):
                    return data, mime
                result = target.read_bytes()
                if result.startswith(signature) and (dst != "webp" or result[8:12] == b"WEBP"):
                    return result, target_mime
        except (OSError, subprocess.SubprocessError):
            logger.warning("Could not prepare a lossless upload with %s", tool)
    return data, mime
