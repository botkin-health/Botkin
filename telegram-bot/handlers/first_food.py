"""Что происходит после сохранения еды: событие E5 и «Неделя знакомства».

E5 first_food_logged — событие активации; пишется всегда с once=True (partial-unique-
индекс дедупит до первого в жизни лога). Новичку (onboarding_data["first_food_pending"]
ставит конец анкеты) предлагаем неделю, дальше считаем дни: core/reminders/first_week.py.
"""

import asyncio
import logging
from typing import Optional

from core.reminders import first_week as week
from database import SessionLocal
from database.models import User, log_event
from handlers import onboarding

logger = logging.getLogger(__name__)


def _record_food_card_shown_sync(telegram_user_id: int, via: str) -> None:
    db = SessionLocal()
    try:
        log_event(db, user_id=telegram_user_id, event="food_card_shown", meta={"via": via})
        db.commit()
    except Exception:
        logger.exception("record_food_card_shown failed for %s", telegram_user_id)
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


async def record_food_card_shown(telegram_user_id: int, via: str) -> None:
    """Пользователь увидел карточку еды «Сохранить / Отмена». via: "photo" | "text".

    Пишется на каждую показанную карточку, для воронки считать уникальных людей. Без этого
    черновик, брошенный без нажатия кнопки, исчезает бесследно и неотличим от
    «человек вообще не прислал еду». Ошибки глотаем — карточка уже отправлена."""
    await asyncio.to_thread(_record_food_card_shown_sync, telegram_user_id, via)


def _record_first_food_sync(telegram_user_id: int) -> tuple[Optional[str], Optional[dict]]:
    """Синхронная DB-часть: E5 (once), снятие демо-флага и счётчик «Недели знакомства».

    Возвращает (текст, клавиатура) сообщения, которое пора отправить. Ошибки не пробрасывает."""
    from core.infra.tz import now_in_user_tz

    today = now_in_user_tz(telegram_user_id).date()
    db = SessionLocal()
    try:
        log_event(db, user_id=telegram_user_id, event="first_food_logged", once=True)
        user = db.query(User).filter_by(telegram_id=telegram_user_id).with_for_update().first()
        data = dict((user.onboarding_data if user else None) or {})
        first = data.pop("first_food_pending", False)
        state = data.get(week.KEY)
        message: tuple[Optional[str], Optional[dict]] = (None, None)
        event = None
        if state is None and first:
            data[week.KEY] = week.new_state(today)
            event, message = "week_offered", (week.OFFER_TEXT, week.KB_OFFER)
        elif state and state["status"] in ("offered", "on") and (fresh := week.add_days(state, [today])):
            data[week.KEY] = fresh
            # После третьего дня разбор уже предложен, дальше молчим.
            if state["status"] == "on" and not week.is_ready(state):
                event, message = "week_day", (week.progress_text(fresh), week.progress_keyboard(fresh))
        if user and data != (user.onboarding_data or {}):
            user.onboarding_data = data
        if event:
            log_event(
                db,
                user_id=telegram_user_id,
                event=event,
                track=data.get("track"),
                source=data.get("source") or None,
                meta={"days": len(data[week.KEY]["days"])},
            )
        db.commit()
        return message
    except Exception:
        logger.exception("record_first_food failed for %s", telegram_user_id)
        try:
            db.rollback()
        except Exception:
            pass
        return None, None
    finally:
        db.close()


async def record_first_food(telegram_user_id: int, message) -> None:
    """После успешного сохранения приёма пищи: E5 (once), предложение «Недели знакомства»
    после первой еды и её счётчик в следующие дни.

    `message` — aiogram Message (нужен чат). Необязательный слой: сохранение еды он не ломает.

    Синхронная работа с БД вынесена в `asyncio.to_thread`: под локом Postgres
    (прецедент 16.07.2026) прямой `db.commit()` в async-функции подвесил бы
    весь aiogram event loop, а не только этот приём пищи."""
    text, keyboard = await asyncio.to_thread(_record_first_food_sync, telegram_user_id)
    if text:
        await onboarding.send_message(message.chat.id, text, reply_markup=keyboard)
