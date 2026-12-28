"""Давление, аллергия и ключ приёма данных с устройства."""

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from .conftest import food

pytestmark = pytest.mark.asyncio

MOSCOW = ZoneInfo("Europe/Moscow")


async def test_yesterdays_pressure_on_january_first_goes_to_december(alice, clock):
    clock("2027-01-01 10:00")

    await alice.sends("вчера 150/95")

    (reading,) = alice.rows("blood_pressure_logs")
    assert (reading["systolic"], reading["diastolic"]) == (150, 95)
    assert reading["measured_at"].astimezone(MOSCOW).date() == date(2026, 12, 31)


# Две разные ветки совета: белка не набрать совсем и белок займёт почти весь остаток.
@pytest.mark.parametrize("kcal, allergen, unsafe", [(1400, "рыба", "тунец"), (1100, "креветки", "креветки")])
@pytest.mark.parametrize("profile_key", ["allergies", "food_allergies"])
async def test_day_does_not_advise_allergen(alice, bob, ai, profile_key, kcal, allergen, unsafe):
    ai.answers("масло", food("Масло", 200, kcal, protein=0, fats=kcal / 9, carbs=0))
    alice.add_profile(**{profile_key: [allergen]})

    advice = {}
    for person in (alice, bob):
        await person.sends("масло 200 г")
        await person.taps("✅ Сохранить")
        advice[person] = (await person.sends("/day")).lower()

    # Без аллергии совет этот продукт содержит — значит, проверка не пустая.
    assert unsafe in advice[bob]
    assert unsafe not in advice[alice]


async def test_revoked_key_stops_accepting_device_data(alice):
    await alice.sends("/health_token")
    with alice.world.engine.connect() as conn:
        key = conn.exec_driver_sql("SELECT health_token FROM users WHERE telegram_id = %s", (alice.uid,)).scalar()
    assert key

    async def phone_sends_steps(day: str, steps: int) -> int:
        points = [{"date": f"{day} 12:00:00 +0300", "qty": steps}]
        metrics = [{"name": "step_count", "units": "count", "data": points}]
        answer = await alice.post(
            "/apple_health_v2", {"data": {"metrics": metrics}}, {"Authorization": f"Bearer {key}"}
        )
        return answer.status_code

    assert await phone_sends_steps("2026-11-08", 4321) == 200
    assert [r["steps"] for r in alice.rows("activity_log")] == [4321]

    await alice.sends("/health_token revoke")

    assert await phone_sends_steps("2026-11-09", 9999) in (401, 403)
    assert [r["steps"] for r in alice.rows("activity_log")] == [4321]
