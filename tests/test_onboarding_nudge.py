"""Пример до анкеты и одно напоминание тем, кто её бросил."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from core.reminders import onboarding_nudge as nudge
from handlers import onboarding as ob
from handlers.callbacks import OnboardingCallback

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
UID = 910001


def _buttons(kb):
    return {b["text"]: b["callback_data"] for row in kb["inline_keyboard"] for b in row}


def _user(db, uid=UID, step="height", hours_ago=30.0, data=None, **kw):
    from database.models import User

    user = User(
        telegram_id=uid,
        first_name=kw.pop("first_name", "Аня"),
        is_active=True,
        role="user",
        onboarding_step=step,
        onboarding_data=data or {},
        registered_at=NOW - timedelta(hours=hours_ago),
        **kw,
    )
    db.add(user)
    db.commit()
    return user


def _dispatch(db, now=NOW, ok=True, dry=False):
    import scripts.server.send_reminders as sr

    with (
        patch.object(sr, "_send", return_value=ok) as send,
        patch("core.infra.tz.get_user_tz", return_value=timezone.utc),
    ):
        n = sr.dispatch_onboarding_nudge(db, token="x", dry=dry, now_fn=lambda tz: now)
    return n, send


# ── чистая логика ──


def test_steps_match_questionnaire():
    assert list(nudge.STEPS) == list(ob.QUESTIONS)


def test_text_counts_remaining_questions():
    assert nudge.build_text("Аня", "height") == (
        "Аня, осталось вопросов: 4. После них посчитаю твою норму калорий, "
        "и можно будет прислать первое фото еды. Продолжим?"
    )
    assert nudge.build_text("", "smoking").startswith("Осталось вопросов: 1.")


def test_buttons_match_aiogram():
    assert _buttons(nudge.build_keyboard()) == {
        "Продолжить": OnboardingCallback(action="resume").pack(),
        "Не напоминать": OnboardingCallback(action="stop").pack(),
    }
    assert _buttons(ob.KB_WELCOME) == {
        "Начать": OnboardingCallback(action="start").pack(),
        "Показать пример": OnboardingCallback(action="example").pack(),
    }


# ── рассылка ──


def test_sends_once(test_db):
    _user(test_db)
    n, send = _dispatch(test_db)
    assert n == 1
    assert send.call_args.args[1] == UID and "осталось вопросов: 4" in send.call_args.args[2]
    assert _dispatch(test_db, NOW + timedelta(hours=1))[0] == 0


@pytest.mark.parametrize(
    "kw",
    [
        {"hours_ago": 23},  # сутки ещё не прошли
        {"hours_ago": 80},  # бросил давно: старым не пишем
        {"step": "done"},
        {"step": "chronic"},  # шаг старой анкеты
        {"health_token": "hvt_x"},  # анкету прошёл, дозаполняет через /setup
        {"data": {"last_answer_at": (NOW - timedelta(hours=2)).isoformat()}},  # отвечал недавно
        {"data": {"nudge_sent_at": "2026-11-15T10:00:00+00:00"}},
    ],
)
def test_does_not_send(test_db, kw):
    _user(test_db, **kw)
    n, send = _dispatch(test_db)
    assert n == 0
    send.assert_not_called()


def test_waits_a_day_after_last_answer(test_db):
    _user(test_db, hours_ago=90, data={"last_answer_at": (NOW - timedelta(hours=26)).isoformat()})
    assert _dispatch(test_db)[0] == 1


@pytest.mark.parametrize("hour,expected", [(9, 0), (10, 1), (19, 1), (20, 0)])
def test_only_daytime(test_db, hour, expected):
    _user(test_db)
    assert _dispatch(test_db, NOW.replace(hour=hour))[0] == expected


def test_failed_send_is_not_repeated(test_db):
    """Лучше не дослать, чем написать дважды: отметка ставится до отправки."""
    _user(test_db)
    assert _dispatch(test_db, ok=False)[0] == 0
    n, send = _dispatch(test_db)
    assert n == 0
    send.assert_not_called()


def test_dry_run_leaves_no_mark(test_db):
    from database.models import User

    _user(test_db)
    _dispatch(test_db, dry=True)
    test_db.expire_all()
    assert "nudge_sent_at" not in test_db.get(User, UID).onboarding_data


def test_mark_keeps_answers(test_db):
    from database.models import User

    _user(test_db, data={"goal": "Похудеть", "age": 42})
    _dispatch(test_db)
    test_db.expire_all()
    data = test_db.get(User, UID).onboarding_data
    assert data["goal"] == "Похудеть" and data["age"] == 42 and data["nudge_sent_at"]


# ── кнопки ──


async def _press(db, action):
    from handlers.onboarding_buttons import handle_onboarding_button

    cb = AsyncMock()
    cb.from_user = MagicMock(id=UID)
    cb.message.chat.id = UID
    db.close = MagicMock()
    with (
        patch("handlers.onboarding.SessionLocal", return_value=db),
        patch("handlers.onboarding.send_message", new=AsyncMock()) as send,
        patch("handlers.onboarding_buttons.safe_edit_text", new=AsyncMock()) as edit,
    ):
        await handle_onboarding_button(cb, OnboardingCallback(action=action))
    return send, edit


def _events(db):
    from database.models import FunnelEvent

    return [e.event for e in db.query(FunnelEvent).filter_by(user_id=UID)]


@pytest.mark.asyncio
async def test_example_changes_no_answers(test_db):
    from database.models import NutritionLog, User

    _user(test_db, step="goal")
    send, _ = await _press(test_db, "example")
    text = send.call_args.args[1]
    assert "Это был пример" in text and "ничего не записано" in text
    assert _buttons(send.call_args.kwargs["reply_markup"]) == {"Начать": OnboardingCallback(action="start").pack()}
    assert test_db.get(User, UID).onboarding_step == "goal"
    assert test_db.query(NutritionLog).filter_by(user_id=UID).count() == 0
    assert _events(test_db) == ["example_shown"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,step,event", [("start", "goal", "questions_started"), ("resume", "height", "onboarding_resumed")]
)
async def test_button_asks_current_question(test_db, action, step, event):
    _user(test_db, step=step)
    send, _ = await _press(test_db, action)
    assert send.call_args.args[1] == ob.QUESTIONS[step]
    assert _events(test_db) == [event]


@pytest.mark.asyncio
async def test_old_button_after_finish(test_db):
    from database.models import User

    _user(test_db, step="done")
    send, _ = await _press(test_db, "resume")
    assert "уже" in send.call_args.args[1]
    assert test_db.get(User, UID).onboarding_step == "done"


@pytest.mark.asyncio
async def test_stop_confirms_and_asks_nothing(test_db):
    _user(test_db)
    send, edit = await _press(test_db, "stop")
    send.assert_not_awaited()
    assert "/start" in edit.await_args.args[1]
    assert _events(test_db) == ["nudge_declined"]


# ── сообщения во время анкеты ──


async def _say(db, text):
    db.close = MagicMock()
    with (
        patch("handlers.onboarding.SessionLocal", return_value=db),
        patch("handlers.onboarding.send_message", new=AsyncMock()) as send,
    ):
        await ob.process_onboarding_message({"message": {"from": {"id": UID}, "chat": {"id": UID}, "text": text}})
    return send


@pytest.mark.asyncio
async def test_start_again_repeats_question(test_db):
    _user(test_db, step="height")
    send = await _say(test_db, "/start")
    assert send.call_args.args[1] == ob.QUESTIONS["height"]


@pytest.mark.asyncio
async def test_start_again_before_first_answer_greets(test_db):
    _user(test_db, step="goal")
    send = await _say(test_db, "/start")
    assert "Привет, Аня" in send.call_args.args[1]
    assert send.call_args.kwargs["reply_markup"] == ob.KB_WELCOME


@pytest.mark.asyncio
async def test_answer_time_is_saved(test_db):
    from database.models import User

    _user(test_db, step="height")
    await _say(test_db, "172")
    test_db.expire_all()
    user = test_db.get(User, UID)
    assert user.onboarding_step == "weight"
    assert user.onboarding_data["height_cm"] == 172 and user.onboarding_data["last_answer_at"]
