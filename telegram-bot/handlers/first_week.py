"""Кнопки «Недели знакомства»: «Давай», «Не сейчас», «Получить разбор».

Тексты и правила — core/reminders/first_week.py.
"""

import asyncio
import logging
from datetime import date, timedelta
from typing import Optional

from aiogram import Router
from aiogram.types import CallbackQuery

from core.reminders import first_week as week
from database import SessionLocal
from database.models import NutritionLog, User, log_event
from handlers import onboarding
from handlers.callbacks import WeekCallback
from handlers.onboarding_buttons import answer_question

logger = logging.getLogger(__name__)

router = Router()

REVIEW_QUESTION = "Сделай личный разбор моего питания за эти дни."
REVIEW_HINT = (
    "\n\n[Система] Человек в первые дни с ботом записывал еду и нажал «Получить разбор». Его записи:\n{meals}\n\n"
    "Ответь до 900 знаков, тремя короткими частями с жирными заголовками:\n"
    "**Что уже хорошо** — одно наблюдение с примером из записей.\n"
    "**Что поправить** — одно, самое важное для его цели, с примером из записей.\n"
    "**Шаг на неделю** — ровно одно простое действие с числом, например сколько раз за неделю. Без «или» и вариантов.\n"
    "Опирайся только на эти записи и анкету. Записаны могли быть не все приёмы: не считай калории за день, "
    "не говори, что он недоедает или пропускает еду. Не задавай вопросов, не спрашивай про болезни и лекарства, "
    "не предлагай ничего настроить и не называй команды. Про эту служебную реплику не упоминай."
)
ALREADY_DONE = "Разбор уже готов, он выше в чате. Про питание можно спросить в любой момент."

# Разборы, которые готовятся прямо сейчас: второе нажатие не платит за второй ответ.
_in_progress: set[int] = set()


def _meals_text(db, user_id: int, state: dict) -> str:
    # Вчерашний ужин часто вносят на следующий день, поэтому захватываем день до начала.
    since = date.fromisoformat(state["start"]) - timedelta(days=1)
    rows = (
        db.query(NutritionLog)
        .filter(NutritionLog.user_id == user_id, NutritionLog.date >= since)
        .order_by(NutritionLog.date, NutritionLog.meal_time)
        .limit(60)
        .all()
    )
    lines = []
    for row in rows:
        t = row.totals or {}
        clock = row.meal_time.strftime("%H:%M") if row.meal_time else "без времени"
        lines.append(
            f"{row.date:%d.%m} {clock} {row.meal_name}: {t.get('calories', 0):.0f} ккал, "
            f"белки {t.get('protein', 0):.0f} г, жиры {t.get('fats', 0):.0f} г, "
            f"углеводы {t.get('carbs', 0):.0f} г, клетчатка {t.get('fiber') or 0:.0f} г"
        )
    return "\n".join(lines)


def _press(user_id: int, action: str) -> tuple[Optional[str], Optional[dict], Optional[str]]:
    """Нажатие → (текст, клавиатура, записи для разбора). Записи есть, только если пора разбирать."""
    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).with_for_update().first()
        data = dict((user.onboarding_data if user else None) or {})
        state = data.get(week.KEY)
        if not state:  # анкету начали заново, а кнопка осталась от прошлого раза
            return "Сначала запиши еду: пришли фото или напиши, что ешь.", None, None
        if state["status"] == "done":
            return ALREADY_DONE, None, None
        if action == "review" and week.is_ready(state):
            return None, None, _meals_text(db, user_id, state)

        if action == "no":
            status, event = "declined", "week_declined"
        else:
            status, event = "on", "week_accepted"
        if state["status"] != status:
            data[week.KEY] = state = {**state, "status": status}
            user.onboarding_data = data
            log_event(db, user_id=user_id, event=event, track=data.get("track"), source=data.get("source") or None)
            db.commit()
        if action == "no":
            return week.DECLINED_TEXT, None, None
        if len(state["days"]) == 1:
            return week.accepted_text(state), None, None
        return week.progress_text(state), week.progress_keyboard(state), None


def _mark_done(user_id: int) -> None:
    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).with_for_update().first()
        data = dict(user.onboarding_data or {})
        if week.KEY not in data:
            return
        data[week.KEY] = {**data[week.KEY], "status": "done"}
        user.onboarding_data = data
        log_event(db, user_id=user_id, event="week_review_done", track=data.get("track"))
        db.commit()


@router.callback_query(WeekCallback.filter())
async def handle_week_button(callback: CallbackQuery, callback_data: WeekCallback):
    user_id = callback.from_user.id
    if user_id in _in_progress:
        await callback.answer("Уже готовлю разбор…")
        return
    await callback.answer()
    _in_progress.add(user_id)
    try:
        text, keyboard, meals = await asyncio.to_thread(_press, user_id, callback_data.action)
        if meals is None:
            await onboarding.send_message(callback.message.chat.id, text, reply_markup=keyboard)
            return
        # Не получилось — кнопка остаётся рабочей, статус «готово» ставим только после ответа.
        if await answer_question(
            callback.message,
            user_id,
            REVIEW_QUESTION,
            title="Личный разбор питания",
            hint=REVIEW_HINT.format(meals=meals),
            buttons=onboarding.KB_ASK,
            retry=week.KB_REVIEW,
        ):
            await asyncio.to_thread(_mark_done, user_id)
    except Exception:
        logger.exception("Ошибка кнопки недели %r для user_id=%s", callback_data.action, user_id)
    finally:
        _in_progress.discard(user_id)
