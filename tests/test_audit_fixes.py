"""Ошибки, найденные общей проверкой 28.12.2026: чтобы не вернулись."""

import io
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.food.alcohol import is_alcohol
from core.food.fiber_table import meal_fiber
from core.health.medas import classify_food
from core.health.supplements import _dose_grams


@pytest.mark.parametrize("name", ["Вино красное", "Ром", "Пиво 0.5 л", "Коньяк", "Саке"])
def test_alcohol(name):
    assert is_alcohol(name)


@pytest.mark.parametrize(
    "name", ["Винегрет", "Виноград", "Салат романо", "Хлеб с сыром", "Пиво 0.0%", "Пиво безалкогольное", "Винный уксус"]
)
def test_not_alcohol(name):
    assert not is_alcohol(name)


@pytest.mark.parametrize(
    "name,tag",
    [
        ("Зелёный чай", "coffee_tea"),
        ("Цыплёнок", "poultry"),
        ("Курица гриль", "poultry"),
        ("Макароны с мясом", "refined_grain"),
        ("Рис с соусом", "refined_grain"),
        ("Абрикос", "fruit"),
        ("Курага сушёная", "fruit"),
        ("Конфета", "sweets"),
        ("Печень говяжья", "red_meat"),
        ("Печенье", "sweets"),
        ("Семга", None),
    ],
)
def test_medas_category(name, tag):
    tags = classify_food(name)
    assert "fish" not in tags and "cheese" not in tags
    if tag:
        assert tag in tags


@pytest.mark.parametrize("name", ["Кукуруза варёная", "Икра кабачковая", "Чиабатта"])
def test_medas_false_friends(name):
    assert not {"fish", "sweets", "poultry", "nuts"} & set(classify_food(name))


@pytest.mark.parametrize(
    "dose,grams",
    [("15 г", 15), ("1000 мг", None), ("2 ч.л.", None), ("25 г белка", None), (None, None), ("7,5 г", 7.5)],
)
def test_dose_grams(dose, grams):
    assert _dose_grams(dose) == grams


def test_mirror_scales_with_dose():
    from core.health import supplements

    with patch.object(supplements, "create_nutrition_log") as create:
        supplements.mirror_supplement_to_nutrition(None, 1, date(2026, 12, 1), time(9), "Whey", dosage="60 г")
    item = create.call_args.kwargs["items"][0]
    assert item["weight_g"] == 60 and item["protein"] == 40.8


def test_meal_fiber_from_items_when_not_saved():
    log = SimpleNamespace(items=[{"product": "Гречка варёная", "weight_g": 200}], totals={"calories": 200})
    assert meal_fiber(log) > 2


def test_greek_yogurt_is_not_buckwheat():
    log = SimpleNamespace(items=[{"product": "Греческий йогурт", "weight_g": 200}], totals={})
    assert meal_fiber(log) == 0


def test_webp_becomes_jpeg():
    from PIL import Image

    from core.vision.image_convert import needs_jpeg, to_jpeg

    for ext, fmt in ((".webp", "WEBP"), (".heic", "HEIF")):
        from pillow_heif import register_heif_opener

        register_heif_opener()
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), "red").save(buf, fmt)
        assert needs_jpeg(ext) and to_jpeg(buf.getvalue())[:2] == b"\xff\xd8"
    assert not needs_jpeg(".png")


@pytest.mark.asyncio
async def test_scan_reads_every_page():
    from core.health import doc_extractor

    pages = [
        {"date": "2026-05-01", "values": {"HbA1c": 5.2}, "units": {}},
        {"date": None, "values": {"LDL": 2.9}, "units": {}},
    ]
    with patch.object(doc_extractor, "extract_medical_data", AsyncMock(side_effect=pages)):
        merged = await doc_extractor.extract_medical_data_from_images([b"1", b"2"], "image/png")
    assert merged["date"] == "2026-05-01"
    assert merged["values"] == {"HbA1c": 5.2, "LDL": 2.9}


