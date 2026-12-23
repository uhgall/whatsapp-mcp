"""Build, cache and attach short chat summaries and searchable media records."""

from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from whatsapp_mcp.db import (
    MediaAttachment,
    WhatsAppRepository,
    resize_image_for_preview,
)
from whatsapp_mcp.digest_extract import (
    audio_format_from_mime,
    classify_attachment,
    clip_is_one_second,
    extract_pdf_text,
    extract_video_frame,
    list_zip_members,
    mime_for_zip_member,
    text_for_zip_member,
    zip_listing_text,
)
from whatsapp_mcp.digest_prompts import (
    DIGEST_PROMPT_VERSION,
    bounded_short,
    build_messages,
    extract_json_object,
    normalize_language_name,
    validate_summary,
)
from whatsapp_mcp.digest_store import DEFAULT_DIGEST_DB_PATH, DigestStore
from whatsapp_mcp.digest_upload import UploadTooLarge, check_upload_size, prepare_upload
from whatsapp_mcp.digest_worker import DigestWorker, claim
from whatsapp_mcp.limits import (
    DIGEST_CHAT_LANGUAGE_DEFAULT,
    DIGEST_IMAGE_TIMEOUT_S,
    DIGEST_LONG_MAX_TOKENS,
    DIGEST_LONG_TIMEOUT_S,
    DIGEST_MAX_BYTES,
    DIGEST_MIN_BYTES,
    DIGEST_SHORT_WORDS_DEFAULT,
    DIGEST_SHORT_WORDS_MAX,
    DIGEST_SHORT_WORDS_MIN,
    DIGEST_STICKER_MAX_TOKENS,
    DIGEST_TEXT_CHUNK_CHARS,
    DIGEST_TEXT_MAX_CHARS,
    DIGEST_TIMEOUT_S_DEFAULT,
    DIGEST_TIMEOUT_S_MIN,
    DIGEST_ZIP_MEMBER_LIMIT,
)
from whatsapp_mcp.media_urls import sha256_bytes, sha256_file
from whatsapp_mcp.openrouter import DEFAULT_DIGEST_MODEL, OpenRouterClient

DEFAULT_SHORT_WORDS = DIGEST_SHORT_WORDS_DEFAULT
DEFAULT_MAX_BYTES = DIGEST_MAX_BYTES


@dataclass(frozen=True)
class DigestConfig:
    model: str = DEFAULT_DIGEST_MODEL
    short_words: int = DEFAULT_SHORT_WORDS
    max_bytes: int = DEFAULT_MAX_BYTES
    db_path: Path = DEFAULT_DIGEST_DB_PATH
    timeout_s: float = DIGEST_TIMEOUT_S_DEFAULT

    @classmethod
    def from_env(cls) -> DigestConfig:
        # Prefer SHORT_WORDS; fall back to legacy TARGET_TOKENS (~1.3 tokens/word heuristic).
        if os.environ.get("WHATSAPP_MCP_DIGEST_SHORT_WORDS"):
            short_words = int(os.environ["WHATSAPP_MCP_DIGEST_SHORT_WORDS"])
        elif os.environ.get("WHATSAPP_MCP_DIGEST_TARGET_TOKENS"):
            short_words = max(
                DIGEST_SHORT_WORDS_MIN, int(int(os.environ["WHATSAPP_MCP_DIGEST_TARGET_TOKENS"]) / 1.3)
            )
        else:
            short_words = DEFAULT_SHORT_WORDS
        max_bytes = int(os.environ.get("WHATSAPP_MCP_DIGEST_MAX_BYTES") or DEFAULT_MAX_BYTES)
        model = (os.environ.get("WHATSAPP_MCP_DIGEST_MODEL") or DEFAULT_DIGEST_MODEL).strip()
        db = os.environ.get("WHATSAPP_MCP_DIGEST_DB")
        timeout = float(os.environ.get("WHATSAPP_MCP_DIGEST_TIMEOUT_S") or DIGEST_TIMEOUT_S_DEFAULT)
        path = Path(db).expanduser() if db else DEFAULT_DIGEST_DB_PATH
        audit_env = os.environ.get("WHATSAPP_MCP_AUDIT_LOG_DB")
        if db is None and audit_env:
            path = Path(audit_env).expanduser().parent / "digests.sqlite"
        return cls(
            model=model or DEFAULT_DIGEST_MODEL,
            short_words=max(DIGEST_SHORT_WORDS_MIN, min(short_words, DIGEST_SHORT_WORDS_MAX)),
            max_bytes=max(DIGEST_MIN_BYTES, max_bytes),
            db_path=path,
            timeout_s=max(DIGEST_TIMEOUT_S_MIN, timeout),
        )


