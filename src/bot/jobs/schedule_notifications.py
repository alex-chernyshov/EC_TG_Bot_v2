import asyncio
import os
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from telegram import InlineKeyboardMarkup
from telegram.error import Forbidden
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from src.bot.constants import KYIV_TZ
from src.bot.keyboards import get_schedule_day_keyboard
from src.bot.lang_pack.base import BaseLangPack
from src.bot.utils import format_schedule, is_nighttime, send_message_with_retry
from src.db.models import DtekSchedule, User
from src.dtek import SITE_UPDATED_FORMAT, off_slots
from src.logger.main import logger


def _is_older(site_updated: str, than: str) -> bool:
    return datetime.strptime(site_updated, SITE_UPDATED_FORMAT) < datetime.strptime(than, SITE_UPDATED_FORMAT)


async def check_and_send_schedule_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notify about changes in the rest of today's DTEK schedule."""
    bot_data = context.application.bot_data
    group = os.getenv("DTEK_GROUP")
    if not group:
        return

    now = datetime.now(KYIV_TZ)
    today = now.date()
    try:
        async with bot_data["session_factory"]() as session:
            schedule = (
                await session.execute(
                    select(DtekSchedule).where(DtekSchedule.group_code == group, DtekSchedule.day == today)
                )
            ).scalar_one_or_none()

            # (day, hours, site_updated) of the last schedule users know about; hours is None if there was no row
            last = bot_data.get("last_notified_schedule")
            current = (today, schedule.hours, schedule.site_updated) if schedule else (today, None, None)
            if last is None or last[0] != today:
                # Bot start or a new day: whatever is in the DB now counts as already notified,
                # so midnight (yesterday's "tomorrow" row becoming today's) never notifies.
                bot_data["last_notified_schedule"] = current
                return
            if schedule is None:
                return

            _, last_hours, last_site_updated = last
            if last_hours is None:
                change = "appeared"
            elif _is_older(schedule.site_updated, last_site_updated):
                # The scheduler fell back to a mirror that lags behind; the fresh data comes back with the next fetch
                return
            else:
                # Only the rest of the day matters: edits to past half-hours (or to site_updated alone) are silent
                current_slot = now.hour * 2 + now.minute // 30
                if off_slots(schedule.hours)[current_slot:] == off_slots(last_hours)[current_slot:]:
                    bot_data["last_notified_schedule"] = current
                    return
                change = "changed"
            bot_data["last_notified_schedule"] = current

            users_result = await session.execute(select(User).where(User.schedule_notifs_enabled.is_(True)))
            users = users_result.scalars().all()

        is_night = is_nighttime()
        logger.info(
            f"Today's DTEK schedule {change} (site updated {schedule.site_updated}), "
            f"is_night={is_night}, notifying {len(users)} users..."
        )
        await _broadcast(
            bot_data,
            users,
            is_night,
            lambda langpack: (
                f"{langpack.NOTIF_SCHEDULE_CHANGED}\n\n"
                f"{escape_markdown(format_schedule(langpack, schedule), version=2)}\n\n{langpack.NOTIF_FOOTER}"
            ),
        )

    except Exception as e:
        logger.error(f"Error in check_and_send_schedule_notifications: {e!r}", exc_info=True)


async def check_and_send_tomorrow_schedule_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notify once that DTEK published tomorrow's schedule; the DB flag keeps it once across restarts."""
    bot_data = context.application.bot_data
    group = os.getenv("DTEK_GROUP")
    if not group:
        return

    tomorrow = datetime.now(KYIV_TZ).date() + timedelta(days=1)
    try:
        async with bot_data["session_factory"]() as session:
            # Claimed before sending: a crash mid-broadcast loses the rest, but nothing is ever sent twice.
            site_updated = (
                await session.execute(
                    update(DtekSchedule)
                    .where(
                        DtekSchedule.group_code == group,
                        DtekSchedule.day == tomorrow,
                        DtekSchedule.tomorrow_notified_at.is_(None),
                    )
                    # Keep date_fetched: its onupdate would make the scheduler postpone its next DTEK fetch
                    .values(tomorrow_notified_at=func.now(), date_fetched=DtekSchedule.date_fetched)
                    .returning(DtekSchedule.site_updated)
                )
            ).scalar_one_or_none()
            if site_updated is None:
                return
            await session.commit()

            users_result = await session.execute(select(User).where(User.schedule_notifs_enabled.is_(True)))
            users = users_result.scalars().all()

        is_night = is_nighttime()
        logger.info(
            f"Tomorrow's DTEK schedule published (site updated {site_updated}), "
            f"is_night={is_night}, notifying {len(users)} users..."
        )
        await _broadcast(
            bot_data,
            users,
            is_night,
            lambda langpack: f"{langpack.NOTIF_SCHEDULE_TOMORROW_PUBLISHED}\n\n{langpack.NOTIF_FOOTER}",
            lambda langpack: get_schedule_day_keyboard(langpack, tomorrow),
        )

    except Exception as e:
        logger.error(f"Error in check_and_send_tomorrow_schedule_notification: {e!r}", exc_info=True)


async def _broadcast(
    bot_data: dict,
    users: Sequence[User],
    is_night: bool,
    build_text: Callable[[BaseLangPack], str],
    build_markup: Callable[[BaseLangPack], InlineKeyboardMarkup] | None = None,
) -> None:
    """Send each user the message built from their language pack; silent at night unless they chose sound."""
    tasks: list[asyncio.Task] = []
    for user in users:
        langpack = bot_data["languages"].from_langcode(user.language_code)
        tasks.append(
            asyncio.create_task(
                send_message_with_retry(
                    bot_app=bot_data["app"],
                    semaphore=bot_data["semaphore"],
                    rate_limiter=bot_data["rate_limiter"],
                    user_id=user.id,
                    message_text=build_text(langpack),
                    disable_sound=is_night and not user.night_notif_sound_enabled,
                    reply_markup=build_markup(langpack) if build_markup else None,
                )
            )
        )

    results = await asyncio.gather(*tasks, return_exceptions=True)
    # Blocked/deactivated users are expected, so count them instead of logging an error per user
    forbidden_reasons: Counter[str] = Counter()
    for user, result in zip(users, results):
        if isinstance(result, Forbidden):
            forbidden_reasons[result.message.removeprefix("Forbidden: ")] += 1
        elif isinstance(result, Exception):
            logger.error(f"Schedule notification failed for user_id={user.id}: {result!r}")
    if forbidden_reasons:
        reasons_text = ", ".join(f"{reason} ({count})" for reason, count in forbidden_reasons.most_common())
        logger.info(f"Skipped {forbidden_reasons.total()} unreachable users: {reasons_text}")
