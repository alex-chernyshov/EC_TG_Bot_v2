import os
from datetime import date, datetime

from telegram import Update
from telegram.ext import ContextTypes

from src.bot.constants import KYIV_TZ
from src.bot.handlers.message.schedule import load_schedule, missing_schedule_message, send_schedule
from src.bot.keyboards import get_main_keyboard
from src.bot.lang_pack.base import BaseLangPack
from src.bot.utils import button_rate_limited, get_user_identity_from_query, registered_only
from src.logger.main import logger


@button_rate_limited
@registered_only
async def handle_schedule_day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the inline button under a schedule answer - send the schedule of the day in its callback data."""
    query = update.callback_query
    if query is None:
        logger.warning("Received schedule day callback but query is None")
        return

    log = logger.bind(username=get_user_identity_from_query(query))
    langpack: BaseLangPack = context.application.bot_data["languages"].from_langcode(
        update.effective_user.language_code
    )

    # The button carries its date, so after midnight it still means the day it was shown for.
    day = date.fromisoformat(query.data.removeprefix("schedule_day:"))
    log.info(f"📒 User requested schedule for {day.isoformat()}")
    if day < datetime.now(KYIV_TZ).date():
        await query.answer(langpack.MSG_SCHEDULE_BUTTON_EXPIRED)
        return

    group = os.getenv("DTEK_GROUP")
    if not group:
        log.error("DTEK_GROUP is not set")
        await query.answer(langpack.MSG_SCHEDULE_FETCH_FAILED)
        return

    session_factory = context.application.bot_data["session_factory"]
    schedule, png = await load_schedule(session_factory, group, day, langpack, log)
    if schedule is None:
        await query.answer(await missing_schedule_message(session_factory, langpack, log))
        return
    await query.answer()
    await send_schedule(query.message, langpack, schedule, png, get_main_keyboard(langpack))
