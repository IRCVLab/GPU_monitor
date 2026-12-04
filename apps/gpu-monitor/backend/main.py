"""FastAPI application entry point."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import delete

try:
    from .config import get_settings
    from .database import AsyncSessionLocal, init_db, preflight_live_database
    from .event_logger import log_event
    from .gpu_usage import refresh_usage_rollups
    from .live_database import list_backups, run_database_maintenance, sqlite_path_from_url
    from .models import EventLog
    from .note_expiry import delete_expired_notes
except ImportError:  # pragma: no cover - direct execution fallback
    from config import get_settings
    from database import AsyncSessionLocal, init_db, preflight_live_database
    from event_logger import log_event
    from gpu_usage import refresh_usage_rollups
    from live_database import list_backups, run_database_maintenance, sqlite_path_from_url
    from models import EventLog
    from note_expiry import delete_expired_notes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


async def cleanup_old_logs() -> None:
    """7일 이상 지난 이벤트 로그 삭제."""
    try:
        cutoff = datetime.utcnow() - timedelta(days=7)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(EventLog).where(EventLog.created_at < cutoff))
            await db.commit()
        logger.debug("Event log cleanup done (cutoff=%s)", cutoff.date())
    except Exception as exc:
        logger.error("Event log cleanup failed: %s", exc)


async def cleanup_expired_notes() -> None:
    try:
        async with AsyncSessionLocal() as db:
            deleted = await delete_expired_notes(db)
            await db.commit()
        if deleted > 0:
            logger.info("Expired note cleanup removed %d note(s)", deleted)
    except Exception as exc:
        logger.error("Expired note cleanup failed: %s", exc)


USAGE_ROLLUP_INTERVAL_SECONDS = 600


async def _usage_rollup_loop() -> None:
    """Backfill on the first pass, then keep today's usage rollup fresh and prune raw history."""
    while True:
        try:
            settings = get_settings()
            days = await refresh_usage_rollups(
                AsyncSessionLocal,
                retention_days=settings.gpu_metrics_retention_days,
                nominal_seconds=settings.archive_interval or 60,
            )
            logger.debug("GPU usage rollup refreshed %d day(s)", len(days))
        except Exception as exc:
            logger.error("GPU usage rollup failed: %s", exc)
        await asyncio.sleep(USAGE_ROLLUP_INTERVAL_SECONDS)


async def _log_cleanup_loop() -> None:
    await cleanup_old_logs()
    while True:
        await asyncio.sleep(60)
        await cleanup_old_logs()


async def _note_cleanup_loop() -> None:
    await cleanup_expired_notes()
    while True:
        await asyncio.sleep(5)
        await cleanup_expired_notes()


DATABASE_MAINTENANCE_INTERVAL = timedelta(days=1)
# First run waits out the deploy so its full-file read does not compete with startup traffic.
DATABASE_MAINTENANCE_STARTUP_DELAY = timedelta(minutes=10)


def _backup_dir(settings) -> Path | None:
    return Path(settings.monitoring_database_backup_dir).expanduser() if settings.monitoring_database_backup_dir else None


def database_maintenance_delay(backup_dir: Path | None, now: datetime) -> float:
    """Seconds until the next daily maintenance, so restarts do not reset the daily cadence."""
    delay = DATABASE_MAINTENANCE_STARTUP_DELAY
    daily = [backup for backup in list_backups(backup_dir) if not backup.pre_schema_change] if backup_dir else []
    if daily:
        delay = max(delay, daily[-1].created_at + DATABASE_MAINTENANCE_INTERVAL - now)
    return delay.total_seconds()


async def run_database_maintenance_job() -> None:
    settings = get_settings()
    path = sqlite_path_from_url(settings.database_url)
    try:
        backup = await asyncio.to_thread(
            run_database_maintenance,
            path,
            _backup_dir(settings),
            settings.monitoring_database_backup_keep,
        )
    except Exception as exc:
        logger.error("Database maintenance failed: %s", exc)
        await log_event("database_maintenance_failed", "critical", f"Database maintenance failed: {exc}")
        if not settings.monitoring_disable_slack:
            try:
                from .slack_client import notify_database_maintenance_failure
            except ImportError:  # pragma: no cover - direct execution fallback
                from slack_client import notify_database_maintenance_failure
            await notify_database_maintenance_failure(str(exc))
        return
    logger.info("Database maintenance passed integrity check; backup=%s", backup)


