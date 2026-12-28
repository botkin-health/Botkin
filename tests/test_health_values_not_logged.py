"""Значения здоровья не попадают в логи: только количество и названия полей."""

import logging
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.crud import create_or_update_activity
from database.models import Base, User

UID = 111111
TOKEN = f"hvt_{UID}_x"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def db(monkeypatch):
    import database

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(User(telegram_id=UID, health_token=TOKEN, timezone="Europe/Moscow"))
    session.commit()
    monkeypatch.setattr(session, "close", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", lambda: session)
    monkeypatch.setattr(database, "system_session", lambda: session)
    return session


def test_apple_v1_logs_no_values(db, caplog):
    from webhook.apple_health import app

    body = {
        "date": "2026-07-19",
        "steps": 12321,
        "resting_heart_rate": 57,
        "distance_walking_km": 7.77,
        "blood_pressure_systolic": 143,
        "blood_pressure_diastolic": 91,
        "weight_kg": 88.8,
        "body_fat_pct": 23.4,
    }
    with caplog.at_level(logging.DEBUG):
        r = TestClient(app).post("/apple_health", json=body, headers=HEADERS)
    assert r.status_code == 200
    messages = [m for m in caplog.messages if "Apple Health import" in m]
    assert messages
    for value in ("12321", "57", "7.77", "143", "91", "88.8", "23.4"):
        assert not [m for m in messages if value in m], value
    assert "resting_heart_rate" in messages[0]
    assert "activity_log" in messages[0] and "blood_pressure" in messages[0] and "weights" in messages[0]
    # Ответ телефону не меняется: Shortcut показывает его пользователю.
    assert "blood_pressure: 143/91" in r.json()["saved"]


def test_activity_regression_logs_field_without_values(db, caplog):
    day = date(2026, 7, 19)
    create_or_update_activity(db, UID, day, steps=12321)
    with caplog.at_level(logging.WARNING):
        create_or_update_activity(db, UID, day, steps=45)
    text = caplog.text
    assert "steps" in text and "regression" in text
    assert "12321" not in text and "→45" not in text


def test_android_anomalous_steps_logged_without_value(db, caplog):
    import webhook.android_health  # noqa: F401 — регистрирует маршрут
    from webhook.apple_health import app

    body = {
        "steps": [{"count": 54321, "start_time": "2026-07-19T06:00:00Z", "end_time": "2026-07-19T07:00:00Z"}],
    }
    with caplog.at_level(logging.DEBUG):
        r = TestClient(app).post("/android_health_v1", json=body, headers=HEADERS)
    assert r.status_code == 200
    assert "anomalous steps" in caplog.text
    assert not [m for m in caplog.messages if "54321" in m]


def test_partial_energy_day_logged_without_value(caplog):
    from webhook.apple_health import _energy_to_kcal

    with caplog.at_level(logging.WARNING):
        _energy_to_kcal(21.5, "kj", points=7, label="active_energy")
    assert "active_energy" in caplog.text
    assert "21.5" not in caplog.text
