"""Local digest cache. Only current message links participate in reads and search."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from whatsapp_mcp.db import _escape_like
from whatsapp_mcp.digest_prompts import DIGEST_PROMPT_VERSION, normalize_language_name
from whatsapp_mcp.limits import DIGEST_CHAT_LANGUAGE_DEFAULT

DEFAULT_DIGEST_DB_PATH = Path("~/.config/whatsapp-mcp/digests.sqlite").expanduser()
_ERROR_DETAIL_CHARS = 2000


@dataclass(frozen=True)
class DigestSource:
    """One read-only join shared by live LIKE queries and the incremental FTS index."""

    db_path: Path
    model: str

    @property
    def identity(self) -> str:
        return f"{self.db_path.resolve()}:{self.db_path.stat().st_ino}:{self.model}:{DIGEST_PROMPT_VERSION}"

    def attach(self, conn: sqlite3.Connection) -> None:
        conn.execute("ATTACH DATABASE ? AS media_cache", (self.db_path.resolve().as_uri() + "?mode=ro",))
        conn.create_function("active_digest_model", 0, lambda: self.model, deterministic=True)

    join = f"""
        LEFT JOIN media_cache.message_digests dl
            ON dl.message_id=m.Z_PK AND dl.model=active_digest_model()
        LEFT JOIN media_cache.digest_cache dc
            ON dc.id=dl.cache_id AND dc.prompt_version={DIGEST_PROMPT_VERSION}
    """


class DigestStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path or DEFAULT_DIGEST_DB_PATH)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.db_path.exists():
            self.db_path.touch(mode=0o600, exist_ok=True)
        self.db_path.chmod(0o600)
        with closing(self._connect()) as conn:
            # Keep pre-v8 data intact. It has neither source provenance nor a trustworthy
            # completion flag. Never advertise those rows as current transcripts.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS digest_cache (
                    id INTEGER PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    language TEXT NOT NULL,
                    input_kind TEXT NOT NULL,
                    prompt_version INTEGER NOT NULL,
                    short TEXT NOT NULL,
                    original TEXT NOT NULL,
                    translation TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    UNIQUE(content_hash, model, language, input_kind)
                );
                CREATE TABLE IF NOT EXISTS message_digests (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    cache_id INTEGER NOT NULL REFERENCES digest_cache(id),
                    UNIQUE(message_id, model)
                );
                CREATE INDEX IF NOT EXISTS digest_lookup ON message_digests(cache_id);
            """)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS digest_skips (
                    message_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    retry_after REAL,
                    PRIMARY KEY (message_id, model)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS error_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    source TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    detail TEXT,
                    message_id INTEGER,
                    handled INTEGER NOT NULL DEFAULT 0,
                    handled_at REAL,
                    handled_by TEXT,
                    model TEXT,
                    duplicate_of INTEGER,
                    occurrence_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS error_log_fingerprint ON error_log(fingerprint, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS error_log_open ON error_log(handled, last_seen DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS error_log_message ON error_log(message_id) WHERE handled=0")
            self._upgrade_errors(conn)

    @staticmethod
    def _upgrade_errors(conn: sqlite3.Connection) -> None:
        """Split historical multi-message groups and reconcile proven recoveries only once."""
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if "handled_by" in {row["name"] for row in conn.execute("PRAGMA table_info(error_log)")}:
                return
            conn.execute("ALTER TABLE error_log ADD COLUMN handled_by TEXT")
            conn.execute("ALTER TABLE error_log ADD COLUMN model TEXT")
            conn.execute("UPDATE error_log SET handled_by='manual' WHERE handled=1")
            # Old errors lack a model. Only a linked, current, completed digest created
            # after that occurrence is evidence of recovery. Older caches are untouched.
            conn.execute(
                """
                UPDATE error_log AS e SET handled=1, handled_at=s.saved_at, handled_by='digest'
                FROM (
                    SELECT l.message_id, MAX(json_extract(d.metadata, '$.created_at')) AS saved_at
                    FROM message_digests l JOIN digest_cache d ON l.cache_id=d.id
                    WHERE d.prompt_version=? AND d.short<>'' AND d.original<>''
                      AND json_valid(d.metadata) AND json_type(d.metadata, '$.created_at') IN ('integer','real')
                    GROUP BY l.message_id
                ) AS s
                WHERE e.source='digest' AND e.handled=0 AND e.message_id=s.message_id
                  AND e.created_at < s.saved_at
                """,
                (DIGEST_PROMPT_VERSION,),
            )
            # Group by the original incident too, so manual closures remain separate.
            conn.execute("""
                WITH groups AS MATERIALIZED (
                    SELECT id, MIN(id) OVER g AS root, COUNT(*) OVER g AS n, MAX(created_at) OVER g AS latest
                    FROM error_log WHERE source='digest'
                    WINDOW g AS (PARTITION BY COALESCE(duplicate_of,id),message_id,handled)
                )
                UPDATE error_log AS e
                SET duplicate_of=NULLIF(g.root,e.id),
                    occurrence_count=CASE WHEN g.root=e.id THEN g.n ELSE 1 END,
                    last_seen=CASE WHEN g.root=e.id THEN g.latest ELSE e.created_at END
                FROM groups g WHERE g.id=e.id
            """)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _record(row: sqlite3.Row) -> dict[str, Any]:
        meta = json.loads(row["metadata"])
        kind = meta["kind"]
        short, original, translation = row["short"], row["original"], row["translation"]
        detail = original + ("\n\nTranslation:\n" + translation if translation else "")
        return {
            **meta,
            "content_hash": row["content_hash"],
            "model": row["model"],
            "input_kind": row["input_kind"],
            "prompt_version": row["prompt_version"],
            "message_id": row["message_id"],
            "language": row["language"],
            "short": short,
            "long": detail,
            "original": original,
            "translation": translation,
            "short_fields": {"kind": kind, "text": short},
            "long_fields": {"kind": kind, "text": detail},
            "short_rendered": short,
            "long_rendered": detail,
            "cached": True,
            "status": "cached",
        }

    def get(
        self,
        *,
        content_hash: str,
        model: str,
        language: str = DIGEST_CHAT_LANGUAGE_DEFAULT,
        input_kind: str | None = None,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT d.*, NULL AS message_id FROM digest_cache d
                WHERE content_hash=? AND model=? AND language=? AND prompt_version=?
                  AND (? IS NULL OR input_kind=?) LIMIT 1
            """,
                (content_hash, model, language, DIGEST_PROMPT_VERSION, input_kind, input_kind),
            ).fetchone()
        return self._record(row) if row else None

    def get_by_message_id(self, message_id: int, *, model: str | None = None) -> dict[str, Any] | None:
        return self.get_many_by_message_ids([message_id], model=model).get(message_id)

    def get_many_by_message_ids(
        self, message_ids: list[int], *, model: str | None = None
    ) -> dict[int, dict[str, Any]]:
        if not message_ids:
            return {}
        out: dict[int, dict[str, Any]] = {}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT l.message_id,d.* FROM message_digests l JOIN digest_cache d ON d.id=l.cache_id
                WHERE l.message_id IN (SELECT value FROM json_each(?)) AND d.prompt_version=?
                    AND (? IS NULL OR l.model=?) ORDER BY l.revision DESC
            """,
                (json.dumps(message_ids), DIGEST_PROMPT_VERSION, model, model),
            )
            for row in rows:
                mid = row["message_id"]
                if mid not in out:
                    out[mid] = self._record(row)
        return out

    def previous_versions(self, ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        """Unverified pre-v8 results for downloaded files in the local viewer only."""
        if not ids:
            return {}
        with closing(self._connect()) as conn:
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(digests)")}
            if not {"model", "message_id", "short_rendered", "long_rendered"} <= columns:
                return {}
            links = {r["name"] for r in conn.execute("PRAGMA table_info(digest_links)")}
            version = "d.prompt_version" if "prompt_version" in columns else "1"
            language = "d.language" if "language" in columns else "NULL"
            fields = f"""d.model, {version} AS prompt_version, {language} AS language,
                        d.short_rendered AS short, d.long_rendered AS long"""
            direct = f"""SELECT d.message_id, {fields} FROM digests d
                         WHERE d.message_id IN (SELECT value FROM json_each(:ids))"""
            if {"model", "message_id", "content_hash"} <= links and "content_hash" in columns:
                match_language = "AND d.language=l.language" if "language" in columns & links else ""
                direct += f"""
                    AND NOT EXISTS (SELECT 1 FROM digest_links l
                        WHERE l.message_id=d.message_id AND l.model=d.model)
                    UNION ALL
                    SELECT l.message_id, {fields} FROM digest_links l
                    JOIN digests d ON d.model=l.model AND d.content_hash=l.content_hash {match_language}
                    WHERE l.message_id IN (SELECT value FROM json_each(:ids))
                """
            records: dict[int, list[dict[str, Any]]] = {}
            for row in conn.execute(direct + " ORDER BY prompt_version DESC", {"ids": json.dumps(ids)}):
                records.setdefault(row["message_id"], []).append(dict(row))
            return records

    def search_message_ids(self, query: str, *, model: str, exact_phrase: bool = False) -> list[int]:
        """Substring fallback. Filter and paginate only after merging with the message source."""
        if not query.strip() or not model:
            return []
        terms = [query.strip()] if exact_phrase else query.split()
        where = " AND ".join(
            [
                "(d.short LIKE ? ESCAPE '\\' OR d.original LIKE ? ESCAPE '\\' OR d.translation LIKE ? ESCAPE '\\')"
            ]
            * len(terms)
        )
        params = [f"%{_escape_like(term)}%" for term in terms for _ in range(3)]
        with closing(self._connect()) as conn:
            return [
                r[0]
                for r in conn.execute(
                    f"""
                SELECT l.message_id FROM message_digests l JOIN digest_cache d ON d.id=l.cache_id
                WHERE l.model=? AND d.prompt_version=? AND {where}
            """,
                    [model, DIGEST_PROMPT_VERSION, *params],
                )
            ]

    @staticmethod
    def _key(record: dict[str, Any]) -> tuple[str, ...]:
        return (
            record["content_hash"],
            record["model"],
            normalize_language_name(record.get("language")),
            record.get("input_kind") or record["kind"],
        )

    @staticmethod
    def _link(conn: sqlite3.Connection, mid: int, model: str, cache_id: int, *, current: bool = True) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO message_digests(message_id,model,cache_id) VALUES(?,?,?)",
            (mid, model, cache_id),
        )
        conn.execute("DELETE FROM digest_skips WHERE message_id=? AND model=?", (mid, model))
        if current:
            conn.execute(
                """
                UPDATE error_log SET handled=1, handled_at=?, handled_by='digest'
                WHERE source='digest' AND message_id=? AND (model=? OR model IS NULL) AND handled=0
                """,
                (time.time(), mid, model),
            )

    def link(self, message_id: int, record: dict[str, Any]) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT d.id, d.prompt_version, l.cache_id AS previous
                FROM digest_cache d LEFT JOIN message_digests l ON l.message_id=? AND l.model=d.model
                WHERE d.content_hash=? AND d.model=? AND d.language=? AND d.input_kind=?
                """,
                (message_id, *self._key(record)),
            ).fetchone()
            # Reading an already linked digest cannot resolve a failed refresh or a manual reopen.
            if row and row["prompt_version"] == DIGEST_PROMPT_VERSION and row["id"] != row["previous"]:
                self._link(conn, message_id, record["model"], row["id"])

    def put(self, record: dict[str, Any]) -> None:
        meta = {
            k: record[k]
            for k in (
                "kind",
                "short_words",
                "tokens_in",
                "tokens_out",
                "cost_usd",
                "latency_ms",
                "resolved_model",
                "system_prompt",
                "languages",
                "zip_members",
                "prompt_kind",
                "extracted",
                "audio_path",
                "upload_bytes",
                "upload_mime",
                "frame_only",
            )
            if k in record
        }
        meta["created_at"] = record.get("created_at") or time.time()
        with closing(self._connect()) as conn, conn:
            version = record.get("prompt_version") or DIGEST_PROMPT_VERSION
            row = conn.execute(
                """
                INSERT INTO digest_cache(content_hash,model,language,input_kind,prompt_version,short,original,translation,metadata)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(content_hash, model, language, input_kind) DO UPDATE SET
                    prompt_version=excluded.prompt_version, short=excluded.short, original=excluded.original,
                    translation=excluded.translation, metadata=excluded.metadata
                RETURNING id
            """,
                (
                    *self._key(record),
                    version,
                    record["short_rendered"],
                    record.get("original", record["long_rendered"]),
                    record.get("translation") or "",
                    json.dumps(meta, ensure_ascii=False),
                ),
            ).fetchone()
            # A forced refresh affects every message sharing this file. Assign fresh
            # revisions so the text index can update those messages incrementally.
            conn.execute(
                """
                INSERT OR REPLACE INTO message_digests(message_id,model,cache_id)
                SELECT message_id,model,cache_id FROM message_digests WHERE cache_id=?
            """,
                (row["id"],),
            )
            if record.get("message_id") is not None:
                self._link(
                    conn, record["message_id"], record["model"], row["id"],
                    current=version == DIGEST_PROMPT_VERSION,
                )

    def covered(self, ids: list[int], model: str) -> set[int]:
        """Check background coverage without loading full transcripts, prompts and ZIPs."""
        with closing(self._connect()) as conn:
            return {
                r[0]
                for r in conn.execute(
                    """
                SELECT l.message_id FROM message_digests l JOIN digest_cache d ON d.id=l.cache_id
                WHERE l.model=? AND d.prompt_version=? AND l.message_id IN (SELECT value FROM json_each(?))
            """,
                    (model, DIGEST_PROMPT_VERSION, json.dumps(ids)),
                )
            }

    def active_skips(self, message_ids: list[int], *, model: str) -> dict[int, str]:
        """Message ids that should not be retried yet (backoff still running)."""
        ids = [int(i) for i in message_ids if i is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        now = time.time()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT message_id, reason FROM digest_skips
                WHERE model = ? AND message_id IN ({placeholders})
                  AND reason IN ('error','failed','retry','upload_too_large')
                  AND retry_after > ?
                """,
                [model, *ids, now],
            ).fetchall()
        return {int(row["message_id"]): row["reason"] for row in rows}

    def skip(
        self,
        message_id: int,
        model: str,
        reason: str,
        *,
        retry_after: float | None,
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO digest_skips(message_id, model, reason, retry_after)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(message_id, model) DO UPDATE SET
                    reason = excluded.reason,
                    retry_after = excluded.retry_after
                """,
                (int(message_id), model, reason, retry_after),
            )
            conn.commit()

    def record_error(
        self,
        *,
        source: str,
        summary: str,
        fingerprint: str,
        detail: str | None = None,
        message_id: int | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Group retries of the same failure for a single message, source and model."""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            primary = conn.execute(
                """
                SELECT id FROM error_log
                WHERE fingerprint=? AND source=? AND message_id IS ? AND model IS ?
                  AND duplicate_of IS NULL AND handled=0
                ORDER BY id LIMIT 1
                """,
                (fingerprint, source, message_id, model),
            ).fetchone()
            primary_id = int(primary["id"]) if primary else None
            cur = conn.execute(
                """
                INSERT INTO error_log(
                    created_at, last_seen, source, fingerprint, summary, detail, message_id, model, duplicate_of
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now, now, source, fingerprint, summary, detail, message_id, model, primary_id),
            )
            result = {"id": int(cur.lastrowid or 0), "duplicate": primary_id is not None}
            if primary_id is not None:
                conn.execute(
                    """
                    UPDATE error_log SET last_seen=?, occurrence_count=occurrence_count+1 WHERE id=?
                    """,
                    (now, primary_id),
                )
                result["duplicate_of"] = primary_id
            conn.commit()
            return result

    def list_errors(self, *, handled: bool | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Primary rows only. Duplicates are nested under the first occurrence."""
        limit = max(1, min(int(limit), 200))
        where = ["duplicate_of IS NULL"]
        params: list[Any] = []
        if handled is True:
            where.append("handled = 1")
        elif handled is False:
            where.append("handled = 0")
        params.append(limit)
        sql = f"""
            SELECT * FROM error_log
            WHERE {' AND '.join(where)}
            ORDER BY last_seen DESC
            LIMIT ?
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            dupes_by_primary: dict[int, list[dict[str, Any]]] = {}
            if rows:
                ids = [int(row["id"]) for row in rows]
                placeholders = ",".join("?" * len(ids))
                for dupe in conn.execute(
                    f"""
                    SELECT id, duplicate_of, created_at, message_id, detail
                    FROM error_log
                    WHERE duplicate_of IN ({placeholders})
                    ORDER BY id DESC
                    """,
                    ids,
                ):
                    parent = int(dupe["duplicate_of"])
                    bucket = dupes_by_primary.setdefault(parent, [])
                    if len(bucket) < 12:
                        bucket.append(
                            {
                                "id": int(dupe["id"]),
                                "created_at": dupe["created_at"],
                                "message_id": dupe["message_id"],
                                "detail": dupe["detail"],
                            }
                        )
        return [self._error_row(row, dupes_by_primary.get(int(row["id"]), [])) for row in rows]

    @staticmethod
    def _error_row(row: sqlite3.Row, dupes: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": row["created_at"],
            "last_seen": row["last_seen"],
            "source": row["source"],
            "summary": (
                describe_digest_error(row["summary"])[0]
                if row["summary"].startswith("OpenRouter HTTP 413") else row["summary"]
            ),
            "detail": dupes[0]["detail"] if dupes else row["detail"],
            "message_id": row["message_id"],
            "handled": bool(row["handled"]),
            "handled_at": row["handled_at"],
            "handled_by": row["handled_by"],
            "occurrence_count": int(row["occurrence_count"] or 1),
            "dupes": dupes,
        }

    def set_handled(self, error_id: int, handled: bool) -> bool:
        """Mark a primary error and its duplicates. Passing a duplicate id marks the group."""
        now = time.time() if handled else None
        flag = 1 if handled else 0
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, duplicate_of FROM error_log WHERE id = ?",
                (int(error_id),),
            ).fetchone()
            if row is None:
                return False
            primary_id = int(row["duplicate_of"] or row["id"])
            conn.execute(
                """
                UPDATE error_log
                SET handled = ?, handled_at = ?, handled_by = ?
                WHERE id = ? OR duplicate_of = ?
                """,
                (flag, now, "manual" if handled else None, primary_id, primary_id),
            )
            conn.commit()
        return True


def describe_digest_error(message: str) -> tuple[str, str]:
    """Stable summary and fingerprint so the same failure groups as one error."""
    text = (message or "").strip()
    lower = text.lower()
    if "http 413" in lower or "exceeded limit on max bytes per data-uri" in lower:
        return "Encoded attachment exceeded the provider’s upload limit", "digest:upload_size"
    if "expecting" in lower or (
        "json" in lower and ("delimiter" in lower or "decode" in lower or "did not contain a json" in lower)
    ):
        return "Model reply was not valid JSON", "digest:json"
    if "too short" in lower:
        return "Video file is too short to digest", "digest:video_too_short"
    if "timed out" in lower or "timeout" in lower:
        return "Model request timed out", "digest:timeout"
    if "illegal" in lower and "image" in lower:
        return "Model rejected the image", "digest:bad_image"
    if "no extractable text" in lower:
        return "Document had no extractable text", "digest:no_text"
    if "could not read a frame" in lower:
        return "Could not read a frame from a short video", "digest:frame"
    if "cut off" in lower or "truncated" in lower:
        return "Model reply was cut off before it finished", "digest:truncated"
    if "could not read chatstorage" in lower:
        return "Digest scan could not read ChatStorage", "digest:scan"
    if "background pass failed" in lower:
        return "Digest background pass failed", "digest:tick"
    collapsed = re.sub(r"\b\d+\b", "#", lower)
    collapsed = re.sub(r"\s+", " ", collapsed)[:160]
    fingerprint = hashlib.sha256(collapsed.encode()).hexdigest()[:12]
    return (text[:240] or "Digest failed"), f"digest:{fingerprint}"


def _error_excerpt(raw: str | None) -> str:
    text = (raw or "").strip()
    if len(text) <= _ERROR_DETAIL_CHARS:
        return text
    head = 400
    tail = _ERROR_DETAIL_CHARS - head
    return text[:head] + "\n…\n" + text[-tail:]
