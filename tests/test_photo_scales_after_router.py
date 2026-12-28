"""Чтение весов идёт после роутера и только когда нужно.

Раньше каждое фото еды сначала уходило в отдельный запрос «это весы?» — около 2 с
ожидания без единой находки за 706 фото. Теперь OCR весов запускается, если роутер
сам сказал «вес» или не ответил вовсе; вес всегда ждёт подтверждения человека.
"""

import sys
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for p in [str(PROJECT_ROOT), str(PROJECT_ROOT / "telegram-bot")]:
    if p not in sys.path:
        sys.path.insert(0, p)

UID = 100421
FOOD = {
    "type": "food",
    "data": {
        "dish_name": "Плов",
        "items": [{"name": "Плов", "weight": 300, "calories": 600, "protein": 20, "fats": 25, "carbs": 70}],
    },
}


def _weight(**data):
    return {"type": "weight", "data": data}


@pytest.fixture(autouse=True)
def _clean_state():
    from services.state import state_manager

    state_manager.clear_state(str(UID))
    yield
    state_manager.clear_state(str(UID))


async def _send(tmp_path, router, ocr, count=1, caption=None):
    """router — ответы роутера по порядку, ocr — ответы чтения весов по порядку фото."""
    from handlers.photo import process_photos_list
    from services.state import state_manager

    photos = [tmp_path / f"{i}.jpg" for i in range(count)]
    for photo in photos:
        photo.write_bytes(b"\xff\xd8\xff\xe0")
    card = AsyncMock(message_id=1)
    msg = AsyncMock(caption=caption, text=None, media_group_id=None, photo=[MagicMock(file_id="f")])
    msg.from_user = MagicMock(id=UID)
    msg.answer = AsyncMock(return_value=card)
    analyze, read, save = MagicMock(side_effect=router), MagicMock(side_effect=ocr), MagicMock(return_value="ok")
    with (
        patch("core.llm.router.analyze_message", analyze),
        patch("core.vision.ocr_weight.parse_weight_screenshot", read),
        patch("helpers.db_save.save_weight_to_db", save),
        patch("handlers.photo.parse_menu_photo", return_value=None),
        patch("handlers.photo.record_food_card_shown", AsyncMock()),
    ):
        await process_photos_list(msg, photos)
    save.assert_not_called()  # без нажатия кнопки вес не пишется никогда
    state = state_manager.get_state(str(UID))
    texts = [c.args[0] for c in (*card.edit_text.call_args_list, *msg.answer.call_args_list)]
    return analyze, read, (state.data if state else {}), "\n".join(texts)


@pytest.mark.asyncio
async def test_food_photo_skips_scale_reading(tmp_path):
    analyze, read, data, _ = await _send(tmp_path, [FOOD], [])
    read.assert_not_called()
    assert analyze.call_count == 1
    assert data["dish_name"] == "Плов"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["medical", "other", "vitamins", "bp"])
async def test_non_scale_photo_skips_scale_reading(tmp_path, kind):
    payload = {"items": ["Магний"], "systolic": 300, "diastolic": 20, "reply": "", "subtype": "lab_report"}
    _, read, _, _ = await _send(tmp_path, lambda **k: {"type": kind, "data": payload}, [])
    read.assert_not_called()


@pytest.mark.asyncio
async def test_scale_screenshot_keeps_details_from_reading(tmp_path):
    ocr = {"weight": 82.5, "body_fat": 21.0, "bone_mass": 3.2, "date": "2026-12-20 08:15"}
    _, _, data, text = await _send(tmp_path, [_weight(weight=82.0)], [ocr])
    (saved,) = data["weight_cards"]["1"]
    assert (saved["weight"], saved["body_fat"], saved["bone_mass"]) == (82.5, 21.0, 3.2)
    assert saved["date"] == "2026-12-20T08:15:00"
    assert "82.5" in text and "20.12" in text
    assert "сохранены" not in text  # ещё не сохранено — не утверждаем обратного


@pytest.mark.asyncio
async def test_router_weight_is_used_when_reading_fails(tmp_path):
    router = [_weight(weight=82.0, water_percent=55, body_fat=None, date="2026-12-20")]
    _, _, data, _ = await _send(tmp_path, router, [RuntimeError("OCR down")])
    (saved,) = data["weight_cards"]["1"]
    assert saved["weight"] == 82.0
    assert saved["water"] == 55  # в БД поле называется water


@pytest.mark.asyncio
@pytest.mark.parametrize("ocr_date", [None, "None"])
async def test_missing_date_is_taken_from_caption(tmp_path, ocr_date):
    from datetime import timedelta

    from core.infra.tz import now_in_user_tz

    _, _, data, _ = await _send(
        tmp_path, [_weight(weight=82.0)], [{"weight": 82.0, "date": ocr_date}], caption="вчера взвесился"
    )
    (saved,) = data["weight_cards"]["1"]
    assert saved["date"][:10] == str((now_in_user_tz(UID) - timedelta(days=1)).date())


@pytest.mark.asyncio
async def test_implausible_router_weight_gets_no_card(tmp_path):
    """Кухонные весы «0.35 kg» — не вес человека."""
    _, _, data, _ = await _send(tmp_path, lambda **k: _weight(weight=0.35), lambda *a, **k: None)
    assert "weight_cards" not in data


@pytest.mark.asyncio
async def test_album_of_scale_screenshots_keeps_every_weight(tmp_path):
    ocr = [{"weight": 82.0, "date": "2026-12-19"}, {"weight": 81.5, "date": "2026-12-20"}]
    analyze, _, data, _ = await _send(tmp_path, [_weight(weight=82.0)], ocr, count=2)
    assert [w["weight"] for w in data["weight_cards"]["1"]] == [82.0, 81.5]
    assert analyze.call_count == 1


@pytest.mark.asyncio
async def test_album_with_scales_and_food_shows_both(tmp_path):
    ocr = [{"weight": 82.0, "date": "2026-12-19"}, None]
    analyze, _, data, text = await _send(tmp_path, [_weight(weight=82.0), FOOD], ocr, count=2)
    assert "82.0 кг" in text
    assert [p.name for p in analyze.call_args_list[1].kwargs["image_paths"]] == ["1.jpg"]
    assert data["dish_name"] == "Плов"


@pytest.mark.asyncio
@pytest.mark.parametrize("router", [[None], [RuntimeError("LLM down")]])
async def test_scales_are_still_read_when_router_is_down(tmp_path, router):
    _, _, data, _ = await _send(tmp_path, router, [{"weight": 82.0, "date": "2026-12-20"}])
    assert data["weight_cards"]["1"][0]["weight"] == 82.0


def test_scale_prompt_does_not_hardcode_year():
    from core.vision import ocr_weight

    with patch.object(ocr_weight, "date", MagicMock(today=lambda: date(2027, 1, 3))):
        prompt = ocr_weight._get_prompt()
    assert "2027-01-03" in prompt and "assume year 2026" not in prompt
