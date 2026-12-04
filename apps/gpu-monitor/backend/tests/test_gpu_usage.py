import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.gpu_usage import IDLE_USER, refresh_usage_rollups, rollup_day
from backend.models import Base, GpuMetric, GpuUsageDaily, Server

# 2026-12-01 00:00 Asia/Seoul is 2026-11-30 15:00 UTC.
DAY = date(2026, 12, 1)
DAY_START = datetime(2026, 11, 30, 15, 0)


def sample(seconds, users=(), util=0, power=0, server=1, gpu=0):
    return (server, gpu, DAY_START + timedelta(seconds=seconds), util, power, tuple(users))


def by_user(rows):
    return {(row["server_id"], row["username"]): row for row in rows}


class RollupMathTests(unittest.TestCase):
    def test_shared_gpu_splits_minutes_utilization_and_energy(self):
        rows = by_user(rollup_day([sample(0, ["a", "b"], 80, 300), sample(60, ["a", "b"], 80, 300)], DAY))
        a, b = rows[(1, "a")], rows[(1, "b")]
        self.assertEqual((a["gpu_minutes"], a["presence_minutes"]), (1.0, 2.0))
        self.assertEqual(a, {**b, "username": "a"})
        self.assertEqual(a["util_minutes"] / a["gpu_minutes"], 80)
        self.assertAlmostEqual(a["energy_wh"], 300 * 2 / 60 / 2)

    def test_gap_over_cap_counts_one_nominal_interval(self):
        rows = by_user(rollup_day([sample(0, ["a"]), sample(60, ["a"]), sample(60 + 3600, ["a"]), sample(60 + 3600 + 120, ["a"])], DAY))
        # first sample 1 nominal minute, then 1, then the 1 h gap counts 1, then a real 2 min gap.
        self.assertEqual(rows[(1, "a")]["gpu_minutes"], 5.0)

    def test_idle_gpu_is_booked_to_reserved_user(self):
        rows = by_user(rollup_day([sample(0), sample(60, ["a"])], DAY))
        self.assertEqual(rows[(1, IDLE_USER)]["gpu_minutes"], 1.0)
        self.assertEqual(rows[(1, "a")]["gpu_minutes"], 1.0)

    def test_asia_seoul_midnight_splits_days_and_keeps_real_interval(self):
        before, after = sample(-30, ["a"]), sample(30, ["a"])
        self.assertEqual(rollup_day([before, after], DAY)[0]["gpu_minutes"], 1.0)
        self.assertEqual(rollup_day([before, after], DAY - timedelta(days=1))[0]["gpu_minutes"], 1.0)
        self.assertEqual(rollup_day([sample(-30, ["a"])], DAY), [])

    def test_series_are_per_gpu(self):
        rows = by_user(rollup_day([sample(0, ["a"], gpu=0), sample(30, ["a"], gpu=1), sample(60, ["a"], gpu=0)], DAY))
        self.assertEqual(rows[(1, "a")]["gpu_minutes"], 3.0)


class DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = await self.make_db("usage.db")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def make_db(self, name):
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp.name) / name}")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return engine

    async def add_minutes(self, sessions, start_minute, count, users=("a",), server=1, gpu=0, util=50, power=200):
        async with sessions() as db:
            await db.execute(insert(GpuMetric), [
                dict(server_id=server, gpu_index=gpu, utilization=util, power_draw=power,
                     active_users=json.dumps(list(users)), collected_at=DAY_START + timedelta(minutes=start_minute + i))
                for i in range(count)])
            await db.commit()

    async def usage(self, sessions):
        async with sessions() as db:
            rows = (await db.execute(select(GpuUsageDaily).order_by(GpuUsageDaily.day, GpuUsageDaily.server_id, GpuUsageDaily.username))).scalars()
            return [(r.day, r.server_id, r.username, round(r.gpu_minutes, 6), round(r.presence_minutes, 6),
                     round(r.util_minutes, 6), round(r.energy_wh, 6)) for r in rows]

    async def raw_count(self, sessions):
        async with sessions() as db:
            return await db.scalar(select(func.count()).select_from(GpuMetric))


