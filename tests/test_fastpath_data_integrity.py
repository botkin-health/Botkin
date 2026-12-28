"""Тихая порча данных в быстрых путях (аудит обвязки, ноябрь 2026, задача 1).

- «вчера 150/95 пульс 70» записывался на сегодня: regex-путь АД игнорировал дату.
- «вчера вес 82.5» — то же в ветке weight.
- голосовое «вес 82,5» (handle_description) отвечало «✅ Записано», ничего не сохраняя.
- «забыл выпить омегу» записывался как приём подстрочной проверкой без LLM.
- при падении роутера добавки угадывались по подстроке.

LLM не зовём: analyze_message и ask_agent замоканы.
"""

import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOT_ROOT = PROJECT_ROOT / "telegram-bot"
for p in [str(PROJECT_ROOT), str(BOT_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)

LLM_ANALYZE = "core.llm.router.analyze_message"
ASK_AGENT = "core.agent_chat.ask_agent"
SAVE_BP = "helpers.db_save.save_bp_to_db"
SAVE_WEIGHT = "helpers.db_save.save_weight_to_db"
SAVE_SUPPS = "core.health.supplements.save_supplements"


def _msg(user_id: int, text: str):
    msg = MagicMock()
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.text = text
    msg.photo = None
    msg.answer = AsyncMock(return_value=MagicMock())
    msg.bot = AsyncMock()
    return msg


def _yesterday(user_id: int) -> str:
    from core.infra.tz import now_in_user_tz

    return (now_in_user_tz(user_id) - timedelta(days=1)).strftime("%Y-%m-%d")


async def _run_text(user_id: int, text: str, router_result, **mocks):
    from handlers.text import handle_text_message
    from services.state import state_manager

    state_manager.clear_state(str(user_id))
    patches = [
        patch(LLM_ANALYZE, return_value=router_result),
        patch(ASK_AGENT, mocks.pop("ask_agent", MagicMock(return_value="ок"))),
        patch("logging.FileHandler", return_value=logging.NullHandler()),
    ] + [patch(target, mock) for target, mock in mocks.items()]
    for p_ in patches:
        p_.start()
    try:
        await handle_text_message(_msg(user_id, text), user_id, MagicMock())
    finally:
        for p_ in patches:
            p_.stop()


@pytest.mark.asyncio
async def test_bp_regex_yesterday_saved_on_yesterday():
    uid = 100201
    save_bp = MagicMock(return_value=True)
    await _run_text(uid, "вчера 150/95 пульс 70", None, **{SAVE_BP: save_bp})
    assert save_bp.call_count == 1
    kw = save_bp.call_args.kwargs
    assert (kw["systolic"], kw["diastolic"], kw["pulse"]) == (150, 95, 70)
    assert kw["measured_at"].strftime("%Y-%m-%d") == _yesterday(uid)


@pytest.mark.asyncio
async def test_bp_regex_today_keeps_now():
    uid = 100202
    save_bp = MagicMock(return_value=True)
    await _run_text(uid, "130/85 пульс 62", None, **{SAVE_BP: save_bp})
    assert save_bp.call_args.kwargs["measured_at"] is None  # save_bp_to_db сам возьмёт «сейчас»


@pytest.mark.asyncio
async def test_weight_text_yesterday_saved_on_yesterday():
    uid = 100203
    save_w = MagicMock(return_value="ok")
    await _run_text(uid, "вчера вес 82.5", {"type": "weight", "data": {"weight": 82.5}}, **{SAVE_WEIGHT: save_w})
    data = save_w.call_args.args[0]
    assert data["weight"] == 82.5
    assert data["date"].startswith(_yesterday(uid))
    assert "+" in data["date"][10:] or data["date"].endswith("Z"), "время без пояса уедет в UTC"


@pytest.mark.asyncio
async def test_forgot_supplement_not_logged_as_intake():
    uid = 100204
    save_s = MagicMock(return_value=True)
    agent = MagicMock(return_value="Ничего страшного, выпей сегодня.")
    router = {"type": "vitamins", "data": {"items": ["Омега 3"], "action": "metadata"}}
    await _run_text(uid, "забыл выпить омегу", router, ask_agent=agent, **{SAVE_SUPPS: save_s})
    save_s.assert_not_called()
    assert agent.called


@pytest.mark.asyncio
async def test_router_failure_goes_to_agent_not_substring_guess():
    uid = 100205
    save_s = MagicMock(return_value=True)
    agent = MagicMock(return_value="Понял.")
    await _run_text(uid, "кончился магний", None, ask_agent=agent, **{SAVE_SUPPS: save_s})
    save_s.assert_not_called()
    assert agent.called


@pytest.mark.asyncio
async def test_voice_weight_in_description_is_saved():
    """Голос идёт в handle_description: ветка weight раньше только отвечала."""
    from handlers.photo import handle_description
    from services.state import state_manager
    from services.state_helpers import create_photo_state

    uid = 100206
    state_manager.clear_state(str(uid))
    state_manager.set_state(
        str(uid), create_photo_state(user_id=str(uid), photo_paths=[], photo_file_ids=[], caption="вчера вес 82,5")
    )
    processing = MagicMock()
    processing.edit_text = AsyncMock()
    save_w = MagicMock(return_value="ok")
    with (
        patch(LLM_ANALYZE, return_value={"type": "weight", "data": {"weight": 82.5}}),
        patch(SAVE_WEIGHT, save_w),
    ):
        await handle_description(_msg(uid, "вчера вес 82,5"), description=None, processing_message=processing)
    assert save_w.call_count == 1
    assert save_w.call_args.args[0]["date"].startswith(_yesterday(uid))
    assert "Записано" in processing.edit_text.call_args.args[0]


@pytest.mark.parametrize(
    "text,expected_date,expected_text",
    [
        ("Сегодня чувствую себя плохо после вчерашнего", None, "Сегодня чувствую себя плохо после вчерашнего"),
    ],
)
def test_today_with_yesterday_adjective_stays_today(text, expected_date, expected_text):
    from handlers.text import extract_date_from_text

    assert extract_date_from_text(text) == (expected_date, expected_text)


def test_near_future_date_stays_this_year():
    from zoneinfo import ZoneInfo

    from handlers.text import extract_date_from_text

    tz = ZoneInfo("Europe/Moscow")
    target = datetime.now(tz) + timedelta(days=5)
    months = [
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    ]
    date_str, _ = extract_date_from_text(f"У меня {target.day} {months[target.month - 1]} приём у врача", user_tz=tz)
    assert date_str == target.strftime("%Y-%m-%d")


@pytest.mark.parametrize(
    "now, text, expected",
    [
        ((2026, 12, 28), "2 января приём у врача", "2027-01-02"),
        ((2026, 12, 28), "02.01 приём у врача", "2027-01-02"),
        ((2027, 1, 2), "31 декабря ужин", "2026-12-31"),
        ((2026, 12, 28), "15 марта анализ", "2026-03-15"),
    ],
)
def test_year_is_resolved_across_new_year(monkeypatch, now, text, expected):
    """На стыке годов дата без года не должна уезжать на год."""
    from zoneinfo import ZoneInfo

    import handlers.text as text_module

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(*now, 12, 0, tzinfo=tz)

    monkeypatch.setattr(text_module, "datetime", FrozenDatetime)
    date_str, _ = text_module.extract_date_from_text(text, user_tz=ZoneInfo("Europe/Moscow"))
    assert date_str == expected


# ── Дата замера АД: в диалоге с агентом и вне его одинаково ──────────────────

DIALOG = "core.agent_chat.dialog_active"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_dialog", [False, True])
async def test_bp_yesterday_same_in_and_out_of_dialog(in_dialog):
    uid = 100207
    save_bp = MagicMock(return_value=True)
    await _run_text(uid, "вчера в 08:00 150/95", None, **{SAVE_BP: save_bp, DIALOG: MagicMock(return_value=in_dialog)})
    assert save_bp.call_args.kwargs["measured_at"].strftime("%Y-%m-%d %H:%M") == f"{_yesterday(uid)} 08:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_dialog", [False, True])
