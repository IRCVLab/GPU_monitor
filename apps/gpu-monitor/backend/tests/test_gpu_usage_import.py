import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine

from backend.gpu_usage import IDLE_USER
from backend.gpu_usage_import import import_backups
from backend.models import Base

# 2026-02-10 00:00 Asia/Seoul.
DAY = date(2026, 2, 10)
DAY_START = datetime(2026, 2, 9, 15, 0)
NOW = datetime(2026, 12, 4)


def at(minute: int) -> datetime:
    return DAY_START + timedelta(minutes=minute)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.live = self.path("live.db")
        engine = create_engine(f"sqlite:///{self.live}")
        Base.metadata.create_all(engine)
        engine.dispose()
        with sqlite3.connect(self.live) as db:
            db.executemany("INSERT INTO servers (id, name, host, ssh_user) VALUES (?, ?, 'h', 'm')",
                           [(1, "Poseidon", ), (2, "Hinton"), (5, "Ace")])

    def path(self, name: str) -> str:
        return str(Path(self.temp.name) / name)

    def old_schema(self, name, metrics, processes):
        """metrics: (minute, alias, gpu, util, power); processes: (minute, alias, gpu, user)."""
        path = self.path(name)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE gpu_metrics (id INTEGER PRIMARY KEY, timestamp TEXT, server_alias TEXT, gpu_id INTEGER, "
                       "gpu_name TEXT, memory_used REAL, memory_total REAL, memory_percent REAL, utilization_gpu REAL, "
                       "utilization_memory REAL, temperature REAL, power_draw REAL)")
            db.execute("CREATE TABLE gpu_process_metrics (id INTEGER PRIMARY KEY, timestamp TEXT, server_alias TEXT, gpu_id INTEGER, "
                       "username TEXT, pid INTEGER, command TEXT, memory_used REAL)")
            stamp = lambda minute: at(minute).isoformat() + "+00:00"
            db.executemany("INSERT INTO gpu_metrics (timestamp, server_alias, gpu_id, utilization_gpu, power_draw) VALUES (?, ?, ?, ?, ?)",
                           [(stamp(m), alias, gpu, util, power) for m, alias, gpu, util, power in metrics])
            db.executemany("INSERT INTO gpu_process_metrics (timestamp, server_alias, gpu_id, username, pid) VALUES (?, ?, ?, ?, ?)",
                           [(stamp(m), alias, gpu, user, i) for i, (m, alias, gpu, user) in enumerate(processes)])
        return path

    def current_schema(self, name, servers, metrics, target=None):
        """servers: (id, name); metrics: (minute, server_id, gpu, users)."""
        path = target or self.path(name)
        if target is None:
            engine = create_engine(f"sqlite:///{path}")
            Base.metadata.create_all(engine)
            engine.dispose()
        with sqlite3.connect(path) as db:
            db.executemany("INSERT OR IGNORE INTO servers (id, name, host, ssh_user) VALUES (?, ?, 'h', 'm')", servers)
            db.executemany("INSERT INTO gpu_metrics (server_id, gpu_index, utilization, power_draw, active_users, collected_at) "
                           "VALUES (?, ?, 50, 100, ?, ?)",
                           [(sid, gpu, json.dumps(users), at(m).strftime("%Y-%m-%d %H:%M:%S.%f")) for m, sid, gpu, users in metrics])
        return path

    def usage(self):
        with sqlite3.connect(self.live) as db:
            rows = db.execute("SELECT day, server_id, username, gpu_minutes, presence_minutes, util_minutes, energy_wh "
                              "FROM gpu_usage_daily ORDER BY day, server_id, username").fetchall()
        return {(day, sid, user): (round(gpu, 6), round(presence, 6), round(util, 6), round(energy, 6))
                for day, sid, user, gpu, presence, util, energy in rows}

    def test_old_schema_joins_processes_and_maps_aliases(self):
        old = self.old_schema(
            "old.db",
            [(m, "00Poseidon", 0, 80, 300) for m in range(3)] + [(m, "04ACE", 1, 20, 100) for m in range(2)],
            [(0, "00Poseidon", 0, "kim"), (0, "00Poseidon", 0, "kim"), (0, "00Poseidon", 0, "lee"),
             (1, "00Poseidon", 0, "kim"), (2, "00Poseidon", 0, "kim"), (5, "00Poseidon", 0, "ghost")])
        result = import_backups(self.live, [old], now=NOW)
        rows = self.usage()
        day = DAY.isoformat()
        # minute 0 shared by kim and lee (two kim processes count once), minutes 1-2 kim alone.
        self.assertEqual(rows[(day, 1, "kim")][:2], (2.5, 3.0))
        self.assertEqual(rows[(day, 1, "lee")], (0.5, 1.0, 40.0, 2.5))
        self.assertEqual(rows[(day, 5, IDLE_USER)][:2], (2.0, 2.0))
        self.assertEqual(result["ranges"], [[day, day]])
        self.assertEqual(result["unmatched_process_groups"], {old: 1})

    def test_servers_without_live_match_are_skipped_and_reported(self):
        old = self.old_schema("old.db", [(0, "09Shannon", 0, 1, 1), (0, "01Hinton", 0, 1, 1)], [])
        result = import_backups(self.live, [old], now=NOW)
        self.assertEqual(result["skipped_servers_without_live_match"], {old: ["09Shannon"]})
        self.assertEqual(set(self.usage()), {(DAY.isoformat(), 2, IDLE_USER)})

    def test_overlapping_backups_dedupe_and_map_ids_by_name(self):
        # Backup B numbers Hinton as 7; both cover minutes 5-9 on the same GPU.
        a = self.current_schema("a.db", [(2, "Hinton")], [(m, 2, 0, ["kim"]) for m in range(10)])
        b = self.current_schema("b.db", [(7, "hinton")], [(m, 7, 0, ["kim"]) for m in range(5, 15)])
        import_backups(self.live, [a, b], now=NOW)
        self.assertEqual(self.usage()[(DAY.isoformat(), 2, "kim")][0], 15.0)

    def test_live_archive_overlap_is_merged_not_doubled(self):
        backup = self.current_schema("a.db", [(1, "Poseidon")], [(m, 1, 0, ["kim"]) for m in range(10)])
        self.current_schema(None, [], [(m, 1, 0, ["kim"]) for m in range(8, 20)], target=self.live)
        import_backups(self.live, [backup], now=NOW)
        self.assertEqual(self.usage()[(DAY.isoformat(), 1, "kim")][0], 20.0)

    def test_rerun_rewrites_identical_rows_and_marks_days_final(self):
        backup = self.current_schema("a.db", [(1, "Poseidon")], [(m, 1, 0, ["kim"]) for m in range(0, 1500, 7)])
        first = import_backups(self.live, [backup], now=NOW)
        rows = self.usage()
        second = import_backups(self.live, [backup], now=NOW)
        self.assertEqual(self.usage(), rows)
        self.assertEqual(first, second)
        with sqlite3.connect(self.live) as db:
            days = [row[0] for row in db.execute("SELECT day FROM gpu_usage_days ORDER BY day")]
        self.assertEqual(days, [DAY.isoformat(), (DAY + timedelta(days=1)).isoformat()])


if __name__ == "__main__":
    unittest.main()
