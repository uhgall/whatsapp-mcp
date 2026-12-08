"""Weekly size-gated backups of WhatsApp Desktop ChatStorage.sqlite."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from whatsapp_mcp.db import resolve_db_dir

BACKUP_NAME_RE = re.compile(
    r"^ChatStorage-(\d{4}-\d{2}-\d{2}T\d{6}Z)\.sqlite$"
)
DEFAULT_KEEP = 3


@dataclass(frozen=True)
class BackupResult:
    action: str  # created | skipped_shrink | skipped_missing | error
    source_path: str
    source_size_bytes: int
    backup_path: str | None = None
    backup_size_bytes: int | None = None
    previous_backup_path: str | None = None
    previous_backup_size_bytes: int | None = None
    kept: list[str] | None = None
    removed: list[str] | None = None
    message: str = ""


def default_backup_dir(repo_root: Path | None = None) -> Path:
    if repo_root is None:
        # src/whatsapp_mcp/backup.py → repo root is parents[2]
        repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.get("WHATSAPP_MCP_BACKUP_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (repo_root / "local" / "backups" / "chatstorage").resolve()


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _list_backups(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    items = [p for p in backup_dir.iterdir() if p.is_file() and BACKUP_NAME_RE.match(p.name)]
    # Newest first (timestamp is sortable in the filename).
    return sorted(items, key=lambda p: p.name, reverse=True)


def _sqlite_backup(source: Path, dest: Path) -> None:
    """Consistent snapshot via SQLite's online backup API (safe while WhatsApp is open)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    # URI read-only open; backup API still works and won't write to the source.
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30.0)
    try:
        dst = sqlite3.connect(str(tmp), timeout=30.0)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    tmp.replace(dest)


def backup_chat_storage(
    *,
    source_db: Path | None = None,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_KEEP,
    force: bool = False,
    timestamp: str | None = None,
) -> BackupResult:
    """Copy ChatStorage.sqlite into backup_dir if it did not shrink vs the latest backup.

    Keeps at most ``keep`` successful backups (newest retained).
    """
    if source_db is None:
        source_db = resolve_db_dir() / "ChatStorage.sqlite"
    else:
        source_db = Path(source_db).expanduser().resolve()

    if backup_dir is None:
        backup_dir = default_backup_dir()
    else:
        backup_dir = Path(backup_dir).expanduser().resolve()

    keep = max(1, int(keep))
    source_size = _file_size(source_db)

    if not source_db.is_file():
        return BackupResult(
            action="skipped_missing",
            source_path=str(source_db),
            source_size_bytes=source_size,
            message=f"Source database not found: {source_db}",
        )

    existing = _list_backups(backup_dir)
    previous = existing[0] if existing else None
    previous_size = _file_size(previous) if previous else None

    if (
        not force
        and previous is not None
        and previous_size is not None
        and source_size < previous_size
    ):
        return BackupResult(
            action="skipped_shrink",
            source_path=str(source_db),
            source_size_bytes=source_size,
            previous_backup_path=str(previous),
            previous_backup_size_bytes=previous_size,
            kept=[str(p) for p in existing[:keep]],
            message=(
                f"Skipped backup: source ({source_size:,} bytes) is smaller than "
                f"latest backup {previous.name} ({previous_size:,} bytes). "
                "Refusing to overwrite history with a shrunk database."
            ),
        )

    stamp = timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    if not BACKUP_NAME_RE.match(f"ChatStorage-{stamp}.sqlite"):
        return BackupResult(
            action="error",
            source_path=str(source_db),
            source_size_bytes=source_size,
            message=f"Invalid backup timestamp {stamp!r}; expected YYYY-MM-DDTHHMMSSZ",
        )
    dest = backup_dir / f"ChatStorage-{stamp}.sqlite"
    try:
        _sqlite_backup(source_db, dest)
    except sqlite3.Error as exc:
        return BackupResult(
            action="error",
            source_path=str(source_db),
            source_size_bytes=source_size,
            previous_backup_path=str(previous) if previous else None,
            previous_backup_size_bytes=previous_size,
            message=f"SQLite backup failed: {exc}",
        )

    backup_size = _file_size(dest)
    manifest = {
        "created_at": stamp,
        "source_path": str(source_db),
        "source_size_bytes": source_size,
        "backup_path": str(dest),
        "backup_size_bytes": backup_size,
        "previous_backup_path": str(previous) if previous else None,
        "previous_backup_size_bytes": previous_size,
        "forced": force,
    }
    dest.with_suffix(".sqlite.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(dest, 0o600)
        os.chmod(dest.with_suffix(".sqlite.json"), 0o600)
    except OSError:
        pass

    remaining = _list_backups(backup_dir)
    removed: list[str] = []
    for stale in remaining[keep:]:
        removed.append(str(stale))
        try:
            stale.unlink(missing_ok=True)
            stale.with_suffix(".sqlite.json").unlink(missing_ok=True)
        except OSError:
            pass

    kept = _list_backups(backup_dir)
    return BackupResult(
        action="created",
        source_path=str(source_db),
        source_size_bytes=source_size,
        backup_path=str(dest),
        backup_size_bytes=backup_size,
        previous_backup_path=str(previous) if previous else None,
        previous_backup_size_bytes=previous_size,
        kept=[str(p) for p in kept],
        removed=removed,
        message=f"Created backup {dest.name} ({backup_size:,} bytes); keeping {len(kept)} of max {keep}.",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backup WhatsApp Desktop ChatStorage.sqlite (skip if shrunk; keep last N).",
    )
    parser.add_argument(
        "--db-dir",
        default=os.environ.get("WHATSAPP_DB_DIR"),
        help="WhatsApp container directory containing ChatStorage.sqlite",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="Destination directory (default: local/backups/chatstorage)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=int(os.environ.get("WHATSAPP_MCP_BACKUP_KEEP", str(DEFAULT_KEEP))),
        help=f"Number of backups to retain (default: {DEFAULT_KEEP})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Backup even if the source is smaller than the latest backup",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print result as JSON",
    )
    args = parser.parse_args(argv)

    source = None
    if args.db_dir:
        source = resolve_db_dir(args.db_dir) / "ChatStorage.sqlite"

    result = backup_chat_storage(
        source_db=source,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        keep=args.keep,
        force=args.force,
    )
    payload = asdict(result)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(result.message, file=sys.stderr if result.action != "created" else sys.stdout)
        if result.action == "created" and result.backup_path:
            print(result.backup_path)

    if result.action == "error":
        return 1
    if result.action == "skipped_missing":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