async def _database_maintenance_loop() -> None:
    delay = database_maintenance_delay(_backup_dir(get_settings()), datetime.now(timezone.utc))
    while True:
        await asyncio.sleep(delay)
        await run_database_maintenance_job()
        delay = DATABASE_MAINTENANCE_INTERVAL.total_seconds()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    live_database_guarded = settings.monitoring_expected_server_count > 0
    if live_database_guarded:
        logger.info("Starting up — preflighting live database before schema initialization")
        snapshot = await asyncio.to_thread(
            preflight_live_database,
            settings.database_url,
            settings.monitoring_expected_server_count,
            _backup_dir(settings),
        )
        logger.info(
            "Live database preflight passed with %d registered server(s)",
            snapshot.server_count,
        )

    logger.info("Starting up — initialising database")
    await init_db()
    slack_socket_service = None
    try:
        from .hardware import HardwareMonitor, read_hardware_snapshots
        from .routers.hardware import _SNAPSHOT_PATH
        from .models import Server
        from .ws_manager import ws_manager
    except ImportError:  # pragma: no cover - direct execution fallback
        from hardware import HardwareMonitor, read_hardware_snapshots
        from routers.hardware import _SNAPSHOT_PATH
        from models import Server
        from ws_manager import ws_manager
    from sqlalchemy import select

    hardware_monitor = HardwareMonitor(
        AsyncSessionLocal, interval=settings.hardware_collect_interval,
        gpu_archive_interval=settings.archive_interval,
        psu_ratings=settings.hardware_psu_rated_output_watts,
    )
    app.state.hardware_monitor = hardware_monitor
    hardware_task = None
    if settings.hardware_collect_enabled and not settings.monitoring_disable_collectors:
        async with AsyncSessionLocal() as db:
            hardware_servers = (await db.execute(select(Server))).scalars().all()
        snapshots = read_hardware_snapshots(_SNAPSHOT_PATH)
        await hardware_monitor.initialize_power_logging(snapshots)
        await hardware_monitor.seed_snapshots(hardware_servers, snapshots)
        await hardware_monitor.cleanup()
        hardware_task = asyncio.create_task(hardware_monitor.run(ws_manager.broadcast))

    if settings.monitoring_disable_collectors:
        logger.info("Collector manager disabled by MONITORING_DISABLE_COLLECTORS")
    else:
        try:
            from sqlalchemy import select
            try:
                from .models import Server
                from .collectors import manager
            except ImportError:  # pragma: no cover - direct execution fallback
                from models import Server
                import collectors.manager as manager

            async with AsyncSessionLocal() as db:
                result = await db.execute(select(Server))
                servers = result.scalars().all()

            await manager.start_all(servers)
            logger.info("Collector manager started for %d server(s)", len(servers))
        except Exception as exc:
            logger.warning("Collector manager not available: %s", exc)

    if settings.monitoring_disable_slack:
        logger.info("Slack Socket Mode disabled by MONITORING_DISABLE_SLACK")
    else:
        try:
            try:
                from .slack_socket import slack_socket_service as _slack_socket_service
            except ImportError:  # pragma: no cover - direct execution fallback
                from slack_socket import slack_socket_service as _slack_socket_service
            slack_socket_service = _slack_socket_service
            slack_socket_service.start()
        except Exception as exc:
            logger.warning("Slack Socket Mode not available: %s", exc)

    log_cleanup_task = asyncio.create_task(_log_cleanup_loop())
    note_cleanup_task = asyncio.create_task(_note_cleanup_loop())
    usage_rollup_task = asyncio.create_task(_usage_rollup_loop())
    maintenance_task = asyncio.create_task(_database_maintenance_loop()) if live_database_guarded else None

    yield

    if hardware_task is not None:
        hardware_task.cancel()
        try:
            await hardware_task
        except asyncio.CancelledError:
            pass
    hardware_monitor.close()
    log_cleanup_task.cancel()
    note_cleanup_task.cancel()
    usage_rollup_task.cancel()
    if maintenance_task is not None:
        maintenance_task.cancel()

    logger.info("Shutting down — cancelling collector tasks")
    try:
        try:
            from .collectors import manager
        except ImportError:  # pragma: no cover - direct execution fallback
            import collectors.manager as manager
        # Cancel all running collector tasks
        for server_id in list(manager._tasks.keys()):
            await manager.remove_server(server_id)
    except Exception as exc:
        logger.warning("Error during collector shutdown: %s", exc)
    if slack_socket_service is not None:
        slack_socket_service.stop()


app = FastAPI(title="GPU Monitor", version="3.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

try:
    from .routers import hardware, logs, metrics, notes, power_flow, servers, slack, usage  # noqa: E402
except ImportError:  # pragma: no cover - direct execution fallback
    from routers import hardware, logs, metrics, notes, power_flow, servers, slack, usage  # noqa: E402

app.include_router(servers.router)
app.include_router(notes.router)
app.include_router(metrics.router)
app.include_router(slack.router)
app.include_router(logs.router)
app.include_router(hardware.router)
app.include_router(power_flow.router)
app.include_router(usage.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
