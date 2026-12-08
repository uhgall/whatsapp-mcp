"""Sidecar FTS5 search index over live WhatsApp ChatStorage (never writes to WhatsApp DBs)."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from whatsapp_mcp.db import looks_like_blob, sanitize_whatsapp_text

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_INDEX_PATH = Path("~/.config/whatsapp-mcp/search_index.sqlite").expanduser()

_BATCH_SIZE = 5_000
_FTS_SPECIAL = re.compile(r'["\*\^\(\)\{\}\[\]\:\-]|OR\b|AND\b|NOT\b|NEAR\b', re.IGNORECASE)


class MessageSearchIndex:
    """Incremental FTS5 index of message text + media captions."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path or DEFAULT_SEARCH_INDEX_PATH).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5(
                    body,
                    chat_id UNINDEXED,
                    message_date UNINDEXED,
                    message_type UNINDEXED,
                    starred UNINDEXED,
                    tokenize = 'unicode61 remove_diacritics 2'
                );
                """
            )

    def _get_meta(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @staticmethod
    def _source_sig(chat_db_path: Path) -> str:
        try:
            st = chat_db_path.stat()
            wal = Path(f"{chat_db_path}-wal")
            wal_mtime = wal.stat().st_mtime if wal.exists() else 0.0
            return f"{st.st_size}:{st.st_mtime_ns}:{wal_mtime}"
        except OSError:
            return "missing"

    @staticmethod
    def _indexable_body(text: str | None, title: str | None) -> str:
        parts: list[str] = []
        for raw in (text, title):
            cleaned = sanitize_whatsapp_text(raw if isinstance(raw, str) else None)
            if cleaned and cleaned.strip() and not looks_like_blob(cleaned):
                parts.append(cleaned.strip())
        # Dedupe when caption was already copied into text
        if len(parts) == 2 and parts[0] == parts[1]:
            parts = parts[:1]
        return "\n".join(parts)

    def ensure_fresh(self, chat_db_path: Path, *, max_batches: int = 40) -> dict[str, Any]:
        """Incrementally sync new ChatStorage rows into the FTS index."""
        chat_db_path = Path(chat_db_path)
        if not chat_db_path.exists():
            return {"status": "missing_source", "indexed": 0}

        source_sig = self._source_sig(chat_db_path)
        t0 = time.perf_counter()
        indexed = 0
        rebuilt = False

        with self._connect() as idx, sqlite3.connect(
            f"file:{chat_db_path}?mode=ro", uri=True, timeout=5.0
        ) as src:
            src.row_factory = sqlite3.Row
            src.execute("PRAGMA query_only = ON")
            src.execute("PRAGMA busy_timeout = 5000")

            stored_sig = self._get_meta(idx, "source_sig")
            last_pk = int(self._get_meta(idx, "last_pk") or "0")

            src_max = src.execute(
                """
                SELECT COALESCE(MAX(m.Z_PK), 0) AS mx
                FROM ZWAMESSAGE m
                JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                WHERE cs.ZREMOVED = 0 AND cs.ZSESSIONTYPE != 3
                """
            ).fetchone()["mx"]

            # Source restored / compacted: rebuild from scratch.
            if last_pk > int(src_max):
                idx.execute("DELETE FROM msg_fts")
                self._set_meta(idx, "last_pk", "0")
                last_pk = 0
                rebuilt = True

            for _ in range(max_batches):
                rows = src.execute(
                    """
                    SELECT m.Z_PK, m.ZCHATSESSION, m.ZMESSAGEDATE, m.ZMESSAGETYPE,
                           m.ZSTARRED, m.ZTEXT, mi.ZTITLE
                    FROM ZWAMESSAGE m
                    JOIN ZWACHATSESSION cs ON m.ZCHATSESSION = cs.Z_PK
                    LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
                    WHERE m.Z_PK > ?
                      AND cs.ZREMOVED = 0
                      AND cs.ZSESSIONTYPE != 3
                    ORDER BY m.Z_PK ASC
                    LIMIT ?
                    """,
                    (last_pk, _BATCH_SIZE),
                ).fetchall()
                if not rows:
                    break

                payload: list[tuple[Any, ...]] = []
                for r in rows:
                    body = self._indexable_body(r["ZTEXT"], r["ZTITLE"])
                    if not body:
                        last_pk = int(r["Z_PK"])
                        continue
                    payload.append(
                        (
                            int(r["Z_PK"]),
                            body,
                            int(r["ZCHATSESSION"]),
                            float(r["ZMESSAGEDATE"] or 0),
                            int(r["ZMESSAGETYPE"] or 0),
                            1 if r["ZSTARRED"] else 0,
                        )
                    )
                    last_pk = int(r["Z_PK"])

                if payload:
                    idx.executemany(
                        """
                        INSERT INTO msg_fts(rowid, body, chat_id, message_date, message_type, starred)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        payload,
                    )
                    indexed += len(payload)

                self._set_meta(idx, "last_pk", str(last_pk))
                if len(rows) < _BATCH_SIZE:
                    break

            self._set_meta(idx, "source_sig", source_sig)
            if stored_sig != source_sig:
                self._set_meta(idx, "synced_at", str(time.time()))
            idx.commit()

        return {
            "status": "ok",
            "indexed": indexed,
            "last_pk": last_pk,
            "rebuilt": rebuilt,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    @staticmethod
    def build_fts_match(query: str, *, exact_phrase: bool = False) -> str | None:
        """Convert a user query into a safe FTS5 MATCH expression."""
        q = (query or "").strip()
        if not q:
            return None
        if exact_phrase:
            return f'"{q.replace(chr(34), chr(34)+chr(34))}"'

        terms = [t for t in q.split() if t]
        if not terms:
            return None
        parts: list[str] = []
        for term in terms:
            # Strip characters that change FTS operator semantics; keep the rest quoted.
            cleaned = _FTS_SPECIAL.sub(" ", term).strip()
            if not cleaned:
                cleaned = term.replace('"', "")
            if not cleaned:
                continue
            parts.append(f'"{cleaned.replace(chr(34), chr(34)+chr(34))}"')
        if not parts:
            return None
        return " AND ".join(parts)

    def search_ids(
        self,
        query: str,
        *,
        exact_phrase: bool = False,
        chat_id: int | None = None,
        after_apple: float | None = None,
        before_apple: float | None = None,
        message_type_codes: tuple[int, ...] | None = None,
        starred_only: bool = False,
        limit: int = 30,
        offset: int = 0,
    ) -> list[int] | None:
        """Return message_ids ranked by FTS, or None if the query cannot use FTS."""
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
            placeholders = ",".join("?" for _ in message_type_codes)
            where.append(f"message_type IN ({placeholders})")
            params.extend(message_type_codes)
        if starred_only:
            where.append("starred = 1")

        sql = f"""
            SELECT rowid AS message_id
            FROM msg_fts
            WHERE {" AND ".join(where)}
            ORDER BY rank, message_date DESC, rowid DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            logger.warning("FTS search failed (%s); caller should fall back to LIKE", exc)
            return None

        return [int(r["message_id"]) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM msg_fts").fetchone()["c"]
            last_pk = self._get_meta(conn, "last_pk")
            synced_at = self._get_meta(conn, "synced_at")
        return {
            "path": str(self.db_path),
            "document_count": int(count),
            "last_pk": int(last_pk or 0),
            "synced_at": float(synced_at) if synced_at else None,
        }
