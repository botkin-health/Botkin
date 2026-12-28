"""Дашборд целиком на Postgres: на SQLite его SQL не выполняется, и поломку страницы не видно."""

import asyncio
import json
import re
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import text

from .conftest import food

pytestmark = pytest.mark.asyncio

ACTIVITY = """INSERT INTO activity_log (user_id, date, steps, sleep_hours, hrv, heart_rate_avg, source, raw_data)
VALUES (:u, :d, 8000, 7.5, 45, 62, :s, '{}')"""
PRESSURE = "INSERT INTO blood_pressure_logs (user_id, measured_at, systolic, diastolic) VALUES (:u, :t, 118, 76)"
WORKOUT = "INSERT INTO workouts (user_id, date, workout_type, duration_minutes) VALUES (:u, :d, 'running', 40)"


async def _payload(person) -> dict:
    """Открыть личную ссылку /mc/… как браузер: права на данные проверяются настоящие."""
    token = f"e2e-dashboard-{person.uid}"
    with person.world.engine.begin() as conn:
        conn.execute(text("UPDATE users SET share_token = :t WHERE telegram_id = :u"), {"t": token, "u": person.uid})

    async def call():
        transport = httpx.ASGITransport(app=person.world.web)
        async with httpx.AsyncClient(transport=transport, base_url="http://bot") as client:
            return await client.get(f"/mc/{token}")

    page = await asyncio.create_task(call())  # отдельный контекст, как у запроса на сервере
    assert page.status_code == 200, page.text
    return json.loads(re.search(r'id="payload"[^>]*>(.*?)</script>', page.text, re.S).group(1))


async def test_newcomer_dashboard_opens(alice):
    await alice.sends("/day")
    data = await _payload(alice)
    assert data["radar"] == {}


async def test_full_dashboard_opens(alice, ai):
    ai.answers("масло", food("Масло", 200, 500))
    await alice.sends("масло 200 г")
    await alice.taps("✅ Сохранить")
    with alice.world.engine.begin() as conn:
        for day, source in (("2026-11-08", "garmin"), ("2026-11-09", "apple_health"), ("2026-11-10", None)):
            conn.execute(text(ACTIVITY), {"u": alice.uid, "d": day, "s": source})
        conn.execute(text(WORKOUT), {"u": alice.uid, "d": "2026-11-09"})
        # 00:30 по Москве 10 ноября — в UTC это ещё 9-е.
        moment = datetime(2026, 11, 9, 21, 30, tzinfo=timezone.utc)
        conn.execute(text(PRESSURE), {"u": alice.uid, "t": moment})

    data = await _payload(alice)
    assert list(data["bp_sys"]) == ["2026-11-10"]
    assert data["steps"]["2026-11-09"] == 8000
    assert data["kcal"]["2026-11-10"] == 500


async def test_protein_target_is_the_same_as_in_day(alice):
    alice.add_profile(weight_kg=80)
    shown = await alice.sends("/day")
    target = int(re.search(r"0/(\d+)г", shown)[1])
    assert target == 144  # 1,8 г на 80 кг: личная норма, а не общая
    assert (await _payload(alice))["totals"]["prot_target"] == target


async def test_worst_result_lowers_the_score_instead_of_disappearing(alice):
    await alice.sends("/day")
    with alice.world.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO blood_tests (user_id, test_date, test_type, values) "
                "VALUES (:u, '2026-10-01', 'Биохимия', CAST(:b AS jsonb))"
            ),
            {"u": alice.uid, "b": json.dumps({"LDL": 6.0, "HbA1c": 5.2})},
        )
    data = await _payload(alice)
    assert data["radar"] == {"Метаболизм": 100, "Липиды / ССЗ": 0}
    assert data["overall_score"] == 50
