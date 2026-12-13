"""Persistent content-addressed HMAC-SHA256 signed media URLs for WhatsApp attachments."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from starlette.responses import FileResponse, Response

DEFAULT_MEDIA_KEY_PATH = Path("~/.config/whatsapp-mcp/media_signing.key").expanduser()

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/vcard": ".vcf",
    "text/csv": ".csv",
    "application/json": ".json",
}


def sha256_bytes(data: bytes) -> str:
    """Return lowercase 64-char hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


_FILE_HASH_CACHE: OrderedDict[tuple[str, int, int], str] = OrderedDict()
_FILE_HASH_CACHE_MAX = 2048
_FILE_HASH_LOCK = threading.Lock()


def sha256_file(path: Path) -> str:
    """Return lowercase 64-char hex SHA-256 digest of a file, cached by (path, size, mtime)."""
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _FILE_HASH_LOCK:
        cached = _FILE_HASH_CACHE.get(key)
        if cached is not None:
            _FILE_HASH_CACHE.move_to_end(key)
            return cached
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    with _FILE_HASH_LOCK:
        _FILE_HASH_CACHE[key] = digest
        while len(_FILE_HASH_CACHE) > _FILE_HASH_CACHE_MAX:
            _FILE_HASH_CACHE.popitem(last=False)
    return digest


def attachment_content_hash(attachment: Any) -> str | None:
    """SHA-256 of an attachment's bytes, from memory when loaded or streamed from disk otherwise."""
    if getattr(attachment, "data", None) is not None:
        return sha256_bytes(attachment.data)
    local = getattr(attachment, "local_path", None)
    if local:
        try:
            return sha256_file(Path(local))
        except OSError:
            return None
    return None


def attachment_response(
    attachment: Any,
    *,
    filename: str,
    disposition: str = "inline",
    headers: dict[str, str] | None = None,
) -> Response:
    """HTTP response for a located attachment: streams files from disk (with Range support)."""
    mime = attachment.mime_type or "application/octet-stream"
    hdrs = {**(headers or {}), "Content-Disposition": f'{disposition}; filename="{filename}"'}
    if attachment.data is not None:
        return Response(content=attachment.data, media_type=mime, headers=hdrs)
    return FileResponse(attachment.local_path, media_type=mime, headers=hdrs)


def is_valid_content_hash(value: str) -> bool:
    return bool(_HEX64_RE.match(value))


def safe_media_filename(
    filename: str | None,
    *,
    message_id: int,
    mime_type: str | None = None,
    thumbnail: bool = False,
) -> str:
    """Produce a clean, URL-safe filename preserving the file extension."""
    ext = _MIME_TO_EXT.get((mime_type or "").lower(), "")
    if filename:
        base = Path(filename).name
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(base).stem).strip("._-")
        raw_ext = re.sub(r"[^A-Za-z0-9.]+", "", Path(base).suffix).lower()
        final_ext = raw_ext if (raw_ext.startswith(".") and 2 <= len(raw_ext) <= 8) else ext
        if stem:
            stem = stem[:64]
            if thumbnail and not stem.endswith("_thumb"):
                stem = f"{stem}_thumb"
            return f"{stem}{final_ext}"

    suffix = "_thumb" if thumbnail else ""
    return f"whatsapp_{message_id}{suffix}{ext}"


def content_media_filename(
    content_hash: str,
    *,
    mime_type: str | None = None,
    filename: str | None = None,
    thumbnail: bool = False,
) -> str:
    """Deterministic URL filename derived from content_hash + extension.

    Using a hash-based filename guarantees that identical photos appearing in
    multiple chats (even with different WhatsApp UUID filenames) receive the
    exact same canonical URL string.
    """
    ext = _MIME_TO_EXT.get((mime_type or "").lower(), "")
    if not ext and filename:
        raw_ext = re.sub(r"[^A-Za-z0-9.]+", "", Path(filename).suffix).lower()
        if raw_ext.startswith(".") and 2 <= len(raw_ext) <= 8:
            ext = raw_ext
    suffix = "_thumb" if thumbnail else ""
    return f"wa_{content_hash[:12]}{suffix}{ext}"


def _load_or_create_key(key_path: Path) -> bytes:
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(key_path.parent, 0o700)
    except OSError:
        pass

    if key_path.exists():
        raw = key_path.read_text(encoding="utf-8").strip()
        if raw:
            try:
                decoded = base64.urlsafe_b64decode(raw.encode("ascii"))
                if len(decoded) >= 32:
                    return decoded
            except Exception:
                pass
            if len(raw.encode("utf-8")) >= 32:
                return hashlib.sha256(raw.encode("utf-8")).digest()

    key = secrets.token_bytes(32)
    encoded = base64.urlsafe_b64encode(key).decode("ascii")
    # Write atomically with restrictive permissions
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (encoded + "\n").encode("ascii"))
    finally:
        os.close(fd)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return key