@pytest.mark.asyncio
async def test_setup_asks_only_missing_steps():
    from handlers import onboarding as ob

    user = MagicMock(telegram_id=1, onboarding_step="weight")
    user.onboarding_data = {"goal": "Похудеть", ob.SETUP_QUEUE_KEY: ["weight", "smoking"]}
    with patch.object(ob, "send_message", AsyncMock()) as send, patch.object(ob, "_ask", AsyncMock()) as ask:
        await ob._run_step(user, "74", 1, MagicMock())
        ask.assert_awaited_once_with(1, "smoking")
        await ob._run_step(user, "никогда", 1, MagicMock())
    assert user.onboarding_step == "done"
    assert ob.SETUP_QUEUE_KEY not in user.onboarding_data
    assert "Готово" in send.call_args.args[1]


def _message(text):
    return SimpleNamespace(text=text, answer=AsyncMock(), from_user=SimpleNamespace(id=1))


@pytest.mark.asyncio
async def test_status_passes_user_id():
    from handlers import commands

    with patch.object(commands, "cmd_day", AsyncMock()) as day:
        message = _message("/status")
        await commands.cmd_status_alias(message, 7)
    day.assert_awaited_once_with(message, 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["cmd_activity", "cmd_burn"])
async def test_activity_hint_has_no_broken_html(command):
    from handlers import commands

    message = _message("/x")
    await getattr(commands, command)(message, 1)
    assert "<" not in message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_setup_calories_understands_plural():
    from handlers import commands

    message = _message("/setup_calories базовый 1400, активные 250, вес 60")
    user = SimpleNamespace(bmr=1400, avg_active_calories=250)
    with (
        patch("database.SessionLocal", MagicMock()),
        patch("database.crud.update_user_calorie_settings", return_value=user) as save,
    ):
        await commands.cmd_setup(message, 1)
    assert save.call_args.kwargs == {"bmr": 1400.0, "avg_active_calories": 250.0, "target_weight_kg": 60.0}
    assert "1650" in message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_voice_silence_gets_answer():
    from handlers import voice

    message = SimpleNamespace(
        voice=SimpleNamespace(file_id="f", file_unique_id="u"),
        reply=AsyncMock(),
        from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(id=1),
    )
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="x.ogg")
    with patch.object(voice, "voice_service", SimpleNamespace(transcribe=AsyncMock(return_value=" "))):
        await voice.handle_voice_message(message, bot, 1)
    assert "Не расслышал" in message.reply.call_args.args[0]


@pytest.mark.asyncio
async def test_evening_supplement_mark_stays_in_the_evening(test_db, monkeypatch):
    """Магний утром и вечером: отмеченная вечерняя строка не перескакивает на утреннюю."""
    from datetime import datetime

    from database.models import User, UserSettings
    from sqlalchemy.orm import sessionmaker
    from webhook import supplements_api as api

    planned = [{"name": "Магний", "slot": "morning_with"}, {"name": "Магний", "slot": "evening"}]
    test_db.add_all([User(telegram_id=77, first_name="Т"), UserSettings(user_id=77, supplements=planned)])
    test_db.commit()
    monkeypatch.setattr(api, "SessionLocal", sessionmaker(bind=test_db.get_bind()))
    monkeypatch.setattr(api, "now_in_user_tz", lambda uid: datetime(2026, 12, 28, 10, 0))
    me, day = {"id": 77}, "2026-12-28"

    async def rows():
        data = await api.get_supplements_day(day, me)
        return {s["slot"]: s["items"][0]["log_id"] for s in data["slots"] if s["items"]}

    await api.take_supplement(api.SupplementTakePayload(date=day, name="Магний", slot="evening"), me)
    first = await rows()
    assert first["evening"] and not first["morning_with"]
    await api.take_supplement(api.SupplementTakePayload(date=day, name="Магний", slot="morning_with"), me)
    both = await rows()
    assert all(both.values())
    payload = api.SupplementTakePayload(date=day, name="Магний", log_id=both["morning_with"])
    await api.untake_supplement(payload, me)
    assert await rows() == first
