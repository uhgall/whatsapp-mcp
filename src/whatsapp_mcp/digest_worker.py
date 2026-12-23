"""Scheduling, concurrent duplicate suppression and error recovery for media digests."""

from __future__ import annotations

import fcntl
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from whatsapp_mcp.db import DIGESTABLE_MESSAGE_TYPE_CODES
from whatsapp_mcp.digest_store import _error_excerpt, describe_digest_error
from whatsapp_mcp.limits import (
    DIGEST_BACKFILL_PARALLEL,
    DIGEST_BACKFILL_PER_TYPE,
    DIGEST_FAIL_BACKOFF_S,
    DIGEST_RETRY_BACKOFF_S,
    DIGEST_SCAN_INTERVAL_S,
    DIGEST_START_DELAY_S,
    DIGEST_UPLOAD_RECHECK_S,
)

if TYPE_CHECKING:
    from whatsapp_mcp.digest import MediaDigester

logger = logging.getLogger(__name__)

# Bound the number of lock files across simultaneous HTTP and stdio processes.
# ZIP parents acquire a separate class of locks before processing their children.
_LOCKS = [threading.Lock() for _ in range(80)]


@contextmanager
def claim(db: Path, content_hash: str, archive: bool) -> Iterator[None]:
    value = int(content_hash[:8], 16)
    slot = 64 + value % 16 if archive else value % 64
    directory = db.parent / ".digest-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    with _LOCKS[slot], (directory / str(slot)).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class DigestWorker:
    def __init__(self, digester: MediaDigester) -> None:
        self.digester = digester
        self.repo = digester.repo
        self.store = digester.store
        self.config = digester.config
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _log_digest_error(self, message_id: int | None, message: str, *, raw: str | None = None) -> None:
        summary, fingerprint = describe_digest_error(message)
        detail = message
        excerpt = _error_excerpt(raw) if raw else ""
        if excerpt:
            detail = f"{message}\n\n{excerpt}"
        try:
            self.store.record_error(
                source="digest",
                summary=summary,
                fingerprint=fingerprint,
                detail=detail,
                message_id=message_id,
                model=self.config.model,
            )
        except Exception:
            logger.warning("Could not write digest error log", exc_info=True)
        logger.warning("Digest error message_id=%s: %s", message_id, summary)

    def _digest_one(self, message_id: int) -> dict[str, Any]:
        """Digest one message and record skips. Both short and long are cached together."""
        model = self.config.model
        try:
            result = self.digester.digest(message_id)
        except Exception as exc:
            self.store.skip(message_id, model, "error", retry_after=time.time() + DIGEST_FAIL_BACKOFF_S)
            self._log_digest_error(message_id, str(exc))
            return {"status": "error", "message_id": message_id, "error": str(exc)}
        status = str(result.get("status") or "")
        if status in {"digested", "cached"}:
            logger.info("Background digest %s message_id=%s", status, message_id)
            return {"status": status, "message_id": message_id}
        if status == "failed":
            self.store.skip(message_id, model, "failed", retry_after=time.time() + DIGEST_FAIL_BACKOFF_S)
            self._log_digest_error(
                message_id, str(result.get("error") or "Digest failed"), raw=result.get("raw")
            )
            return {"status": "failed", "message_id": message_id, "error": result.get("error")}
        if result.get("reason") == "upload_too_large":
            # No provider error occurred. Avoid running the same encoder every scan.
            self.store.skip(message_id, model, "upload_too_large", retry_after=time.time() + DIGEST_UPLOAD_RECHECK_S)
        if status in {"unsupported", "too_large", "no_media", "not_downloaded"}:
            return {"status": status, "message_id": message_id}
        if status == "error":
            self._log_digest_error(
                message_id, str(result.get("note") or result.get("error") or "Digest failed")
            )
        self.store.skip(
            message_id, model, status or "retry", retry_after=time.time() + DIGEST_RETRY_BACKOFF_S
        )
        return {"status": status or "retry", "message_id": message_id}

    def _backfill_candidates(self) -> list[int]:
        """Newest downloaded file of each type that has no digest for this model yet."""
        ordered: list[int] = []
        seen: set[int] = set()
        for code in DIGESTABLE_MESSAGE_TYPE_CODES:
            ids = self.repo.list_local_media_message_ids(
                message_type_codes=(code,),
                limit=DIGEST_BACKFILL_PER_TYPE,
            )
            for message_id in ids:
                if message_id not in seen:
                    seen.add(message_id)
                    ordered.append(message_id)
        if not ordered:
            return []
        model = self.config.model
        have = self.store.covered(ordered, model)
        skipped = self.store.active_skips(ordered, model=model)
        return [message_id for message_id in ordered if message_id not in have and message_id not in skipped]

    def scan_once(self) -> dict[str, Any]:
        """Digest the newest files of each type that do not have a digest yet."""
        if not self.background_enabled():
            return {"status": "disabled"}
        if not self.digester.client.configured:
            return {"status": "disabled", "reason": "no_api_key"}
        try:
            pending = self._backfill_candidates()
        except Exception as exc:
            logger.warning("Digest scan could not read ChatStorage", exc_info=True)
            self._log_digest_error(None, f"Digest scan could not read ChatStorage: {exc}")
            return {"status": "error"}
        if not pending:
            return {"status": "idle"}
        workers = max(1, min(DIGEST_BACKFILL_PARALLEL, len(pending)))
        if workers == 1:
            outcomes = [self._digest_one(message_id) for message_id in pending]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(self._digest_one, pending))
        digested = sum(1 for outcome in outcomes if outcome.get("status") in {"digested", "cached"})
        return {"status": "ok", "digested": digested, "considered": len(pending)}

    def backfill_newest(self, *, limit: int = 10) -> dict[str, Any]:
        """Digest the newest local attachments that do not already have a short and long digest."""
        limit = max(1, min(int(limit), 50))
        if not self.digester.client.configured:
            return {"status": "disabled", "reason": "no_api_key", "covered": 0, "results": []}
        ids = self.repo.list_local_media_message_ids(limit=limit)[:limit]
        model = self.config.model
        have = self.store.covered(ids, model)
        results: list[dict[str, Any]] = []
        covered = 0
        for message_id in ids:
            if message_id in have:
                covered += 1
                results.append({"message_id": message_id, "status": "cached"})
                continue
            outcome = self._digest_one(message_id)
            results.append(outcome)
            if outcome.get("status") in {"digested", "cached"}:
                covered += 1
        return {"status": "ok", "covered": covered, "requested": limit, "results": results}

    def start_background(self, *, interval: float = DIGEST_SCAN_INTERVAL_S) -> None:
        """Digest the newest files of each type, then check again for files that appear."""
        if not self.background_enabled():
            logger.info("Background digests disabled (WHATSAPP_MCP_DIGEST_BACKGROUND)")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _run() -> None:
            if self._stop.wait(DIGEST_START_DELAY_S):
                return
            while not self._stop.is_set():
                try:
                    self.scan_once()
                except Exception as exc:
                    logger.warning("Digest background tick failed", exc_info=True)
                    self._log_digest_error(None, f"Digest background pass failed: {exc}")
                if self._stop.wait(interval):
                    return

        self._thread = threading.Thread(target=_run, name="whatsapp-mcp-digest", daemon=True)
        self._thread.start()

    def stop_background(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    @staticmethod
    def background_enabled() -> bool:
        raw = os.environ.get("WHATSAPP_MCP_DIGEST_BACKGROUND", "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}
