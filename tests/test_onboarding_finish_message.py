"""#436: финальное сообщение онбординга должно явно объяснять двухшаговый
флоу логирования еды — иначе пользователь думает, что отправка фото/текста
уже сохранила запись, и молча теряет данные (прецедент: 30 фото еды за
3 недели, 0 сохранений в nutrition_log — ни разу не нажата кнопка
«Сохранить» ни «Отмена»).
"""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOT_ROOT = PROJECT_ROOT / "telegram-bot"
for p in [str(PROJECT_ROOT), str(BOT_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)


def test_food_button_explains_confirm_step():
    """Кнопка «Записать еду» после анкеты: что прислать, какая придёт карточка и что её надо сохранить."""
    from handlers.onboarding import FOOD_TEXT

    assert "Сохранить" in FOOD_TEXT and "карточка" in FOOD_TEXT
    assert "сфоткай" in FOOD_TEXT.lower()


@pytest.mark.asyncio
@patch("handlers.onboarding.send_message", new_callable=AsyncMock)
async def test_finish_onboarding_does_not_require_doc_command(mock_send):
    """#439/#441/#449: анализы распознаются автоматически без /doc. С 12.2026
    сообщение после анкеты просит только еду, про анализы — после первой записи.

    финальное сообщение не должно учить новичка команде, которая больше не
    нужна (прецедент этой сессии: подруге Ники объясняли устаревшую /doc,
    хотя бот уже сам предлагает сохранить присланный файл)."""
    from handlers.onboarding import _finish_onboarding

    db = MagicMock()
    user = MagicMock(
        telegram_id=999890,
        onboarding_data={"persona": None},
        sex="female",
        height_cm=170,
        health_token=None,
        share_token=None,
    )

    await _finish_onboarding(user, db, chat_id=999890)

    sent_text = " ".join(c.args[1] for c in mock_send.await_args_list)
    assert "/doc" not in sent_text
    assert "анализ" not in sent_text.lower()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
