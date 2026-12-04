from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import quote, unquote

from sqlalchemy.engine import make_url


class LiveDatabaseError(RuntimeError):
    pass


@dataclass(frozen=True)
class DatabaseSnapshot:
    server_count: int
    server_names: tuple[str, ...]
    note_count: int


def sqlite_path_from_url(database_url: str) -> Path:
    try:
        url = make_url(database_url)
    except Exception as exc:  # pragma: no cover - defensive parse guard
        raise LiveDatabaseError(f"Invalid SQLite database URL: {exc}") from exc

    if not url.drivername.startswith("sqlite"):
        raise LiveDatabaseError(f"Expected a SQLite database URL, got {url.drivername!r}")

    database = url.database
    if not database or database == ":memory:":
        raise LiveDatabaseError("SQLite database URL must point to a file-backed database")

    return Path(unquote(database)).expanduser()


def _readonly_sqlite_uri(path: Path) -> str:
    return f"file:{quote(str(path))}?mode=ro"


def connect_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(_readonly_sqlite_uri(path), uri=True)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def inspect_live_database(path: Path) -> DatabaseSnapshot:
    if not path.exists():
        raise LiveDatabaseError(f"Live database missing at {path}")
    if not path.is_file():
        raise LiveDatabaseError(f"Live database path is not a file: {path}")

    try:
        with closing(connect_readonly(path)) as conn:
            if not _table_exists(conn, "servers"):
                raise LiveDatabaseError(f"Live database missing servers table at {path}")

            server_columns = _table_columns(conn, "servers")
            if "name" not in server_columns:
                raise LiveDatabaseError(f"Live database servers table missing name column at {path}")

            order_by = "id"
            if "display_order" in server_columns and "id" in server_columns:
                order_by = "display_order, id"
            elif "id" not in server_columns:
                order_by = "name"

            server_names = tuple(
                row[0] for row in conn.execute(f"SELECT name FROM servers ORDER BY {order_by}").fetchall()
            )

            note_count = 0
            if _table_exists(conn, "notes"):
                note_count = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
    except LiveDatabaseError:
        raise
    except sqlite3.DatabaseError as exc:
        raise LiveDatabaseError(f"Live database corrupt or unreadable at {path}") from exc
    except OSError as exc:
        raise LiveDatabaseError(f"Unable to inspect live database at {path}") from exc

    return DatabaseSnapshot(
        server_count=len(server_names),
        server_names=server_names,
        note_count=note_count,
    )


def check_live_database_integrity(path: Path) -> None:
    """Run the full-file PRAGMA integrity_check. It reads every page, so it stays off the startup path."""
    try:
        with closing(connect_readonly(path)) as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as exc:
        raise LiveDatabaseError(f"Live database corrupt or unreadable at {path}") from exc
    if len(rows) != 1 or rows[0][0] != "ok":
        detail = "; ".join(str(row[0]) for row in rows[:5])
        raise LiveDatabaseError(f"Live database corrupt at {path}: {detail}")


# Backup rotation rule: keep the newest `keep` backups of either kind, and also keep every
# pre-schema-change backup younger than PRE_SCHEMA_CHANGE_PROTECTION. Files whose names do not
# match _BACKUP_NAME are never deleted. Only the daily maintenance job rotates; startup never does.
# Rotation also removes temp files older than a day, left behind when a process stopped mid-backup.
PRE_SCHEMA_CHANGE_PROTECTION = timedelta(days=30)
_STALE_TEMP_AGE = timedelta(days=1)
_BACKUP_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"
_PRE_SCHEMA_CHANGE_SUFFIX = "-pre-schema-change"
_BACKUP_NAME = re.compile(rf"^gpu-monitor-(\d{{8}}T\d{{12}}Z)({_PRE_SCHEMA_CHANGE_SUFFIX})?\.db$")


@dataclass(frozen=True)
class BackupFile:
    path: Path
    created_at: datetime
    pre_schema_change: bool


def list_backups(backup_dir: Path) -> list[BackupFile]:
    """Backups this module wrote, oldest first."""
    backups = []
    for path in backup_dir.glob("gpu-monitor-*.db"):
        match = _BACKUP_NAME.match(path.name)
        if match is None:
            continue
        created_at = datetime.strptime(match.group(1), _BACKUP_TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
        backups.append(BackupFile(path, created_at, pre_schema_change=match.group(2) is not None))
    return sorted(backups, key=lambda backup: backup.created_at)


def backup_live_database(source: Path, backup_dir: Path, *, pre_schema_change: bool = False) -> Path:
    if not source.exists():
        raise LiveDatabaseError(f"Live database missing at {source}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime(_BACKUP_TIMESTAMP_FORMAT)
    suffix = _PRE_SCHEMA_CHANGE_SUFFIX if pre_schema_change else ""
    published_path = backup_dir / f"gpu-monitor-{timestamp}{suffix}.db"
    temp_fd, temp_name = tempfile.mkstemp(prefix=".gpu-monitor-", suffix=".db", dir=backup_dir)
    os.close(temp_fd)
    temp_path = Path(temp_name)

    try:
        os.chmod(temp_path, 0o600)
        with closing(connect_readonly(source)) as source_conn, closing(sqlite3.connect(temp_path)) as backup_conn:
            source_conn.backup(backup_conn)
            backup_conn.commit()
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, published_path)
        os.chmod(published_path, 0o600)
    except sqlite3.DatabaseError as exc:
        raise LiveDatabaseError(f"Failed to back up live database at {source}") from exc
    finally:
        if temp_path.exists():
            temp_path.unlink()

    return published_path


def rotate_backups(backup_dir: Path, keep: int, now: datetime | None = None) -> list[Path]:
    """Delete backups outside the rotation rule above and return the deleted paths."""
    if keep < 1:
        raise LiveDatabaseError("Backup retention must be at least 1")
    current = now or datetime.now(timezone.utc)
    backups = list_backups(backup_dir)
    deleted = []
    for backup in backups[:-keep]:
        if backup.pre_schema_change and current - backup.created_at < PRE_SCHEMA_CHANGE_PROTECTION:
            continue
        backup.path.unlink()
        deleted.append(backup.path)
    for temp_path in backup_dir.glob(".gpu-monitor-*.db"):
        modified_at = datetime.fromtimestamp(temp_path.stat().st_mtime, timezone.utc)
        if current - modified_at > _STALE_TEMP_AGE:
            temp_path.unlink()
            deleted.append(temp_path)
    return deleted


def run_database_maintenance(path: Path, backup_dir: Path | None, keep: int) -> Path | None:
    """Daily job: full integrity check, then an online backup and rotation.

    A failed integrity check raises before any backup or rotation, so the existing backups,
    taken while the database was still healthy, are never rotated away by a corrupt copy.
    """
    check_live_database_integrity(path)
    if backup_dir is None:
        return None
    backup = backup_live_database(path, backup_dir)
    rotate_backups(backup_dir, keep)
    return backup


def prepare_live_database(database_url: str, expected_server_count: int) -> DatabaseSnapshot:
    """Cheap structural preflight: servers table and name column, server floor, notes count."""
    path = sqlite_path_from_url(database_url)
    snapshot = inspect_live_database(path)

    if expected_server_count > 0:
        if snapshot.server_count == 0:
            raise LiveDatabaseError(
                f"Live database has 0 registered servers at {path}; expected {expected_server_count}"
            )
        if snapshot.server_count < expected_server_count:
            raise LiveDatabaseError(
                "Live database has "
                f"{snapshot.server_count} registered servers at {path}; expected {expected_server_count}"
            )

    return snapshot
