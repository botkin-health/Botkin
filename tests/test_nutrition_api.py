import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telegram-bot"))

import pytest
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

# /api/day определяет «сегодня» в МСК (фикс. UTC+3, см. nutrition_api.py).
# Naive date.today() (UTC) в окне 21:00–24:00 UTC отстаёт на сутки и уводит
# запрос в DB-ветку вместо sync-ветки → флак. Считаем «сегодня» в МСК.
MSK = ZoneInfo("Europe/Moscow")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base
from database.crud import create_nutrition_log


@pytest.fixture
def api_db():
    """Separate in-memory SQLite DB using StaticPool — safe for threaded TestClient."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client(api_db, monkeypatch):
    """Build a FastAPI app with only the nutrition router, stub auth + SessionLocal."""
    from fastapi import FastAPI
    from webhook import nutrition_api

    # Patch close() on the session so production code's db.close() is a no-op
    monkeypatch.setattr(api_db, "close", lambda: None)
    monkeypatch.setattr(nutrition_api, "SessionLocal", lambda: api_db)
    app = FastAPI()
    app.include_router(nutrition_api.router)
    from webhook.apple_health import get_tg_user

    app.dependency_overrides[get_tg_user] = lambda: {"id": 895655}
    return TestClient(app)


def test_get_day_empty(client):
    r = client.get("/api/day?date=2026-04-17")
    assert r.status_code == 200
    body = r.json()
    assert body["date"] == "2026-04-17"
    assert body["meals"] == []
    assert body["open_plans"] == 0
    assert body["totals_day"] == {"kcal": 0, "p": 0, "f": 0, "c": 0, "fib": 0}
    # Baseline macro goals must always be present
    assert {"kcal", "protein", "fats", "carbs", "fiber"} <= set(body["goals"].keys())
    # Activity for historical date (not today) comes from DB or None
    assert "activity_today" in body["goals"]


def test_get_day_with_meals(client, api_db):
    create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[
            {
                "product": "Курица",
                "weight_g": 100,
                "calories": 165,
                "protein": 31,
                "fats": 3.6,
                "carbs": 0,
                "fiber": 0,
            }
        ],
        totals={"calories": 165, "protein": 31, "fats": 3.6, "carbs": 0, "fiber": 0},
    )
    r = client.get("/api/day?date=2026-04-17")
    assert r.status_code == 200
    body = r.json()
    assert len(body["meals"]) == 1
    meal = body["meals"][0]
    assert meal["slot"] == "lunch"
    assert meal["meal_name"] == "Обед"
    assert meal["meal_time"] == "13:00"
    assert len(meal["items"]) == 1
    item = meal["items"][0]
    assert item == {
        "idx": 0,
        "name": "Курица",
        "weight": 100,
        "kcal": 165,
        "p": 31,
        "f": 3.6,
        "c": 0,
        "fib": 0,
    }
    assert body["totals_day"]["kcal"] == 165


def test_get_day_invalid_date(client):
    r = client.get("/api/day?date=not-a-date")
    assert r.status_code == 400


def test_get_day_user_scoped(client, api_db):
    create_nutrition_log(
        db=api_db,
        user_id=111,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[
            {
                "product": "Пицца",
                "weight_g": 300,
                "calories": 800,
                "protein": 30,
                "fats": 30,
                "carbs": 90,
                "fiber": 4,
            }
        ],
        totals={"calories": 800, "protein": 30, "fats": 30, "carbs": 90, "fiber": 4},
    )
    r = client.get("/api/day?date=2026-04-17")
    assert r.json()["meals"] == []


DAY = "2026-04-17"
BORSCH = {"name": "Борщ", "weight": 300, "kcal": 150, "p": 6, "f": 5, "c": 18, "fib": 3}


def _add(client, **over):
    return client.post("/api/meal/items", json={"date": DAY, "slot": "lunch", "items": [BORSCH], **over})


def _meals(client):
    return client.get(f"/api/day?date={DAY}").json()["meals"]


def _log(db, name="Обед", at=time(13, 0), user_id=895655, status="eaten", kcal=195):
    macros = {"calories": kcal, "protein": 4.5, "fats": 1.5, "carbs": 42, "fiber": 2}
    return create_nutrition_log(
        db=db,
        user_id=user_id,
        date=date(2026, 4, 17),
        meal_time=at,
        meal_name=name,
        items=[{"food": "Рис", "amount": 150, "unit": "г", **macros}],
        totals=dict(macros),
        status=status,
    )


def test_add_to_empty_slot_saves_exactly_what_was_shown(client):
    r = _add(client)
    assert r.status_code == 201, r.text
    (meal,) = _meals(client)
    assert (meal["slot"], meal["meal_name"], meal["meal_time"]) == ("lunch", "Обед", "13:00")
    assert meal["items"] == [{"idx": 0, **BORSCH}]
    assert meal["totals"] == {"kcal": 150, "p": 6, "f": 5, "c": 18, "fib": 3}


def test_add_again_appends_to_the_same_meal(client):
    _add(client)
    _add(client)
    (meal,) = _meals(client)
    assert len(meal["items"]) == 2
    assert meal["totals"]["kcal"] == 300


def test_add_keeps_stored_total_of_existing_meal(client, api_db):
    """Итог записи бывает точнее состава (этикетка): прибавляем к нему, а не пересчитываем."""
    row = _log(api_db)
    row.totals = {**row.totals, "calories": 400}
    api_db.commit()
    _add(client)
    assert _meals(client)[0]["totals"]["kcal"] == 550


def test_add_does_not_hide_food_inside_a_dish_from_chat(client, api_db):
    _log(api_db, name="Плов с бараниной", at=time(12, 40))
    _add(client)
    assert [(m["meal_name"], len(m["items"])) for m in _meals(client)] == [("Плов с бараниной", 1), ("Обед", 1)]


def test_eaten_food_is_not_added_to_a_plan(client, api_db):
    _log(api_db, status="plan")
    _add(client)
    _add(client)
    meals = _meals(client)
    assert [(m["meal_name"], m["status"], len(m["items"])) for m in meals] == [
        ("Обед", "plan", 1),
        ("Обед (2)", "eaten", 2),
    ]
    assert {m["slot"] for m in meals} == {"lunch"}


def test_undo_returns_item_to_its_meal_or_recreates_it(client, api_db):
    row = _log(api_db, name="Плов", at=time(12, 40))
    _add(client, meal_id=row.id)
    (meal,) = _meals(client)
    assert meal["meal_name"] == "Плов" and len(meal["items"]) == 2

    for _ in range(2):
        removed = client.delete(f"/api/meal/item?meal_id={row.id}&idx=0").json()["removed"]
    assert _meals(client) == []
    r = _add(client, items=[removed], meal_id=row.id, meal_name="Плов", meal_time="12:40", status="plan")
    assert r.status_code == 201, r.text
    (meal,) = _meals(client)
    assert (meal["meal_name"], meal["meal_time"], meal["status"]) == ("Плов", "12:40", "plan")
    assert meal["items"][0]["kcal"] == removed["kcal"] > 0


def test_cannot_add_to_another_persons_meal(client, api_db):
    row = _log(api_db, user_id=111)
    r = _add(client, meal_id=row.id)
    assert r.json()["meal_id"] != row.id
    api_db.refresh(row)
    assert len(row.items) == 1


def test_alcohol_survives_saving(client, api_db):
    from database.models import NutritionLog

    _add(client, items=[{**BORSCH, "name": "Вино", "drinks": 1.5}])
    assert api_db.query(NutritionLog).one().items[0]["drinks"] == 1.5


@pytest.mark.parametrize(
    "over, code",
    [
        ({"slot": "brunch"}, 400),
        ({"date": "вчера"}, 400),
        ({"meal_time": "обед"}, 400),
        ({"items": []}, 422),
        ({"items": [{**BORSCH, "weight": 6000}]}, 422),
        ({"items": [{**BORSCH, "kcal": -1}]}, 422),
    ],
)
def test_add_rejects_bad_input(client, over, code):
    assert _add(client, **over).status_code == code
    assert _meals(client) == []


# ── Оценка по тексту: показать до записи, никаких тихих нулей ────────────────


def _llm_food(*items, **extra):
    rows = [dict(zip(("name", "weight", "calories", "protein", "fats", "carbs"), it)) for it in items]
    return {"type": "food", "data": {"dish_name": "Еда", "items": rows, **extra}}


@pytest.fixture
def router(monkeypatch):
    """Ответ модели: router(answer) — вернуть его, router(Exception()) — упасть."""
    from core.food import verified_products
    from core.llm import router as llm_router
    from core.llm_budget import Verdict
    from webhook import nutrition_api

    monkeypatch.setattr(nutrition_api, "check_llm_allowed", lambda uid: Verdict.ok())
    monkeypatch.setattr(verified_products, "match_and_apply_verified_products", lambda items, uid: 0)

    def answers(answer):
        def fake(text, user_id):
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(llm_router, "analyze_message", fake)

    return answers


def _estimate(client, text="борщ и два куска хлеба"):
    return client.post("/api/meal/estimate", json={"text": text})


def test_estimate_returns_every_product_and_saves_nothing(client, router):
    router(_llm_food(("Борщ", 300, 150, 6, 5, 18), ("Хлеб ржаной", 60, 130, 4, 1, 25)))
    r = _estimate(client)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert [i["name"] for i in items] == ["Борщ", "Хлеб ржаной"]
    assert all(i["kcal"] > 0 and i["weight"] > 0 for i in items)
    assert _meals(client) == []
    # Показанное сохраняется как есть.
    assert _add(client, items=items).status_code == 201
    saved = _meals(client)[0]["totals"]["kcal"]
    assert saved == pytest.approx(sum(i["kcal"] for i in items), abs=1)


def test_estimate_joins_two_meals_into_the_chosen_one(client, router):
    meals = [_llm_food(("Борщ", 300, 150, 6, 5, 18))["data"], _llm_food(("Рис", 150, 195, 4, 1, 42))["data"]]
    router({"type": "multi_food", "data": {"meals": meals}})
    assert [i["name"] for i in _estimate(client).json()["items"]] == ["Борщ", "Рис"]


@pytest.mark.parametrize(
    "answer, code",
    [
        (None, 502),
        (RuntimeError("нет сети"), 502),
        ({"type": "other", "data": {}}, 422),
        ({"type": "vitamins", "data": {}}, 422),
        ({"type": "food", "data": {"items": []}}, 422),
    ],
)
def test_estimate_failure_is_an_error_not_a_zero(client, router, answer, code):
    router(answer)
    r = _estimate(client)
    assert r.status_code == code
    assert isinstance(r.json()["detail"], str)  # строку форма покажет человеку
    assert _meals(client) == []


def test_estimate_respects_llm_budget(client, router, monkeypatch):
    from core.llm_budget import Verdict
    from webhook import nutrition_api

    router(RuntimeError("модель не должна вызываться"))
    monkeypatch.setattr(nutrition_api, "check_llm_allowed", lambda uid: Verdict(False, "rate", 30, "⏳ Подожди"))
    r = _estimate(client)
    assert (r.status_code, r.json()["detail"]) == (429, "⏳ Подожди")


def test_old_add_endpoint_is_gone(client):
    """Она сохраняла продукты с нулём калорий; открытое старое приложение получит ошибку."""
    r = client.post("/api/meal/item", json={"date": DAY, "slot": "lunch", "name": "Борщ", "weight": 300})
    assert r.status_code == 405


def test_patch_item_rescales(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[
            {"product": "Курица", "weight_g": 100, "calories": 165, "protein": 31, "fats": 3.6, "carbs": 0, "fiber": 0}
        ],
        totals={"calories": 165, "protein": 31, "fats": 3.6, "carbs": 0, "fiber": 0},
    )
    r = client.patch("/api/meal/item", json={"meal_id": row.id, "idx": 0, "weight": 200})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["item"]["weight"] == 200
    assert body["item"]["kcal"] == 330
    assert body["totals"]["kcal"] == 330


def test_patch_item_wrong_user_404(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=111,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[{"product": "X", "weight_g": 100, "calories": 100, "protein": 0, "fats": 0, "carbs": 0, "fiber": 0}],
        totals={"calories": 100, "protein": 0, "fats": 0, "carbs": 0, "fiber": 0},
    )
    r = client.patch("/api/meal/item", json={"meal_id": row.id, "idx": 0, "weight": 200})
    assert r.status_code == 404


def test_patch_meal_fields(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[{"product": "X", "weight_g": 100, "calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0}],
        totals={"calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0},
    )
    r = client.patch("/api/meal", json={"meal_id": row.id, "meal_name": "Поздний обед", "meal_time": "15:30"})
    assert r.status_code == 200
    day = client.get("/api/day?date=2026-04-17").json()
    assert day["meals"][0]["meal_name"] == "Поздний обед"
    assert day["meals"][0]["meal_time"] == "15:30"
    assert day["meals"][0]["slot"] == "snack"


def test_get_day_exposes_status(client, api_db):
    create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(9, 0),
        meal_name="Завтрак",
        items=[
            {
                "product": "Яйца",
                "weight_g": 110,
                "calories": 155,
                "protein": 13,
                "fats": 11,
                "carbs": 1,
                "fiber": 0,
            }
        ],
        totals={"calories": 155, "protein": 13, "fats": 11, "carbs": 1, "fiber": 0},
        status="plan",
    )
    body = client.get("/api/day?date=2026-04-17").json()
    assert body["meals"][0]["status"] == "plan"
    assert body["open_plans"] == 1


def test_patch_meal_status(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(9, 0),
        meal_name="Завтрак",
        items=[{"product": "Яйца", "weight_g": 110, "calories": 155}],
        totals={"calories": 155},
        status="plan",
    )
    r = client.patch("/api/meal", json={"meal_id": row.id, "status": "eaten"})
    assert r.status_code == 200
    assert r.json()["status"] == "eaten"
    r2 = client.patch("/api/meal", json={"meal_id": row.id, "status": "weird"})
    assert r2.status_code == 400


def test_delete_meal_item(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[
            {"product": "A", "weight_g": 100, "calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0},
            {"product": "B", "weight_g": 100, "calories": 50, "protein": 0, "fats": 0, "carbs": 10, "fiber": 0},
        ],
        totals={"calories": 150, "protein": 1, "fats": 1, "carbs": 11, "fiber": 0},
    )
    r = client.delete(f"/api/meal/item?meal_id={row.id}&idx=0")
    assert r.status_code == 200
    assert r.json()["removed"]["name"] == "A"
    day = client.get("/api/day?date=2026-04-17").json()
    assert len(day["meals"][0]["items"]) == 1


def test_delete_last_item_removes_meal_api(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[{"product": "A", "weight_g": 100, "calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0}],
        totals={"calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0},
    )
    r = client.delete(f"/api/meal/item?meal_id={row.id}&idx=0")
    assert r.status_code == 200
    day = client.get("/api/day?date=2026-04-17").json()
    assert day["meals"] == []


def test_delete_meal_whole(client, api_db):
    row = create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=date(2026, 4, 17),
        meal_time=time(13, 0),
        meal_name="Обед",
        items=[{"product": "A", "weight_g": 100, "calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0}],
        totals={"calories": 100, "protein": 1, "fats": 1, "carbs": 1, "fiber": 0},
    )
    r = client.delete(f"/api/meal?meal_id={row.id}")
    assert r.status_code == 204
    day = client.get("/api/day?date=2026-04-17").json()
    assert day["meals"] == []


def test_get_favorites(client, api_db):
    from datetime import timedelta

    # get_recent_product_names использует окно [date.today()-90, date.today()].
    # Раньше здесь была захардкоженная date(2026, 4, 17) — она «протухла» (вышла
    # за окно к середине июля 2026) и тест стал падать по времени. Берём today
    # относительно текущей даты, чтобы seed всегда попадал в окно.
    today = date.today()
    create_nutrition_log(
        db=api_db,
        user_id=895655,
        date=today - timedelta(days=1),
        meal_time=time(9, 0),
        meal_name="Завтрак",
        items=[
            {"product": "Кофе", "weight_g": 200, "calories": 10, "protein": 0, "fats": 0, "carbs": 2, "fiber": 0},
            {"product": "Овсянка", "weight_g": 60, "calories": 240, "protein": 8, "fats": 5, "carbs": 42, "fiber": 6},
        ],
        totals={"calories": 250, "protein": 8, "fats": 5, "carbs": 44, "fiber": 6},
    )
    r = client.get("/api/favorites?limit=15")
    assert r.status_code == 200
    body = r.json()
    names = [x["name"] for x in body]
    assert "Кофе" in names
    assert "Овсянка" in names
    for rec in body:
        assert set(rec.keys()) >= {"name", "default_weight", "last_used", "per_100"}
        assert set(rec["per_100"].keys()) == {"kcal", "p", "f", "c", "fib"}


def test_get_favorites_respects_limit(client, api_db):
    r = client.get("/api/favorites?limit=0")
    assert r.status_code == 422


# ── Goals: today's activity vs historical ──────────────────────────────────
# Regression tests for 2026-04-19 fix: banner should show TODAY's actual
# Garmin activity (fresh, via sync_today_garmin), not the 14-day average —
# but for past dates we pull from the DB so old days stay stable.


def test_goals_activity_today_uses_garmin_for_today(client, monkeypatch):
    """For today's date we call sync_today_garmin, not the DB."""

    from webhook import nutrition_api

    calls = {"sync": 0, "db_lookup": 0}

    def fake_sync(user_id, for_date):
        calls["sync"] += 1
        return 487.0, "ok"

    def fake_db(*args, **kwargs):
        calls["db_lookup"] += 1
        return None

    monkeypatch.setattr(nutrition_api, "sync_today_garmin", fake_sync)
    monkeypatch.setattr(nutrition_api, "get_activity_by_date", fake_db)

    today = datetime.now(MSK).date().isoformat()
    r = client.get(f"/api/day?date={today}")
    assert r.status_code == 200
    assert r.json()["goals"]["activity_today"] == 487
    assert calls["sync"] == 1
    assert calls["db_lookup"] == 0


