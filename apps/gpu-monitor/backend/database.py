from contextlib import closing
import logging
from pathlib import Path
import sqlite3
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

try:
    from .config import get_settings
    from .live_database import (
        DatabaseSnapshot,
        LiveDatabaseError,
        backup_live_database,
        connect_readonly,
        prepare_live_database,
        sqlite_path_from_url,
    )
    from .models import Base
except ImportError:  # pragma: no cover - direct execution fallback
    from config import get_settings
    from live_database import (
        DatabaseSnapshot,
        LiveDatabaseError,
        backup_live_database,
        connect_readonly,
        prepare_live_database,
        sqlite_path_from_url,
    )
    from models import Base

logger = logging.getLogger(__name__)


settings = get_settings()

engine = create_async_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
)

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


# Schema steps init_db applies on top of create_all. pending_schema_changes reads the same
# tables so the startup backup decision cannot drift from what init_db does.
# create_all skips indexes for tables that already exist, so these tables get theirs explicitly.
ADDITIVE_INDEX_TABLES = (
    "power_raw_samples",
    "power_psu_readings",
    "power_rollups",
    "cpu_temperature_observations",
    "gpu_metrics",
    "network_metrics",
)
NOTES_ADDED_COLUMNS = {
    "expires_at": "DATETIME",
    "kind": "TEXT NOT NULL DEFAULT 'memo'",
    "gpu_indices": "TEXT NOT NULL DEFAULT '[]'",
    "priority": "TEXT DEFAULT 'normal'",
    "display_name": "TEXT",
}
NOTES_EXPIRES_AT_INDEX = "ix_notes_expires_at"


def ensure_notes_expiry_schema_sync(conn: Connection) -> None:
    result = conn.execute(text("PRAGMA table_info(notes)"))
    columns = {row[1] for row in result.fetchall()}

    for column, ddl in NOTES_ADDED_COLUMNS.items():
        if column not in columns:
            conn.execute(text(f"ALTER TABLE notes ADD COLUMN {column} {ddl}"))

    conn.execute(text("UPDATE notes SET kind = 'memo' WHERE kind IS NULL OR kind = ''"))
    conn.execute(text("UPDATE notes SET gpu_indices = '[]' WHERE gpu_indices IS NULL OR gpu_indices = ''"))
    conn.execute(text("UPDATE notes SET priority = 'normal' WHERE priority IS NULL OR TRIM(priority) = '' OR priority NOT IN ('normal', 'high', 'urgent')"))
    conn.execute(text("UPDATE notes SET display_name = SUBSTR(TRIM(display_name), 1, 40) WHERE display_name IS NOT NULL"))
    conn.execute(text("UPDATE notes SET display_name = NULL WHERE display_name IS NOT NULL AND display_name = ''"))
    conn.execute(text(f"CREATE INDEX IF NOT EXISTS {NOTES_EXPIRES_AT_INDEX} ON notes (expires_at)"))


def apply_schema_sync(conn: Connection) -> None:
    Base.metadata.create_all(conn)
    for table_name in ADDITIVE_INDEX_TABLES:
        for index in Base.metadata.tables[table_name].indexes:
            index.create(conn, checkfirst=True)
    ensure_notes_expiry_schema_sync(conn)


def pending_schema_changes(conn: sqlite3.Connection) -> list[str]:
    """Tables, columns and indexes that apply_schema_sync would add to this database."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}

    changes = [f"table {name}" for name in Base.metadata.tables if name not in tables]
    for table_name in ADDITIVE_INDEX_TABLES:
        if table_name in tables:
            changes.extend(
                f"index {index.name}"
                for index in Base.metadata.tables[table_name].indexes
                if index.name not in indexes
            )
    if "notes" in tables:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(notes)")}
        changes.extend(f"column notes.{name}" for name in NOTES_ADDED_COLUMNS if name not in columns)
        if NOTES_EXPIRES_AT_INDEX not in indexes:
            changes.append(f"index {NOTES_EXPIRES_AT_INDEX}")
    return changes


def preflight_live_database(
    database_url: str,
    expected_server_count: int,
    backup_dir: Path | None,
) -> DatabaseSnapshot:
    """Startup gate: structural checks, then a blocking backup only when init_db will change the schema."""
    snapshot = prepare_live_database(database_url, expected_server_count)
    path = sqlite_path_from_url(database_url)
    try:
        with closing(connect_readonly(path)) as conn:
            changes = pending_schema_changes(conn)
    except sqlite3.DatabaseError as exc:
        raise LiveDatabaseError(f"Live database corrupt or unreadable at {path}") from exc

    if changes and backup_dir is not None:
        logger.info("Schema change pending (%s); backing up live database first", ", ".join(changes))
        backup = backup_live_database(path, backup_dir, pre_schema_change=True)
        logger.info("Pre-schema-change backup written to %s", backup)
    return snapshot


async def init_db():
    """앱 시작 시 테이블 생성 + WAL 모드 활성화."""
    try:
        db_path = sqlite_path_from_url(settings.database_url)
    except LiveDatabaseError:
        db_path = None
    if db_path is not None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.execute(text("PRAGMA synchronous=NORMAL"))
        await conn.run_sync(apply_schema_sync)


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session
