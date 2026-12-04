"""Per-user GPU usage statistics from the gpu_usage_daily rollups."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

try:
    from ..database import get_db
    from ..gpu_usage import IDLE_USER, day_ranges, local_day
    from ..models import GpuUsageDaily, Server
except ImportError:  # pragma: no cover - direct execution fallback
    from database import get_db
    from gpu_usage import IDLE_USER, day_ranges, local_day
    from models import GpuUsageDaily, Server

router = APIRouter(prefix="/usage", tags=["usage"])

MAX_RANGE_DAYS = 3 * 366
DEFAULT_RANGE_DAYS = 30
CALENDAR_RANGE_DAYS = 365


class DayRange(BaseModel):
    start: date
    end: date


class ServerShare(BaseModel):
    server_id: int
    server_name: str
    gpu_hours: float


class UserUsage(BaseModel):
    username: str
    gpu_hours: float
    presence_hours: float
    share: float                    # of the lab's held GPU-hours in the range
    avg_utilization: float | None   # % while held
    energy_kwh: float
    active_days: int
    servers: list[ServerShare]


class LabUsage(BaseModel):
    gpu_hours: float                # held by someone
    idle_gpu_hours: float
    avg_utilization: float | None   # % while held
    energy_kwh: float               # all GPUs, idle included
    users: int


class UsersResponse(BaseModel):
    start: date
    end: date
    server_id: int | None
    coverage: list[DayRange]        # days in range that have data
    history: list[DayRange]         # every day with data, any range or server
    lab: LabUsage
    users: list[UserUsage]


class Bucket(BaseModel):
    start: date
    days: int                       # days of the bucket inside the range
    covered_days: int               # of those, days that have data


class UserSeries(BaseModel):
    username: str
    gpu_hours: list[float | None]   # None where the bucket has no data


class TimeseriesResponse(BaseModel):
    start: date
    end: date
    bucket: Literal["day", "week", "month"]
    buckets: list[Bucket]
    series: list[UserSeries]
    idle_gpu_hours: list[float | None]


class CalendarUser(BaseModel):
    username: str
    gpu_hours: float
    active_days: int
    days: list[tuple[date, float, float | None]]   # [day, gpu_hours, avg utilization % while held]; days with data only


class CalendarResponse(BaseModel):
    start: date
    end: date
    server_id: int | None
    coverage: list[DayRange]        # days in range that have data; a day outside is "no record", not zero use
    users: list[CalendarUser]       # by total GPU-hours, idle excluded


def _range(start: Optional[date], end: Optional[date], default_days: int = DEFAULT_RANGE_DAYS) -> tuple[date, date]:
    end = end or local_day(datetime.now(timezone.utc).replace(tzinfo=None))
    start = start or end - timedelta(days=default_days - 1)
    if start > end:
        raise HTTPException(status_code=422, detail="from must not be after to")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail=f"range must be at most {MAX_RANGE_DAYS} days")
    return start, end


def _filters(start: date, end: date, server_id: int | None, user: str | None = None) -> list:
    clauses = [GpuUsageDaily.day >= start, GpuUsageDaily.day <= end]
    if server_id is not None:
        clauses.append(GpuUsageDaily.server_id == server_id)
    if user is not None:
        clauses.append(GpuUsageDaily.username == user)
    return clauses


def _ranges(days) -> list[DayRange]:
    return [DayRange(start=a, end=b) for a, b in day_ranges(sorted(days))]


def bucket_start(day: date, bucket: str) -> date:
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    if bucket == "month":
        return day.replace(day=1)
    return day


def _hours(minutes: float) -> float:
    return round(minutes / 60, 2)


@router.get("/users", response_model=UsersResponse)
async def usage_users(
    start: Optional[date] = Query(None, alias="from"),
    end: Optional[date] = Query(None, alias="to"),
    server_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    start, end = _range(start, end)
    where = _filters(start, end, server_id)
    names = dict((await db.execute(select(Server.id, Server.name))).all())
    totals = (await db.execute(
        select(
            GpuUsageDaily.username, GpuUsageDaily.server_id,
            func.sum(GpuUsageDaily.gpu_minutes), func.sum(GpuUsageDaily.presence_minutes),
            func.sum(GpuUsageDaily.util_minutes), func.sum(GpuUsageDaily.energy_wh),
        ).where(*where).group_by(GpuUsageDaily.username, GpuUsageDaily.server_id)
    )).all()
    active_days = dict((await db.execute(
        select(GpuUsageDaily.username, func.count(distinct(GpuUsageDaily.day)))
        .where(*where).group_by(GpuUsageDaily.username)
    )).all())
    covered = (await db.execute(select(distinct(GpuUsageDaily.day)).where(*where))).scalars().all()
    history = (await db.execute(select(distinct(GpuUsageDaily.day)))).scalars().all()

    users: dict[str, dict] = defaultdict(lambda: {"gpu": 0.0, "presence": 0.0, "util": 0.0, "energy": 0.0, "servers": []})
    idle_minutes = idle_energy = 0.0
    for username, sid, gpu, presence, util, energy in totals:
        if username == IDLE_USER:
            idle_minutes += gpu
            idle_energy += energy
            continue
        entry = users[username]
        entry["gpu"] += gpu
        entry["presence"] += presence
        entry["util"] += util
        entry["energy"] += energy
        entry["servers"].append(ServerShare(server_id=sid, server_name=names.get(sid, f"server {sid}"), gpu_hours=_hours(gpu)))

    held = sum(entry["gpu"] for entry in users.values())
    held_util = sum(entry["util"] for entry in users.values())
    held_energy = sum(entry["energy"] for entry in users.values())
    ranked = sorted(users.items(), key=lambda item: (-item[1]["gpu"], item[0]))
    return UsersResponse(
        start=start, end=end, server_id=server_id,
        coverage=_ranges(covered), history=_ranges(history),
        lab=LabUsage(
            gpu_hours=_hours(held), idle_gpu_hours=_hours(idle_minutes),
            avg_utilization=round(held_util / held, 1) if held else None,
            energy_kwh=round((held_energy + idle_energy) / 1000, 2), users=len(users),
        ),
        users=[
            UserUsage(
                username=username, gpu_hours=_hours(entry["gpu"]), presence_hours=_hours(entry["presence"]),
                share=round(entry["gpu"] / held, 4) if held else 0.0,
                avg_utilization=round(entry["util"] / entry["gpu"], 1) if entry["gpu"] else None,
                energy_kwh=round(entry["energy"] / 1000, 2), active_days=active_days.get(username, 0),
                servers=sorted(entry["servers"], key=lambda share: -share.gpu_hours),
            )
            for username, entry in ranked
        ],
    )


@router.get("/timeseries", response_model=TimeseriesResponse)
async def usage_timeseries(
    start: Optional[date] = Query(None, alias="from"),
    end: Optional[date] = Query(None, alias="to"),
    bucket: Literal["day", "week", "month"] = "day",
    user: Optional[str] = None,
    server_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    start, end = _range(start, end)
    rows = (await db.execute(
        select(GpuUsageDaily.day, GpuUsageDaily.username, func.sum(GpuUsageDaily.gpu_minutes))
        .where(*_filters(start, end, server_id)).group_by(GpuUsageDaily.day, GpuUsageDaily.username)
    )).all()

    starts: list[date] = []
    days_in: dict[date, int] = defaultdict(int)
    day = start
    while day <= end:
        key = bucket_start(day, bucket)
        if not starts or starts[-1] != key:
            starts.append(key)
        days_in[key] += 1
        day += timedelta(days=1)
    index = {key: i for i, key in enumerate(starts)}

    covered: dict[date, set[date]] = defaultdict(set)
    minutes: dict[str, list[float]] = defaultdict(lambda: [0.0] * len(starts))
    for day, username, gpu in rows:
        key = bucket_start(day, bucket)
        covered[key].add(day)
        if user is None or username in (user, IDLE_USER):
            minutes[username][index[key]] += gpu

    def series(values: list[float]) -> list[float | None]:
        return [_hours(v) if covered[key] else None for key, v in zip(starts, values)]

    idle = minutes.pop(IDLE_USER, [0.0] * len(starts))
    return TimeseriesResponse(
        start=start, end=end, bucket=bucket,
        buckets=[Bucket(start=key, days=days_in[key], covered_days=len(covered[key])) for key in starts],
        series=[
            UserSeries(username=name, gpu_hours=series(values))
            for name, values in sorted(minutes.items(), key=lambda item: -sum(item[1]))
        ],
        idle_gpu_hours=series(idle),
    )


@router.get("/calendar", response_model=CalendarResponse)
async def usage_calendar(
    start: Optional[date] = Query(None, alias="from"),
    end: Optional[date] = Query(None, alias="to"),
    server_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    start, end = _range(start, end, CALENDAR_RANGE_DAYS)
    where = _filters(start, end, server_id)
    rows = (await db.execute(
        select(
            GpuUsageDaily.day, GpuUsageDaily.username,
            func.sum(GpuUsageDaily.gpu_minutes), func.sum(GpuUsageDaily.util_minutes),
        ).where(*where).group_by(GpuUsageDaily.day, GpuUsageDaily.username).order_by(GpuUsageDaily.day)
    )).all()

    days: dict[str, list[tuple[date, float, float | None]]] = defaultdict(list)
    totals: dict[str, float] = defaultdict(float)
    covered = set()
    for day, username, gpu, util in rows:
        covered.add(day)
        if username == IDLE_USER:
            continue
        totals[username] += gpu
        days[username].append((day, _hours(gpu), round(util / gpu, 1) if gpu else None))
    return CalendarResponse(
        start=start, end=end, server_id=server_id, coverage=_ranges(covered),
        users=[
            CalendarUser(username=name, gpu_hours=_hours(total), active_days=len(days[name]), days=days[name])
            for name, total in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
        ],
    )