class RefreshTests(DbCase):
    async def test_rerun_rewrites_identical_rows(self):
        await self.add_minutes(self.sessions, 0, 90, users=("a", "b"))
        now = DAY_START + timedelta(days=1, hours=1)
        self.assertEqual(await refresh_usage_rollups(self.sessions, retention_days=400, now=now), [DAY, DAY + timedelta(days=1)])
        first = await self.usage(self.sessions)
        self.assertEqual(await refresh_usage_rollups(self.sessions, retention_days=400, now=now), [DAY + timedelta(days=1)])
        self.assertEqual(await self.usage(self.sessions), first)

    async def test_backfill_equals_incremental(self):
        incremental = self.sessions
        await self.add_minutes(incremental, 0, 600)
        await refresh_usage_rollups(incremental, retention_days=400, now=DAY_START + timedelta(minutes=601))
        await self.add_minutes(incremental, 600, 1440, users=("a", "c"))
        await self.add_minutes(incremental, 2000, 50, users=("b",), server=2)
        await refresh_usage_rollups(incremental, retention_days=400, now=DAY_START + timedelta(days=2, minutes=10))

        backfill = async_sessionmaker(await self.make_db("backfill.db"), expire_on_commit=False)
        await self.add_minutes(backfill, 0, 600)
        await self.add_minutes(backfill, 600, 1440, users=("a", "c"))
        await self.add_minutes(backfill, 2000, 50, users=("b",), server=2)
        await refresh_usage_rollups(backfill, retention_days=400, now=DAY_START + timedelta(days=2, minutes=10))

        self.assertEqual(await self.usage(incremental), await self.usage(backfill))
        days = {row[0] for row in await self.usage(backfill)}
        self.assertEqual(days, {DAY, DAY + timedelta(days=1)})

    async def test_prune_keeps_days_without_final_rollup(self):
        await self.add_minutes(self.sessions, 0, 10)                     # DAY
        await self.add_minutes(self.sessions, 3 * 1440, 10)              # DAY + 3
        late = DAY_START + timedelta(days=10)
        from backend.gpu_usage import prune_raw_metrics
        await prune_raw_metrics(self.sessions, {}, retention_days=2, now=late)
        self.assertEqual(await self.raw_count(self.sessions), 20)

        await refresh_usage_rollups(self.sessions, retention_days=2, now=late)
        self.assertEqual(await self.raw_count(self.sessions), 0)
        self.assertEqual({row[0] for row in await self.usage(self.sessions)}, {DAY, DAY + timedelta(days=3)})

    async def test_prune_respects_retention_window(self):
        await self.add_minutes(self.sessions, 0, 10)
        await self.add_minutes(self.sessions, 5 * 1440, 10)
        await refresh_usage_rollups(self.sessions, retention_days=3, now=DAY_START + timedelta(days=6, hours=1))
        self.assertEqual(await self.raw_count(self.sessions), 10)


