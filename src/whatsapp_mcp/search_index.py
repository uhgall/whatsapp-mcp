"""Sidecar FTS5 search index over live WhatsApp ChatStorage (never writes to WhatsApp DBs)."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from whatsapp_mcp.digest_store import DigestSource
from whatsapp_mcp.db import looks_like_blob, sanitize_whatsapp_text
from whatsapp_mcp.limits import (
    SEARCH_INDEX_BATCH,
    SEARCH_INDEX_RECONCILE_S,
    SEARCH_INDEX_REFRESH_S,
)

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_INDEX_PATH = Path("~/.config/whatsapp-mcp/search_index.sqlite").expanduser()

# Bump when the FTS table layout or tokenizer changes; mismatches trigger a full rebuild.
SCHEMA_VERSION = "3"

_BATCH_SIZE = SEARCH_INDEX_BATCH
_REFRESH_INTERVAL_SECONDS = SEARCH_INDEX_REFRESH_S
_RECONCILE_INTERVAL_SECONDS = SEARCH_INDEX_RECONCILE_S

_SOURCE_FILTER = "cs.ZREMOVED = 0 AND cs.ZSESSIONTYPE != 3"
_SOURCE_SELECT = """
    SELECT m.Z_PK, m.ZCHATSESSION, m.ZMESSAGEDATE, m.ZMESSAGETYPE,
           m.ZSTARRED, m.ZTEXT, mi.ZTITLE, {fields}
    FROM ZWAMESSAGE m
    JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
    LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
    {join}
    WHERE {source_filter}
