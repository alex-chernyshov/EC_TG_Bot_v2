import os
from datetime import datetime

from sqlalchemy import and_, select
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
    attach_image = os.getenv("DTEK_SCHEDULE_ATTACH_IMAGE", "").strip().lower() in {"1", "true", "yes", "on"}
    stmt = select(DtekSchedule).where(DtekSchedule.group_code == group, DtekSchedule.day == today)
    if attach_image:
        # One statement reads text and image from the same snapshot, so they can't straddle a scheduler commit.
        stmt = stmt.add_columns(
            DtekScheduleImage.png, DtekScheduleImage.hours, DtekScheduleImage.site_updated
        ).outerjoin(
            DtekScheduleImage,
            and_(
                DtekScheduleImage.group_code == DtekSchedule.group_code,
                DtekScheduleImage.day == DtekSchedule.day,
                DtekScheduleImage.lang == langpack.LANG_CODE,
            ),
        )
    session_factory = context.application.bot_data["session_factory"]
    async with session_factory() as session:
        row = (await session.execute(stmt)).one_or_none()
    schedule = row[0] if row else None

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

    if attach_image:
        # The text is the ground truth: an image drawn from any other data is never attached.
        png, image_hours, image_site_updated = row[1:]
        image_id = f"group={group}, day={today.isoformat()}, lang={langpack.LANG_CODE}"
        if png is None:
            log.warning(f"No DTEK schedule image for {image_id}")
        elif (image_hours, image_site_updated) != (schedule.hours, schedule.site_updated):
            log.error(
                f"DTEK schedule image for {image_id} is out of sync with the text "
                f"(image site_updated={image_site_updated}, text site_updated={schedule.site_updated}); not attaching"
            )
        else:
            await update.message.reply_photo(photo=png, caption="\n".join(lines), reply_markup=keyboard)
            return
    await update.message.reply_text("\n".join(lines), reply_markup=keyboard)
