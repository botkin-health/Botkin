"""Вес с устройств: единицы HAE, дубли условных строк, сохранность состава тела.

HAE и Health Connect пишут вес на условное время (08:00 / 12:00 UTC). Раньше такая
строка вставала рядом с настоящим замером весов за тот же день, а повторный
неполный пакет обнулял состав тела. Все числа синтетические.
"""

import logging
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, User, Weight
from webhook.apple_health import _hae_to_daily_payloads

UID = 100501
HC_TOKEN = "hc_synthetic_token"
D = "2026-03-10"


# ── Единицы веса в HAE ────────────────────────────────────────────────────────


def _parse(name, units, qty):
    metrics = [{"name": name, "units": units, "data": [{"date": f"{D} 00:00:00 +0300", "qty": qty}]}]
    return _hae_to_daily_payloads(metrics)[D]


@pytest.mark.parametrize("units", ["lb", "lbs", "LB", " pounds "])
@pytest.mark.parametrize("name, field", [("weight_body_mass", "weight_kg"), ("lean_body_mass", "lean_mass_kg")])
def test_pounds_converted_to_kg(name, field, units):
    assert getattr(_parse(name, units, 200), field) == 90.72


@pytest.mark.parametrize("units", ["kg", "KG", "", None])
@pytest.mark.parametrize("name, field", [("weight_body_mass", "weight_kg"), ("lean_body_mass", "lean_mass_kg")])
def test_kg_and_missing_units_kept_as_is(name, field, units):
    assert getattr(_parse(name, units, 70.5), field) == 70.5


@pytest.mark.parametrize("name, field", [("weight_body_mass", "weight_kg"), ("lean_body_mass", "lean_mass_kg")])
def test_unknown_unit_skipped_with_warning_without_value(name, field, caplog):
    with caplog.at_level(logging.WARNING):
        assert getattr(_parse(name, "furlong", 123.45), field) is None
    assert "furlong" in caplog.text
    assert "123.45" not in caplog.text


# ── Запись в БД ───────────────────────────────────────────────────────────────


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    session.add(User(telegram_id=UID, health_token=HC_TOKEN, timezone="Europe/Moscow"))
    session.commit()
    yield session
    session.close()


@pytest.fixture
def client(db, monkeypatch):
    import database
    from webhook import android_health, apple_health

    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", lambda: db)
    monkeypatch.setattr(database, "system_session", lambda: db)
    monkeypatch.setattr(apple_health, "APPLE_HEALTH_TOKEN", "testtok")
    monkeypatch.setattr(apple_health, "_target_user_id", UID)
    return TestClient(android_health.app)


def _send_v1(client, kg, fat=None):
    body = {"date": D, "weight_kg": kg}
    if fat is not None:
        body["body_fat_pct"] = fat
    return client.post("/apple_health", json=body, headers={"Authorization": "Bearer testtok"})


def _send_v2(client, kg, fat=None):
    def metric(name, units, qty):
        return {"name": name, "units": units, "data": [{"date": f"{D} 00:00:00 +0300", "qty": qty}]}

    metrics = [metric("weight_body_mass", "kg", kg)]
    if fat is not None:
        metrics.append(metric("body_fat_percentage", "%", fat))
    return client.post(
        "/apple_health_v2", json={"data": {"metrics": metrics}}, headers={"Authorization": "Bearer testtok"}
    )


def _send_hc(client, kg, fat=None):
    body = {"weight": [{"kilograms": kg, "time": f"{D}T05:00:00Z"}]}
    if fat is not None:
        body["body_fat"] = [{"percentage": fat, "time": f"{D}T05:00:00Z"}]
    return client.post("/android_health_v1", json=body, headers={"Authorization": f"Bearer {HC_TOKEN}"})


SENDERS = pytest.mark.parametrize("send", [_send_v1, _send_v2, _send_hc], ids=["shortcut", "hae", "health_connect"])