@pytest.mark.parametrize("prefix", ["12.11", "12/11"])
async def test_bp_numeric_date_same_in_and_out_of_dialog(in_dialog, prefix):
    """Дата не должна читаться ни как время 12:11, ни как давление 12/11."""
    save_bp = MagicMock(return_value=True)
    await _run_text(100208, f"{prefix} 150/95", None, **{SAVE_BP: save_bp, DIALOG: MagicMock(return_value=in_dialog)})
    kw = save_bp.call_args.kwargs
    assert (kw["systolic"], kw["diastolic"]) == (150, 95)
    assert kw["measured_at"].strftime("%m-%d") == "11-12"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_dialog", [False, True])
async def test_bp_via_router_keeps_date_in_dialog(in_dialog):
    """Regex АД не сработал («150 на 95») → роутер; дата из текста та же."""
    uid = 100209
    save_bp = MagicMock(return_value=True)
    router = {"type": "bp", "data": {"systolic": 150, "diastolic": 95, "pulse": None}}
    await _run_text(
        uid,
        "запиши вчера давление 150 на 95",
        router,
        **{SAVE_BP: save_bp, DIALOG: MagicMock(return_value=in_dialog)},
    )
    assert save_bp.call_args.kwargs["measured_at"].strftime("%Y-%m-%d") == _yesterday(uid)