class MediaURLSigner:
    """Mints and verifies HMAC-SHA256 signed URLs for WhatsApp media attachments.

    Primary format (v2, content-addressed by SHA-256 of bytes):
        {public_url}/media/h/{content_hash}/{sig}/wa_{hash[:12]}{ext}[?exp=...]
    Because URLs are keyed by content hash, the same photo referenced in multiple
    chats always produces the exact same canonical URL and revoking that hash
    immediately invalidates it everywhere.

    Legacy format (v1, per message_id) remains verifiable for existing links.
    """

    def __init__(
        self,
        *,
        public_url: str,
        key_path: Path | str | None = None,
        secret: str | None = None,
        ttl_seconds: int = 0,
    ) -> None:
        self.public_url = public_url.strip().rstrip("/")
        self.key_path = Path(key_path or DEFAULT_MEDIA_KEY_PATH).expanduser()
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._lock = threading.Lock()
        self._content_sources: dict[str, list[tuple[int, bool]]] = {}
        if secret:
            self._key = hashlib.sha256(secret.encode("utf-8")).digest()
        else:
            self._key = _load_or_create_key(self.key_path)

    def reset_key(self) -> None:
        """Rotate the persisted signing key, immediately invalidating all prior media URLs."""
        if self.key_path.exists():
            self.key_path.unlink()
        self._key = _load_or_create_key(self.key_path)

    def register_content_source(
        self,
        content_hash: str,
        *,
        message_id: int,
        is_thumbnail: bool = False,
    ) -> None:
        """Remember a (message_id, is_thumbnail) source for a content_hash in memory."""
        if not is_valid_content_hash(content_hash):
            return
        pair = (int(message_id), bool(is_thumbnail))
        with self._lock:
            lst = self._content_sources.setdefault(content_hash, [])
            if pair not in lst:
                lst.insert(0, pair)

    def lookup_content_sources(self, content_hash: str) -> list[tuple[int, bool]]:
        with self._lock:
            return list(self._content_sources.get(content_hash, ()))

    # --- Content-addressed (v2) signing & verification ---

    def _compute_content_sig(self, *, content_hash: str, exp: int) -> str:
        payload = f"v2:{content_hash}:{exp}".encode("ascii")
        digest = hmac.new(self._key, payload, hashlib.sha256).digest()
        # 192 bits (24 bytes -> 32 URL-safe base64 chars): unforgeable & compact
        return base64.urlsafe_b64encode(digest[:24]).rstrip(b"=").decode("ascii")

    def mint_content_url(
        self,
        *,
        content_hash: str,
        filename: str | None = None,
        mime_type: str | None = None,
        thumbnail: bool = False,
        ttl_seconds: int | None = None,
    ) -> tuple[str, str | None]:
        """Return (canonical_content_signed_url, expires_at_iso_or_none)."""
        if not is_valid_content_hash(content_hash):
            raise ValueError("content_hash must be a 64-character lowercase hex SHA-256 digest")
        eff_ttl = self.ttl_seconds if ttl_seconds is None else max(0, int(ttl_seconds))
        exp = int(time.time()) + eff_ttl if eff_ttl > 0 else 0
        sig = self._compute_content_sig(content_hash=content_hash, exp=exp)
        safe_name = content_media_filename(
            content_hash, mime_type=mime_type, filename=filename, thumbnail=thumbnail
        )
        url = f"{self.public_url}/media/h/{content_hash}/{sig}/{safe_name}"

        if exp > 0:
            url = f"{url}?{urlencode({'exp': str(exp)})}"

        expires_iso = (
            datetime.fromtimestamp(exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            if exp > 0
            else None
        )
        return url, expires_iso

    def verify_content(
        self,
        *,
        content_hash: str,
        sig: str,
        exp: int | None = None,
    ) -> tuple[bool, str | None]:
        """Verify a content-addressed v2 signed media URL."""
        if not is_valid_content_hash(content_hash):
            return False, "Invalid content hash"
        if not sig:
            return False, "Missing signature"

        eff_exp = int(exp) if exp is not None else 0
        if self.ttl_seconds > 0 and eff_exp <= 0:
            return False, "Expiration parameter required"
        if eff_exp > 0 and eff_exp < int(time.time()):
            return False, "Media URL has expired"

        expected = self._compute_content_sig(content_hash=content_hash, exp=eff_exp)
        if not hmac.compare_digest(sig, expected):
            return False, "Invalid signature"
        return True, None

    # --- Legacy per-message (v1) signing & verification ---

    def _compute_sig(self, *, message_id: int, thumbnail: bool, exp: int) -> str:
        payload = f"v1:{message_id}:{1 if thumbnail else 0}:{exp}".encode("ascii")
        digest = hmac.new(self._key, payload, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest[:24]).rstrip(b"=").decode("ascii")

    def mint_url(
        self,
        *,
        message_id: int,
        filename: str | None = None,
        mime_type: str | None = None,
        thumbnail: bool = False,
        ttl_seconds: int | None = None,
    ) -> tuple[str, str | None]:
        """Mint a legacy per-message v1 signed URL."""
        eff_ttl = self.ttl_seconds if ttl_seconds is None else max(0, int(ttl_seconds))
        exp = int(time.time()) + eff_ttl if eff_ttl > 0 else 0
        sig = self._compute_sig(message_id=message_id, thumbnail=thumbnail, exp=exp)
        safe_name = safe_media_filename(
            filename, message_id=message_id, mime_type=mime_type, thumbnail=thumbnail
        )
        url = f"{self.public_url}/media/{message_id}/{sig}/{safe_name}"

        params: dict[str, str] = {}
        if exp > 0:
            params["exp"] = str(exp)
        if thumbnail:
            params["thumb"] = "1"
        if params:
            url = f"{url}?{urlencode(params)}"

        expires_iso = (
            datetime.fromtimestamp(exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            if exp > 0
            else None
        )
        return url, expires_iso

    def verify(
        self,
        *,
        message_id: int,
        sig: str,
        thumbnail: bool = False,
        exp: int | None = None,
    ) -> tuple[bool, str | None]:
        """Verify a legacy per-message v1 signed media URL."""
        if not sig:
            return False, "Missing signature"

        eff_exp = int(exp) if exp is not None else 0
        if self.ttl_seconds > 0 and eff_exp <= 0:
            return False, "Expiration parameter required"
        if eff_exp > 0 and eff_exp < int(time.time()):
            return False, "Media URL has expired"

        expected = self._compute_sig(message_id=message_id, thumbnail=thumbnail, exp=eff_exp)
        if not hmac.compare_digest(sig, expected):
            return False, "Invalid signature"
        return True, None
