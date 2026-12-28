"""Кнопки вокруг анкеты: «Начать», «Показать пример», «Продолжить», «Не напоминать».

Сама анкета — handlers/onboarding.py, напоминание шлёт
scripts/server/send_reminders.py::dispatch_onboarding_nudge.
"""

import logging

from aiogram import Router
from aiogram.types import CallbackQuery

from handlers import onboarding
from handlers.callbacks import OnboardingCallback
from handlers.photo import safe_edit_text

logger = logging.getLogger(__name__)

router = Router()

STOPPED = "Хорошо, больше не напомню. Захочешь продолжить — напиши /start."


@router.callback_query(OnboardingCallback.filter())
async def handle_onboarding_button(callback: CallbackQuery, callback_data: OnboardingCallback):
    user_id = callback.from_user.id
    try:
        await callback.answer()
        await onboarding.handle_button(user_id, callback.message.chat.id, callback_data.action)
        if callback_data.action == "stop":
            await safe_edit_text(callback.message, STOPPED)
    except Exception:
        logger.exception("Ошибка кнопки анкеты %r для user_id=%s", callback_data.action, user_id)