@pytest.mark.asyncio
async def test_fraction_portion_reaches_food_parser():
    from handlers.text import handle_text_message
    from services.state import state_manager

    uid = 100210
    state_manager.clear_state(str(uid))
    item = {"name": "Банан", "weight": 60, "calories": 53, "protein": 1, "fats": 0, "carbs": 13}
    analyze = MagicMock(return_value={"type": "food", "data": {"dish_name": "Банан", "items": [item]}})
    msg = _msg(uid, "1/2 банана")
    msg.answer.return_value.message_id = 1
    with (
        patch(LLM_ANALYZE, analyze),
        patch(DIALOG, return_value=False),
        patch("logging.FileHandler", return_value=logging.NullHandler()),
    ):
        await handle_text_message(msg, uid, MagicMock())
    assert analyze.call_args.kwargs["text"] == "1/2 банана"
    assert "date" not in state_manager.get_state(str(uid)).data
    state_manager.clear_state(str(uid))


# ── Фото тонометра с датой в подписи ─────────────────────────────────────────


async def _tonometer_photo(tmp_path, uid, caption, time_str, via_description):
    from handlers.photo import handle_description, process_photos_list
    from services.state import state_manager
    from services.state_helpers import create_photo_state

    state_manager.clear_state(str(uid))
    photo = tmp_path / "t.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0")
    card = AsyncMock()
    card.message_id = 1
    msg = _msg(uid, None)
    msg.caption, msg.media_group_id, msg.photo = caption, None, [MagicMock(file_id="f")]
    msg.answer = AsyncMock(return_value=card)
    bp = {"systolic": 150, "diastolic": 95, "pulse": 70, "measured_at_time": time_str}
    save_bp = MagicMock(return_value=True)
    with (
        patch("core.vision.ocr_weight.parse_weight_screenshot", return_value=None),
        patch(LLM_ANALYZE, return_value={"type": "bp", "data": bp}),
        patch(SAVE_BP, save_bp),
    ):
        if via_description:
            state_manager.set_state(
                str(uid), create_photo_state(user_id=str(uid), photo_paths=[photo], photo_file_ids=["f"])
            )
            await handle_description(msg, caption, processing_message=card)
        else:
            await process_photos_list(msg, [photo])
    state_manager.clear_state(str(uid))
    return save_bp.call_args.kwargs["measured_at"], card.edit_text.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("via_description", [False, True])
async def test_tonometer_photo_uses_date_from_caption(tmp_path, via_description):
    uid = 100212
    at, reply = await _tonometer_photo(tmp_path, uid, "вчера в 08:00", "08:00", via_description)
    assert at.strftime("%Y-%m-%d %H:%M") == f"{_yesterday(uid)} 08:00"
    assert f"за {at.strftime('%d.%m')}" in reply

    at, _ = await _tonometer_photo(tmp_path, uid, "вчера давление", None, via_description)
    assert at.strftime("%Y-%m-%d") == _yesterday(uid)

    at, _ = await _tonometer_photo(tmp_path, uid, "12.11 давление", None, via_description)
    assert at.strftime("%m-%d") == "11-12"


@pytest.mark.asyncio
@pytest.mark.parametrize("via_description", [False, True])
async def test_tonometer_photo_without_date_stays_today(tmp_path, via_description):
    from core.infra.tz import now_in_user_tz

    uid = 100213
    at, _ = await _tonometer_photo(tmp_path, uid, "давление", None, via_description)
    assert at is None  # save_bp_to_db сам возьмёт «сейчас»
    at, _ = await _tonometer_photo(tmp_path, uid, "давление", "00:01", via_description)
    assert at.strftime("%Y-%m-%d %H:%M") == now_in_user_tz(uid).strftime("%Y-%m-%d 00:01")
