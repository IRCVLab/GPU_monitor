from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
import importlib
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import sleep
import unittest
from unittest import mock

from pydantic import ValidationError
from sqlalchemy import create_engine, text

from backend.config import Settings
from backend.database import apply_schema_sync, ensure_notes_expiry_schema_sync, pending_schema_changes
from backend.models import Base


SERVER_NAMES = (
    "atlas",
    "borealis",
    "ceres",
    "daedalus",
    "echo",
    "forge",
    "gaia",
    "helios",
    "io",
)


def import_live_database(test_case: unittest.TestCase):
    try:
        return importlib.import_module("backend.live_database")
    except ImportError as exc:
        test_case.fail(f"backend.live_database import failed: {exc}")


def import_database_modules(test_case: unittest.TestCase):
    """backend.database bound to the live_database module currently in sys.modules."""
    live_database_module = import_live_database(test_case)
    return importlib.import_module("backend.database"), live_database_module


def create_legacy_live_db(path: Path, *, server_names=SERVER_NAMES) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                host TEXT NOT NULL,
                port INTEGER DEFAULT 22,
                ssh_user TEXT NOT NULL,
                network TEXT DEFAULT 'internal',
                display_order INTEGER DEFAULT 0,
                created_at DATETIME
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at DATETIME
            )
            """
        )
        for index, name in enumerate(server_names):
            conn.execute(
                """
                INSERT INTO servers (name, host, port, ssh_user, network, display_order, created_at)
                VALUES (?, ?, 22, 'monitor', 'internal', ?, '2026-08-08 00:00:00')
                """,
                (name, f"10.0.0.{index + 1}", index),
            )
        conn.execute(
            """
            INSERT INTO notes (server_id, username, content, created_at)
            VALUES (1, 'legacy-operator', 'legacy note', '2026-08-08 00:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()


def create_current_live_db(path: Path, *, server_names=SERVER_NAMES) -> None:
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as conn:
            apply_schema_sync(conn)
            for index, name in enumerate(server_names):
                conn.execute(
                    text(
                        "INSERT INTO servers (name, host, port, ssh_user, network, display_order) "
                        "VALUES (:name, :host, 22, 'monitor', 'internal', :order)"
                    ),
                    {"name": name, "host": f"10.0.0.{index + 1}", "order": index},
                )
            conn.execute(text("INSERT INTO notes (server_id, username, content) VALUES (1, 'operator', 'note')"))
    finally:
        engine.dispose()


def corrupt_servers_index(path: Path) -> None:
    """Leave the file readable but make PRAGMA integrity_check report missing index rows."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE INDEX ix_test_servers_name ON servers (name)")
        conn.commit()
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX ix_test_servers_name ON servers (host)' "
            "WHERE name = 'ix_test_servers_name'"
        )
        conn.commit()


def schema_objects(path: Path) -> set[tuple[str, str]]:
    with closing(sqlite3.connect(path)) as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        objects = {(row[0], row[1]) for row in conn.execute("SELECT type, name FROM sqlite_master")}
        for table in tables:
            objects |= {("column", f"{table}.{row[1]}") for row in conn.execute(f"PRAGMA table_info({table})")}
    return objects


def apply_schema_to_file(path: Path) -> None:
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as conn:
            apply_schema_sync(conn)
    finally:
        engine.dispose()


def pending_changes_for_file(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return pending_schema_changes(conn)


def write_backup_file(backup_dir: Path, created_at: datetime, *, pre_schema_change: bool = False) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    suffix = "-pre-schema-change" if pre_schema_change else ""
    path = backup_dir / f"gpu-monitor-{created_at.strftime('%Y%m%dT%H%M%S%fZ')}{suffix}.db"
    path.write_bytes(b"backup")
    return path


def live_env(db_path: Path, backup_dir: Path) -> dict[str, str]:
    return {
        "SECRET_KEY": "0123456789abcdef0123456789abcdef",
        "ADMIN_PASSWORD": "safe-admin-password",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "MONITORING_EXPECTED_SERVER_COUNT": "9",
        "MONITORING_DATABASE_BACKUP_DIR": str(backup_dir),
        "MONITORING_DATABASE_BACKUP_KEEP": "1",
        "MONITORING_DISABLE_COLLECTORS": "true",
        "MONITORING_DISABLE_SLACK": "true",
    }


@asynccontextmanager
async def import_backend_main_for_env(env: dict[str, str]):
    module_names = (
        "backend.main",
        "backend.database",
        "backend.config",
        "backend.live_database",
    )
    previous_values = {key: os.environ.get(key) for key in env}

    existing_database_module = sys.modules.get("backend.database")
    if existing_database_module is not None and hasattr(existing_database_module, "engine"):
        await existing_database_module.engine.dispose()

    for key, value in env.items():
        os.environ[key] = value

    for module_name in module_names:
        sys.modules.pop(module_name, None)

    try:
        main_module = importlib.import_module("backend.main")
        live_database_module = importlib.import_module("backend.live_database")
        yield main_module, live_database_module
    finally:
        reloaded_database_module = sys.modules.get("backend.database")
        if reloaded_database_module is not None and hasattr(reloaded_database_module, "engine"):
            await reloaded_database_module.engine.dispose()

        for module_name in module_names:
            sys.modules.pop(module_name, None)

        for key, previous_value in previous_values.items():
            if previous_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous_value


class LiveDatabasePathTests(unittest.TestCase):
    def test_sqlite_path_from_url_decodes_absolute_file_uri_and_strips_query(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory(prefix="gpu monitor ") as tmpdir:
            db_path = Path(tmpdir) / "state dir" / "live.db"
            encoded = str(db_path).replace(" ", "%20")

            resolved = module.sqlite_path_from_url(f"sqlite+aiosqlite:///{encoded}?cache=shared")

        self.assertEqual(resolved, db_path)

    def test_sqlite_path_from_url_rejects_in_memory_database(self) -> None:
        module = import_live_database(self)

        with self.assertRaises(module.LiveDatabaseError):
            module.sqlite_path_from_url("sqlite+aiosqlite:///:memory:")


class LiveDatabaseBackupTests(unittest.TestCase):
    def test_backup_live_database_creates_private_copies_without_rotating(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = root / "live.db"
            backup_dir = root / "backups"
            create_legacy_live_db(source)

            first = module.backup_live_database(source, backup_dir)
            first_mode = first.stat().st_mode & 0o777
            self.assertEqual(first_mode, 0o600)

            sleep(0.01)
            with sqlite3.connect(source) as conn:
                conn.execute(
                    "INSERT INTO notes (server_id, username, content, created_at) VALUES (1, 'second', 'note', '2026-08-08 00:00:00')"
                )
                conn.commit()
            second = module.backup_live_database(source, backup_dir)

            sleep(0.01)
            with sqlite3.connect(source) as conn:
                conn.execute(
                    "INSERT INTO notes (server_id, username, content, created_at) VALUES (1, 'third', 'note', '2026-08-08 00:00:00')"
                )
                conn.commit()
            third = module.backup_live_database(source, backup_dir)

            backups = sorted(backup_dir.glob("gpu-monitor-*.db"))
            self.assertEqual(backups, [first, second, third])

            with sqlite3.connect(third) as conn:
                note_count = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            self.assertEqual(note_count, 3)

    def test_rotate_keeps_newest_and_recent_pre_schema_change_backups(self) -> None:
        module = import_live_database(self)
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

        with TemporaryDirectory() as tmpdir:
            backup_dir = Path(tmpdir)
            old_pre_schema = write_backup_file(backup_dir, now - timedelta(days=31), pre_schema_change=True)
            old_daily = write_backup_file(backup_dir, now - timedelta(days=20))
            recent_pre_schema = write_backup_file(backup_dir, now - timedelta(days=29), pre_schema_change=True)
            daily = [write_backup_file(backup_dir, now - timedelta(days=days)) for days in (3, 2, 1)]
            unrelated = backup_dir / "gpu-monitor-manual-rescue.db"
            unrelated.write_bytes(b"keep me")
            stale_temp = backup_dir / ".gpu-monitor-abandoned.db"
            stale_temp.write_bytes(b"partial")
            stale_mtime = (now - timedelta(days=2)).timestamp()
            os.utime(stale_temp, (stale_mtime, stale_mtime))

            deleted = module.rotate_backups(backup_dir, 2, now=now)

            self.assertEqual(set(deleted), {old_pre_schema, old_daily, daily[0], stale_temp})
            survivors = sorted(path.name for path in backup_dir.iterdir())
            self.assertEqual(
                survivors,
                sorted(path.name for path in (recent_pre_schema, daily[1], daily[2], unrelated)),
            )

    def test_rotate_keeps_configured_count_even_when_all_are_old(self) -> None:
        module = import_live_database(self)
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

        with TemporaryDirectory() as tmpdir:
            backup_dir = Path(tmpdir)
            backups = [
                write_backup_file(backup_dir, now - timedelta(days=days), pre_schema_change=days % 2 == 0)
                for days in (90, 80, 70, 60)
            ]

            module.rotate_backups(backup_dir, 3, now=now)

            self.assertEqual(sorted(backup_dir.iterdir()), backups[1:])


class LiveDatabasePrepareTests(unittest.TestCase):
    def test_prepare_live_database_accepts_legacy_schema_without_backup_and_preserves_rows(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "gpu-monitor.db"
            backup_dir = root / "backups"
            create_legacy_live_db(db_path)

            snapshot = module.prepare_live_database(f"sqlite+aiosqlite:///{db_path}", 9)

            self.assertEqual(snapshot.server_count, 9)
            self.assertEqual(snapshot.server_names, SERVER_NAMES)
            self.assertEqual(snapshot.note_count, 1)
            self.assertFalse(backup_dir.exists())

            engine = create_engine(f"sqlite:///{db_path}")
            try:
                with engine.begin() as conn:
                    ensure_notes_expiry_schema_sync(conn)
                    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(notes)")).fetchall()}
                    server_count = conn.execute(text("SELECT COUNT(*) FROM servers")).scalar_one()
                    note_count = conn.execute(text("SELECT COUNT(*) FROM notes")).scalar_one()

                self.assertTrue(
                    {"display_name", "priority", "kind", "gpu_indices", "expires_at"}.issubset(columns)
                )
                self.assertEqual(server_count, 9)
                self.assertEqual(note_count, 1)
            finally:
                engine.dispose()

    def test_prepare_live_database_rejects_missing_database_before_schema_mutation(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            missing_path = root / "missing.db"

            with self.assertRaisesRegex(module.LiveDatabaseError, "missing"):
                module.prepare_live_database(
                    f"sqlite+aiosqlite:///{missing_path}",
                    9,
                )

            self.assertFalse(missing_path.exists())

    def test_prepare_live_database_rejects_non_sqlite_urls_when_expected_count_is_set(self) -> None:
        module = import_live_database(self)

        with self.assertRaisesRegex(module.LiveDatabaseError, "SQLite"):
            module.prepare_live_database(
                "postgresql+psycopg://monitor:pw@localhost/gpu_monitor",
                9,
            )

    def test_prepare_live_database_rejects_corrupt_database_before_schema_mutation(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "corrupt.db"
            db_path.write_bytes(b"not a sqlite database")

            with self.assertRaisesRegex(module.LiveDatabaseError, "corrupt"):
                module.prepare_live_database(
                    f"sqlite+aiosqlite:///{db_path}",
                    9,
                )

            self.assertEqual(db_path.read_bytes(), b"not a sqlite database")

    def test_prepare_live_database_rejects_zero_registered_servers_before_schema_mutation(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "zero.db"
            create_legacy_live_db(db_path, server_names=())

            with self.assertRaisesRegex(module.LiveDatabaseError, "0 registered"):
                module.prepare_live_database(
                    f"sqlite+aiosqlite:///{db_path}",
                    9,
                )

            with sqlite3.connect(db_path) as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
                server_count = conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
            self.assertEqual(server_count, 0)
            self.assertNotIn("priority", columns)
            self.assertNotIn("display_name", columns)

    def test_prepare_live_database_rejects_count_mismatch_before_schema_mutation(self) -> None:
        module = import_live_database(self)

        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "mismatch.db"
            create_legacy_live_db(db_path, server_names=SERVER_NAMES[:8])

            with self.assertRaisesRegex(module.LiveDatabaseError, "expected 9"):
                module.prepare_live_database(
                    f"sqlite+aiosqlite:///{db_path}",
                    9,
                )

            with sqlite3.connect(db_path) as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
                server_count = conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
            self.assertEqual(server_count, 8)
            self.assertNotIn("priority", columns)
            self.assertNotIn("display_name", columns)


class LiveDatabaseLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_current_schema_skips_integrity_check_and_backup(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "gpu-monitor.db"
            backup_dir = root / "backups"
            create_current_live_db(db_path)

            async with import_backend_main_for_env(live_env(db_path, backup_dir)) as (main_module, live_database_module):
                with mock.patch.object(
                    live_database_module,
                    "check_live_database_integrity",
                    side_effect=AssertionError("integrity check at startup"),
                ) as integrity_check:
                    async with main_module.app.router.lifespan_context(main_module.app):
                        pass

            integrity_check.assert_not_called()
            self.assertFalse(backup_dir.exists())

    async def test_lifespan_missing_database_fails_before_init_db_creates_file(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "missing.db"
            backup_dir = root / "backups"

            env = {
                "SECRET_KEY": "0123456789abcdef0123456789abcdef",
                "ADMIN_PASSWORD": "safe-admin-password",
                "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
                "MONITORING_EXPECTED_SERVER_COUNT": "9",
                "MONITORING_DATABASE_BACKUP_DIR": str(backup_dir),
                "MONITORING_DATABASE_BACKUP_KEEP": "1",
                "MONITORING_DISABLE_COLLECTORS": "true",
                "MONITORING_DISABLE_SLACK": "true",
            }

            async with import_backend_main_for_env(env) as (main_module, live_database_module):
                with self.assertRaisesRegex(live_database_module.LiveDatabaseError, "missing"):
                    async with main_module.app.router.lifespan_context(main_module.app):
                        pass

            self.assertFalse(db_path.exists())
            self.assertFalse(backup_dir.exists())

    async def test_lifespan_legacy_database_backs_up_before_migration_and_preserves_rows(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "gpu-monitor.db"
            backup_dir = root / "backups"
            create_legacy_live_db(db_path)

            env = {
                "SECRET_KEY": "0123456789abcdef0123456789abcdef",
                "ADMIN_PASSWORD": "safe-admin-password",
                "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
                "MONITORING_EXPECTED_SERVER_COUNT": "9",
                "MONITORING_DATABASE_BACKUP_DIR": str(backup_dir),
                "MONITORING_DATABASE_BACKUP_KEEP": "1",
                "MONITORING_DISABLE_COLLECTORS": "true",
                "MONITORING_DISABLE_SLACK": "true",
            }

            async with import_backend_main_for_env(env) as (main_module, _):
                async with main_module.app.router.lifespan_context(main_module.app):
                    pass

            backups = sorted(backup_dir.glob("gpu-monitor-*.db"))
            self.assertEqual(len(backups), 1)

            with sqlite3.connect(backups[0]) as backup_conn:
                backup_columns = {row[1] for row in backup_conn.execute("PRAGMA table_info(notes)").fetchall()}
                backup_server_count = backup_conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
                backup_note_count = backup_conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]

            self.assertEqual(backup_server_count, 9)
            self.assertEqual(backup_note_count, 1)
            self.assertNotIn("priority", backup_columns)
            self.assertNotIn("display_name", backup_columns)
            self.assertNotIn("kind", backup_columns)
            self.assertNotIn("gpu_indices", backup_columns)
            self.assertNotIn("expires_at", backup_columns)

            with sqlite3.connect(db_path) as live_conn:
                live_columns = {row[1] for row in live_conn.execute("PRAGMA table_info(notes)").fetchall()}
                live_server_count = live_conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0]
                live_note_count = live_conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]

            self.assertEqual(live_server_count, 9)
            self.assertEqual(live_note_count, 1)
            self.assertTrue(
                {"display_name", "priority", "kind", "gpu_indices", "expires_at"}.issubset(live_columns)
            )


class PendingSchemaChangeTests(unittest.TestCase):
    def test_current_schema_has_no_pending_changes_and_init_schema_is_a_no_op(self) -> None:
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "current.db"
            create_current_live_db(db_path)
            before = schema_objects(db_path)

            self.assertEqual(pending_changes_for_file(db_path), [])
            apply_schema_to_file(db_path)
            self.assertEqual(schema_objects(db_path), before)

    def test_pending_changes_are_reported_exactly_when_init_schema_would_change_the_database(self) -> None:
        drops = [f"DROP TABLE {name}" for name in Base.metadata.tables]
        drops += [
            f"DROP INDEX {index.name}"
            for table in Base.metadata.tables.values()
            for index in table.indexes
        ]
        drops += [
            "DROP INDEX ix_notes_expires_at; ALTER TABLE notes DROP COLUMN expires_at",
            "ALTER TABLE notes DROP COLUMN kind",
            "ALTER TABLE notes DROP COLUMN gpu_indices",
            "ALTER TABLE notes DROP COLUMN priority",
            "ALTER TABLE notes DROP COLUMN display_name",
        ]
        with TemporaryDirectory() as tmpdir:
            template = Path(tmpdir) / "template.db"
            create_current_live_db(template)
            for drop in drops:
                with self.subTest(drop=drop):
                    db_path = Path(tmpdir) / "case.db"
                    db_path.write_bytes(template.read_bytes())
                    with closing(sqlite3.connect(db_path)) as conn:
                        conn.executescript(drop)

                    before = schema_objects(db_path)
                    pending = pending_changes_for_file(db_path)
                    apply_schema_to_file(db_path)
                    changed = schema_objects(db_path) != before

                    self.assertEqual(bool(pending), changed, pending)

    def test_legacy_schema_reports_missing_tables_and_note_columns(self) -> None:
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy.db"
            create_legacy_live_db(db_path)

            pending = pending_changes_for_file(db_path)

        self.assertIn("table gpu_metrics", pending)
        self.assertIn("column notes.priority", pending)
        self.assertIn("index ix_notes_expires_at", pending)


class LiveDatabasePreflightTests(unittest.TestCase):
    def test_preflight_skips_integrity_check_and_backup_when_schema_is_current(self) -> None:
        database, module = import_database_modules(self)
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "current.db"
            backup_dir = root / "backups"
            create_current_live_db(db_path)

            with mock.patch.object(
                module, "check_live_database_integrity", side_effect=AssertionError("integrity check at startup")
            ):
                snapshot = database.preflight_live_database(f"sqlite+aiosqlite:///{db_path}", 9, backup_dir)

            self.assertEqual(snapshot.server_names, SERVER_NAMES)
            self.assertFalse(backup_dir.exists())

    def test_preflight_backs_up_before_a_pending_schema_change(self) -> None:
        database, module = import_database_modules(self)
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "legacy.db"
            backup_dir = root / "backups"
            create_legacy_live_db(db_path)

            database.preflight_live_database(f"sqlite+aiosqlite:///{db_path}", 9, backup_dir)

            backups = module.list_backups(backup_dir)
            self.assertEqual([backup.pre_schema_change for backup in backups], [True])
            with closing(sqlite3.connect(backups[0].path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0], 9)

    def test_preflight_rejects_server_floor_before_backing_up(self) -> None:
        database, module = import_database_modules(self)
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "legacy.db"
            create_legacy_live_db(db_path, server_names=SERVER_NAMES[:8])

            with self.assertRaisesRegex(module.LiveDatabaseError, "expected 9"):
                database.preflight_live_database(f"sqlite+aiosqlite:///{db_path}", 9, root / "backups")

            self.assertFalse((root / "backups").exists())


class DatabaseMaintenanceTests(unittest.TestCase):
    def test_maintenance_checks_integrity_backs_up_and_rotates(self) -> None:
        module = import_live_database(self)
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "live.db"
            backup_dir = root / "backups"
            create_legacy_live_db(db_path)
            now = datetime.now(timezone.utc)
            oldest = write_backup_file(backup_dir, now - timedelta(days=3))
            older = write_backup_file(backup_dir, now - timedelta(days=2))
            recent_pre_schema = write_backup_file(backup_dir, now - timedelta(days=5), pre_schema_change=True)

            backup = module.run_database_maintenance(db_path, backup_dir, 2)

            self.assertFalse(oldest.exists())
            self.assertEqual(
                [entry.path for entry in module.list_backups(backup_dir)],
                [recent_pre_schema, older, backup],
            )
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM servers").fetchone()[0], 9)

    def test_maintenance_integrity_failure_keeps_existing_backups_untouched(self) -> None:
        module = import_live_database(self)
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "live.db"
            backup_dir = root / "backups"
            create_legacy_live_db(db_path)
            corrupt_servers_index(db_path)
            existing = [
                write_backup_file(backup_dir, datetime.now(timezone.utc) - timedelta(days=days)) for days in (3, 2, 1)
            ]

            with self.assertRaisesRegex(module.LiveDatabaseError, "missing from index"):
                module.run_database_maintenance(db_path, backup_dir, 1)

            self.assertEqual(sorted(backup_dir.iterdir()), existing)

    def test_corrupt_index_passes_startup_preflight(self) -> None:
        module = import_live_database(self)
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "live.db"
            create_legacy_live_db(db_path)
            corrupt_servers_index(db_path)

            snapshot = module.prepare_live_database(f"sqlite+aiosqlite:///{db_path}", 9)

        self.assertEqual(snapshot.server_count, 9)


class DatabaseMaintenanceScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_delay_follows_newest_daily_backup_and_ignores_pre_schema_change_backups(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "live.db"
            backup_dir = root / "backups"
            create_current_live_db(db_path)
            now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

            async with import_backend_main_for_env(live_env(db_path, backup_dir)) as (main_module, _):
                startup_delay = main_module.DATABASE_MAINTENANCE_STARTUP_DELAY.total_seconds()
                self.assertEqual(main_module.database_maintenance_delay(None, now), startup_delay)
                self.assertEqual(main_module.database_maintenance_delay(backup_dir, now), startup_delay)

                write_backup_file(backup_dir, now - timedelta(hours=2))
                write_backup_file(backup_dir, now - timedelta(minutes=1), pre_schema_change=True)
                self.assertEqual(
                    main_module.database_maintenance_delay(backup_dir, now), timedelta(hours=22).total_seconds()
                )
                self.assertEqual(
                    main_module.database_maintenance_delay(backup_dir, now + timedelta(hours=30)), startup_delay
                )

    async def test_maintenance_job_failure_logs_event_and_alerts_slack(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "live.db"
            backup_dir = root / "backups"
            create_current_live_db(db_path)
            corrupt_servers_index(db_path)
            env = live_env(db_path, backup_dir) | {"MONITORING_DISABLE_SLACK": "false"}

            async with import_backend_main_for_env(env) as (main_module, _):
                with (
                    mock.patch.object(main_module, "log_event", new=mock.AsyncMock()) as log_event,
                    mock.patch(
                        "backend.slack_client.notify_database_maintenance_failure", new=mock.AsyncMock()
                    ) as notify,
                ):
                    await main_module.run_database_maintenance_job()

            log_event.assert_awaited_once()
            self.assertEqual(log_event.await_args.args[:2], ("database_maintenance_failed", "critical"))
            notify.assert_awaited_once()
            self.assertIn("missing from index", notify.await_args.args[0])
            self.assertFalse(backup_dir.exists())


class LiveDatabaseSettingsTests(unittest.TestCase):
    def test_settings_reject_negative_existing_integer_fields(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                secret_key="0123456789abcdef0123456789abcdef",
                admin_password="safe-admin-password",
                collect_interval=-1,
            )

    def test_settings_reject_negative_monitoring_expected_server_count(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                secret_key="0123456789abcdef0123456789abcdef",
                admin_password="safe-admin-password",
                monitoring_expected_server_count=-1,
            )

    def test_settings_require_positive_backup_keep_when_backup_dir_is_configured(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                secret_key="0123456789abcdef0123456789abcdef",
                admin_password="safe-admin-password",
                monitoring_database_backup_dir="/tmp/backups",
                monitoring_database_backup_keep=0,
            )


if __name__ == "__main__":
    unittest.main()
