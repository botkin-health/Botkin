"""Физиологический диапазон давления — один на все пути записи.

Значения синтетические. Опечатка («120 на 800») не должна попадать в журнал, а
человек, который ввёл её руками, должен увидеть просьбу перепроверить.
"""

import importlib.util
import logging
import runpy
import sys
from datetime import timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.health.blood_pressure import is_plausible_bp

ROOT = Path(__file__).resolve().parent.parent
UID = 100501


@pytest.mark.parametrize("sys_v,dia_v", [(120, 80), (60, 30), (260, 160), (120.0, 80.0), (90, 89)])
def test_plausible(sys_v, dia_v):
    assert is_plausible_bp(sys_v, dia_v)


@pytest.mark.parametrize(
    "sys_v,dia_v",
    [
        (59, 40),
        (261, 100),
        (120, 29),
        (200, 161),
        (80, 120),
        (80, 80),
        (0, 0),
        (None, 80),
        (120, None),
        ("120", "80"),
        (True, 80),
        (float("nan"), 80),
    ],
)
def test_implausible(sys_v, dia_v):
    assert not is_plausible_bp(sys_v, dia_v)


# ── Последний рубеж: общая функция записи ────────────────────────────────────


def test_save_bp_refuses_implausible_without_values_in_log(monkeypatch, caplog):
    import helpers.db_save as ds

    session = MagicMock()
    monkeypatch.setattr(ds, "SessionLocal", session)
    with caplog.at_level(logging.WARNING):
        assert ds.save_bp_to_db(systolic=80, diastolic=127, user_id=UID) is False
    session.assert_not_called()
    assert caplog.records and "127" not in caplog.text


# ── Пакеты с устройств ───────────────────────────────────────────────────────


def test_hae_timed_measurements_skip_implausible():
    from webhook.apple_health import _hae_bp_measurements

    def metric(name, *vals):
        data = [{"date": f"2026-03-10 0{i + 1}:15:00 +0300", "qty": v} for i, v in enumerate(vals)]
        return {"name": name, "units": "mmHg", "data": data}

    rows = _hae_bp_measurements(
        [metric("blood_pressure_systolic", 120, 80, 300), metric("blood_pressure_diastolic", 80, 120, 90)]
    )
    assert [(r["systolic"], r["diastolic"]) for r in rows] == [(120, 80)]


def test_health_connect_skips_implausible():
    from webhook.android_health import HealthConnectPayload, _hc_aggregate_by_day

    payload = HealthConnectPayload(
        blood_pressure=[
            {"time": "2026-03-10T08:00:00Z", "systolic": 120, "diastolic": 80},
            {"time": "2026-03-10T09:00:00Z", "systolic": 80, "diastolic": 120},
        ]
    )
    days = _hc_aggregate_by_day(payload, timezone.utc)
    got = [(b["systolic"], b["diastolic"]) for d in days.values() for b in d["blood_pressure"]]
    assert got == [(120, 80)]


# ── Инструмент агента ────────────────────────────────────────────────────────


@pytest.mark.parametrize("sys_v,dia_v", [(80, 120), (300, 100), (120, 20)])
def test_agent_tool_rejects_and_asks_to_recheck(sys_v, dia_v):
    from pydantic import ValidationError

    from webhook.agent_tools.vitals import LogBPRequest

    with pytest.raises(ValidationError) as e:
        LogBPRequest(systolic=sys_v, diastolic=dia_v)
    assert "перепровер" in str(e.value).lower()


# ── Фото тонометра ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"systolic": 80, "diastolic": 127}, {"systolic": 300, "diastolic": 90}])
async def test_photo_implausible_asks_to_recheck(tmp_path, data):
    from handlers.photo import process_photos_list
    from services.state import state_manager
    from test_photo_handler import LLM_ANALYZE, OCR_WEIGHT, _fake_photo, _make_message

    state_manager.clear_state(str(UID))
    msg, processing_msg = _make_message(caption=None)
    msg.from_user.id = UID
    save = MagicMock(return_value=True)
    with (
        patch(OCR_WEIGHT, return_value=None),
        patch(LLM_ANALYZE, return_value={"type": "bp", "data": data}),
        patch("helpers.db_save.save_bp_to_db", save),
    ):
        await process_photos_list(msg, [_fake_photo(tmp_path)])
    save.assert_not_called()
    assert "Перепроверь" in processing_msg.edit_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("data,expected", [({"systolic": 80, "diastolic": 127}, "Перепроверь"), ({}, "120/80")])
async def test_photo_description_implausible_is_not_silent(data, expected):
    """Фото + подпись: раньше неподходящие цифры заканчивались полной тишиной."""
    from handlers import photo
    from services.state import UserState, state_manager

    msg = MagicMock()
    msg.from_user.id = UID
    msg.answer = AsyncMock()
    processing = MagicMock(edit_text=AsyncMock())
    state_manager.set_state(
        str(UID), UserState(user_id=str(UID), state="waiting_description", data={"photo_paths": [], "caption": ""})
    )
    save = MagicMock(return_value=True)
    with (
        patch("core.llm.router.analyze_message", return_value={"type": "bp", "data": data}),
        patch("helpers.db_save.save_bp_to_db", save),
    ):
        await photo.handle_description(msg, "давление", processing_message=processing)
    save.assert_not_called()
    assert expected in processing.edit_text.await_args.args[0]


# ── Разовые импортёры ────────────────────────────────────────────────────────


def test_csv_import_skips_implausible(tmp_path):
    spec = importlib.util.spec_from_file_location("bp_csv", ROOT / "scripts/import/blood_pressure.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    f = tmp_path / "bp.csv"
    f.write_text("Date,Systolic,Diastolic,Source\n2026-03-10,120,80,x\n2026-03-11,80,120,x\n", encoding="utf-8")
    assert [(r["systolic"], r["diastolic"]) for r in mod.load_csv(f)] == [(120, 80)]


def test_xml_import_skips_implausible(tmp_path, monkeypatch):
    def rec(kind, hour, value):
        t = f"2026-03-10 {hour}:00:00 +0300"
        return (
            f'<Record type="HKQuantityTypeIdentifier{kind}" sourceName="x" unit="mmHg" '
            f'creationDate="{t}" startDate="{t}" endDate="{t}" value="{value}"/>'
        )

    steps = '<Record type="HKQuantityTypeIdentifierStepCount" sourceName="x" unit="count" creationDate="2026-03-10 10:00:00 +0300" startDate="2026-03-10 10:00:00 +0300" endDate="2026-03-10 10:05:00 +0300" value="100"/>'
    xml = tmp_path / "export.xml"
    xml.write_text(
        "<HealthData>"
        + steps
        + rec("BloodPressureSystolic", "08", 121)
        + rec("BloodPressureDiastolic", "08", 81)
        + rec("BloodPressureSystolic", "20", 82)
        + rec("BloodPressureDiastolic", "20", 122)
        + "</HealthData>"
    )
    out = tmp_path / "out.sql"
    script = ROOT / "scripts/import/import_apple_health_xml_user.py"
    monkeypatch.setattr(sys, "argv", [str(script), "--user-id", str(UID), "--xml", str(xml), "--out", str(out)])
    ns = runpy.run_path(str(script))
    assert [(int(s), int(d)) for _, s, d in ns["bp_pairs"]] == [(121, 81)]
