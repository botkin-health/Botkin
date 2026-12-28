"""«Неделя знакомства»: предложение после первой еды, счётчик дней, напоминание, разбор."""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from core.reminders import first_week as week
from database.models import FunnelEvent, NutritionLog, User
from handlers import first_food
from handlers import first_week as handler
from handlers.callbacks import WeekCallback

UID = 910077
MONDAY = date(2026, 12, 28)


def _state(*offsets, status="on", **extra):
    days = [(MONDAY + timedelta(days=i)).isoformat() for i in offsets]
    return {"status": status, "start": MONDAY.isoformat(), "days": days, **extra}


def _at(offset, hour=12):
    return datetime(2026, 12, 28, hour, tzinfo=timezone.utc) + timedelta(days=offset)


# ── тексты и правила ──


def test_buttons_match_aiogram():
    packed = [
        b["callback_data"] for kb in (week.KB_OFFER, week.KB_REVIEW) for row in kb["inline_keyboard"] for b in row
    ]
    assert packed == [WeekCallback(action=a).pack() for a in ("yes", "no", "review")]


def test_texts():
    assert "до воскресенья, 3 января" in week.accepted_text(_state(0))
    assert "Пн ✓ · Вт · Ср ✓ · Чт · Пт · Сб · Вс" in week.progress_text(_state(0, 2))
    assert "2 дня из 3" in week.progress_text(_state(0, 2))
    assert "3 дня из 3" in week.progress_text(_state(0, 2, 5))
    # Третий день пришёлся на следующую неделю: разбор всё равно делаем.
    assert "Пн ✓ · Ср ✓ · Чт ✓" in week.progress_text(_state(0, 2, 10))
    # Болезни и лекарства анкета не спрашивает, оба ответа должны о них напомнить.
    for text in (week.accepted_text(_state(0)), week.DECLINED_TEXT):
        assert "хроническ" in text and "лекарств" in text and "/doc" not in text


@pytest.mark.parametrize(
    "state, now, expected",
    [
        (_state(0), _at(1), False),
        (_state(0), _at(2), True),
        (_state(0, 1), _at(3), True),
        (_state(0), _at(2, hour=9), False),
        (_state(0), _at(2, hour=20), False),
        (_state(0), _at(7), False),  # неделя прошла
        (_state(0, reminded=True), _at(2), False),
        (_state(0, status="offered"), _at(2), False),  # не соглашался
        (_state(0, status="declined"), _at(2), False),
        (_state(0, 1, 2), _at(5), False),
    ],
)
def test_reminder_rule(state, now, expected):
    assert week.should_remind(state, now) is expected


# ── сохранение еды ──


@pytest.fixture
def person(test_db, monkeypatch):
    factory = sessionmaker(bind=test_db.get_bind())
    for module in (first_food, handler):
        monkeypatch.setattr(module, "SessionLocal", factory)

    def make(**data):
        test_db.add(
            User(telegram_id=UID, first_name="Аня", is_active=True, onboarding_step="done", onboarding_data=data)
        )
        test_db.commit()

    def saves(offset):
        with patch("core.infra.tz.now_in_user_tz", return_value=_at(offset)):
            text, _ = first_food._record_first_food_sync(UID)
        test_db.expire_all()
        return text

    def state():
        test_db.expire_all()
        return test_db.get(User, UID).onboarding_data.get(week.KEY)

    return SimpleNamespace(make=make, saves=saves, state=state)


def test_offer_only_to_newcomer(person, test_db):
    person.make()
    assert person.saves(0) is None and person.state() is None
    assert test_db.query(FunnelEvent).one().event == "first_food_logged"


def test_days_are_counted_once_and_silent_until_accepted(person):
    person.make(first_food_pending=True)
    assert person.saves(0) == week.OFFER_TEXT
    assert person.saves(0) is None
    assert person.saves(1) is None  # не ответил — не пристаём, но день помним
    text, _, _ = handler._press(UID, "yes")
    assert "2 дня из 3" in text
    assert person.saves(1) is None
    assert "3 дня из 3" in person.saves(4)
    assert person.saves(5) is None


