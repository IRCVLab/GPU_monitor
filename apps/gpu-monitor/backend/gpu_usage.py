"""Daily per-user GPU usage rollups from the 60 s gpu_metrics archive.

Each archived sample covers the interval since the previous sample of the same
GPU. Gaps longer than GAP_CAP (collector outage) count as one nominal archive
interval instead, so downtime never inflates usage. A GPU held by k users gives
each user 1/k of that interval; a GPU nobody holds is booked to IDLE_USER.
"""
import asyncio
import json
import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker

try:
    from .models import GpuMetric, GpuUsageDaily, GpuUsageDay
except ImportError:  # pragma: no cover - direct execution fallback
    from models import GpuMetric, GpuUsageDaily, GpuUsageDay

logger = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo("Asia/Seoul")
# Parentheses are not allowed in Linux login names, so this never collides with a real user.
IDLE_USER = "(idle)"
GAP_CAP = timedelta(minutes=5)

Sample = tuple[int, int, datetime, int | None, int | None, tuple[str, ...]]
"""(server_id, gpu_index, collected_at UTC naive, utilization %, power W, users on the GPU)."""


def local_day(at_utc: datetime) -> date:
    return at_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(LOCAL_TZ).date()


def day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    """[start, end) of an Asia/Seoul day as UTC naive datetimes."""
    def to_utc(d: date) -> datetime:
        return datetime.combine(d, time(), LOCAL_TZ).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    return to_utc(day), to_utc(day + timedelta(days=1))


def day_ranges(days: Iterable[date]) -> list[tuple[date, date]]:
    """Sorted days -> inclusive runs of consecutive days."""
    ranges: list[list[date]] = []
    for day in days:
        if ranges and (day - ranges[-1][1]).days == 1:
            ranges[-1][1] = day
        else:
            ranges.append([day, day])
    return [(start, end) for start, end in ranges]


def parse_users(raw: str | None) -> tuple[str, ...]:
    """active_users JSON -> distinct usernames; malformed values mean nobody."""
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(sorted({user for user in parsed if isinstance(user, str) and user}))


UsageKey = tuple[date, int, str]
"""(Asia/Seoul day, server_id, username)."""


def accumulate(samples: Iterable[Sample], nominal_seconds: float = 60) -> dict[UsageKey, list[float]]:
    """Sum [gpu_minutes, presence_minutes, util_minutes, energy_wh] per day, server and user.

    `samples` must be ordered by (server_id, gpu_index, collected_at): each sample covers
    the interval since the previous sample of the same GPU.
    """
    acc: dict[UsageKey, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    previous: tuple[int, int, datetime] | None = None
    for server_id, gpu_index, at, utilization, power, users in samples:
        gap = None
        if previous is not None and previous[:2] == (server_id, gpu_index):
            gap = (at - previous[2]).total_seconds()
        previous = (server_id, gpu_index, at)
        seconds = gap if gap is not None and gap <= GAP_CAP.total_seconds() else nominal_seconds
        minutes = seconds / 60
        holders = users or (IDLE_USER,)
        share = minutes / len(holders)
        day = local_day(at)
        for user in holders:
            row = acc[(day, server_id, user)]
            row[0] += share
            row[1] += minutes
            row[2] += (utilization or 0) * share
            row[3] += (power or 0) * share / 60
    return acc


def usage_rows(acc: dict[UsageKey, list[float]], days: set[date]) -> list[dict]:
    return [
        {
            "day": day, "server_id": server_id, "username": user,
            "gpu_minutes": gpu, "presence_minutes": presence, "util_minutes": util, "energy_wh": energy,
        }
        for (day, server_id, user), (gpu, presence, util, energy) in sorted(acc.items())
        if day in days and gpu > 0
    ]


def rollup_day(samples: Iterable[Sample], day: date, nominal_seconds: float = 60) -> list[dict]:
    """Usage rows for one local day; samples may start up to GAP_CAP early for the first interval."""
    return usage_rows(accumulate(samples, nominal_seconds), {day})


def _is_final(day: date, computed_at: datetime | None) -> bool:
    # GAP_CAP of grace lets samples stamped just before midnight finish committing.
    return computed_at is not None and computed_at >= day_bounds_utc(day)[1] + GAP_CAP


async def _load_samples(db, day: date) -> list[Sample]:
    start, end = day_bounds_utc(day)
    result = await db.execute(
        select(
            GpuMetric.server_id, GpuMetric.gpu_index, GpuMetric.collected_at,
            GpuMetric.utilization, GpuMetric.power_draw, GpuMetric.active_users,
        )
        .where(GpuMetric.collected_at >= start - GAP_CAP, GpuMetric.collected_at < end)
        .order_by(GpuMetric.server_id, GpuMetric.gpu_index, GpuMetric.collected_at)
    )
    return [(*row[:5], parse_users(row[5])) for row in result.all()]


async def refresh_usage_rollups(
    sessions: async_sessionmaker,
    *,
    retention_days: int,
    nominal_seconds: float = 60,
    now: datetime | None = None,
) -> list[date]:
    """Recompute every day with live raw samples that is not final yet, then prune expired raw samples.

    The first run backfills all of history; later runs touch only today (and yesterday
    until it is final). Rerunning rewrites the same rows. Returns the days recomputed.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    today = local_day(now)
    async with sessions() as db:
        first_at = await db.scalar(select(func.min(GpuMetric.collected_at)))
        computed = dict((await db.execute(select(GpuUsageDay.day, GpuUsageDay.computed_at))).all())
    if first_at is None:
        return []

    pending = []
    day = local_day(first_at)
    while day <= today:
        if not _is_final(day, computed.get(day)):
            pending.append(day)
        day += timedelta(days=1)

    for day in pending:
        async with sessions() as db:
            samples = await _load_samples(db, day)
            rows = await asyncio.to_thread(rollup_day, samples, day, nominal_seconds)
            await db.execute(delete(GpuUsageDaily).where(GpuUsageDaily.day == day))
            if rows:
                await db.execute(insert(GpuUsageDaily), rows)
            await db.execute(delete(GpuUsageDay).where(GpuUsageDay.day == day))
            db.add(GpuUsageDay(day=day, computed_at=now))
            await db.commit()
        computed[day] = now

    await prune_raw_metrics(sessions, computed, retention_days=retention_days, now=now)
    return pending


async def prune_raw_metrics(
    sessions: async_sessionmaker,
    computed: dict[date, datetime],
    *,
    retention_days: int,
    now: datetime,
) -> None:
    """Delete gpu_metrics older than retention_days, but never a day whose rollup is not final."""
    async with sessions() as db:
        first_at = await db.scalar(select(func.min(GpuMetric.collected_at)))
        if first_at is None:
            return
        cutoff = day_bounds_utc(local_day(now) - timedelta(days=retention_days))[0]
        day = local_day(first_at)
        while day_bounds_utc(day)[0] < cutoff:
            if not _is_final(day, computed.get(day)):
                # Keep GAP_CAP before it too: that day's first sample needs its predecessor.
                cutoff = day_bounds_utc(day)[0] - GAP_CAP
                break
            day += timedelta(days=1)
        if first_at >= cutoff:
            return
        result = await db.execute(delete(GpuMetric).where(GpuMetric.collected_at < cutoff))
        await db.commit()
    logger.info("Pruned %d gpu_metrics row(s) before %s", result.rowcount, cutoff)
