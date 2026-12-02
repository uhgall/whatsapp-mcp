"""Persistent HMAC-SHA256 signed media URLs for displaying WhatsApp attachments in cloud AI chats."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

DEFAULT_MEDIA_KEY_PATH = Path("~/.config/whatsapp-mcp/media_signing.key").expanduser()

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

    By default (`ttl_seconds=0`), signed URLs do not expire and persist across server
    restarts via a local 0600 key file, so embedded photos stay accessible indefinitely
    in chat histories while remaining non-enumerable and instantly revocable via key rotation.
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
        if secret:
            self._key = hashlib.sha256(secret.encode("utf-8")).digest()
        else:
            self._key = _load_or_create_key(self.key_path)

    def reset_key(self) -> None:
        """Rotate the persisted signing key, immediately invalidating all prior media URLs."""
        if self.key_path.exists():
            self.key_path.unlink()
        self._key = _load_or_create_key(self.key_path)

    def _compute_sig(self, *, message_id: int, thumbnail: bool, exp: int) -> str:
        payload = f"v1:{message_id}:{1 if thumbnail else 0}:{exp}".encode("ascii")
        digest = hmac.new(self._key, payload, hashlib.sha256).digest()
        # 192 bits (24 bytes -> 32 URL-safe base64 chars): unforgeable & compact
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
        """Return (signed_url, expires_at_iso_or_none)."""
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
        """Verify a signed media URL. Returns (is_valid, error_reason)."""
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
