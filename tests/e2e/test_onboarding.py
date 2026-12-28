"""Новичок: приветствие → пример → анкета → пауза на сутки → напоминание → конец."""

import pytest
from sqlalchemy import text


pytestmark = pytest.mark.asyncio


@pytest.fixture
def newcomer(alice, monkeypatch):
    """Человек, которого бот ещё не видел. Анкета шлёт сообщения мимо aiogram — ловим и их."""
    from handlers import onboarding

    async def send(chat_id, words, reply_markup=None):
        inline = reply_markup if reply_markup and "inline_keyboard" in reply_markup else None
        alice.world.telegram.put(chat_id, from_bot=True, text=words, **({"reply_markup": inline} if inline else {}))

    monkeypatch.setattr(onboarding, "send_message", send)
    with alice.world.engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE telegram_id = :u"), {"u": alice.uid})
    return alice


def _remind(person, monkeypatch) -> int:
    """Запуск рассылки по расписанию — той же служебной ролью, что на сервере."""
    import database
    from scripts.server import send_reminders

    def send(token, chat_id, words, dry, reply_markup=None):
        person.world.telegram.put(chat_id, from_bot=True, text=words, reply_markup=reply_markup)
        return True

    monkeypatch.setattr(send_reminders, "_send", send)
    db = database.SystemSessionLocal()
    try:
        return send_reminders.dispatch_onboarding_nudge(db, "x")
    finally:
        db.close()


async def test_example_then_quit_then_resume(newcomer, clock, monkeypatch):
    assert "Привет" in await newcomer.sends("/start")
    assert "Это был пример" in await newcomer.taps("Показать пример")
    assert newcomer.rows("nutrition_log") == []
    assert "1 из 7" in await newcomer.taps("Начать")
    assert "2 из 7" in await newcomer.sends("🔻 Похудеть")
    assert "3 из 7" in await newcomer.sends("Женский")

    assert _remind(newcomer, monkeypatch) == 0  # сутки не прошли
    clock("2026-11-11 14:00")
    assert _remind(newcomer, monkeypatch) == 1
    assert "осталось вопросов: 5" in newcomer.sees()
    assert _remind(newcomer, monkeypatch) == 0  # второй раз не пишем

    assert "3 из 7" in await newcomer.taps("Продолжить")
    for answer in ("42", "172", "70", "🚶 1–3"):
        await newcomer.sends(answer)
    assert "С чего начнём?" in await newcomer.sends("Нет")
    assert "ккал в день" in newcomer._messages()[-2]["text"]
    assert [e["event"] for e in newcomer.rows("funnel_events")] == [
        "onboarding_started",
        "example_shown",
        "questions_started",
        "nudge_sent",
        "onboarding_resumed",
        "quiz_completed",
        "goal_computed",
    ]


async def test_stop_button(newcomer, clock, monkeypatch):
    await newcomer.sends("/start")
    # registered_at ставит сама база, замороженных часов теста она не видит
    with newcomer.world.engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET registered_at = '2026-11-10 13:00+03' WHERE telegram_id = :u"), {"u": newcomer.uid}
        )
    clock("2026-11-11 14:00")
    assert _remind(newcomer, monkeypatch) == 1
    assert "больше не напомню" in await newcomer.taps("Не напоминать")
    assert "Привет" in await newcomer.sends("/start")


async def test_choice_after_quiz(newcomer, monkeypatch):
    """Анкета → «Спросить ИИ» → готовый вопрос → ответ; «Записать еду» тоже под рукой."""
    import core.agent_chat

    asked = []

    def answer(user_id, question, *args, **kwargs):
        asked.append((user_id, question))
        return "Около **110 г** в день."

    monkeypatch.setattr(core.agent_chat, "ask_agent", answer)
    await newcomer.sends("/start")
    await newcomer.taps("Начать")
    for words in ("🔻 Похудеть", "Женский", "45", "172", "70", "🚶 1–3", "Нет"):
        await newcomer.sends(words)
    choice = newcomer.card()

    await newcomer.taps("💬 Спросить ИИ")
    questions = newcomer.card()
    reply = await newcomer.taps("Сколько мне нужно белка?")
    assert "Сколько мне нужно белка?" in reply and "<b>110 г</b>" in reply
    await newcomer.taps("Какие анализы сдать в 45?", questions)
    assert [q for _, q in asked] == ["Сколько мне нужно белка?", "Какие анализы сдать в 45?"]
    assert {u for u, _ in asked} == {newcomer.uid}

    assert "Сохранить" in await newcomer.taps("🍽 Записать еду", choice)
    assert [e["event"] for e in newcomer.rows("funnel_events")][-4:] == [
        "next_ask_chosen",
        "next_question_chosen",
        "next_question_chosen",
        "next_food_chosen",
    ]
