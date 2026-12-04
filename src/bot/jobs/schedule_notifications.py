import asyncio
import os
from collections import Counter
from datetime import datetime

from sqlalchemy import select
from telegram.error import Forbidden
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from src.bot.constants import KYIV_TZ
from src.bot.utils import format_schedule, is_nighttime, send_message_with_retry
from src.db.models import DtekSchedule, User
from src.dtek import SITE_UPDATED_FORMAT, off_slots
from src.logger.main import logger


def _is_older(site_updated: str, than: str) -> bool:
    return datetime.strptime(site_updated, SITE_UPDATED_FORMAT) < datetime.strptime(than, SITE_UPDATED_FORMAT)


async def check_and_send_schedule_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notify about changes in the rest of today's DTEK schedule (experimental, admins only)."""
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

            users_result = await session.execute(
                # Experimental: admins only
                select(User).where(User.schedule_notifs_enabled.is_(True), User.is_admin.is_(True))
            )
            users = users_result.scalars().all()

        is_night = is_nighttime()
        logger.info(
            f"Today's DTEK schedule {change} (site updated {schedule.site_updated}), "
            f"is_night={is_night}, notifying {len(users)} users..."
        )

        tasks: list[asyncio.Task] = []
        for user in users:
            langpack = bot_data["languages"].from_langcode(user.language_code)
            text = (
                f"{langpack.NOTIF_ATTENTION}\n\n{langpack.NOTIF_SCHEDULE_CHANGED}\n\n"
                f"{escape_markdown(format_schedule(langpack, schedule), version=2)}\n\n{langpack.NOTIF_FOOTER}"
            )
            tasks.append(
                asyncio.create_task(
                    send_message_with_retry(
                        bot_app=bot_data["app"],
                        semaphore=bot_data["semaphore"],
                        rate_limiter=bot_data["rate_limiter"],
                        user_id=user.id,
                        message_text=text,
                        disable_sound=is_night and not user.night_notif_sound_enabled,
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

    except Exception as e:
        logger.error(f"Error in check_and_send_schedule_notifications: {e!r}", exc_info=True)
