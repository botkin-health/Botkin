"""Одноразовая празднующая приписка при первом логировании еды + событие E5.

Замыкает демо-петлю онбординга (PR1 ставит onboarding_data["first_food_pending"]
в конце мастера). E5 first_food_logged — событие активации; пишется всегда с
once=True (partial-unique-индекс дедупит до первого в жизни лога). Празднующая
строка — только если стоит флаг демо.
"""

import asyncio
import logging

from database import SessionLocal
from database.models import User, log_event

logger = logging.getLogger(__name__)

_CELEBRATION = (
    "🎉 Первая запись есть! Дальше так же: фото, текст или голосовое.\n\n"
    "Когда будет время, пришли фото или PDF анализов, я их разберу. "
    "И напиши, если есть хронические болезни или постоянные лекарства, я учту их в советах.\n\n"
    "Тон общения можно сменить командой /persona."
)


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


def _record_first_food_sync(telegram_user_id: int) -> bool:
    """Синхронная DB-часть: E5 (once) + снятие демо-флага. Возвращает, нужно ли
    праздновать (стоял ли `first_food_pending`). Ошибки не пробрасывает."""
    db = SessionLocal()
    try:
        log_event(db, user_id=telegram_user_id, event="first_food_logged", once=True)
        user = db.query(User).filter_by(telegram_id=telegram_user_id).first()
        pending = bool((user.onboarding_data or {}).get("first_food_pending")) if user else False
        if pending:
            data = dict(user.onboarding_data or {})
            data.pop("first_food_pending", None)
            user.onboarding_data = data
        db.commit()
        return pending
    except Exception:
        logger.exception("record_first_food failed for %s", telegram_user_id)
        try:
            db.rollback()
        except Exception:
            pass
        return False
    finally:
        db.close()


async def record_first_food(telegram_user_id: int, message) -> None:
    """После успешного сохранения приёма пищи: логируем E5 (once) и, если юзер
    в демо-этапе онбординга, шлём празднующую строку и снимаем флаг.

    `message` — aiogram Message (для .answer). Ошибки не пробрасываем: это
    необязательный «украшающий» слой, он не должен ломать сохранение еды.

    Синхронная работа с БД вынесена в `asyncio.to_thread`: под локом Postgres
    (прецедент 16.07.2026) прямой `db.commit()` в async-функции подвесил бы
    весь aiogram event loop, а не только этот приём пищи."""
    pending = await asyncio.to_thread(_record_first_food_sync, telegram_user_id)
    if pending:
        await message.answer(_CELEBRATION)
