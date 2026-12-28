"""Выбор после анкеты: записать еду или спросить ИИ."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from database.models import FunnelEvent, User
from handlers import onboarding as ob
from handlers import onboarding_buttons as buttons

UID = 555111


@pytest.mark.parametrize("goal", [label for label, _ in ob.GOAL_MAP.values()])
def test_three_questions_fit_buttons(goal):
    questions = ob.starter_questions({"goal": goal, "age": 45})
    assert len(set(questions)) == 3 and "в 45?" in questions[1]
    assert all(len(q) <= 35 for q in questions)  # длиннее Telegram на телефоне обрезает


def test_questions_depend_on_goal_and_survive_empty_profile():
    lose, muscle = (ob.starter_questions({"goal": g})[2] for g in ("Похудеть", "Набрать мышцы"))
    assert lose != muscle
    assert "None" not in " ".join(ob.starter_questions({}))


@pytest.mark.asyncio
async def test_old_button_returns_to_current_question(test_db):
    """Анкету начали заново, а кнопка осталась от прошлого раза: ИИ не зовём."""
    from sqlalchemy.orm import sessionmaker

    test_db.add(User(telegram_id=UID, first_name="Тест", onboarding_step="height", onboarding_data={}))
    test_db.commit()
    with (
        patch.object(ob, "SessionLocal", sessionmaker(bind=test_db.get_bind())),
        patch.object(ob, "send_message", new=AsyncMock()) as send,
    ):
        assert await ob.handle_button(UID, UID, "q0") is None
    assert send.call_args.args[1] == ob.QUESTIONS["height"]
    assert test_db.query(FunnelEvent).count() == 0


@pytest.fixture
def chat():
    progress = SimpleNamespace(edit_text=AsyncMock())
    return SimpleNamespace(answer=AsyncMock(return_value=progress), progress=progress)


@pytest.mark.asyncio
async def test_limit_reached_does_not_call_ai(chat):
    from core.llm_budget import Verdict

    verdict = Verdict(False, reason="rate", user_message="Подожди минуту")
    with patch("core.llm_budget.check_llm_allowed", return_value=verdict), patch("core.agent_chat.ask_agent") as ask:
        await buttons.answer_question(chat, UID, "Вопрос?")
    ask.assert_not_called()
    chat.answer.assert_awaited_once_with("Подожди минуту")


@pytest.mark.asyncio
async def test_ai_failure_is_reported(chat):
    from core.llm_budget import Verdict

    with (
        patch("core.llm_budget.check_llm_allowed", return_value=Verdict.ok()),
        patch("core.agent_chat.ask_agent", side_effect=RuntimeError("529")),
    ):
        await buttons.answer_question(chat, UID, "Вопрос?")
    assert "Не получилось ответить" in chat.progress.edit_text.call_args.args[0]
