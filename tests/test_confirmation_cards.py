"""Кнопка карточки работает только со своей карточкой.

Состояние одно на пользователя, поэтому кнопка под первой карточкой сохраняла
содержимое второй (два фото добавок/весов/еды подряд). Плюс повторное нажатие
одной кнопки не должно дублировать запись, а отдельная еда в том же приёме —
теряться.
"""

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOT_ROOT = PROJECT_ROOT / "telegram-bot"
for p in [str(PROJECT_ROOT), str(BOT_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)

from database.models import NutritionLog

OCR_WEIGHT = "core.vision.ocr_weight.parse_weight_screenshot"
LLM_ANALYZE = "core.llm.router.analyze_message"
MENU_PARSER = "handlers.photo.parse_menu_photo"
SAVE_SUPPS = "core.health.supplements.save_supplements"
SAVE_WEIGHT = "helpers.db_save.save_weight_to_db"
SAVE_MEAL = "helpers.db_save.save_meal_to_db"

UID = 100401


@pytest.fixture(autouse=True)
def _clean_state():
    from services.state import state_manager

    state_manager.clear_state(str(UID))
    yield
    state_manager.clear_state(str(UID))


def _message(card_id: int):
    card = AsyncMock()
    card.message_id = card_id
    msg = AsyncMock()
    msg.from_user = MagicMock(id=UID)
    msg.caption = None
    msg.text = None
    msg.photo = [MagicMock(file_id="f")]
    msg.media_group_id = None
    msg.answer = AsyncMock(return_value=card)
    return msg


def _callback(card_id: int):
    cb = AsyncMock()
    cb.from_user = MagicMock(id=UID)
    cb.message = AsyncMock()
    cb.message.message_id = card_id
    cb.message.text = "карточка. Записать как приём сейчас? Сохранить запись в журнал?"
    return cb


async def _send_photo(tmp_path, card_id: int, router_result=None, weight=None):
    from handlers.photo import process_photos_list

    photo = tmp_path / f"{card_id}.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0")
    with (
        patch(OCR_WEIGHT, return_value=weight),
        patch(LLM_ANALYZE, return_value=router_result),
        patch(MENU_PARSER, return_value=None),
        patch("handlers.photo.record_food_card_shown", AsyncMock()),
    ):
        await process_photos_list(_message(card_id), [photo])


def _supplement(name):
    return {"type": "vitamins", "data": {"items": [{"name": name, "dosage": None}]}}


def _food(name, kcal):
    item = {"name": name, "weight": 200, "calories": kcal, "protein": 10, "fats": 5, "carbs": 20}
    return {"type": "food", "data": {"dish_name": name, "items": [item]}}


async def _tap_supplement(card_id, action="save"):
    from handlers.callbacks import SupplementConfirmationCallback
    from handlers.photo import handle_supplement_confirmation

    cb = _callback(card_id)
    with patch(SAVE_SUPPS, return_value=True) as save:
        await handle_supplement_confirmation(cb, SupplementConfirmationCallback(action=action))
    return cb, save


@pytest.mark.asyncio
async def test_each_supplement_card_saves_its_own_items(tmp_path):
    await _send_photo(tmp_path, 1, _supplement("Магний"))
    await _send_photo(tmp_path, 2, _supplement("Витамин D3"))

    _, save = await _tap_supplement(1)
    assert [i["name"] for i in save.call_args.args[0]] == ["Магний"]
    _, save = await _tap_supplement(2)
    assert [i["name"] for i in save.call_args.args[0]] == ["Витамин D3"]


@pytest.mark.asyncio
async def test_supplement_card_second_tap_and_cancel_do_not_touch_other_card(tmp_path):
    await _send_photo(tmp_path, 1, _supplement("Магний"))
    await _send_photo(tmp_path, 2, _supplement("Витамин D3"))

    _, save = await _tap_supplement(1, action="cancel")
    save.assert_not_called()
    _, save = await _tap_supplement(1)  # карточка уже закрыта
    save.assert_not_called()
    _, save = await _tap_supplement(2)
    assert [i["name"] for i in save.call_args.args[0]] == ["Витамин D3"]


@pytest.mark.asyncio
async def test_leftover_card_does_not_keep_photo_state(tmp_path):
    """Незакрытая карточка не должна удерживать answered/caption прошлого альбома."""
    from services.state import state_manager

    await _send_photo(tmp_path, 1, _supplement("Магний"))
    state_manager.get_state(str(UID)).data.update(answered=True, caption="старая подпись")
    await _send_photo(tmp_path, 2, _supplement("Витамин D3"))
    await _tap_supplement(2)

    data = state_manager.get_state(str(UID)).data
    assert "answered" not in data and "caption" not in data


@pytest.mark.asyncio
async def test_each_weight_card_saves_its_own_weight(tmp_path):
    from handlers.callbacks import WeightConfirmationCallback
    from handlers.photo import handle_weight_confirmation

    await _send_photo(tmp_path, 1, weight={"weight": 70.0})
    await _send_photo(tmp_path, 2, weight={"weight": 71.0})

    with patch(SAVE_WEIGHT, return_value="ok") as save:
        await handle_weight_confirmation(_callback(1), WeightConfirmationCallback(action="save"))
    assert [c.args[0]["weight"] for c in save.call_args_list] == [70.0]


