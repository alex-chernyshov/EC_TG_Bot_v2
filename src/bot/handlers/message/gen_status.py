import os
from datetime import datetime

from sqlalchemy import select, desc
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    ContextTypes,
)

from src.bot.constants import KYIV_TZ
from src.bot.keyboards import get_main_keyboard
from src.bot.lang_pack.base import BaseLangPack
from src.bot.utils import (
    RICH_BLANK_LINE,
    get_user_identity_from_update,
    format_generator_schedule,
    markdown_v2_to_html,
    button_rate_limited,
    registered_only,
)
from src.db.models import GeneratorSchedule, Status
from src.enums import Label
from src.generator_schedule import segments_from_json
from src.logger.main import logger


@button_rate_limited
@registered_only
async def handle_gen_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None:
        logger.warning("Received generator status request but effective_user is None")
        return

    u_identity = get_user_identity_from_update(update)
    user_lang = update.effective_user.language_code
    langpack: BaseLangPack = context.application.bot_data["languages"].from_langcode(user_lang)

    session_factory = context.application.bot_data["session_factory"]
    if session_factory is None:
        logger.bind(username=u_identity).error("Session factory not initialized in handle_get_status")
        await update.message.reply_text(langpack.ERR_BOT_NOT_INITIALIZED)
        return

    logger.bind(username=u_identity).info("🔋 User requested generator status")

    async with session_factory() as session:
        # Get latest status ordered by date_created DESC
        power_label = str(Label.power)
        result = await session.execute(
            select(Status).where(Status.label == power_label).order_by(desc(Status.date_created)).limit(1)
        )
        latest_power_status = result.scalar_one_or_none()

        if latest_power_status and latest_power_status.value:
            await update.message.reply_text(
                langpack.MSG_GEN_NOT_REQUIRED,
                reply_markup=get_main_keyboard(langpack),
            )
            return

        gen_label = str(Label.generator)
        result = await session.execute(
            select(Status).where(Status.label == gen_label).order_by(desc(Status.date_created)).limit(1)
        )
        latest_gen_status = result.scalar_one_or_none()

        if not latest_gen_status:
            logger.bind(username=u_identity).error("Generator status not found")
            return

        logger.bind(username=u_identity).info(
            f"Retrieved latest [{gen_label}] status value={latest_gen_status.value}, date_created={latest_gen_status.date_created.isoformat()}"
        )

        gen_schedule = None
        if latest_power_status and os.getenv("GEN_SCHEDULE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
            # The latest build for the current outage wins (the curfew-end rebuild adds a row)
            result = await session.execute(
                select(GeneratorSchedule)
                .where(GeneratorSchedule.outage_status_id == latest_power_status.id)
                .order_by(desc(GeneratorSchedule.id))
                .limit(1)
            )
            gen_schedule = result.scalar_one_or_none()

    # Statuses are inserted only on change, so the latest row's time is when the generator switched
    gen_state_text = langpack.MSG_GEN_ON if latest_gen_status.value else langpack.MSG_GEN_OFF
    switch_label_text = langpack.MSG_POWER_TURN_ON_TIME if latest_gen_status.value else langpack.MSG_POWER_TURN_OFF_TIME
    switch_time = latest_gen_status.date_created.astimezone(KYIV_TZ)
    gen_status_text = f"{gen_state_text}\n\n{switch_label_text}\n{switch_time:%H:%M %d\\.%m\\.%Y}"

    if gen_schedule is not None:
        # Tables need a rich message (Bot API 10.2), which python-telegram-bot doesn't wrap yet
        rich_html = (
            f"<p>{markdown_v2_to_html(gen_state_text)}</p>{RICH_BLANK_LINE}"
            f"<p>{markdown_v2_to_html(switch_label_text)}<br>{switch_time:%H:%M %d.%m.%Y}</p>{RICH_BLANK_LINE}"
            + format_generator_schedule(langpack, segments_from_json(gen_schedule.segments), datetime.now(KYIV_TZ))
        )
        try:
            await context.bot.do_api_request(
                "sendRichMessage",
                api_kwargs={
                    "chat_id": update.effective_chat.id,
                    "rich_message": {"html": rich_html},
                    "reply_markup": get_main_keyboard(langpack),
                },
            )
            return
        except TelegramError as exc:
            logger.bind(username=u_identity).error(f"Generator schedule not sent, falling back to status only: {exc!r}")

    await update.message.reply_text(
        gen_status_text,
        reply_markup=get_main_keyboard(langpack),
        parse_mode=ParseMode.MARKDOWN_V2,
    )
