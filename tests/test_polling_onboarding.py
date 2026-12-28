"""Анкета при polling: стенд и собственные установки получают обновления мимо webhook."""

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from aiogram.types import Chat, Message, PhotoSize, Update
from aiogram.types import User as TgUser

from database.models import User
from middlewares.polling_onboarding import PollingOnboardingMiddleware

UID = 777001


def _update(text=None, **extra):
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=UID, type="private"),
        from_user=TgUser(id=UID, is_bot=False, first_name="Тест"),
        text=text,
        **extra,
    )
    return Update(update_id=1, message=message)


@pytest.fixture
def send(test_db, monkeypatch):
    """Отправить обновление; вернуть (тексты анкеты, дошло ли до обычных обработчиков)."""
    from sqlalchemy.orm import sessionmaker

    import database
    import handlers.onboarding as onboarding
    import webhook.telegram_router as telegram_router

    factory = sessionmaker(bind=test_db.get_bind())
    for module in (database, onboarding, telegram_router):
        monkeypatch.setattr(module, "SessionLocal", factory)

    async def _send(update):
        handler = AsyncMock(return_value="handled")
        with patch.object(onboarding, "send_message", new_callable=AsyncMock) as sent:
            await PollingOnboardingMiddleware()(handler, update, {})
        test_db.expire_all()
        return [c.args[1] for c in sent.await_args_list], handler.await_count == 1

    return _send


def _add(db, step, **fields):
    db.add(User(telegram_id=UID, first_name="Тест", onboarding_step=step, onboarding_data={}, **fields))
    db.commit()


@pytest.mark.asyncio
async def test_newcomer_gets_greeting(send, test_db):
    texts, handled = await send(_update("/start"))
    assert "Я Botkin" in texts[0] and not handled
    assert test_db.get(User, UID).onboarding_step == "goal"


@pytest.mark.asyncio
async def test_answer_goes_to_wizard(send, test_db):
    _add(test_db, "height")
    texts, handled = await send(_update("180"))
    assert texts and not handled
    assert test_db.get(User, UID).onboarding_step == "weight"


@pytest.mark.asyncio
async def test_finished_user_and_photo_pass_through(send, test_db):
    photo = [PhotoSize(file_id="x", file_unique_id="x", width=1, height=1)]
    _add(test_db, "height")
    assert await send(_update(photo=photo)) == ([], True)
    test_db.get(User, UID).onboarding_step = "done"
    test_db.commit()
    assert await send(_update("гречка 200 г")) == ([], True)


@pytest.mark.asyncio
async def test_restart_on_dev(send, test_db, monkeypatch):
    monkeypatch.setenv("BOTKIN_ENV", "dev")
    _add(test_db, "done", health_token="t", height_cm=180)
    texts, handled = await send(_update("/restart"))
    user = test_db.get(User, UID)
    assert "Я Botkin" in texts[0] and not handled
    assert (user.onboarding_step, user.health_token, user.height_cm) == ("goal", None, 180)


@pytest.mark.asyncio
@pytest.mark.parametrize("env", ["prod", None])
async def test_restart_elsewhere_changes_nothing(send, test_db, monkeypatch, env):
    monkeypatch.setenv("BOTKIN_ENV", env) if env else monkeypatch.delenv("BOTKIN_ENV", raising=False)
    _add(test_db, "done", health_token="t")
    assert await send(_update("/restart")) == ([], True)
    assert test_db.get(User, UID).health_token == "t"


@pytest.mark.asyncio
async def test_next_day_only_on_stand(send, test_db, monkeypatch, route_system_session):
    """/nextday сдвигает записи и счётчик на сутки; вне стенда это обычный текст."""
    from datetime import timedelta

    from core.infra.tz import now_in_user_tz
    from core.reminders import first_week
    from database.models import NutritionLog
    from middlewares import polling_onboarding as module

    route_system_session(test_db)
    today = now_in_user_tz(UID).date()
    state = {**first_week.new_state(today), "status": "on"}
    test_db.add(User(telegram_id=UID, first_name="Тест", onboarding_step="done", onboarding_data={"first_week": state}))
    test_db.add(NutritionLog(user_id=UID, date=today, meal_name="Суп", items=[], totals={}))
    test_db.commit()

    assert "напоминание" not in module._next_day(UID)
    assert "осталось два любых дня" in module._next_day(UID)
    test_db.expire_all()
    assert test_db.query(NutritionLog).one().date == today - timedelta(days=2)
    assert test_db.get(User, UID).onboarding_data["first_week"]["days"] == [(today - timedelta(days=2)).isoformat()]

    monkeypatch.setenv("BOTKIN_ENV", "prod")
    with patch.object(module, "_next_day") as shift:
        assert await send(_update("/nextday")) == ([], True)
    shift.assert_not_called()
