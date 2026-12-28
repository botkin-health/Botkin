"""Дашборд целиком на Postgres: на SQLite его SQL не выполняется, и поломку страницы не видно."""

import json
import re
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from .conftest import food

pytestmark = pytest.mark.asyncio

ACTIVITY = """INSERT INTO activity_log (user_id, date, steps, sleep_hours, hrv, heart_rate_avg, source, raw_data)
VALUES (:u, :d, 8000, 7.5, 45, 62, :s, '{}')"""
PRESSURE = "INSERT INTO blood_pressure_logs (user_id, measured_at, systolic, diastolic) VALUES (:u, :t, 118, 76)"
WORKOUT = "INSERT INTO workouts (user_id, date, workout_type, duration_minutes) VALUES (:u, :d, 'running', 40)"


def _payload(uid: int) -> dict:
    from dashboard_generator import generate_dashboard_html
    from database import system_session

    with system_session() as db:
        html = generate_dashboard_html(db, uid)
    return json.loads(re.search(r'id="payload"[^>]*>(.*?)</script>', html, re.S).group(1))


async def test_newcomer_dashboard_opens(alice):
    await alice.sends("/day")
    data = _payload(alice.uid)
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

    data = _payload(alice.uid)
    assert list(data["bp_sys"]) == ["2026-11-10"]
    assert data["steps"]["2026-11-09"] == 8000
    assert data["kcal"]["2026-11-10"] == 500