class MediaDigester:
    """Digest a WhatsApp attachment through OpenRouter."""

    def __init__(
        self,
        repo: WhatsAppRepository,
        *,
        client: OpenRouterClient | None = None,
        config: DigestConfig | None = None,
        store: DigestStore | None = None,
    ) -> None:
        self.repo = repo
        self.config = config or DigestConfig.from_env()
        self.client = client or OpenRouterClient()
        self.store = store or DigestStore(self.config.db_path)
        self.worker = DigestWorker(self)

    def start_background(self, **kwargs: Any) -> None:
        self.worker.start_background(**kwargs)

    def stop_background(self, **kwargs: Any) -> None:
        self.worker.stop_background(**kwargs)

    def scan_once(self) -> dict[str, Any]:
        return self.worker.scan_once()

    def backfill_newest(self, *, limit: int = 10) -> dict[str, Any]:
        return self.worker.backfill_newest(limit=limit)

    def lookup(self, message_id: int) -> dict[str, Any] | None:
        return self.store.get_by_message_id(message_id, model=self.config.model)

    def _apply_cached(
        self,
        media: dict[str, Any],
        rec: dict[str, Any],
        *,
        include_long: bool,
    ) -> None:
        media.pop("digest_status", None)
        media["digest"] = rec["short"]
        members = rec.get("zip_members") or []
        if members:
            media["zip_members"] = [
                {
                    "path": member.get("path"),
                    "from_zip": True,
                    "digest": member.get("short"),
                    **({"digest_detail": member.get("long")} if include_long and member.get("long") else {}),
                    **({"note": member.get("note")} if member.get("note") else {}),
                }
                for member in members
            ]
        if include_long:
            media["digest_detail"] = rec["long"]

    def attach_to_messages(
        self,
        messages: list[dict[str, Any]] | None,
        *,
        include_long: bool = False,
    ) -> None:
        """Attach digests that are already stored. Does not call the model."""
        if not messages:
            return
        ids = [m["message_id"] for m in messages if m.get("media") and m.get("message_id") is not None]
        if not ids:
            return
        cached = self.store.get_many_by_message_ids(ids, model=self.config.model)
        for m in messages:
            media = m.get("media")
            mid = m.get("message_id")
            if not isinstance(media, dict) or mid is None:
                continue
            rec = cached.get(mid)
            if rec:
                self._apply_cached(media, rec, include_long=include_long)

    def attach_to_result(self, result: dict[str, Any], *, include_long: bool = False) -> dict[str, Any]:
        """Attach stored digests to a tool result that contains a ``messages`` list (or nested groups)."""
        if "messages" in result and isinstance(result["messages"], list):
            self.attach_to_messages(result["messages"], include_long=include_long)
        chats = result.get("chats")
        if isinstance(chats, list):
            for chat in chats:
                if isinstance(chat, dict) and isinstance(chat.get("messages"), list):
                    self.attach_to_messages(chat["messages"], include_long=include_long)
        for key in ("before", "after"):
            if isinstance(result.get(key), list):
                self.attach_to_messages(result[key], include_long=include_long)
        if isinstance(result.get("target"), dict) and result["target"].get("media"):
            self.attach_to_messages([result["target"]], include_long=include_long)
        return result

    def digest(
        self,
        message_id: int,
        *,
        short_words: int | None = None,
        force: bool = False,
        focus: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.config
        words = max(
            DIGEST_SHORT_WORDS_MIN,
            min(int(short_words if short_words is not None else cfg.short_words), DIGEST_SHORT_WORDS_MAX),
        )
        model_id = (model or cfg.model).strip() or DEFAULT_DIGEST_MODEL

        attachment = self.repo.get_media(
            message_id=message_id,
            thumbnail=False,
            allow_thumbnail_fallback=False,
            max_bytes=cfg.max_bytes,
            hard_max_bytes=cfg.max_bytes,
            read_data=False,
        )
        if attachment.status == "not_downloaded":
            return {
                "status": "not_downloaded",
                "message_id": message_id,
                "note": attachment.note,
                "remediation": "Open the chat in WhatsApp Desktop and tap the attachment so it downloads locally.",
            }
        if attachment.status == "no_media":
            return {"status": "no_media", "message_id": message_id, "note": attachment.note}
        if attachment.status == "too_large":
            return {
                "status": "too_large",
                "message_id": message_id,
                "size_bytes": attachment.size_bytes,
                "max_bytes": cfg.max_bytes,
                "note": attachment.note,
            }
        if attachment.status != "ok":
            return {"status": attachment.status, "message_id": message_id, "note": attachment.note}
        if attachment.size_bytes is not None and attachment.size_bytes > cfg.max_bytes:
            return {
                "status": "too_large",
                "message_id": message_id,
                "size_bytes": attachment.size_bytes,
                "max_bytes": cfg.max_bytes,
                "note": (
                    f"Attachment size ({attachment.size_bytes:,} bytes) exceeds digest max "
                    f"({cfg.max_bytes:,} bytes). Raise WHATSAPP_MCP_DIGEST_MAX_BYTES if needed."
                ),
            }

        kind = classify_attachment(
            mime=attachment.mime_type,
            filename=attachment.filename,
            message_type=attachment.message_type,
        )
        if kind == "other":
            return {"status": "unsupported", "message_id": message_id, "note": "Unsupported attachment type."}
        try:
            hint = getattr(self.repo, "chat_language_hint", None)
            language = (
                normalize_language_name(hint(attachment.chat_id))
                if callable(hint) and attachment.chat_id
                else DIGEST_CHAT_LANGUAGE_DEFAULT
            )
            job = DigestJob(model_id, language, words, force, (focus or "").strip(), words == cfg.short_words)
            return self._process(attachment, kind, job)
        except UploadTooLarge as exc:
            return {
                "status": "too_large",
                "reason": "upload_too_large",
                "message_id": message_id,
                "note": str(exc),
            }
        except Exception as exc:
            return {
                "status": "failed",
                "message_id": message_id,
                "model": model_id,
                "kind": kind,
                "error": str(exc),
                "note": str(exc),
            }

    def _process(
        self,
        attachment: MediaAttachment,
        kind: str,
        job: DigestJob,
        *,
        archive: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        mid = attachment.message_id if archive is None else None
        if attachment.data is None and not attachment.local_path:
            raise ValueError("Attachment bytes unavailable")
        digest_hash = (
            sha256_bytes(attachment.data)
            if attachment.data is not None
            else sha256_file(Path(attachment.local_path))
        )
        frame = (
            kind == "video"
            and attachment.message_type == "gif"
            and clip_is_one_second(getattr(attachment, "duration_seconds", None))
            and attachment.local_path
        )
        input_kind = "gif_frame" if frame else kind
        with claim(self.store.db_path, digest_hash, kind == "zip"):
            if job.cacheable and not job.force:
                cached = self.store.get(
                    content_hash=digest_hash, model=job.model, language=job.language, input_kind=input_kind
                )
                if cached:
                    if mid is not None:
                        self.store.link(mid, cached)
                    return {
                        **cached,
                        "message_id": mid,
                        "filename": attachment.filename,
                        "size_bytes": attachment.size_bytes,
                        "mime_type": attachment.mime_type,
                    }
            if not self.client.configured:
                raise ValueError("Set OPENROUTER_API_KEY to generate digests.")
            data = (
                attachment.data if attachment.data is not None else Path(attachment.local_path).read_bytes()
            )
            if not data or sha256_bytes(data) != digest_hash or len(data) > self.config.max_bytes:
                raise ValueError("Attachment changed during processing or exceeds the size limit.")
            if kind == "zip":
                fields = self._zip(attachment, data, job)
            else:
                fields = self._summarize(attachment, data, kind, job, bool(frame), archive, path)
            short, original, translation = fields["short"], fields["original"], fields.get("translation", "")
            long = original + ("\n\nTranslation:\n" + translation if translation else "")
            record = {
                **fields,
                "message_id": mid,
                "content_hash": digest_hash,
                "kind": kind,
                "input_kind": input_kind,
                "model": job.model,
                "prompt_version": DIGEST_PROMPT_VERSION,
                "language": job.language,
                "short_words": job.words,
                "short_rendered": short,
                "long_rendered": long,
                "long": long,
                "filename": attachment.filename,
                "mime_type": attachment.mime_type,
                "size_bytes": len(data),
                "created_at": time.time(),
                "status": "digested",
                "cached": False,
            }
            if job.cacheable:
                self.store.put(record)
            return record

    def _summarize(
        self,
        attachment: MediaAttachment,
        data: bytes,
        kind: str,
        job: DigestJob,
        frame: bool,
        archive: str | None,
        path: str | None,
    ) -> dict[str, Any]:
        name = attachment.filename or "unnamed"
        mime = (attachment.mime_type or "application/octet-stream").split(";")[0]
        source = None
        if kind in {"document", "text"}:
            source = getattr(attachment, "text_content", None) or text_for_zip_member(name, mime, data)
            if not source or not source.strip() or getattr(attachment, "text_truncated", False):
                raise ValueError("No complete extractable text in this document.")
        elif kind == "pdf":
            source = extract_pdf_text(data)
        upload_bytes = None
        if source is None and not frame:
            prepared, target_mime = prepare_upload(data, kind, mime)
            if len(prepared) < len(data):
                upload_bytes = len(prepared)
                data, mime = prepared, target_mime
                if mime in {"audio/flac", "image/webp"}:
                    name += "." + mime.split("/")[1]
        if kind == "image" and mime == "image/heic":
            data, mime, _ = resize_image_for_preview(data, mime, max_dimension=2048)
            mime = mime or "image/jpeg"
        prompt_kind = kind
        while True:
            if frame:
                data = extract_video_frame(Path(attachment.local_path))
                prompt_kind, mime = "image", "image/jpeg"
            try:
                fields = self._complete(job, prompt_kind, name, mime, data, source, archive, path)
                if frame:
                    fields["frame_only"] = True
                    fields["original"] = "[Single video frame]\n" + fields["original"]
                if prompt_kind == "transcript":
                    fields["audio_path"] = "stt_then_digest"
                elif kind == "audio" and upload_bytes:
                    fields["audio_path"] = "wav_to_flac"
                if upload_bytes:
                    fields.update(upload_bytes=upload_bytes, upload_mime=mime)
                return fields
            except Exception as exc:
                if prompt_kind == "video" and "too short" in str(exc).lower() and attachment.local_path:
                    frame = True
                    continue
                if prompt_kind == "audio" and _looks_like_audio_modality_error(str(exc)):
                    source = self.client.transcribe(
                        audio_b64=base64.b64encode(data).decode("ascii"),
                        audio_format=audio_format_from_mime(mime, name),
                        timeout_s=max(self.config.timeout_s, DIGEST_LONG_TIMEOUT_S),
                    )
                    prompt_kind = "transcript"
                    continue
                raise

    def _complete(
        self,
        job: DigestJob,
        kind: str,
        name: str,
        mime: str,
        data: bytes,
        source: str | None,
        archive: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        """Validate every chunk before publishing anything. Keep extracted originals byte-for-byte as text."""
        if source is not None and (not source.strip() or len(source) > DIGEST_TEXT_MAX_CHARS):
            raise ValueError("Empty document or extracted text exceeds the digestion limit.")
        chunks = _text_chunks(source) if source is not None else [None]
        encoded = None
        if source is None:
            check_upload_size(job.model, mime, len(data))
            encoded = base64.b64encode(data).decode("ascii")
        details: list[str] = []
        translations: list[str] = []
        summaries: list[str] = []
        languages = [job.language]
        stats = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "latency_ms": 0.0}
        for i, chunk in enumerate(chunks, 1):
            messages = build_messages(
                kind=kind,
                name=name,
                mime=mime,
                size_bytes=len(data),
                short_words=job.words,
                language=job.language,
                text_content=chunk,
                focus=job.focus,
                from_zip=archive is not None,
                zip_name=archive,
                zip_path=path,
                audio_b64=encoded if kind == "audio" else None,
                audio_format=audio_format_from_mime(mime, name) if kind == "audio" else None,
                data_url=f"data:{mime};base64,{encoded}" if encoded and kind != "audio" else None,
            )
            if len(chunks) > 1:
                messages[1]["content"] = (
                    f"Part {i} of {len(chunks)}. Summarize this part briefly.\n" + messages[1]["content"]
                )
            result = self.client.chat(
                model=job.model,
                messages=messages,
                max_tokens=DIGEST_STICKER_MAX_TOKENS if kind == "sticker" else DIGEST_LONG_MAX_TOKENS,
                temperature=0.1,
                json_mode=True,
                reasoning_effort=None,
                timeout_s=max(
                    self.config.timeout_s,
                    DIGEST_IMAGE_TIMEOUT_S if kind in {"image", "sticker"} else DIGEST_LONG_TIMEOUT_S,
                ),
            )
            if result.finish_reason not in (None, "stop", "end_turn"):
                raise ValueError(f"Incomplete digest (finish_reason={result.finish_reason})")
            raw = extract_json_object(result.text or "")
            detected = validate_summary(raw, kind=kind, language=job.language, extracted=chunk is not None)
            summaries.append(bounded_short(raw["short"], job.words))
            if chunk is None:
                details.append(raw["long"].strip())
            translation = raw["translation"]
            for language in detected:
                if language not in languages:
                    languages.append(language)
            if translation.strip():
                translations.append(translation.strip())
            for key in stats:
                stats[key] += getattr(result, key, 0) or 0
        return {
            **stats,
            "languages": languages,
            "prompt_kind": kind,
            "extracted": source is not None,
            "resolved_model": result.model or job.model,
            "system_prompt": messages[0]["content"],
            "short": bounded_short(" ".join(summaries), job.words),
            "original": source if source is not None else "\n".join(details),
            "translation": "\n".join(translations),
        }

    def _zip(self, attachment: MediaAttachment, data: bytes, job: DigestJob) -> dict[str, Any]:
        members = list_zip_members(data)
        name = attachment.filename or "archive.zip"
        if len(members) > DIGEST_ZIP_MEMBER_LIMIT:
            return {
                **self._complete(job, "zip", name, "application/zip", data, zip_listing_text(members)),
                "zip_members": [],
            }
        stored = []
        stats = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "latency_ms": 0.0}
        languages = [job.language]
        for entry in members:
            path = entry["path"]
            item: dict[str, Any] = {"path": path, "from_zip": True}
            stored.append(item)
            if "skipped" in entry:
                item["note"] = entry["skipped"]
                continue
            payload = entry["data"]
            mime = mime_for_zip_member(path, payload)
            kind = classify_attachment(mime=mime, filename=path, message_type="document")
            if kind == "zip":
                item["note"] = zip_listing_text(list_zip_members(payload, listing_only=True))
                continue
            if kind == "other" or not payload:
                item["note"] = "Unsupported or empty file"
                continue
            child = replace(
                attachment,
                filename=Path(path).name,
                mime_type=mime,
                message_type="document",
                size_bytes=len(payload),
                data=payload,
                local_path=None,
                text_content=None,
                text_truncated=False,
            )
            record = self._process(child, kind, job, archive=name, path=path)
            item.update(
                {k: record[k] for k in ("content_hash", "short", "long", "system_prompt", "resolved_model")}
            )
            for language in record["languages"]:
                if language not in languages:
                    languages.append(language)
            if not record["cached"]:
                for key in stats:
                    stats[key] += record[key]
        short = " · ".join(f"{m['path']} — {m.get('short') or m.get('note')}" for m in stored)
        long = "\n\n".join(f"{m['path']}\n{m.get('long') or m.get('note')}" for m in stored)
        return {
            **stats,
            "languages": languages,
            "zip_members": stored,
            "prompt_kind": "zip_members",
            "short": bounded_short(short or f"{name} (0)", job.words),
            "original": long or name,
        }


@dataclass(frozen=True)
class DigestJob:
    model: str
    language: str
    words: int
    force: bool
    focus: str
    default_budget: bool

    @property
    def cacheable(self) -> bool:
        return not self.focus and self.default_budget


def _text_chunks(text: str) -> list[str]:
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + DIGEST_TEXT_CHUNK_CHARS)
        if end < len(text):
            newline = text.rfind("\n", start + DIGEST_TEXT_CHUNK_CHARS // 2, end)
            if newline != -1:
                end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _looks_like_audio_modality_error(message: str) -> bool:
    lower = message.lower()
    return any(
        term in lower
        for term in (
            "input_audio",
            "modality",
            "modalities",
            "unsupported content",
            "does not support audio",
            "unsupported audio",
        )
    )
