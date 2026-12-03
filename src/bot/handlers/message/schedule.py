import os
from datetime import datetime

from sqlalchemy import select
from telegram import Update
from telegram.ext import ContextTypes

from src.bot.constants import KYIV_TZ
from src.bot.keyboards import get_main_keyboard
from src.bot.lang_pack.base import BaseLangPack
from src.bot.utils import get_user_identity_from_update, button_rate_limited, registered_only
from src.db.models import DtekSchedule, DtekScheduleImage
from src.dtek import outage_intervals
from src.logger.main import logger


@button_rate_limited
@registered_only
async def handle_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u_identity = get_user_identity_from_update(update)
    langpack: BaseLangPack = context.application.bot_data["languages"].from_langcode(
        update.effective_user.language_code
    )
    keyboard = get_main_keyboard(langpack)
    log = logger.bind(username=u_identity)

    group = os.getenv("DTEK_GROUP")
    if not group:
        log.error("DTEK_GROUP is not set")
        await update.message.reply_text(langpack.MSG_SCHEDULE_UNAVAILABLE, reply_markup=keyboard)
        return

    log.info("📒 User requested schedule")

    # Only today's schedule: an older day would mislead users if the scheduler couldn't fetch today's data.
    today = datetime.now(KYIV_TZ).date()
    session_factory = context.application.bot_data["session_factory"]
    async with session_factory() as session:
        # Temporary experiment: the image replaces the text answer; text stays as the fallback.
        if os.getenv("DTEK_SCHEDULE_AS_IMAGE", "").strip().lower() in {"1", "true", "yes", "on"}:
            image = (
                await session.execute(
                    select(DtekScheduleImage).where(
                        DtekScheduleImage.group_code == group,
                        DtekScheduleImage.day == today,
                        DtekScheduleImage.lang == langpack.LANG_CODE,
                    )
                )
            ).scalar_one_or_none()
            if image is not None:
                log.info(
                    f"Sending [DTEK {group}] schedule image day={today.isoformat()}, lang={image.lang}, site_updated={image.site_updated}"
                )
                await update.message.reply_photo(photo=image.png, reply_markup=keyboard)
                return
            log.warning(
                f"No DTEK schedule image for group={group}, day={today.isoformat()}, lang={langpack.LANG_CODE}; sending text"
            )

        result = await session.execute(
            select(DtekSchedule).where(DtekSchedule.group_code == group, DtekSchedule.day == today)
        )
        schedule = result.scalar_one_or_none()

    if schedule is None:
        log.warning(f"No DTEK schedule in DB for group={group}, day={today.isoformat()}")
        await update.message.reply_text(langpack.MSG_SCHEDULE_UNAVAILABLE, reply_markup=keyboard)
        return

    log.info(
        f"Retrieved [DTEK {group}] schedule day={schedule.day.isoformat()}, "
        f"site_updated={schedule.site_updated}, date_fetched={schedule.date_fetched.isoformat()}"
    )

    intervals = outage_intervals(schedule.hours)
    lines = [f"{langpack.MSG_SCHEDULE_TITLE} {schedule.day:%d.%m.%Y} ({langpack.WORD_GROUP} {group})", ""]
    if intervals:
        lines += [f"🪫 {start} – {end}" for start, end in intervals]
    else:
        lines.append(langpack.MSG_SCHEDULE_NO_OUTAGES)
    lines += ["", f"{langpack.MSG_SCHEDULE_UPDATED} {schedule.site_updated}"]

    await update.message.reply_text("\n".join(lines), reply_markup=keyboard)