class ApiTests(DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from backend.config import Settings
        settings = Settings(_env_file=None, secret_key='isolated-testing-secret-key', admin_password='isolated-testing-password',
                            database_url='sqlite+aiosqlite:///:memory:', monitoring_disable_collectors=True, monitoring_disable_slack=True)
        config = patch('backend.config.get_settings', return_value=settings)
        config.start()
        self.addCleanup(config.stop)
        from backend.routers import usage

        async def session():
            async with self.sessions() as db:
                yield db
        app = FastAPI()
        app.include_router(usage.router)
        app.dependency_overrides[usage.get_db] = session
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)
        async with self.sessions() as db:
            db.add_all([Server(id=1, name='Poseidon', host='a', ssh_user='m'), Server(id=2, name='Hinton', host='b', ssh_user='m')])
            await db.commit()
        # DAY: a+b share server 1 GPU 0 for 60 min; b alone on server 2 for 120 min at 10 %; GPU 1 idle 60 min.
        await self.add_minutes(self.sessions, 0, 60, users=("a", "b"), util=90, power=300)
        await self.add_minutes(self.sessions, 0, 120, users=("b",), server=2, util=10, power=100)
        await self.add_minutes(self.sessions, 0, 60, users=(), gpu=1, util=0, power=50)
        # DAY + 9: a alone 30 min.
        await self.add_minutes(self.sessions, 9 * 1440, 30, users=("a",))
        await refresh_usage_rollups(self.sessions, retention_days=400, now=DAY_START + timedelta(days=11))

    async def get(self, path, **params):
        return await self.client.get(path, params=params)

    async def test_users_totals_shares_and_server_split(self):
        response = await self.get('/usage/users', **{'from': '2026-12-01', 'to': '2026-12-31'})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        users = {u['username']: u for u in body['users']}
        self.assertEqual([u['username'] for u in body['users']], ['b', 'a'])
        self.assertEqual(users['b']['gpu_hours'], 2.5)
        self.assertEqual(users['a']['gpu_hours'], 1.0)
        self.assertEqual(users['a']['active_days'], 2)
        self.assertEqual(users['b']['servers'], [
            {'server_id': 2, 'server_name': 'Hinton', 'gpu_hours': 2.0},
            {'server_id': 1, 'server_name': 'Poseidon', 'gpu_hours': 0.5}])
        self.assertAlmostEqual(users['b']['avg_utilization'], round((0.5 * 90 + 2 * 10) / 2.5, 1))
        self.assertAlmostEqual(users['b']['share'] + users['a']['share'], 1.0, places=3)
        self.assertEqual(body['lab']['idle_gpu_hours'], 1.0)
        self.assertEqual(body['lab']['gpu_hours'], 3.5)
        self.assertEqual(body['lab']['users'], 2)
        self.assertEqual(body['coverage'], [{'start': '2026-12-01', 'end': '2026-12-01'}, {'start': '2026-12-10', 'end': '2026-12-10'}])
        self.assertEqual(body['history'], body['coverage'])
        self.assertNotIn(IDLE_USER, users)

    async def test_server_filter(self):
        body = (await self.get('/usage/users', **{'from': '2026-12-01', 'to': '2026-12-31', 'server_id': 2})).json()
        self.assertEqual([(u['username'], u['gpu_hours']) for u in body['users']], [('b', 2.0)])
        self.assertEqual(body['lab']['idle_gpu_hours'], 0.0)
        self.assertEqual(body['coverage'], [{'start': '2026-12-01', 'end': '2026-12-01'}])

    async def test_range_validation(self):
        self.assertEqual((await self.get('/usage/users', **{'from': '2026-12-02', 'to': '2026-12-01'})).status_code, 422)
        self.assertEqual((await self.get('/usage/users', **{'from': '2026-13-01'})).status_code, 422)
        self.assertEqual((await self.get('/usage/users', **{'from': '2020-01-01', 'to': '2026-12-01'})).status_code, 422)
        year = await self.get('/usage/timeseries', **{'from': '2025-12-02', 'to': '2026-12-01', 'bucket': 'week'})
        self.assertEqual(year.status_code, 200)

    async def test_timeseries_marks_buckets_without_data_as_null(self):
        body = (await self.get('/usage/timeseries', **{'from': '2026-12-01', 'to': '2026-12-03'})).json()
        self.assertEqual([b['covered_days'] for b in body['buckets']], [1, 0, 0])
        series = {s['username']: s['gpu_hours'] for s in body['series']}
        self.assertEqual(series, {'b': [2.5, None, None], 'a': [0.5, None, None]})
        self.assertEqual(body['idle_gpu_hours'], [1.0, None, None])

    async def test_timeseries_week_buckets_and_user_filter(self):
        body = (await self.get('/usage/timeseries', **{'from': '2026-11-30', 'to': '2026-12-13', 'bucket': 'week', 'user': 'a'})).json()
        self.assertEqual([(b['start'], b['days'], b['covered_days']) for b in body['buckets']],
                         [('2026-11-30', 7, 1), ('2026-12-07', 7, 1)])
        self.assertEqual(body['series'], [{'username': 'a', 'gpu_hours': [0.5, 0.5]}])
        self.assertEqual((await self.get('/usage/timeseries', bucket='year')).status_code, 422)

    async def test_calendar_lists_user_days_and_coverage(self):
        body = (await self.get('/usage/calendar', **{'from': '2026-11-25', 'to': '2026-12-31'})).json()
        self.assertEqual([u['username'] for u in body['users']], ['b', 'a'])
        a = body['users'][1]
        self.assertEqual(a['days'], [['2026-12-01', 0.5, 90.0], ['2026-12-10', 0.5, 50.0]])
        self.assertEqual((a['gpu_hours'], a['active_days']), (1.0, 2))
        b = body['users'][0]
        self.assertEqual(b['days'], [['2026-12-01', 2.5, round((0.5 * 90 + 2 * 10) / 2.5, 1)]])
        self.assertEqual(body['coverage'], [{'start': '2026-12-01', 'end': '2026-12-01'}, {'start': '2026-12-10', 'end': '2026-12-10'}])
        self.assertNotIn(IDLE_USER, [u['username'] for u in body['users']])

    async def test_calendar_server_filter_and_idle_only_day_counts_as_covered(self):
        body = (await self.get('/usage/calendar', **{'from': '2026-12-01', 'to': '2026-12-31', 'server_id': 2})).json()
        self.assertEqual([(u['username'], u['gpu_hours']) for u in body['users']], [('b', 2.0)])
        self.assertEqual(body['coverage'], [{'start': '2026-12-01', 'end': '2026-12-01'}])
        async with self.sessions() as db:
            await db.execute(insert(GpuUsageDaily), [dict(
                day=date(2026, 12, 20), server_id=1, username=IDLE_USER,
                gpu_minutes=60.0, presence_minutes=60.0, util_minutes=0.0, energy_wh=1.0)])
            await db.commit()
        body = (await self.get('/usage/calendar', **{'from': '2026-12-15', 'to': '2026-12-31'})).json()
        self.assertEqual(body['users'], [])
        self.assertEqual(body['coverage'], [{'start': '2026-12-20', 'end': '2026-12-20'}])

    async def test_calendar_defaults_to_a_year_and_validates_range(self):
        body = (await self.get('/usage/calendar', **{'to': '2026-12-31'})).json()
        self.assertEqual((body['start'], body['end']), ('2026-01-01', '2026-12-31'))
        self.assertEqual((await self.get('/usage/calendar', **{'from': '2026-12-02', 'to': '2026-12-01'})).status_code, 422)


if __name__ == "__main__":
    unittest.main()
