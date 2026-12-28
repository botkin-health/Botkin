"""Фото + подпись «съел примерно 35%» → доля доходит до деления (30.10.2026).

Путь фото с подписью: роутер → menu_data_from_router_data → menu_data в state
(Pydantic MenuData) → build_router_result_from_menu_data → process_llm_food_data.
Раньше eaten_fraction терялся на каждом из первых трёх шагов, и в превью шёл итог
всего стола: 1887 ккал вместо ~660. Тест идёт через state, как бот: первый фикс
(30.10) обходил state и пропустил, что MenuData выкидывает незнакомые поля.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telegram-bot"))

import pytest

from core.food.nutrition import process_llm_food_data
from handlers.photo import build_router_result_from_menu_data, menu_data_from_router_data
from services.state_helpers import create_photo_state

CAPTION = "ужин. из этой кучи японских суши и сашими съел примерно 35%"

# Компоненты ровно из лога прода (сумма 1887 ккал)
_ITEMS = [
    ("Роллы ассорти", 480, 840, 30, 24, 123),
    ("Сашими из тунца", 120, 144, 31, 1, 0),
    ("Нигири с лососем", 105, 170, 10, 4, 24),
    ("Нигири с тунцом", 70, 100, 10, 1, 14),
    ("Гункан с авокадо", 120, 230, 5, 10, 30),
    ("Поке с тунцом и авокадо", 250, 370, 24, 20, 22),
    ("Огурец", 50, 8, 0, 0, 2),
    ("Имбирь маринованный и соус", 40, 25, 1, 0, 5),
]


def _router_data(fraction=0.35, with_total=False):
    items = [
        {"name": n, "weight": w, "calories": c, "protein": p, "fats": f, "carbs": u} for n, w, c, p, f, u in _ITEMS
    ]
    data = {"dish_name": "Суши, роллы, сашими и поке (съедена примерно треть: 35%)", "items": items}
    if with_total:
        data["total_nutrition"] = {"calories": 1887, "protein": 111, "fats": 60, "carbs": 220}
    if fraction is not None:
        data["eaten_fraction"] = fraction
    return data


def _totals(router_data):
    menu_data = menu_data_from_router_data(router_data)
    state = create_photo_state(user_id="1", photo_paths=[], photo_file_ids=[], caption=CAPTION, menu_data=menu_data)
    menu_data = state.data["menu_data"]
    result = build_router_result_from_menu_data(menu_data, caption=CAPTION)
    _, totals = process_llm_food_data(result, CAPTION)
    return totals


def test_fraction_scales_photo_with_caption():
    assert abs(_totals(_router_data()).get("calories") - 1887 * 0.35) <= 1


def test_fraction_scales_when_router_gives_total():
    # Итог роутера якорит items (totals_anchor=card), доля применяется поверх.
    assert abs(_totals(_router_data(with_total=True)).get("calories") - 1887 * 0.35) <= 1


def test_no_fraction_keeps_full_total():
    assert abs(_totals(_router_data(fraction=None)).get("calories") - 1887) <= 1


def test_empty_router_data_gives_none():
    assert menu_data_from_router_data({"dish_name": "X"}) is None


# ── Доля в подписи: ровно один раз через весь обработчик фото ────────────────


async def _photo_card_calories(tmp_path, caption, router_data):
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.photo import process_photos_list
    from services.state import state_manager

    uid = 100411
    state_manager.clear_state(str(uid))
    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0")
    card = AsyncMock()
    card.message_id = 1
    msg = AsyncMock()
    msg.from_user = MagicMock(id=uid)
    msg.caption, msg.text, msg.media_group_id = caption, None, None
    msg.photo = [MagicMock(file_id="f")]
    msg.answer = AsyncMock(return_value=card)
    with (
        patch("core.vision.ocr_weight.parse_weight_screenshot", return_value=None),
        patch("core.llm.router.analyze_message", return_value={"type": "food", "data": router_data}),
        patch("handlers.photo.parse_menu_photo", return_value=None),
        patch("handlers.photo.record_food_card_shown", AsyncMock()),
    ):
        await process_photos_list(msg, [photo])
    data = state_manager.get_state(str(uid)).data
    state_manager.clear_state(str(uid))
    return data["meal_totals"]["calories"], card.edit_text.call_args.args[0]


def _dish(fraction, kcal=800):
    item = {"name": "Лазанья", "weight": 400, "calories": kcal, "protein": 40, "fats": 40, "carbs": 70}
    if not kcal:
        item = {"name": "Лазанья", "weight": 400}  # модель не дала КБЖУ
    data = {"dish_name": "Лазанья", "items": [item]}
    if fraction is not None:
        data["eaten_fraction"] = fraction
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("fraction", [0.5, None, 1])
async def test_half_in_caption_applied_exactly_once(tmp_path, fraction):
    calories, card_text = await _photo_card_calories(tmp_path, "съел половину", _dish(fraction))
    assert calories == pytest.approx(400, abs=1)
    assert "× 0.5" in card_text


@pytest.mark.asyncio
async def test_half_applied_once_when_zero_kcal_recalculated(tmp_path):
    """Модель вернула 0 ккал → КБЖУ пересчитываются до разбора подписи; доля там терялась."""
    full, _ = await _photo_card_calories(tmp_path, "лазанья", _dish(None, kcal=0))
    half, _ = await _photo_card_calories(tmp_path, "съел половину", _dish(0.5, kcal=0))
    assert full > 0
    assert half == pytest.approx(full / 2, abs=1)
