import os
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.bot.constants import KYIV_TZ
from src.db.models import DtekSchedule, GeneratorSchedule, Status
from src.dtek import outage_windows
from src.enums import Label
from src.generator_schedule import (
    build_schedule,
    curfew_end,
    expected_power_on,
    generator_runs,
    last_run,
    move_power_on,
    segments_from_json,
    segments_to_json,
    validate,
)
from src.logger.main import logger

# Enough to see the previous generator run and any chain of continued pieces before it.
HISTORY = timedelta(hours=24)
JOB_ID = "generator_schedule_rebuild"


def gen_schedule_enabled() -> bool:
    return os.getenv("GEN_SCHEDULE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


async def _latest_power_status(session: AsyncSession) -> Status | None:
    result = await session.execute(
        select(Status).where(Status.label == str(Label.power)).order_by(desc(Status.date_created)).limit(1)
    )
    return result.scalar_one_or_none()


async def _status_changes(session: AsyncSession, label: Label, until: datetime) -> list[tuple[datetime, bool]]:
    """Status changes of the last HISTORY before `until`, starting with the last change before that window."""
    since = until - HISTORY
    seed = await session.execute(
        select(Status)
        .where(Status.label == str(label), Status.date_created < since)
        .order_by(desc(Status.date_created))
        .limit(1)
    )
    rows = await session.execute(
        select(Status)
        .where(Status.label == str(label), Status.date_created >= since, Status.date_created <= until)
        .order_by(Status.date_created, Status.id)
    )
    return [(s.date_created, s.value) for s in [*seed.scalars(), *rows.scalars()]]


async def _expected_power_on(session: AsyncSession, start: datetime) -> datetime | None:
    """⚡: end of the next DTEK_GROUP window ending after `start`; None without DTEK data for the start's day."""
    group = os.getenv("DTEK_GROUP")
    if not group or os.getenv("DTEK_PARSE_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    day = start.astimezone(KYIV_TZ).date()
    # A window can cross midnight, so tomorrow's row gives its real end
    rows = await session.execute(
        select(DtekSchedule.day, DtekSchedule.hours).where(
            DtekSchedule.group_code == group, DtekSchedule.day.in_([day, day + timedelta(days=1)])
        )
    )
    hours_by_day = {row.day: row.hours for row in rows}
    if day not in hours_by_day:
        return None
    return expected_power_on(outage_windows(hours_by_day), start)


async def build_and_store(session: AsyncSession, outage_status: Status, start: datetime) -> None:
    power = await _status_changes(session, Label.power, start)
    generator = await _status_changes(session, Label.generator, start)
    last_gen_stop, prev_run = last_run(generator_runs(power, generator, start))
    expected = await _expected_power_on(session, start)

    segments = build_schedule(start, expected, last_gen_stop, prev_run)
    violations = validate(segments, start, expected, last_gen_stop, prev_run)
    if violations:
        logger.error(f"Generator schedule breaks hard rules: {violations}")

    session.add(
        GeneratorSchedule(
            outage_status_id=outage_status.id,
            planned_from=start,
            expected_power_on=expected,
            segments=segments_to_json(segments),
        )
    )
    await session.commit()

    plan = ", ".join(f"{s.start:%H:%M}-{s.end:%H:%M} {s.kind}{'?' if s.conditional else ''}" for s in segments)
    stop = f"{last_gen_stop.astimezone(KYIV_TZ):%d.%m %H:%M} after {prev_run}" if last_gen_stop else "none"
    power_on = f"{expected.astimezone(KYIV_TZ):%d.%m %H:%M}" if expected else "none"
    logger.info(f"Generator schedule built (expected power-on {power_on}, last generator stop {stop}): {plan}")


async def on_power_off(session: AsyncSession) -> None:
    """Called right after the POWER→OFF status row is inserted. Never raises: polling must go on."""
    try:
        outage_status = await _latest_power_status(session)
        await build_and_store(session, outage_status, outage_status.date_created)
    except Exception as exc:
        await session.rollback()
        logger.error(f"Generator schedule build failed: {exc!r}")


async def on_dtek_refresh(session: AsyncSession) -> None:
    """Called after new DTEK data is stored: if it moves the current plan's ⚡, move the ⚡ line. Never raises.

    The plan itself is kept: DTEK may edit an outage many times, and ⚡ doesn't shape the plan (see build_schedule).
    """
    try:
        outage_status = await _latest_power_status(session)
        if outage_status is None or outage_status.value:
            return
        result = await session.execute(
            select(GeneratorSchedule)
            .where(GeneratorSchedule.outage_status_id == outage_status.id)
            .order_by(desc(GeneratorSchedule.id))
            .limit(1)
        )
        schedule = result.scalar_one_or_none()
        if schedule is None:
            # The POWER→OFF build failed or raced this refresh
            await build_and_store(session, outage_status, datetime.now(KYIV_TZ))
            return
        # ⚡ as seen from where the plan started: after a late power-on ⚡(now) would jump to the next window
        expected = await _expected_power_on(session, schedule.planned_from)
        if expected == schedule.expected_power_on:
            return
        old, new = (
            f"{t.astimezone(KYIV_TZ):%d.%m %H:%M}" if t else "none" for t in (schedule.expected_power_on, expected)
        )
        schedule.segments = segments_to_json(move_power_on(segments_from_json(schedule.segments), expected))
        schedule.expected_power_on = expected
        await session.commit()
        logger.info(
            f"DTEK moved expected power-on {old} -> {new}, moved the ⚡ line of generator schedule {schedule.id}"
        )
    except Exception as exc:
        await session.rollback()
        logger.error(f"Moving the generator schedule's ⚡ line after a DTEK refresh failed: {exc!r}")


async def rebuild_job(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """At curfew end, re-plan the day if the outage is still going on."""
    try:
        start = curfew_end(datetime.now(KYIV_TZ))
        async with session_factory() as session:
            outage_status = await _latest_power_status(session)
            if outage_status is None or outage_status.value or outage_status.date_created >= start:
                return  # power is on, or the outage started after curfew end and already has its schedule
            await build_and_store(session, outage_status, start)
    except Exception as exc:
        logger.error(f"Generator schedule rebuild failed: {exc!r}")


def add_generator_job(scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]) -> None:
    # Must match curfew_end(): 06:00 Mon-Fri, 07:00 Sat-Sun
    trigger = OrTrigger(
        [
            CronTrigger(day_of_week="mon-fri", hour=6, timezone=KYIV_TZ),
            CronTrigger(day_of_week="sat,sun", hour=7, timezone=KYIV_TZ),
        ]
    )
    scheduler.add_job(rebuild_job, trigger, args=[session_factory], id=JOB_ID)
