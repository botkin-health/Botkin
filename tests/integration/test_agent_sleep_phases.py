"""Фазы сна в /recent_sleep читаются из обоих каналов записи (фикс 22.09.2026).

Почему integration, а не unit: инструмент выполняет сырой Postgres-SQL
(`raw_data->>`, `::numeric`, `::interval`), который на SQLite не исполняется, а
ошибка была именно в нём: Garmin-синк пишет фазы как `deep_h`/`rem_h`, приёмник
Apple Health — как `sleep_deep_h`/`sleep_rem_h`/`sleep_core_h`/`sleep_awake_h`, и
у всех пользователей Apple Health фазы приходили пустыми.

Вызываем настоящий обработчик: раньше тест исполнял свою копию запроса и остался
бы зелёным при поломке рабочего.
"""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from webhook.agent_tools.sleep import recent_sleep

pytestmark = pytest.mark.integration

_UID = -999001  # не пересекается с настоящими telegram_id


@pytest.fixture
def session(owner_session):
    s = owner_session
    s.execute(
        text(
            "INSERT INTO users (telegram_id, first_name, cohort, is_active) "
            "VALUES (:uid, 'sleep-phase-test', 'external', false) ON CONFLICT DO NOTHING"
        ),
        {"uid": _UID},
    )
    s.commit()
    yield s
    s.rollback()
    s.execute(text("DELETE FROM activity_log WHERE user_id = :uid"), {"uid": _UID})
    s.execute(text("DELETE FROM users WHERE telegram_id = :uid"), {"uid": _UID})
    s.commit()


def _night_as_agent_sees_it(session, raw_data: str, source: str) -> dict:
    session.execute(
        text(
            "INSERT INTO activity_log (user_id, date, sleep_hours, source, raw_data) "
            "VALUES (:uid, CURRENT_DATE - 1, 7.4, :src, CAST(:raw AS jsonb))"
        ),
        {"uid": _UID, "src": source, "raw": raw_data},
    )
    session.commit()
    answer = asyncio.run(recent_sleep(days=7, user=SimpleNamespace(telegram_id=_UID), db=session))
    assert answer["count"] == 1
    return answer["items"][0]


def test_hae_phase_keys_are_read(session):
    night = _night_as_agent_sees_it(
        session,
        '{"sleep_deep_h": 0.9, "sleep_rem_h": 1.5, "sleep_core_h": 4.6, "sleep_awake_h": 0.4}',
        "apple_health_v2",
    )
    assert (night["deep_min"], night["rem_min"], night["core_min"], night["awake_min"]) == (54, 90, 276, 24)
    assert night["duration_hours"] == 7.4


def test_garmin_phase_keys_still_work(session):
    night = _night_as_agent_sees_it(session, '{"deep_h": 1.2, "rem_h": 2.0, "sleep_score": 84}', "garmin")
    assert (night["deep_min"], night["rem_min"], night["quality_score"]) == (72, 120, 84)
    assert night["core_min"] is None  # у Garmin таких фаз нет — и это не ошибка