def _rows(db):
    db.expire_all()
    return db.query(Weight).filter(Weight.user_id == UID).order_by(Weight.measured_at).all()


def _scale(db, ts, kg, source="withings", **kw):
    db.add(Weight(user_id=UID, measured_at=ts, weight=kg, source=source, **kw))
    db.commit()


@SENDERS
def test_repeat_without_body_fat_keeps_it(client, db, send):
    assert send(client, 70.0, fat=20.0).status_code == 200
    assert send(client, 70.4).status_code == 200
    (row,) = _rows(db)
    assert row.weight == 70.4  # условная строка того же ключа обновляется
    assert row.body_fat == 20.0


@SENDERS
def test_same_weight_from_real_scale_not_duplicated(client, db, send):
    # 01:30 МСК 10 марта — по UTC это ещё 9-е: день обязан считаться местным.
    _scale(db, datetime(2026, 3, 9, 22, 30, tzinfo=timezone.utc), 70.0, muscle_mass=50.0)
    assert send(client, 70.1).status_code == 200
    (row,) = _rows(db)
    assert row.source == "withings" and row.weight == 70.0 and row.muscle_mass == 50.0


@SENDERS
def test_different_weight_same_day_is_written(client, db, send):
    _scale(db, datetime(2026, 3, 10, 4, 15, tzinfo=timezone.utc), 70.0)
    assert send(client, 71.0).status_code == 200
    assert len(_rows(db)) == 2


@SENDERS
def test_same_weight_on_neighbour_local_day_is_written(client, db, send):
    # 00:30 МСК 11 марта — по UTC ещё 10-е, но местный день уже другой.
    _scale(db, datetime(2026, 3, 10, 21, 30, tzinfo=timezone.utc), 70.0)
    assert send(client, 70.0).status_code == 200
    assert len(_rows(db)) == 2


@SENDERS
def test_existing_conventional_row_updated_even_next_to_real(client, db, send):
    assert send(client, 70.0).status_code == 200
    _scale(db, datetime(2026, 3, 10, 4, 15, tzinfo=timezone.utc), 70.0)
    assert send(client, 70.0, fat=21.0).status_code == 200
    rows = _rows(db)
    assert len(rows) == 2
    assert [r.body_fat for r in rows if r.source != "withings"] == [21.0]


def test_other_users_scale_does_not_suppress(client, db):
    db.add(User(telegram_id=UID + 1))
    db.add(Weight(user_id=UID + 1, measured_at=datetime(2026, 3, 10, 5, tzinfo=timezone.utc), weight=70.0, source="w"))
    db.commit()
    assert _send_v2(client, 70.0).status_code == 200
    assert len(_rows(db)) == 1


# ── Давление тех же каналов: опечатка датчика не попадает в журнал ───────────


def _bp_v1(client, sys_v, dia_v):
    body = {"date": D, "blood_pressure_systolic": sys_v, "blood_pressure_diastolic": dia_v}
    return client.post("/apple_health", json=body, headers={"Authorization": "Bearer testtok"})


def _bp_v2(client, sys_v, dia_v):
    rec = {"date": f"{D} 00:00:00 +0300", "systolic": sys_v, "diastolic": dia_v}
    body = {"data": {"metrics": [{"name": "blood_pressure", "units": "mmHg", "data": [rec]}]}}
    return client.post("/apple_health_v2", json=body, headers={"Authorization": "Bearer testtok"})


@pytest.mark.parametrize("send", [_bp_v1, _bp_v2], ids=["shortcut", "hae_daily"])
@pytest.mark.parametrize("sys_v,dia_v,stored", [(120, 80, 1), (80, 120, 0), (300, 90, 0)])
def test_implausible_daily_bp_not_stored(client, db, send, sys_v, dia_v, stored):
    from database.models import BloodPressureLog

    assert send(client, sys_v, dia_v).status_code == 200
    assert db.query(BloodPressureLog).filter(BloodPressureLog.user_id == UID).count() == stored
