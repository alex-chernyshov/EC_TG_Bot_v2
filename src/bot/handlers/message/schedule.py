import os
from datetime import date, datetime, timedelta

from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from telegram import InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, Update
from telegram.ext import ContextTypes

from src.bot.constants import KYIV_TZ
from src.bot.keyboards import get_main_keyboard, get_schedule_day_keyboard
from src.bot.lang_pack.base import BaseLangPack
from src.bot.utils import get_user_identity_from_update, button_rate_limited, registered_only, format_schedule
from src.db.models import DtekFetchStatus, DtekSchedule, DtekScheduleImage
from src.logger.main import logger

# The scheduler reads DTEK every ~5 min and backs off 5, 10, 20 min on failures; older than this means it's broken.
DTEK_FETCH_STALE_AFTER = timedelta(minutes=30)


async def missing_schedule_message(session_factory: async_sessionmaker, langpack: BaseLangPack, log) -> str:
    """Why a day has no schedule: DTEK hasn't published it, or our fetching hasn't succeeded lately."""
    async with session_factory() as session:
        last_success = (await session.execute(select(DtekFetchStatus.last_success_at))).scalar_one_or_none()
    if last_success is not None and datetime.now(KYIV_TZ) - last_success < DTEK_FETCH_STALE_AFTER:
        return langpack.MSG_SCHEDULE_NOT_PUBLISHED
    log.error(f"DTEK schedules are stale, last successful fetch: {last_success}")
    return langpack.MSG_SCHEDULE_FETCH_FAILED


async def load_schedule(
    session_factory: async_sessionmaker, group: str, day: date, langpack: BaseLangPack, log
) -> tuple[DtekSchedule | None, bytes | None]:
    """The `day` schedule row and its PNG in `langpack`'s language; the PNG is None unless enabled and in sync."""
    attach_image = os.getenv("DTEK_SCHEDULE_ATTACH_IMAGE", "").strip().lower() in {"1", "true", "yes", "on"}
    stmt = select(DtekSchedule).where(DtekSchedule.group_code == group, DtekSchedule.day == day)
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
    async with session_factory() as session:
        row = (await session.execute(stmt)).one_or_none()

    if row is None:
        log.warning(f"No DTEK schedule in DB for group={group}, day={day.isoformat()}")
        return None, None
    schedule = row[0]
    log.info(
        f"Retrieved [DTEK {group}] schedule day={schedule.day.isoformat()}, "
        f"site_updated={schedule.site_updated}, date_fetched={schedule.date_fetched.isoformat()}"
    )
    if not attach_image:
        return schedule, None

    # The text is the ground truth: an image drawn from any other data is never attached.
    png, image_hours, image_site_updated = row[1:]
    image_id = f"group={group}, day={day.isoformat()}, lang={langpack.LANG_CODE}"
    if png is None:
        log.warning(f"No DTEK schedule image for {image_id}")
    elif (image_hours, image_site_updated) != (schedule.hours, schedule.site_updated):
        log.error(
            f"DTEK schedule image for {image_id} is out of sync with the text "
            f"(image site_updated={image_site_updated}, text site_updated={schedule.site_updated}); not attaching"
        )
        png = None
    return schedule, png


async def send_schedule(
    message: Message,
    langpack: BaseLangPack,
    schedule: DtekSchedule,
    png: bytes | None,
    reply_markup: InlineKeyboardMarkup | ReplyKeyboardMarkup,
) -> None:
    text = format_schedule(langpack, schedule)
    if png is not None:
        await message.reply_photo(photo=png, caption=text, reply_markup=reply_markup)
    else:
        await message.reply_text(text, reply_markup=reply_markup)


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
        await update.message.reply_text(langpack.MSG_SCHEDULE_FETCH_FAILED, reply_markup=keyboard)
        return

    log.info("📒 User requested schedule")

    # Today's schedule, plus a button for tomorrow's once it is published. Never an older day: it would mislead
    # users if the scheduler couldn't fetch today's data.
    today = datetime.now(KYIV_TZ).date()
    tomorrow = today + timedelta(days=1)
    session_factory = context.application.bot_data["session_factory"]
    schedule, png = await load_schedule(session_factory, group, today, langpack, log)
    async with session_factory() as session:
        has_tomorrow = (
            await session.execute(
                select(exists().where(DtekSchedule.group_code == group, DtekSchedule.day == tomorrow))
            )
        ).scalar()
    # A message holds one markup; the persistent main keyboard stays visible under an inline one.
    reply_markup = get_schedule_day_keyboard(langpack, tomorrow) if has_tomorrow else keyboard

    if schedule is None:
        text = await missing_schedule_message(session_factory, langpack, log)
        await update.message.reply_text(text, reply_markup=reply_markup)
        return
    await send_schedule(update.message, langpack, schedule, png, reply_markup)