"""


def resolve_search_index_path(explicit: str | Path | None = None) -> Path | None:
    """Pick the index location: explicit arg > env > next to the audit DB > default. None = disabled."""
    if os.environ.get("WHATSAPP_MCP_SEARCH_INDEX", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("WHATSAPP_MCP_SEARCH_INDEX_DB")
    if env_path:
        return Path(env_path).expanduser()
    audit_env = os.environ.get("WHATSAPP_MCP_AUDIT_LOG_DB")
    if audit_env:
        return Path(audit_env).expanduser().parent / "search_index.sqlite"
    return DEFAULT_SEARCH_INDEX_PATH


class MessageSearchIndex:
    """Incremental FTS5 index of message text + media captions.

    The index holds a plaintext copy of message bodies, so the file is kept at 0600.
    New messages are appended by ``sync``; edits, deletions, starring and removed
    chats are applied by ``reconcile``. ``start_background`` runs both periodically.
    """

    def __init__(self, db_path: str | Path | None = None, *, digests: DigestSource | None = None) -> None:
        self.digests = digests
        self._select = _SOURCE_SELECT.format(
            fields=(
                "dc.short, dc.original, dc.translation"
                if digests
                else "NULL AS short, NULL AS original, NULL AS translation"
            ),
            join=digests.join if digests else "",
            source_filter=_SOURCE_FILTER,
        )
        self.db_path = Path(db_path or DEFAULT_SEARCH_INDEX_PATH).expanduser()
        if not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.db_path.parent, 0o700)
            except OSError:
                pass
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._init_db()
        self._secure_files()

    # ------------------------------------------------------------------ storage

    def _secure_files(self) -> None:
        # SQLite creates -wal/-shm with the main file's mode, so this only matters for pre-existing files.
        for path in (self.db_path, Path(f"{self.db_path}-wal"), Path(f"{self.db_path}-shm")):
            try:
                if path.exists():
                    os.chmod(path, 0o600)
            except OSError:
                pass

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(self._open()) as conn:
            with conn:
                yield conn

    @contextmanager
    def _source(self, chat_db_path: Path) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(f"file:{chat_db_path}?mode=ro", uri=True, timeout=5.0)) as src:
            src.row_factory = sqlite3.Row
            src.execute("PRAGMA query_only = ON")
            src.execute("PRAGMA busy_timeout = 5000")
            if self.digests:
                self.digests.attach(src)
            yield src

    def _init_db(self) -> None:
        with self._db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            identity = self.digests.identity if self.digests else ""
            if (
                self._get_meta(conn, "schema_version") != SCHEMA_VERSION
                or self._get_meta(conn, "digest_source") != identity
            ):
                conn.execute("DROP TABLE IF EXISTS msg_fts")
                conn.execute("DELETE FROM meta")
                self._set_meta(conn, "schema_version", SCHEMA_VERSION)
                self._set_meta(conn, "digest_source", identity)
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5(
                    body,
                    chat_id UNINDEXED,
                    message_date UNINDEXED,
                    message_type UNINDEXED,
                    starred UNINDEXED,
                    tokenize = 'unicode61 remove_diacritics 2'
                )
                """
            )

    @staticmethod
    def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @staticmethod
    def _indexable_body(text: str | None, title: str | None) -> str:
        parts: list[str] = []
        for raw in (text, title):
            cleaned = sanitize_whatsapp_text(raw if isinstance(raw, str) else None)
            if cleaned and cleaned.strip() and not looks_like_blob(cleaned):
                parts.append(cleaned.strip())
        if len(parts) == 2 and parts[0] == parts[1]:
            parts = parts[:1]
        return "\n".join(parts)

    @classmethod
    def _row_payload(cls, r: sqlite3.Row) -> tuple[Any, ...] | None:
        body = "\n".join(part for part in (
            cls._indexable_body(r["ZTEXT"],r["ZTITLE"]),r["short"],r["original"],r["translation"]
        ) if part)
        if not body:
            return None
        return (
            int(r["Z_PK"]),
            body,
            int(r["ZCHATSESSION"]),
            float(r["ZMESSAGEDATE"] or 0),
            int(r["ZMESSAGETYPE"] or 0),
            1 if r["ZSTARRED"] else 0,
        )

    @staticmethod
    def _insert(conn: sqlite3.Connection, payload: list[tuple[Any, ...]]) -> None:
        conn.executemany(
            "INSERT INTO msg_fts(rowid, body, chat_id, message_date, message_type, starred) VALUES (?, ?, ?, ?, ?, ?)",
            payload,
        )

    # ------------------------------------------------------------------ state

    @property
    def ready(self) -> bool:
        """True once a full initial build has completed (persisted across restarts)."""
        try:
            with self._db() as conn:
                return self._get_meta(conn, "build_complete") == "1"
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------ sync

    def sync(self, chat_db_path: Path, *, max_batches: int | None = None, blocking: bool = True) -> dict[str, Any]:
        """Append ChatStorage rows newer than the last indexed Z_PK.

        With ``blocking=False`` returns ``{"status": "busy"}`` instead of waiting for
        another sync/reconcile to finish (used on the search hot path).
        """
        chat_db_path = Path(chat_db_path)
        if not chat_db_path.exists():
            return {"status": "missing_source", "indexed": 0}
        if not self._lock.acquire(blocking=blocking):
            return {"status": "busy", "indexed": 0}
        try:
            return self._sync_locked(chat_db_path, max_batches=max_batches)
        finally:
            self._lock.release()

    def _sync_locked(self, chat_db_path: Path, *, max_batches: int | None) -> dict[str, Any]:
        t0 = time.perf_counter()
        indexed = 0
        rebuilt = False
        exhausted = False

        with self._db() as idx, self._source(chat_db_path) as src:
            last_pk = int(self._get_meta(idx, "last_pk") or "0")
            src_max = int(
                src.execute(
                    f"""
                    SELECT COALESCE(MAX(m.Z_PK), 0) AS mx
                    FROM ZWAMESSAGE m JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                    WHERE {_SOURCE_FILTER}
                    """
                ).fetchone()["mx"]
            )

            # ChatStorage was restored or recreated (primary keys went backwards): start over.
            if last_pk > src_max:
                idx.execute("DELETE FROM msg_fts")
                self._set_meta(idx, "build_complete", "0")
                last_pk = 0
                rebuilt = True

            if self.digests:
                # A digest may arrive after the message was indexed. Re-index only changed
                # links, including previously empty captions. Never cap matching messages.
                revision = int(self._get_meta(idx, "digest_revision") or 0)
                high = src.execute("SELECT coalesce(max(revision),0) FROM media_cache.message_digests").fetchone()[
                    0
                ]
                if high > revision and last_pk:
                    changes = src.execute(
                        f"{self._select} AND dl.revision > ? AND dl.revision <= ? AND m.Z_PK <= ?",
                        (revision, high, last_pk),
                    )
                    while rows := changes.fetchmany(_BATCH_SIZE):
                        idx.executemany("DELETE FROM msg_fts WHERE rowid=?", [(r["Z_PK"],) for r in rows])
                        self._insert(idx, [p for r in rows if (p := self._row_payload(r)) is not None])
                self._set_meta(idx, "digest_revision", str(high))

            batches = 0
            while max_batches is None or batches < max_batches:
                batches += 1
                rows = src.execute(
                    f"{self._select} AND m.Z_PK > ? ORDER BY m.Z_PK ASC LIMIT ?",
                    (last_pk, _BATCH_SIZE),
                ).fetchall()
                if rows:
                    payload = [p for p in (self._row_payload(r) for r in rows) if p is not None]
                    if payload:
                        self._insert(idx, payload)
                        indexed += len(payload)
                    last_pk = int(rows[-1]["Z_PK"])
                    self._set_meta(idx, "last_pk", str(last_pk))
                if len(rows) < _BATCH_SIZE:
                    exhausted = True
                    break
                idx.commit()

            if exhausted:
                self._set_meta(idx, "build_complete", "1")
            self._set_meta(idx, "synced_at", str(time.time()))

        return {
            "status": "ok",
            "indexed": indexed,
            "last_pk": last_pk,
            "rebuilt": rebuilt,
            "complete": exhausted,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    def reconcile(self, chat_db_path: Path) -> dict[str, Any]:
        """Apply edits, deletions, starring changes and removed chats to already-indexed rows."""
        chat_db_path = Path(chat_db_path)
        if not chat_db_path.exists():
            return {"status": "missing_source"}
        with self._lock:
            return self._reconcile_locked(chat_db_path)

    def _reconcile_locked(self, chat_db_path: Path) -> dict[str, Any]:
        t0 = time.perf_counter()
        added = updated = deleted = 0
        with self._db() as idx, self._source(chat_db_path) as src:
            last_pk = int(self._get_meta(idx, "last_pk") or "0")
            lo = 0
            while lo < last_pk:
                rows = src.execute(
                    f"{self._select} AND m.Z_PK > ? AND m.Z_PK <= ? ORDER BY m.Z_PK ASC LIMIT ?",
                    (lo, last_pk, _BATCH_SIZE),
                ).fetchall()
                hi = int(rows[-1]["Z_PK"]) if len(rows) == _BATCH_SIZE else last_pk

                desired: dict[int, tuple[Any, ...]] = {}
                for r in rows:
                    p = self._row_payload(r)
                    if p is not None:
                        desired[p[0]] = p
                current = {
                    int(r["rowid"]): (r["body"], int(r["starred"] or 0))
                    for r in idx.execute(
                        "SELECT rowid, body, starred FROM msg_fts WHERE rowid > ? AND rowid <= ?",
                        (lo, hi),
                    )
                }

                stale = [pk for pk in current if pk not in desired]
                deleted += len(stale)
                inserts: list[tuple[Any, ...]] = []
                star_updates: list[tuple[int, int]] = []
                for pk, p in desired.items():
                    cur = current.get(pk)
                    if cur is None:
                        inserts.append(p)
                        added += 1
                    elif cur[0] != p[1]:
                        stale.append(pk)
                        inserts.append(p)
                        updated += 1
                    elif cur[1] != p[5]:
                        star_updates.append((p[5], pk))
                        updated += 1

                if stale:
                    idx.executemany("DELETE FROM msg_fts WHERE rowid = ?", [(pk,) for pk in stale])
                if inserts:
                    self._insert(idx, inserts)
                if star_updates:
                    idx.executemany("UPDATE msg_fts SET starred = ? WHERE rowid = ?", star_updates)
                idx.commit()
                lo = hi

            self._set_meta(idx, "reconciled_at", str(time.time()))

        return {
            "status": "ok",
            "added": added,
            "updated": updated,
            "deleted": deleted,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # ------------------------------------------------------------------ background

    def start_background(
        self,
        chat_db_path: Path,
        *,
        refresh_interval: float = _REFRESH_INTERVAL_SECONDS,
        reconcile_interval: float = _RECONCILE_INTERVAL_SECONDS,
    ) -> None:
        """Build (if needed) and keep the index fresh on a daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def _run() -> None:
            last_reconcile = 0.0
            while not self._stop.is_set():
                try:
                    info = self.sync(chat_db_path)
                    if info.get("indexed"):
                        logger.info("Search index: +%s messages (%s ms)", info["indexed"], info.get("duration_ms"))
                    if time.monotonic() - last_reconcile >= reconcile_interval:
                        rec = self.reconcile(chat_db_path)
                        last_reconcile = time.monotonic()
                        if rec.get("added") or rec.get("updated") or rec.get("deleted"):
                            logger.info("Search index reconciled: %s", rec)
                except Exception:
                    logger.warning("Search index refresh failed", exc_info=True)
                self._stop.wait(refresh_interval)

        self._thread = threading.Thread(target=_run, name="whatsapp-mcp-search-index", daemon=True)
        self._thread.start()

    def stop_background(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    # ------------------------------------------------------------------ query

    @staticmethod
    def build_fts_match(query: str, *, exact_phrase: bool = False) -> str | None:
        """Convert a user query into a safe FTS5 MATCH expression.

        Each whitespace-separated term becomes a quoted prefix query (``"invoic"*``), so
        FTS operators in user input are inert and partial words still match.
        """
        q = (query or "").strip()
        if not q:
            return None

        def quote(term: str) -> str:
            return '"' + term.replace('"', '""') + '"'

        if exact_phrase:
            return quote(q) if any(c.isalnum() for c in q) else None
        parts = [quote(t) + "*" for t in q.split() if any(c.isalnum() for c in t)]
        return " AND ".join(parts) if parts else None

    def search_ids(
        self,
        query: str,
        *,
        exact_phrase: bool = False,
        sort: str = "recent",
        chat_id: int | None = None,
        after_apple: float | None = None,
        before_apple: float | None = None,
        message_type_codes: tuple[int, ...] | None = None,
        starred_only: bool = False,
        limit: int = 30,
        offset: int = 0,
    ) -> list[int] | None:
        """Return matching message_ids, or None if the query cannot use FTS."""
        match = self.build_fts_match(query, exact_phrase=exact_phrase)
        if match is None:
            return None

        where = ["msg_fts MATCH ?"]
        params: list[Any] = [match]
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(chat_id)
        if after_apple is not None:
            where.append("message_date >= ?")
            params.append(after_apple)
        if before_apple is not None:
            where.append("message_date <= ?")
            params.append(before_apple)
        if message_type_codes:
            where.append(f"message_type IN ({','.join('?' for _ in message_type_codes)})")
            params.extend(message_type_codes)
        if starred_only:
            where.append("starred = 1")

        order = "rank, message_date DESC" if sort == "relevance" else "message_date DESC"
        sql = f"""
            SELECT rowid AS message_id FROM msg_fts
            WHERE {" AND ".join(where)}
            ORDER BY {order}, rowid DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        try:
            with self._db() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            logger.warning("FTS search failed (%s); caller should fall back to LIKE", exc)
            return None
        return [int(r["message_id"]) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._db() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM msg_fts").fetchone()["c"]
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        return {
            "path": str(self.db_path),
            "document_count": int(count),
            "last_pk": int(meta.get("last_pk") or 0),
            "ready": meta.get("build_complete") == "1",
            "synced_at": float(meta["synced_at"]) if meta.get("synced_at") else None,
            "reconciled_at": float(meta["reconciled_at"]) if meta.get("reconciled_at") else None,
        }
