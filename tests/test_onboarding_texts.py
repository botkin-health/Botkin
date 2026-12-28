"""Новые тексты анкеты (12.2026): подписи кнопок понимаются, старые — тоже."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from handlers import onboarding as ob


def _labels(kb):
    return [b for row in kb["keyboard"] for b in row]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("🪑 Почти нет", "sedentary"),
        ("🚶 1–3", "light"),
        ("🏃 4–5", "moderate"),
        ("🏋 6 и больше", "high"),
        ("0", "sedentary"),
        ("3 раза", "light"),
        ("🪑 Сидячий", "sedentary"),
        ("🚶 Лёгкий 1-3/нед", "light"),
        ("🏃 Умеренный 4-5/нед", "moderate"),
        ("🏋 Высокий 6+/нед", "high"),
    ],
)
def test_activity_answers(text, expected):
    assert ob._match_activity(text)[0] == expected


def test_activity_garbage_is_rejected():
    assert ob._match_activity("привет") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Нет", "never"),
        ("Раньше да", "former"),
        ("Да", "current"),
        ("Никогда", "never"),
        ("Бросил", "former"),
        ("Курю", "current"),
        ("не курю", "never"),
        ("раньше курил, сейчас нет", "former"),
        ("не знаю", None),
    ],
)
def test_smoking_answers(text, expected):
    assert ob._match_smoking(text) == expected


def test_every_goal_button_is_recognised():
    for label in _labels(ob.KB_GOAL) + ["⚖ Удержать форму", "🛡 Долголетие/профилактика"]:
        assert any(key in label.lower() for key in ob.GOAL_MAP), label


def test_seven_numbered_questions():
    assert [q[3:9] for q in ob.QUESTIONS.values()] == [f"{i} из 7" for i in range(1, 8)]


@pytest.mark.asyncio
@patch("handlers.onboarding.send_message", new_callable=AsyncMock)
async def test_greeting_escapes_name(mock_send):
    await ob._send_greeting(1, MagicMock(first_name="<Аня>"))
    assert "Привет, &lt;Аня&gt;!" in mock_send.call_args.args[1]


def test_norm_line():
    assert ob._norm_line({"goal_kcal": 1850, "tdee": 2176}, -15) == (
        "Готово! Твоя норма — <b>1850 ккал в день</b>. Если её держаться, уйдёт примерно 0,3 кг в неделю."
    )
    assert "кг в неделю" not in ob._norm_line({"goal_kcal": 2176, "tdee": 2176}, 0)
    assert "«вес 74»" in ob._norm_line({}, -15)


@pytest.mark.asyncio
@patch("handlers.onboarding.log_event")
@patch("handlers.onboarding.send_message", new_callable=AsyncMock)
async def test_full_walk_with_new_buttons(mock_send, _le):
    """Все семь ответов новыми кнопками → done: по сообщению на шаг, в конце норма и выбор."""
    db = MagicMock()
    db.query.return_value.filter_by.return_value.first.return_value = None  # еды ещё нет
    user = MagicMock(
        telegram_id=1, onboarding_step="goal", onboarding_data={}, health_token=None, share_token=None, height_cm=None
    )
    for answer in ["🔻 Похудеть", "Женский", "42", "172", "Напишу позже", "🚶 1–3", "Раньше да"]:
        await ob._run_step(user, answer, 1, db)
    assert user.onboarding_step == "done"
    assert user.sex == "female" and user.smoking_status == "former"
    assert user.onboarding_data["first_food_pending"] is True
    assert mock_send.await_count == 8
    assert mock_send.call_args.kwargs["reply_markup"] == ob.KB_NEXT