def test_declined_is_left_alone(person):
    person.make(first_food_pending=True)
    person.saves(0)
    assert handler._press(UID, "no")[0] == week.DECLINED_TEXT
    assert person.saves(1) is None and person.saves(2) is None


def test_setup_does_not_offer_again(person):
    """/setup снова ставит first_food_pending: счётчик не сбрасываем."""
    person.make(first_food_pending=True, first_week=_state(0))
    assert "2 дня из 3" in person.saves(1)


# ── разбор ──


async def _tap(action, answered):
    message = SimpleNamespace(chat=SimpleNamespace(id=UID))
    callback = SimpleNamespace(from_user=SimpleNamespace(id=UID), message=message, answer=AsyncMock())

    async def same_thread(func, *args):  # база тестов живёт в памяти одного потока
        return func(*args)

    with (
        patch.object(handler.asyncio, "to_thread", new=same_thread),
        patch.object(handler, "answer_question", new=AsyncMock(return_value=answered)) as ask,
        patch.object(handler.onboarding, "send_message", new=AsyncMock()) as send,
    ):
        await handler.handle_week_button(callback, WeekCallback(action=action))
    return ask, send


@pytest.mark.asyncio
async def test_review_uses_own_meals_and_can_be_retried(person, test_db):
    person.make(first_week=_state(0, 1, 2))
    test_db.add(User(telegram_id=UID + 1, first_name="Другой", onboarding_step="done"))
    for uid, name in ((UID, "Омлет"), (UID + 1, "Чужой суп")):
        test_db.add(NutritionLog(user_id=uid, date=MONDAY, meal_name=name, items=[], totals={"calories": 350}))
    test_db.commit()

    ask, _ = await _tap("review", answered=False)
    hint = ask.call_args.kwargs["hint"]
    assert "Омлет: 350 ккал" in hint and "Чужой суп" not in hint
    assert person.state()["status"] == "on"  # ИИ не ответил — кнопка ещё работает

    ask, _ = await _tap("review", answered=True)
    ask.assert_awaited_once()
    assert person.state()["status"] == "done"

    ask, send = await _tap("review", answered=True)
    ask.assert_not_awaited()
    assert send.call_args.args[1] == handler.ALREADY_DONE


@pytest.mark.asyncio
async def test_old_buttons_do_not_break(person):
    person.make()
    ask, send = await _tap("yes", answered=True)
    ask.assert_not_awaited()
    assert "запиши еду" in send.call_args.args[1]


# ── рассылка ──


def _dispatch(db, offset, hour=12, dry=False):
    import scripts.server.send_reminders as sr

    with (
        patch.object(sr, "_send", return_value=True) as send,
        patch("core.infra.tz.get_user_tz", return_value=timezone.utc),
    ):
        n = sr.dispatch_first_week(db, "x", dry=dry, now_fn=lambda tz: _at(offset, hour))
    return n, (send.call_args.args[2] if n else None)


def test_reminds_once(person, test_db):
    person.make(first_week=_state(0))
    assert _dispatch(test_db, 1)[0] == 0
    assert _dispatch(test_db, 2, dry=True)[0] == 1 and "reminded" not in person.state()
    n, text = _dispatch(test_db, 2)
    assert n == 1 and "осталось два любых дня" in text
    assert _dispatch(test_db, 3)[0] == 0


def test_counts_food_saved_without_card(person, test_db):
    """Мини-апп и ИИ пишут еду мимо карточки: день засчитывает рассылка, один раз."""
    person.make(first_week=_state(0))
    test_db.add(NutritionLog(user_id=UID, date=MONDAY, meal_name="Суп", items=[], totals={}, created_at=_at(1, 9)))
    test_db.commit()
    n, text = _dispatch(test_db, 1)
    assert n == 1 and "2 дня из 3" in text
    assert _dispatch(test_db, 1)[0] == 0
