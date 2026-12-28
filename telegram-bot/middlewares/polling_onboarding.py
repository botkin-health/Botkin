"""Анкета при polling: стенд и собственные установки.

На проде сообщения приходят в /telegram/webhook, и новичков к анкете отправляет
webhook/telegram_router.py. При polling обновления идут сразу в диспетчер, поэтому
ту же развилку подключаем здесь. Регистрируется только вместе с polling (bot.py).
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

from core.env import botkin_env

RESTART_COMMAND = "/restart"


def _restart_onboarding(user_id: int) -> None:
    """Снова сделать человека новичком. Дневник, вес и настройки не трогаем."""
    from database import SessionLocal
    from database.models import User

    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).first()
        if user:
            user.onboarding_step = "goal"
            user.onboarding_data = {"track": "b2c", "source": ""}
            # С токеном напоминание бросившим анкету не приходит: он есть только у прошедших её.
            user.health_token = None
            db.commit()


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

        msg = message.model_dump(mode="json", by_alias=True, exclude_none=True)
        user_exists, onboarding_done = _load_user_flags(message.from_user.id, msg["from"])
        if await route_to_wizard({"message": msg}, msg, user_exists, onboarding_done):
            return None
        return await handler(event, data)
