import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

import pytest
from unittest.mock import patch, AsyncMock, MagicMock


@pytest.mark.asyncio
@patch("handlers.first_food.asyncio.to_thread", new_callable=AsyncMock)
async def test_db_work_offloaded_to_thread(mock_to_thread):
    """Синхронный DB-путь идёт через asyncio.to_thread — не блокирует event loop
    (прецедент 16.07.2026: под локом Postgres прямой db.commit подвесил бы loop)."""
    mock_to_thread.return_value = (None, None)
    from handlers import first_food

    with patch.object(first_food.onboarding, "send_message", new=AsyncMock()) as send:
        await first_food.record_first_food(9, MagicMock())

    mock_to_thread.assert_awaited_once_with(first_food._record_first_food_sync, 9)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_photo_save_calls_record_first_food(monkeypatch):
    """После сохранения приёма пищи handle_meal_confirmation зовёт record_first_food."""
    import handlers.photo as photo

    called = {}

    async def fake_record(uid, message):
        called["uid"] = uid

    monkeypatch.setattr(photo, "record_first_food", fake_record, raising=False)
    # Прямой вызов helper-обёртки, добавленной в photo.py:
    msg = object()
    await photo._maybe_record_first_food(777, msg)
    assert called["uid"] == 777


@pytest.mark.asyncio
@patch("handlers.first_food.log_event")
@patch("handlers.first_food.SessionLocal")
async def test_food_card_shown_logged(MockSession, mock_le):
    db = MagicMock()
    MockSession.return_value = db
    from handlers.first_food import record_food_card_shown

    await record_food_card_shown(11, "photo")

    assert mock_le.call_args.kwargs == {"user_id": 11, "event": "food_card_shown", "meta": {"via": "photo"}}
    db.commit.assert_called_once()


@pytest.mark.asyncio
@patch("handlers.first_food.SessionLocal")
async def test_food_card_shown_never_raises(MockSession):
    db = MagicMock()
    db.commit.side_effect = RuntimeError("db down")
    MockSession.return_value = db
    from handlers.first_food import record_food_card_shown

    await record_food_card_shown(12, "text")
    db.close.assert_called_once()
