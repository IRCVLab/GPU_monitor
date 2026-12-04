"""One-shot import of per-minute GPU history from old SQLite backups into gpu_usage_daily.

    python -m backend.gpu_usage_import --database /path/to/gpu_monitor.db BACKUP.db [BACKUP.db ...]

Each backup is detected by schema:
- old schema (gpu_metrics.server_alias + gpu_process_metrics): the GPU's users at a minute
  are the distinct usernames in gpu_process_metrics with the same timestamp, alias and
  gpu_id; aliases like "04ACE" map to live servers by name after the 2-digit prefix;
- current schema (gpu_metrics.server_id + active_users): server ids map to live servers
  by the backup's own servers table, by name.
Servers with no live match are skipped and listed in the printed summary.

Backups may overlap each other and the live archive. Samples are merged per GPU and
deduplicated on (server, gpu, collected_at); the live archive wins, then later backups.
Every day present in a backup is recomputed from the merged samples with the same math
as the live rollup and marked final. Sources are opened read-only; rerunning rewrites
the same rows.
"""
import argparse
import heapq
import json
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timezone
from itertools import groupby
from typing import Callable, Iterator

from sqlalchemy import create_engine

try:
    from .gpu_usage import Sample, accumulate, day_ranges, local_day, parse_users, usage_rows
    from .models import Base, GpuUsageDaily, GpuUsageDay
except ImportError:  # pragma: no cover - direct execution fallback
    from gpu_usage import Sample, accumulate, day_ranges, local_day, parse_users, usage_rows
    from models import Base, GpuUsageDaily, GpuUsageDay

SeriesReader = Callable[[int], Iterator[Sample]]
"""live server id -> that server's samples ordered by (gpu_index, collected_at)."""


