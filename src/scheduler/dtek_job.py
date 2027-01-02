import asyncio
import os
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.bot.constants import KYIV_TZ
from src.bot.lang_pack.container import LangContainer
from src.db.models import DtekFetchStatus, DtekSchedule, DtekScheduleImage
from src.dtek import ParsedSchedule, fetch_schedules
from src.dtek_image import render_schedule
from src.logger.main import logger
from src.scheduler.generator_job import gen_schedule_enabled, on_dtek_refresh

# GitHub caches the mirrors for 5 minutes, so polling faster only re-reads the same copy.
REFRESH_INTERVAL_SECONDS = 300
JITTER = 0.1
FAILURE_BACKOFF_START_SECONDS = 300
FAILURE_BACKOFF_MAX_SECONDS = 3600
JOB_ID = "dtek_refresh"

_backoff = FAILURE_BACKOFF_START_SECONDS
# {(group_code, day): (hours, site_updated)} last written to the DB; unchanged refreshes skip the write.
_last_rows: dict = {}


async def seconds_until_next_fetch(session: AsyncSession) -> float:
    """Based on the DB, so restarts/deploys don't trigger an extra request to DTEK."""
    last_fetched = (await session.execute(select(func.max(DtekSchedule.date_fetched)))).scalar_one()
    if last_fetched is None:
        return 0
    elapsed = (datetime.now(UTC) - last_fetched).total_seconds()
    return max(0, REFRESH_INTERVAL_SECONDS - elapsed)


async def refresh_once(session: AsyncSession) -> None:
    global _last_rows
    schedules = await fetch_schedules()
    # Lets the bot tell "DTEK hasn't published this day" from "our fetching is broken".
    success = insert(DtekFetchStatus).values(id=1, last_success_at=func.now())
    await session.execute(
        success.on_conflict_do_update(index_elements=["id"], set_={"last_success_at": success.excluded.last_success_at})
    )
    rows = {(s.group_code, s.day): (s.hours, s.site_updated) for s in schedules}
    # Nothing published keeps the stored days as they are.
    if not schedules or rows == _last_rows:
        await session.commit()
        return

    stmt = insert(DtekSchedule).values(
        [
            {"group_code": s.group_code, "day": s.day, "hours": s.hours, "site_updated": s.site_updated}
            for s in schedules
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["group_code", "day"],
        set_={"hours": stmt.excluded.hours, "site_updated": stmt.excluded.site_updated, "date_fetched": func.now()},
    )
    await session.execute(stmt)
    # Same transaction as the schedule rows, so the bot never sees new data with an old image (or vice versa).
    await store_images(session, schedules, rows)
    await session.commit()

    site_updated = {s.site_updated for s in schedules}
    if site_updated != {updated for _, updated in _last_rows.values()}:
        logger.info(f"DTEK schedules updated (site updated {', '.join(sorted(site_updated))}): {len(schedules)} rows")
    _last_rows = rows

    if gen_schedule_enabled():
        await on_dtek_refresh(session)


async def store_images(session: AsyncSession, schedules: list[ParsedSchedule], rows: dict) -> None:
    """Re-renders DTEK_GROUP's changed days (yesterday..tomorrow) in every language; keeps at most 3 days x langs."""
    group = os.getenv("DTEK_GROUP")
    if not group:
        return
    today = datetime.now(KYIV_TZ).date()
    yesterday, tomorrow = today - timedelta(days=1), today + timedelta(days=1)
    changed = [
        s
        for s in schedules
        if s.group_code == group
        and yesterday <= s.day <= tomorrow
        and rows[(s.group_code, s.day)] != _last_rows.get((s.group_code, s.day))
    ]
    if changed:
        # Rendering is CPU-bound; keep it off the event loop the heartbeat job shares.
        images = await asyncio.to_thread(_render_images, changed)
        stmt = insert(DtekScheduleImage).values(images)
        stmt = stmt.on_conflict_do_update(
            index_elements=["group_code", "day", "lang"],
            set_={"png": stmt.excluded.png, "hours": stmt.excluded.hours, "site_updated": stmt.excluded.site_updated},
        )
        await session.execute(stmt)
        logger.debug(f"Rendered {len(images)} DTEK schedule images for {[str(s.day) for s in changed]}")
    await session.execute(
        delete(DtekScheduleImage).where(or_(DtekScheduleImage.day < yesterday, DtekScheduleImage.group_code != group))
    )


def _render_images(schedules: list[ParsedSchedule]) -> list[dict]:
    langpacks = list(LangContainer())
    return [
        {
            "group_code": s.group_code,
            "day": s.day,
            "lang": langpack.LANG_CODE,
            "png": render_schedule(s, langpack),
            "hours": s.hours,
            "site_updated": s.site_updated,
        }
        for s in schedules
        for langpack in langpacks
    ]


async def dtek_job(scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regular runs follow the interval trigger; "still fresh" and failures move the next run explicitly."""
    global _backoff
    try:
        async with session_factory() as session:
            delay = await seconds_until_next_fetch(session)
            if delay > 0:
                logger.debug(f"DTEK schedules are fresh, next fetch in {delay:.0f}s")
            else:
                await refresh_once(session)
                _backoff = FAILURE_BACKOFF_START_SECONDS
                return
    except Exception as exc:
        logger.error(f"DTEK refresh failed, retrying in {_backoff}s: {exc!r}")
        delay = _backoff
        _backoff = min(_backoff * 2, FAILURE_BACKOFF_MAX_SECONDS)
    scheduler.modify_job(JOB_ID, next_run_time=datetime.now(UTC) + timedelta(seconds=delay))


def add_dtek_job(scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]) -> None:
    scheduler.add_job(
        dtek_job,
        IntervalTrigger(seconds=REFRESH_INTERVAL_SECONDS, jitter=REFRESH_INTERVAL_SECONDS * JITTER),
        args=[scheduler, session_factory],
        id=JOB_ID,
        next_run_time=datetime.now(UTC),
    )
