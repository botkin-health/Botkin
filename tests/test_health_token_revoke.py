"""/health_token revoke: ключ перестаёт работать, новый не создаётся и не показывается."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, User

UID = 111111
TOKEN = f"hvt_{UID}_old"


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


def _command(text):
    from handlers.commands import cmd_health_token

    message = SimpleNamespace(text=text, answer=AsyncMock())
    asyncio.run(cmd_health_token(message, UID))
    message.answer.assert_awaited_once()
    return message.answer.await_args.args[0]


def _token(db):
    db.expire_all()
    return db.get(User, UID).health_token


@pytest.mark.parametrize(
    "path, body",
    [
        ("/apple_health", {"date": "2026-07-19", "steps": 10}),
        (
            "/apple_health_v2",
            {
                "data": {
                    "metrics": [
                        {
                            "name": "step_count",
                            "units": "count",
                            "data": [{"date": "2026-07-19 00:00:00 +0300", "qty": 10}],
                        }
                    ]
                }
            },
        ),
        ("/android_health_v1", {"steps": []}),
    ],
)
def test_revoked_token_is_rejected(db, path, body):
    import webhook.android_health  # noqa: F401 — регистрирует маршрут
    from webhook.apple_health import app

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post(path, json=body, headers=headers).status_code != 403

    _command("/health_token revoke")

    assert client.post(path, json=body, headers=headers).status_code == 403


def test_revoke_shows_no_new_token(db):
    text = _command("/health_token revoke")
    assert _token(db) is None
    assert "hvt_" not in text
    assert "отозван" in text.lower()


def test_revoke_without_token(db):
    _command("/health_token revoke")
    text = _command("/health_token revoke")
    assert _token(db) is None
    assert "нет" in text.lower()


def test_new_token_after_revoke(db):
    _command("/health_token revoke")
    text = _command("/health_token")
    assert _token(db) and _token(db) != TOKEN
    assert _token(db) in text


def test_rotate_still_works(db):
    text = _command("/health_token rotate")
    assert _token(db) != TOKEN
    assert _token(db) in text


def test_unknown_argument_gives_hint_and_keeps_token(db):
    text = _command("/health_token revok")
    assert _token(db) == TOKEN
    assert TOKEN not in text
    assert "/health_token revoke" in text and "/health_token rotate" in text
