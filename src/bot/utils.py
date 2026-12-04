import asyncio
import time
from collections import deque
from datetime import datetime, timedelta
import re
from typing import Callable

from aiolimiter import AsyncLimiter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes, Application
from telegram.error import TimedOut, NetworkError
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception, before_sleep_log

from src.bot.constants import (
    NIGHT_START_HOUR,
    NIGHT_END_HOUR,
    KYIV_TZ,
    GEN_WORKTIME_SCHEDULE_WEEKDAY,
    GEN_WORKTIME_SCHEDULE_WEEKEND,
)
from src.bot.keyboards import get_main_keyboard, get_night_sound_choice_keyboard, get_night_sound_options_text
from src.bot.lang_pack.base import BaseLangPack
from src.db.models import DtekSchedule, User
from src.dtek import outage_intervals
from src.logger.main import logger


async def cleanup_registration_context(context: ContextTypes.DEFAULT_TYPE, user_identity: str) -> None:
    """Clean up registration/reconfiguration context and log completion."""
    is_reconfiguration = context.user_data.get("is_reconfiguration", False)
    context.user_data.pop("registering_user_id", None)
    context.user_data.pop("is_reconfiguration", None)
    logger.bind(username=user_identity).info(
        f"{'Settings reconfiguration' if is_reconfiguration else 'Registration'} flow completed"
    )


def _is_retryable_telegram_exception(exc: Exception) -> bool:
    """Check if exception is retryable (transient network/API errors for Telegram)."""
    # Retry on network-related errors
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True

    # Retry on telegram library specific errors
    if isinstance(exc, (TimedOut, NetworkError)):
        return True

    # Check for Telegram-specific exceptions
    exc_name = type(exc).__name__.lower()
    exc_msg = str(exc).lower()

    # Retry on network/timeout related exceptions
    if "network" in exc_name or "network" in exc_msg:
        return True
    if "timeout" in exc_name or "timeout" in exc_msg:
        return True
    if "connection" in exc_name or "connection" in exc_msg:
        return True

    # Retry on rate limiting (429) - Telegram may rate limit
    if "retry" in exc_name or "rate" in exc_name or "429" in exc_msg:
        return True

    # Retry on server errors (5xx)
    if hasattr(exc, "status_code"):
        status_code = getattr(exc, "status_code", None)
        if status_code and status_code >= 500:
            return True

    # Retry on temporary Telegram API errors
    if hasattr(exc, "error_code"):
        # Some Telegram errors are temporary (like 500, 502, 503)
        error_code = getattr(exc, "error_code", None)
        if error_code in (500, 502, 503, 504):
            return True

    return False


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    retry=retry_if_exception(_is_retryable_telegram_exception),
    reraise=True,  # Reraise after retries - we'll catch in outer function
    before_sleep=before_sleep_log(logger, "WARNING"),
)
async def send_message_with_retry(
    bot_app: Application,
    semaphore: asyncio.Semaphore,
    rate_limiter: AsyncLimiter,
    user_id: int,
    message_text: str,
    disable_sound: bool,
    markdown: bool = True,
) -> None:
    """Internal function to send message with retry logic.

    Retries up to 3 times on transient errors (network, timeouts, rate limits).
    Uses exponential backoff: 1s, 2s, 4s (max 5s).
    """
    if markdown:
        parse_mode = ParseMode.MARKDOWN_V2
    else:
        parse_mode = None
    async with semaphore:
        async with rate_limiter:
            await bot_app.bot.send_message(
                chat_id=user_id,
                text=message_text,
                parse_mode=parse_mode,
                disable_notification=disable_sound,
            )


def is_nighttime() -> bool:
    """Check if current time is nighttime (22:00 - 08:00 Kyiv time)."""
    now = datetime.now(KYIV_TZ)
    hour = now.hour
    return hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR


def get_user_identity_from_update(update: Update) -> str:
    """Extract username from update for logging."""
    user = update.effective_user
    if user is None:
        return "Unknown(null)"
    username = user.username or "User"
    user_id = user.id
    return f"{username}({user_id})"


def get_user_identity_from_query(query) -> str:
    """Extract username from callback query for logging."""
    if query is None or query.from_user is None:
        return "Unknown(null)"
    user = query.from_user
    username = user.username or "User"
    user_id = user.id
    return f"{username}({user_id})"


def _get_gen_schedule_for_date(current_time: datetime) -> list[tuple[int, int, bool]]:
    is_weekend = current_time.weekday() >= 5
    return GEN_WORKTIME_SCHEDULE_WEEKEND if is_weekend else GEN_WORKTIME_SCHEDULE_WEEKDAY


def get_generator_schedule_status(current_time: datetime) -> bool:
    current_minutes = current_time.hour * 60 + current_time.minute
    schedule = _get_gen_schedule_for_date(current_time)

    for start_time, end_time, is_on in schedule:
        if start_time <= current_minutes < end_time:
            return is_on

    # Safety fallback (should never happen)
    return False


def get_generator_time_to_next_switch(current_time: datetime) -> timedelta:
    current_minutes = current_time.hour * 60 + current_time.minute
    schedule = _get_gen_schedule_for_date(current_time)

    for start_time, end_time, _ in schedule:
        if start_time <= current_minutes < end_time:
            minutes_left = end_time - current_minutes
            return timedelta(minutes=minutes_left)

    # Safety fallback (should never happen)
    return timedelta(0)


