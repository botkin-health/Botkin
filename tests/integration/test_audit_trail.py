"""Запись владельцем схемы в nutrition_log оставляет след в audit_log (триггер)."""

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration

_UID = 900_000_003


@pytest.fixture
def user(owner_session):
    owner_session.execute(
        text(
            "INSERT INTO users (telegram_id, first_name, is_active) VALUES (:u, 'audit', true) ON CONFLICT DO NOTHING"
        ),
        {"u": _UID},
    )
    owner_session.commit()
    yield _UID
    owner_session.rollback()
    owner_session.execute(text("DELETE FROM nutrition_log WHERE user_id = :u"), {"u": _UID})
    owner_session.execute(text("DELETE FROM users WHERE telegram_id = :u"), {"u": _UID})
    owner_session.commit()


@pytest.mark.xfail(
    strict=True,
    reason="Триггер audit_admin есть только в старых SQL-миграциях; baseline Alembic его не создаёт, "
    "поэтому на базе, поднятой с нуля, audit_log пуст. Нужна отдельная миграция.",
)
def test_admin_insert_logged(owner_session, user):
    count = text("SELECT count(*) FROM audit_log WHERE table_name = 'nutrition_log'")
    before = owner_session.execute(count).scalar()

    owner_session.execute(
        text(
            "INSERT INTO nutrition_log (user_id, date, meal_time, items, totals) "
            "VALUES (:u, CURRENT_DATE, CURRENT_TIME, '[]'::jsonb, '{}'::jsonb)"
        ),
        {"u": user},
    )
    owner_session.commit()

    assert owner_session.execute(count).scalar() == before + 1
    last = owner_session.execute(
        text("SELECT db_user, query_type, table_name FROM audit_log ORDER BY ts DESC LIMIT 1")
    ).one()
    assert tuple(last) == ("healthvault", "INSERT", "nutrition_log")
