import asyncio
import os
import time
from typing import Optional
from datetime import datetime, UTC

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.models import Status, Heartbeat
from src.enums import Label
from src.logger.main import logger
from src.scheduler.dtek_job import add_dtek_job
from src.scheduler.generator_job import add_generator_job, on_power_off
from src.utils import get_database_url

LAST_SEEN_TIMESTAMP = None
WAIT_TILL_MAKE_DECISION = 5
STARTED_AT = time.monotonic()


def gen_schedule_enabled() -> bool:
    return os.getenv("GEN_SCHEDULE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


async def get_heartbeat(session: AsyncSession, label: str) -> Heartbeat | None:
    result = await session.execute(select(Heartbeat).where(Heartbeat.label == label).limit(1))
    return result.scalar_one_or_none()


async def get_last_event_value(session: AsyncSession, label: str) -> Optional[bool]:
    result = await session.execute(
        select(Status.value).where(Status.label == label).order_by(Status.date_created.desc()).limit(1)
    )
    return result.scalar_one_or_none()


async def record_event_if_changed(session: AsyncSession, value: bool, label: str) -> bool:
    last_value = await get_last_event_value(session, label)

    if last_value is not None and last_value == value:
        return False

    session.add(Status(value=value, label=label))
    await session.commit()
    return True


def detect_power_value(current_dt: datetime, heartbeat_dt: datetime, interval: int) -> bool:
    # Business logic desc:
    # If time diff became too large between current datetime and datetime from DB,
    # it means that power outage happen and client that performs heartbeat is dead -> interpret as POWER_OFF.
    # If the diff is within acceptable limits -> interpret as POWER_ON
    diff = current_dt - heartbeat_dt
    compare = int(interval) * WAIT_TILL_MAKE_DECISION
    return diff.total_seconds() <= compare


async def poll_once(session_factory: async_sessionmaker[AsyncSession], interval: int) -> None:
    global LAST_SEEN_TIMESTAMP

    async with session_factory() as session:
        for label in list(Label):
            heartbeat = await get_heartbeat(session, label)
            if not heartbeat:
                logger.warning(f'Heartbeat labeled as "{label}" not found. Creating init heartbeat...')
                # Epoch timestamp -> interpreted as offline until the first real heartbeat arrives
                heartbeat = Heartbeat(label=label, timestamp=datetime.fromtimestamp(0, UTC))
                session.add(heartbeat)
                await session.commit()

            LAST_SEEN_TIMESTAMP = datetime.now(UTC)
            power_value = detect_power_value(
                current_dt=LAST_SEEN_TIMESTAMP, heartbeat_dt=heartbeat.timestamp, interval=interval
            )
            # After a restart (e.g. deploy) pi_server was down too, so the stored heartbeat is stale
            # even though devices are alive. Don't declare "offline" until devices had a full window to report.
            in_startup_grace = time.monotonic() - STARTED_AT < int(interval) * WAIT_TILL_MAKE_DECISION
            if not power_value and in_startup_grace:
                logger.info(f"{label}: heartbeat is stale, skipping offline decision during startup grace period")
                continue

            changed = await record_event_if_changed(session=session, value=power_value, label=label)

            if changed:
                from_v = "offline" if power_value else "online"
                to_v = "online" if power_value else "offline"
                logger.info(f"{label} device status changed: {from_v} -> {to_v}")
                if label == Label.power and not power_value and gen_schedule_enabled():
                    await on_power_off(session)


async def heartbeat_job(session_factory: async_sessionmaker[AsyncSession], interval: int) -> None:
    try:
        await poll_once(session_factory=session_factory, interval=interval)
    except Exception as exc:
        logger.error(f"Poll error: {exc!r}")


async def run_scheduler() -> None:
    interval_s = float(os.getenv("LISTEN_HEARTBEAT_INTERVAL_SECONDS", "10"))

    engine = create_async_engine(
        get_database_url(),
        pool_pre_ping=True,
        pool_size=3,  # heartbeat job + DTEK refresh job + generator schedule rebuild
        max_overflow=0,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    # A late tick still runs (no misfire skipping); overlapping/backlogged runs collapse into one.
    scheduler = AsyncIOScheduler(
        timezone=UTC, job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": None}
    )
    scheduler.add_job(
        heartbeat_job,
        "interval",
        seconds=interval_s,
        kwargs={"session_factory": session_factory, "interval": int(interval_s)},
        id="heartbeat_poll",
        next_run_time=datetime.now(UTC),
    )
    if os.getenv("DTEK_PARSE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
        add_dtek_job(scheduler, session_factory)
    else:
        logger.info("DTEK_PARSE_ENABLED is not set, DTEK schedule refresh is off")
    if gen_schedule_enabled():
        add_generator_job(scheduler, session_factory)
    else:
        logger.info("GEN_SCHEDULE_ENABLED is not set, generator schedules are off")

    scheduler.start()
    logger.info(f"Started polling every {interval_s:.1f}s")
    try:
        await asyncio.Event().wait()
    finally:
        scheduler.shutdown(wait=False)
        await engine.dispose()


def start_scheduler() -> None:
    asyncio.run(run_scheduler())
