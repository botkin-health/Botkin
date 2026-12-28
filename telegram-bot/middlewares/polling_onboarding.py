"""Анкета при polling: стенд и собственные установки.

На проде сообщения приходят в /telegram/webhook, и новичков к анкете отправляет
webhook/telegram_router.py. При polling обновления идут сразу в диспетчер, поэтому
ту же развилку подключаем здесь. Регистрируется только вместе с polling (bot.py).
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

from core.env import botkin_env

RESTART_COMMAND = "/restart"
NEXT_DAY_COMMAND = "/nextday"
SUNDAY_COMMAND = "/sunday"


def _restart_onboarding(user_id: int) -> None:
    """Снова сделать человека новичком. Дневник, вес и настройки не трогаем."""
    from database import SessionLocal
    from database.models import User

    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).first()
        if user:
            user.onboarding_step = "goal"
            user.onboarding_data = {"track": "b2c", "source": "", "first_food_pending": True}
            # С токеном напоминание бросившим анкету не приходит: он есть только у прошедших её.
            user.health_token = None
            db.commit()


def _next_day(user_id: int) -> str:
    """Стенд: «прошли сутки» для «Недели знакомства», чтобы не ждать три дня.

    Часы не переводим, а сдвигаем на день назад записи еды и счётчик этого человека.
    Напоминание на сервере шлёт рассылка по расписанию, здесь показываем его сразу.
    """
    from datetime import date, timedelta

    from core.infra.tz import now_in_user_tz
    from core.reminders import first_week
    from database import system_session
    from database.models import NutritionLog, User

    now = now_in_user_tz(user_id).replace(hour=12)
    day = timedelta(days=1)
    with system_session() as db:
        user = db.query(User).filter_by(telegram_id=user_id).with_for_update().first()
        data = dict((user.onboarding_data if user else None) or {})
        state = data.get(first_week.KEY)
        if not state:
            return "Стенд: недели знакомства ещё нет. Пройди анкету и сохрани первую еду."
        start = date.fromisoformat(state["start"])
        for meal in db.query(NutritionLog).filter(NutritionLog.user_id == user_id, NutritionLog.date >= start):
            meal.date -= day
            meal.created_at -= day
        state = {
            **state,
            "start": (start - day).isoformat(),
            "days": [(date.fromisoformat(d) - day).isoformat() for d in state["days"]],
        }
        reply = "Стенд: прошли сутки. Можно записывать еду за новый день."
        if first_week.should_remind(state, now):
            state["reminded"] = True
            reply += f"\n\nСегодня днём бот прислал бы напоминание:\n\n{first_week.remind_text(state)}"
        user.onboarding_data = {**data, first_week.KEY: state}
        db.commit()
    return reply


class PollingOnboardingMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        message = (event.message or event.edited_message) if isinstance(event, Update) else None
        if message is None or message.from_user is None:
            return await handler(event, data)

        from webhook.telegram_router import _load_user_flags, route_to_wizard

        # /restart — только на дев-стенде: пройти анкету заново, чтобы проверить изменения.
        if message.text == RESTART_COMMAND and botkin_env() == "dev":
            _restart_onboarding(message.from_user.id)
            message = message.model_copy(update={"text": "/start"})

        if message.text == NEXT_DAY_COMMAND and botkin_env() == "dev":
            await message.answer(await asyncio.to_thread(_next_day, message.from_user.id))
            return None

        # Воскресное сообщение шлёт рассылка по расписанию, на стенде показываем его сразу.
        if message.text == SUNDAY_COMMAND and botkin_env() == "dev":
            from core.health.weekly_nutrition import KB_SUNDAY
            from handlers.week import show_week

            await show_week(message, message.from_user.id, KB_SUNDAY)
            return None

        msg = message.model_dump(mode="json", by_alias=True, exclude_none=True)
        user_exists, onboarding_done = _load_user_flags(message.from_user.id, msg["from"])
        if await route_to_wizard({"message": msg}, msg, user_exists, onboarding_done):
            return None
        return await handler(event, data)