def test_goals_activity_today_uses_db_for_past(client, api_db, monkeypatch):
    """For historical dates we read activity_log from the DB, never Garmin."""
    from webhook import nutrition_api

    class FakeActRow:
        # Code first tries total_calories - bmr_calories; if missing, falls back to active_calories
        total_calories = None
        bmr_calories = None
        active_calories = 312.0

    def should_not_be_called(*args, **kwargs):
        raise AssertionError("sync_today_garmin must not be called for past dates")

    monkeypatch.setattr(nutrition_api, "sync_today_garmin", should_not_be_called)
    monkeypatch.setattr(nutrition_api, "get_activity_by_date", lambda db, uid, d: FakeActRow())

    # Use a date that's definitely in the past
    r = client.get("/api/day?date=2020-01-01")
    assert r.status_code == 200
    assert r.json()["goals"]["activity_today"] == 312


def test_goals_activity_today_null_when_no_data(client, monkeypatch):
    """When Garmin has no data for today, activity_today is null (not 0)."""

    from webhook import nutrition_api

    monkeypatch.setattr(nutrition_api, "sync_today_garmin", lambda uid, d: (None, "no-data"))

    r = client.get(f"/api/day?date={datetime.now(MSK).date().isoformat()}")
    assert r.status_code == 200
    assert r.json()["goals"]["activity_today"] is None


def test_goals_exposes_bmr_and_deficit_when_budget_available(client, monkeypatch):
    """When caloric budget is computed, goals must expose bmr/activity_avg/calorie_goal_pct."""
    # Patch in nutrition_goals where it's actually called from
    from webhook import nutrition_goals

    monkeypatch.setattr(
        nutrition_goals,
        "get_daily_budget",
        lambda user_id, for_date=None: {
            "consumed": 0,
            "target": 2000,
            "remaining": 2000,
            "pct": 0,
            "warn": False,
            "has_garmin": True,
            "bmr_avg": 1650,
            "activity_avg": 350,
            "calorie_goal_pct": -15,
        },
    )

    r = client.get("/api/day?date=2026-04-17")
    assert r.status_code == 200
    g = r.json()["goals"]
    assert g["kcal"] == 2000
    assert g["bmr"] == 1650
    assert g["activity_avg"] == 350
    assert g["calorie_goal_pct"] == -15
    # Macros derived from kcal
    assert g["protein"] == round(2000 * 0.30 / 4)
    assert g["fats"] == round(2000 * 0.30 / 9)
    assert g["carbs"] == round(2000 * 0.40 / 4)
    assert g["fiber"] == 30