async def _tap_meal(card_id, action="save", meal_type="menu", save=None, slot=""):
    from handlers.callbacks import MealConfirmationCallback
    from handlers.photo import handle_meal_confirmation

    cb = _callback(card_id)
    save = save or MagicMock(return_value=5)
    with (
        patch(SAVE_MEAL, save),
        patch("core.food.interaction_log.log_food_interaction"),
        patch("core.health.caloric_budget.format_budget_line", return_value=""),
        patch("database.crud.get_user_settings", return_value=None),
        patch("database.SessionLocal", return_value=MagicMock()),
        patch("handlers.photo._maybe_record_first_food", AsyncMock()),
        patch("handlers.photo._log_meal_tracker"),
    ):
        await handle_meal_confirmation(cb, MealConfirmationCallback(action=action, meal_type=meal_type, slot=slot))
    return cb, save


@pytest.mark.asyncio
@pytest.mark.parametrize("action,slot", [("save", ""), ("cancel", ""), ("set_slot", "lunch")])
async def test_stale_meal_card_is_rejected_and_new_one_stays(tmp_path, action, slot):
    from services.state import state_manager

    await _send_photo(tmp_path, 1, _food("Суп", 200))
    await _send_photo(tmp_path, 2, _food("Плов", 600))
    before = dict(state_manager.get_state(str(UID)).data)

    cb, save = await _tap_meal(1, action=action, slot=slot)
    save.assert_not_called()
    assert "устарела" in cb.answer.call_args.args[0]
    cb.message.delete.assert_not_called()  # текст карточки остаётся: видно, что не записано
    assert state_manager.get_state(str(UID)).data == before

    _, save = await _tap_meal(2)
    assert save.call_args.args[0]["dish_name"] == "Плов"


@pytest.mark.asyncio
async def test_double_tap_saves_once_and_keeps_confirmation(tmp_path):
    await _send_photo(tmp_path, 1, _food("Суп", 200))
    save = MagicMock(side_effect=lambda *a, **k: time.sleep(0.1) or 5)

    from handlers.callbacks import MealConfirmationCallback
    from handlers.photo import handle_meal_confirmation

    second = _callback(1)

    async def _second_tap():
        await asyncio.sleep(0.03)
        await handle_meal_confirmation(second, MealConfirmationCallback(action="save", meal_type="menu"))

    await asyncio.gather(_tap_meal(1, save=save), _second_tap())
    assert save.call_count == 1
    second.message.delete.assert_not_called()


@pytest.mark.asyncio
async def test_card_shown_while_saving_is_not_wiped(tmp_path):
    from services.state import state_manager

    await _send_photo(tmp_path, 1, _food("Суп", 200))
    save = MagicMock(side_effect=lambda *a, **k: time.sleep(0.2) or 5)
    task = asyncio.create_task(_tap_meal(1, save=save))
    await asyncio.sleep(0.03)
    await _send_photo(tmp_path, 2, _food("Плов", 600))
    await task
    assert state_manager.get_state(str(UID)).data["dish_name"] == "Плов"


@pytest.fixture
def meals_db():
    """Одна SQLite-БД на все потоки: сохранение идёт через asyncio.to_thread."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from database.models import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    with (
        patch("helpers.db_save.SessionLocal", session),
        patch("core.food.verified_products.match_and_apply_verified_products", return_value=0),
    ):
        yield session()


async def _agent_card(card_id: int, product: str, kcal: int):
    from zoneinfo import ZoneInfo

    from handlers.text import show_agent_meal_preview

    totals = {"calories": kcal, "protein": 5, "fats": 5, "carbs": 5, "fiber": 0}
    preview = {
        "text": product,
        "date": "2026-03-10",
        "slot": "lunch",
        "meal_name": "Обед",
        "items": [{"product": product, "weight_g": 100, **totals}],
        "totals": totals,
    }
    with patch("handlers.text.record_food_card_shown", AsyncMock()):
        await show_agent_meal_preview(_message(card_id), str(UID), preview, ZoneInfo("Europe/Moscow"))


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [("Хлеб", 90), ("Суп", 200)])
async def test_second_card_in_same_slot_is_not_lost(meals_db, second):
    """Суп и забытый хлеб (или ещё одна такая же порция) — обе записи на месте."""
    from helpers.db_save import save_meal_to_db

    await _agent_card(1, "Суп", 200)
    await _tap_meal(1, meal_type="regular", save=MagicMock(side_effect=save_meal_to_db))
    await _agent_card(2, *second)
    await _tap_meal(2, meal_type="regular", save=MagicMock(side_effect=save_meal_to_db))

    rows = meals_db.query(NutritionLog).order_by(NutritionLog.id).all()
    assert [r.items[0]["food"] for r in rows] == ["Суп", second[0]]
    assert sum(r.totals["calories"] for r in rows) == 200 + second[1]


@pytest.mark.asyncio
async def test_retap_after_failure_past_commit_does_not_duplicate(meals_db):
    """Запись прошла, а ответ упал (состояние живо) → повторное нажатие не дублирует."""
    from helpers.db_save import save_meal_to_db

    save = MagicMock(side_effect=save_meal_to_db)
    await _agent_card(1, "Суп", 200)
    with (
        patch("handlers.photo.safe_edit_text", AsyncMock(side_effect=RuntimeError("telegram down"))),
        pytest.raises(RuntimeError),
    ):
        await _tap_meal(1, meal_type="regular", save=save)
    await _tap_meal(1, meal_type="regular", save=save)

    assert save.call_count == 2
    assert meals_db.query(NutritionLog).count() == 1