def _utc_naive(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at.astimezone(timezone.utc).replace(tzinfo=None) if at.tzinfo else at


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # table is a literal here


def _live_servers(conn: sqlite3.Connection) -> dict[str, int]:
    return {name.lower(): server_id for server_id, name in conn.execute("SELECT id, name FROM servers")}


def _resolve(names: dict[str, str], live: dict[str, int]) -> tuple[dict[str, int], list[str]]:
    """source key -> live server id by lower-cased name, plus the keys with no live server."""
    skipped = sorted(key for key, name in names.items() if name not in live)
    return {key: live[name] for key, name in names.items() if name in live}, skipped


class OldSchemaSource:
    """gpu_metrics(timestamp, server_alias, gpu_id, ...) joined with gpu_process_metrics."""

    def __init__(self, conn: sqlite3.Connection, live: dict[str, int], label: str):
        self.conn, self.label = conn, label
        aliases = [row[0] for row in conn.execute("SELECT DISTINCT server_alias FROM gpu_metrics")]
        names = {alias: re.sub(r"^\d{2}", "", alias).lower() for alias in aliases}
        resolved, self.skipped = _resolve(names, live)
        self.alias_for = {server_id: alias for alias, server_id in resolved.items()}
        self.unmatched_process_groups = 0

    def series(self, server_id: int) -> Iterator[Sample]:
        alias = self.alias_for.get(server_id)
        if alias is None:
            return
        metrics = self.conn.execute(
            "SELECT CAST(gpu_id AS INTEGER), timestamp, utilization_gpu, power_draw FROM gpu_metrics "
            "WHERE server_alias = ? ORDER BY CAST(gpu_id AS INTEGER), timestamp", (alias,))
        processes = self.conn.execute(
            "SELECT CAST(gpu_id AS INTEGER), timestamp, group_concat(DISTINCT username) FROM gpu_process_metrics "
            "WHERE server_alias = ? AND username IS NOT NULL AND username != '' "
            "GROUP BY CAST(gpu_id AS INTEGER), timestamp ORDER BY CAST(gpu_id AS INTEGER), timestamp", (alias,))
        pending = next(processes, None)
        for gpu, stamp, utilization, power in metrics:
            while pending is not None and (pending[0], pending[1]) < (gpu, stamp):
                self.unmatched_process_groups += 1
                pending = next(processes, None)
            users: tuple[str, ...] = ()
            if pending is not None and (pending[0], pending[1]) == (gpu, stamp):
                users = tuple(sorted(set(pending[2].split(","))))
                pending = next(processes, None)
            yield server_id, gpu, _utc_naive(stamp), _int(utilization), _int(power), users
        self.unmatched_process_groups += (pending is not None) + sum(1 for _ in processes)


class CurrentSchemaSource:
    """gpu_metrics(server_id, gpu_index, ..., active_users, collected_at), as the live archive."""

    def __init__(self, conn: sqlite3.Connection, live: dict[str, int] | None, label: str):
        self.conn, self.label = conn, label
        ids = [row[0] for row in conn.execute("SELECT DISTINCT server_id FROM gpu_metrics")]
        self.skipped: list[str] = []
        if live is None:  # the live archive itself
            self.source_ids = {server_id: [server_id] for server_id in ids}
            return
        names = {str(server_id): name.lower() for server_id, name in conn.execute("SELECT id, name FROM servers")}
        unnamed = [server_id for server_id in ids if str(server_id) not in names]
        if unnamed:
            raise SystemExit(f"{label}: gpu_metrics server_id(s) {unnamed} missing from its servers table")
        resolved, skipped = _resolve({key: names[key] for key in map(str, ids)}, live)
        self.skipped = [f"{key} ({names[key]})" for key in skipped]
        self.source_ids = defaultdict(list)
        for key, server_id in resolved.items():
            self.source_ids[server_id].append(int(key))

    def series(self, server_id: int) -> Iterator[Sample]:
        streams = [
            ((server_id, gpu, _utc_naive(at), util, power, parse_users(users))
             for gpu, at, util, power, users in self.conn.execute(
                "SELECT gpu_index, collected_at, utilization, power_draw, active_users FROM gpu_metrics "
                "WHERE server_id = ? ORDER BY gpu_index, collected_at", (source_id,)))
            for source_id in self.source_ids.get(server_id, [])
        ]
        yield from heapq.merge(*streams, key=lambda sample: (sample[1], sample[2]))


def _int(value) -> int | None:
    return None if value is None else round(float(value))


def open_source(path: str, live: dict[str, int] | None) -> OldSchemaSource | CurrentSchemaSource:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    columns = _columns(conn, "gpu_metrics")
    if "server_alias" in columns:
        return OldSchemaSource(conn, live, path)
    if "server_id" in columns and "active_users" in columns:
        return CurrentSchemaSource(conn, live, path)
    raise SystemExit(f"{path}: unrecognized gpu_metrics schema {sorted(columns)}")


def _tagged(samples: Iterator[Sample], index: int) -> Iterator[tuple[Sample, int]]:
    for sample in samples:
        yield sample, index


def merged_samples(readers: list[SeriesReader], server_ids: list[int]) -> Iterator[tuple[Sample, int]]:
    """All samples ordered by (server, gpu, time), one per (server, gpu, time): the last reader wins.

    Yields (sample, index of the reader it came from).
    """
    for server_id in sorted(server_ids):
        streams = [_tagged(reader(server_id), index) for index, reader in enumerate(readers)]
        merged = heapq.merge(*streams, key=lambda item: (item[0][1], item[0][2], item[1]))
        for _key, group in groupby(merged, key=lambda item: (item[0][1], item[0][2])):
            *_, last = group
            yield last


def import_backups(database: str, backup_paths: list[str], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine, tables=[GpuUsageDaily.__table__, GpuUsageDay.__table__])
    engine.dispose()

    target = sqlite3.connect(database, timeout=60)
    live = _live_servers(target)
    backups = [open_source(path, live) for path in backup_paths]
    archive = CurrentSchemaSource(target, None, database)
    readers = [source.series for source in backups] + [archive.series]

    imported_days: set[date] = set()
    per_source = defaultdict(int)

    def tracked() -> Iterator[Sample]:
        for sample, index in merged_samples(readers, list(live.values())):
            if index < len(backups):
                imported_days.add(local_day(sample[2]))
            per_source[index] += 1
            yield sample

    rows = usage_rows(accumulate(tracked()), imported_days) if backups else []
    stamp = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    with target:
        for day in sorted(imported_days):
            target.execute("DELETE FROM gpu_usage_daily WHERE day = ?", (day.isoformat(),))
            target.execute("DELETE FROM gpu_usage_days WHERE day = ?", (day.isoformat(),))
            target.execute("INSERT INTO gpu_usage_days (day, computed_at) VALUES (?, ?)", (day.isoformat(), stamp))
        target.executemany(
            "INSERT INTO gpu_usage_daily (day, server_id, username, gpu_minutes, presence_minutes, util_minutes, energy_wh) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(r["day"].isoformat(), r["server_id"], r["username"], r["gpu_minutes"], r["presence_minutes"],
              r["util_minutes"], r["energy_wh"]) for r in rows])
    target.close()

    days = sorted(imported_days)
    return {
        "days": len(days),
        "ranges": [[start.isoformat(), end.isoformat()] for start, end in day_ranges(days)],
        "rows": len(rows),
        "gpu_hours_by_user": dict(sorted(
            ((user, round(hours, 1)) for user, hours in _hours_by_user(rows).items()),
            key=lambda item: -item[1])),
        "samples_used": {source.label: per_source[i] for i, source in enumerate(backups + [archive])},
        "skipped_servers_without_live_match": {source.label: source.skipped for source in backups if source.skipped},
        "unmatched_process_groups": {
            source.label: source.unmatched_process_groups for source in backups if isinstance(source, OldSchemaSource)},
    }


def _hours_by_user(rows: list[dict]) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for row in rows:
        totals[row["username"]] += row["gpu_minutes"] / 60
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", required=True, help="live gpu_monitor.db to write rollups into")
    parser.add_argument("backups", nargs="+", help="backup .db files, old or current schema, read-only")
    args = parser.parse_args(argv)
    print(json.dumps(import_backups(args.database, args.backups), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
