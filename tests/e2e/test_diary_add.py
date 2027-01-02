"""Добавление еды из мини-приложения: вход Telegram, расчёт, запись и права — на настоящем Postgres."""

import hashlib
import hmac
import json
import time
import urllib.parse

import pytest

from .conftest import food

pytestmark = pytest.mark.asyncio


def _signed_in(uid: int) -> dict:
    from webhook.tg_auth import BOT_TOKEN

    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return {"Authorization": "tma " + urllib.parse.urlencode(fields)}


async def test_lunch_added_from_diary_is_seen_in_chat(alice, ai):
    await alice.sends("/day")
    ai.answers("борщ", food("Борщ", 300, 250))
    me = _signed_in(alice.uid)

    shown = await alice.post("/api/meal/estimate", {"text": "борщ"}, me)
    assert shown.status_code == 200, shown.text
    items = shown.json()["items"]
    assert items[0]["kcal"] == 250

    for _ in range(2):  # второй раз — дописать в тот же обед
        saved = await alice.post("/api/meal/items", {"date": "2026-11-10", "slot": "lunch", "items": items}, me)
        assert saved.status_code == 201, saved.text
    assert "500" in await alice.sends("/day")


async def test_cannot_write_into_another_persons_meal(alice, bob, ai):
    await alice.sends("/day")
    await bob.sends("/day")
    item = {"name": "Борщ", "weight": 300, "kcal": 250}
    body = {"date": "2026-11-10", "slot": "lunch", "items": [item]}
    hers = (await alice.post("/api/meal/items", body, _signed_in(alice.uid))).json()["meal_id"]
    his = (await alice.post("/api/meal/items", {**body, "meal_id": hers}, _signed_in(bob.uid))).json()["meal_id"]
    assert his != hers
    assert "250" in await alice.sends("/day")
