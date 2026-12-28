"""Одно напоминание тем, кто бросил анкету: через сутки после последнего ответа.

Как day_check: диспетчер (scripts/server/send_reminders.py) поставляет факты из БД,
решение, текст и клавиатура — здесь. Отметка — users.onboarding_data["nudge_sent_at"].
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Mapping, Optional

# Порядок вопросов анкеты; совпадение с handlers.onboarding.QUESTIONS проверяет тест.
STEPS = ("goal", "sex", "age", "height", "weight", "activity", "smoking")

SENT_KEY = "nudge_sent_at"
LAST_ANSWER_KEY = "last_answer_at"
AFTER = timedelta(hours=24)
# Позже не пишем: сообщение из ниоткуда через месяц — спам. Заодно после первой
# выкладки рассылка не уйдёт всем, кто бросил анкету за прошлые месяцы.
UNTIL = timedelta(hours=72)
DAYTIME = (time(10, 0), time(20, 0))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def last_activity(registered_at: Optional[datetime], data: Mapping) -> Optional[datetime]:
    """Последний ответ в анкете, а если ответов не было — момент прихода."""
    try:
        return _aware(datetime.fromisoformat(data[LAST_ANSWER_KEY]))
    except (KeyError, TypeError, ValueError):
        return _aware(registered_at) if registered_at else None


def should_nudge(now_local: datetime, step: Optional[str], registered_at: Optional[datetime], data: Mapping) -> bool:
    if step not in STEPS or data.get(SENT_KEY):
        return False
    if not DAYTIME[0] <= now_local.time() < DAYTIME[1]:
        return False
    since = last_activity(registered_at, data)
    return since is not None and AFTER <= now_local - since <= UNTIL


def build_text(name: Optional[str], step: str) -> str:
    left = f"осталось вопросов: {len(STEPS) - STEPS.index(step)}."
    head = f"{name}, {left}" if name else left.capitalize()
    return f"{head} После них посчитаю твою норму калорий, и можно будет прислать первое фото еды. Продолжим?"


def build_keyboard() -> dict:
    """callback_data — как у aiogram OnboardingCallback; эквивалентность проверяет тест."""
    return {
        "inline_keyboard": [
            [
                {"text": "Продолжить", "callback_data": "onb:resume"},
                {"text": "Не напоминать", "callback_data": "onb:stop"},
            ]
        ]
    }
