"""Команда /week и кнопки воскресного итога. Расчёт и тексты — core/health/weekly_nutrition.py."""

import asyncio
import contextvars
import logging
from typing import Optional

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from core.health import weekly_nutrition as weekly
from handlers.callbacks import WeekSummaryCallback

logger = logging.getLogger(__name__)

router = Router()


async def show_week(message: Message, user_id: int, keyboard: Optional[dict] = None) -> None:
    """Цифры сразу, «Один шаг» дописываем в то же сообщение, когда ответит ИИ."""
    from core.infra.tz import now_in_user_tz

    markup = InlineKeyboardMarkup.model_validate(keyboard) if keyboard else None
    week = await asyncio.to_thread(lambda: weekly.build_week(user_id, now_in_user_tz(user_id)))
    if not week.enough:
        await message.answer(week.text, parse_mode="HTML", reply_markup=markup)
        return
    sent = await message.answer(week.with_step("⏳ думаю…"), parse_mode="HTML")
    try:
        step = await asyncio.get_running_loop().run_in_executor(
            None, contextvars.copy_context().run, weekly.week_step, user_id, week
        )
    except Exception:
        logger.exception("Итог недели: ИИ не ответил user_id=%s", user_id)
        step = None
    await sent.edit_text(week.with_step(step), parse_mode="HTML", reply_markup=markup)


@router.message(Command("week"))
async def cmd_week(message: Message, user_id: int):
    """Итог последних семи дней."""
    try:
        off = (await asyncio.to_thread(weekly.get_state, user_id)).get("off")
        await show_week(message, user_id, weekly.KB_TURN_ON if off else None)
    except Exception:
        logger.exception("Ошибка /week user_id=%s", user_id)
        await message.answer("Не получилось собрать итог недели. Попробуй ещё раз через минуту.")


@router.callback_query(WeekSummaryCallback.filter())
async def handle_week_summary_button(callback: CallbackQuery, callback_data: WeekSummaryCallback):
    off = callback_data.action == "off"
    await callback.answer()
    await asyncio.to_thread(
        weekly.update_state, callback.from_user.id, "week_summary_off" if off else "week_summary_on", off=off
    )
    await callback.message.answer(weekly.OFF_TEXT if off else weekly.ON_TEXT)