async def get_user_from_db(session_factory: async_sessionmaker, user_id: int) -> User | None:
    """Get user from database by ID."""
    if session_factory is None:
        return None
    async with session_factory() as session:
        result = await session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()


def get_settings_summary(langpack: BaseLangPack, user: User) -> str:
    """One line per setting, shared by Settings display and reconfiguration completion."""

    def on_off(enabled: bool) -> str:
        return langpack.WORD_ENABLED_LOWER if enabled else langpack.WORD_DISABLED_LOWER

    lines = [f"{langpack.MSG_SETTING_NOTIFS} {on_off(user.notifs_enabled)}"]
    if user.is_admin:
        # Experimental: schedule change notifications are exposed to admins only
        lines.append(f"{langpack.MSG_SETTING_SCHEDULE_NOTIFS} {on_off(user.schedule_notifs_enabled)}")
    if user.notifs_enabled or (user.is_admin and user.schedule_notifs_enabled):
        # Night sound only matters when notifications are enabled
        lines.append(f"🌙 {langpack.MSG_NOTIF_NIGHT_SOUND}: {on_off(user.night_notif_sound_enabled)}")
    lines.append(f"{langpack.MSG_SETTING_LANGUAGE} {langpack.LANG_NAME} {langpack.MSG_LANGUAGE_FOLLOWS_TG}")
    return "\n".join(lines)


def get_completion_message(langpack: BaseLangPack, is_reconfiguration: bool, user: User) -> str:
    """Get completion message based on flow type and settings."""
    title = langpack.MSG_SETTINGS_UPDATED if is_reconfiguration else langpack.MSG_REGISTRATION_COMPLETED
    summary = get_settings_summary(langpack, user)
    return f"{title}:\n\n{summary}"


async def ask_night_sound(query, langpack: BaseLangPack) -> None:
    """Last step of the registration/settings flow, asked when any notifications are enabled."""
    await query.edit_message_text(
        f"{langpack.MSG_NOTIFICATIONS_ON}\n\n{get_night_sound_options_text(langpack)}\n\n{langpack.MSG_PRESS_OPTION}",
        reply_markup=get_night_sound_choice_keyboard(langpack),
    )


async def finish_settings_flow(
    query, context: ContextTypes.DEFAULT_TYPE, langpack: BaseLangPack, user: User, user_identity: str
) -> None:
    is_reconfiguration = context.user_data.get("is_reconfiguration", False)
    await query.edit_message_text(get_completion_message(langpack, is_reconfiguration, user))
    if not is_reconfiguration:
        await query.message.reply_text(langpack.MSG_USE_KEYBOARD, reply_markup=get_main_keyboard(langpack))
    await cleanup_registration_context(context, user_identity)


def format_schedule(langpack: BaseLangPack, schedule: DtekSchedule) -> str:
    """Plain-text schedule, shared by the Schedule button and schedule change notifications."""
    intervals = outage_intervals(schedule.hours)
    lines = [f"{langpack.MSG_SCHEDULE_TITLE} {schedule.day:%d.%m.%Y} ({langpack.WORD_GROUP} {schedule.group_code})", ""]
    if intervals:
        lines += [f"🪫 {start} – {end}" for start, end in intervals]
    else:
        lines.append(langpack.MSG_SCHEDULE_NO_OUTAGES)
    lines += ["", f"{langpack.MSG_SCHEDULE_UPDATED} {schedule.site_updated}"]
    return "\n".join(lines)


def build_button_pattern(attr: str, languages: list[BaseLangPack]) -> str:
    options = [re.escape(getattr(lang, attr)) for lang in languages]
    return f"^(?:{'|'.join(options)})$"


def allow_button_press(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    buckets = context.application.bot_data["button_rate_limit_buckets"]
    bucket = buckets.get(user_id)
    if bucket is None:
        bucket = deque()
        buckets[user_id] = bucket

    now = time.monotonic()
    window = context.application.bot_data["button_rate_limit_window_seconds"]
    while bucket and now - bucket[0] > window:
        bucket.popleft()

    rate = context.application.bot_data["button_rate_limit_per_sec"]
    if len(bucket) >= rate:
        return False

    bucket.append(now)
    return True


def button_rate_limited(handler: Callable):
    async def _wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is not None and not allow_button_press(context, user.id):
            logger.warning(f"Max requests exceeded by user: {user.id}")
            return
        await handler(update, context)

    return _wrapped


def registered_only(handler: Callable):
    """Reject requests from users missing in `users` table and ask them to run /start."""

    async def _wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is not None:
            session_factory = context.application.bot_data["session_factory"]
            if await get_user_from_db(session_factory, user.id) is None:
                u_identity = get_user_identity_from_update(update)
                logger.bind(username=u_identity).warning("User not found in DB - redirecting to /start")
                langpack = context.application.bot_data["languages"].from_langcode(user.language_code)
                await update.message.reply_text(langpack.MSG_USER_NOT_FOUND)
                return
        await handler(update, context)

    return _wrapped
