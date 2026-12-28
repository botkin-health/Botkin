"""Итог недели: /week и воскресное сообщение, единая цель белка."""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from core.health import weekly_nutrition as weekly
from core.health.nutrition_targets import macro_split, reference_weight
from database.models import FunnelEvent, NutritionDayStatus, NutritionLog, User, UserSettings, Weight
from handlers.callbacks import OnboardingCallback, WeekSummaryCallback

UID = 910078
SUNDAY = date(2026, 12, 27)


def _at(hour=20, day=SUNDAY):
    return datetime(day.year, day.month, day.day, hour, 5, tzinfo=timezone.utc)


@pytest.fixture
def person(test_db, monkeypatch):
    import database
    import services.nutrition_service as service
    from core.health import caloric_budget

    factory = sessionmaker(bind=test_db.get_bind())
    for module in (weekly, database, service):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(caloric_budget, "get_user_tz", lambda uid: timezone.utc)
    test_db.add(User(telegram_id=UID, first_name="Аня", is_active=True, onboarding_data={"weight_kg": 60}))
    test_db.commit()

    def eats(days_ago, name="Суп", kcal=1500, protein=80, weight=300, fiber=10):
        test_db.add(
            NutritionLog(
                user_id=UID,
                date=SUNDAY - timedelta(days=days_ago),
                meal_name="Обед",
                items=[{"food": name, "amount": weight, "fiber": fiber}],
                totals={"calories": kcal, "protein": protein, "fats": 50, "carbs": 150, "fiber": fiber},
            )
        )
        test_db.commit()

    def state():
        test_db.expire_all()
        return test_db.get(User, UID).onboarding_data.get("week") or {}

    return SimpleNamespace(eats=eats, state=state)


# ── единая цель белка ──


def test_macro_split():
    assert macro_split(2000, 60) == {"protein": 108, "fats": 67, "carbs": 242}
    assert macro_split(1200, 100)["protein"] == 105  # не больше 35% калорий
    assert macro_split(2000, None)["protein"] == 150


def test_reference_weight(test_db):
    user = User(telegram_id=UID, first_name="Аня", height_cm=170, onboarding_data={"weight_kg": 65})
    test_db.add(user)
    test_db.commit()
    assert reference_weight(test_db, user) == 65
    test_db.add(Weight(user_id=UID, measured_at=_at(), weight=110))
    test_db.commit()
    assert reference_weight(test_db, user) == pytest.approx(72.25)  # ИМТ 25, а не 110 кг
    assert reference_weight(test_db, user, UserSettings(user_id=UID, target_weight_kg=80)) == 80


def test_protein_goal_is_same_everywhere(person):
    from services.nutrition_service import NutritionService
    from webhook.nutrition_goals import compute_goals

    day = NutritionService(UID).get_day_stats(SUNDAY)["targets"]
    app = compute_goals(UID, SUNDAY)
    assert day["protein"] == app["protein"] == 108
    assert (day["fats"], day["carbs"], day["calories"]) == (app["fats"], app["carbs"], app["kcal"])


# ── расчёт ──


def test_numbers_and_averages(person, test_db):
    for i, kcal in ((0, 1000), (2, 1500), (6, 2000), (7, 9000)):  # последний — прошлая неделя
        person.eats(i, kcal=kcal)
    for d, kg in ((6, 78.4), (3, 79), (0, 78.0)):
        test_db.add(Weight(user_id=UID, measured_at=_at(8, SUNDAY - timedelta(days=d)), weight=kg))
    test_db.commit()
    week = weekly.build_week(UID, _at())
    assert week.enough and week.days == 3
    assert "<b>Неделя 21–27 декабря</b>\nЗаписано 3 дня из 7" in week.text
    assert "Калории: 1 500 при норме" in week.text and "Белок: 80 г при цели 140 г" in week.text
    assert "78,4 → 78,0 кг" in week.text


def test_unfinished_and_incomplete_days_do_not_spoil_average(person, test_db):
    person.eats(0, kcal=300)
    person.eats(1, kcal=1500)
    person.eats(2, kcal=1700)
    person.eats(3, kcal=200)
    test_db.add(NutritionDayStatus(user_id=UID, date=SUNDAY - timedelta(days=3), complete=False, source="manual"))
    test_db.commit()
    text = weekly.build_week(UID, _at(12)).text
    assert "Записано 4 дня из 7" in text and "без неполных (2 дня)" in text and "Калории: 1 600" in text


def test_few_records(person):
    assert "Записей еды нет" in weekly.build_week(UID, _at()).text
    person.eats(0)
    week = weekly.build_week(UID, _at())
    assert not week.enough and "За этот день:" in week.text and "нужны хотя бы 3 дня" in week.text


def test_period_across_months():
    assert weekly._period(date(2026, 12, 28), date(2027, 1, 3)) == "28 декабря – 3 января".replace(" – ", "–")


@pytest.mark.parametrize(
    "name, note",
    [
        ("Бокал вина", True),
        ("Пиво светлое", True),
        ("Пиво безалкогольное", False),
        ("Виноград", False),
        ("Свиная рулька с винным соусом", False),
    ],
)
def test_alcohol_note(person, name, note):
    for i in range(3):
        person.eats(i, name=name)
    assert ("алкоголь был 3 дня" in weekly.build_week(UID, _at()).text) is note


def test_fish_note_respects_allergy(person, test_db):
    for i in range(5):
        person.eats(i)
    assert "жирной рыбы не было" in weekly.build_week(UID, _at()).text
    user = test_db.get(User, UID)
    user.onboarding_data = {**user.onboarding_data, "allergies": ["рыба"]}
    test_db.commit()
    assert "рыбы" not in weekly.build_week(UID, _at()).text


# ── «Один шаг» ──


def _allowed(ok=True):
    return patch("core.llm_budget.check_llm_allowed", return_value=SimpleNamespace(allowed=ok))


def test_step_is_paid_once(person):
    for i in range(3):
        person.eats(i)
    week = weekly.build_week(UID, _at())
    with _allowed(), patch("core.agent_chat.ask_agent", return_value="Добавь **150 г** овощей") as ask:
        assert "<b>150 г</b>" in weekly.week_step(UID, week)
        weekly.week_step(UID, weekly.build_week(UID, _at()))
        assert ask.call_count == 1
        person.eats(1, name="Омлет")
        weekly.week_step(UID, weekly.build_week(UID, _at()))
        assert ask.call_count == 2
    assert "Суп" not in week.text and "Обед" in ask.call_args.args[1]


def test_no_step_over_limit(person):
    for i in range(3):
        person.eats(i)
    with _allowed(False), patch("core.agent_chat.ask_agent") as ask:
        assert weekly.week_step(UID, weekly.build_week(UID, _at())) is None
    ask.assert_not_called()


# ── воскресная рассылка ──


def _dispatch(db, now, dry=False, reply="Ешь рыбу 2 раза", **ask):
    import scripts.server.send_reminders as sr

    with (
        _allowed(),
        patch("core.agent_chat.ask_agent", **(ask or {"return_value": reply})),
        patch.object(sr, "_send", return_value=True) as send,
        patch("core.infra.tz.get_user_tz", return_value=timezone.utc),
    ):
        n = sr.dispatch_week_summary(db, "x", dry=dry, now_fn=lambda tz: now)
    if n:
        assert send.call_args.kwargs["html"] is True
        return send.call_args.args[2]
    return None


def test_sunday_once(person, test_db):
    for i in range(3):
        person.eats(i)
    assert _dispatch(test_db, _at(19)) is None
    assert _dispatch(test_db, _at(22)) is None
    assert _dispatch(test_db, _at(20, SUNDAY - timedelta(days=1))) is None
    assert _dispatch(test_db, _at(), dry=True) and not person.state().get("sent")
    text = _dispatch(test_db, _at())
    assert "Один шаг:</b> Ешь рыбу 2 раза" in text
    assert _dispatch(test_db, _at(21)) is None
    assert test_db.query(FunnelEvent).filter_by(event="week_summary_sent").count() == 1


def test_sunday_without_ai_still_comes(person, test_db):
    for i in range(3):
        person.eats(i)
    text = _dispatch(test_db, _at(), side_effect=RuntimeError("529"))
    assert "Записано 3 дня" in text and "Один шаг" not in text


def test_sunday_skips_few_records_and_unsubscribed(person, test_db):
    person.eats(0)
    person.eats(1)
    assert _dispatch(test_db, _at()) is None
    person.eats(2)
    weekly.update_state(UID, off=True)
    assert _dispatch(test_db, _at()) is None
    weekly.update_state(UID, off=False)
    assert _dispatch(test_db, _at())


def test_html_flag_reaches_telegram():
    import scripts.server.send_reminders as sr

    ok = SimpleNamespace(status_code=200, json=lambda: {"ok": True})
    with patch.object(sr.requests, "post", return_value=ok) as post:
        sr._send("x", 1, "<b>2 дня из 3</b>", False, html=True)
        assert post.call_args.kwargs["json"]["parse_mode"] == "HTML"
        sr._send("x", 1, "a < b", False)
        assert "parse_mode" not in post.call_args.kwargs["json"]


# ── бот ──


def test_buttons_match_aiogram():
    data = [
        b["callback_data"] for kb in (weekly.KB_SUNDAY, weekly.KB_TURN_ON) for r in kb["inline_keyboard"] for b in r
    ]
    assert data == [
        OnboardingCallback(action="ask").pack(),
        WeekSummaryCallback(action="off").pack(),
        WeekSummaryCallback(action="on").pack(),
    ]


@pytest.mark.asyncio
async def test_command(person, monkeypatch):
    from handlers import week as handler

    async def same_thread(func, *args):  # база тестов живёт в памяти одного потока
        return func(*args)

    monkeypatch.setattr(handler.asyncio, "to_thread", same_thread)
    monkeypatch.setattr("core.infra.tz.now_in_user_tz", lambda uid: _at())
    monkeypatch.setattr(weekly, "week_step", lambda uid, week: "Ешь рыбу 2 раза")
    for i in range(3):
        person.eats(i)
    weekly.update_state(UID, off=True)
    message = SimpleNamespace(answer=AsyncMock())
    await handler.cmd_week(message, UID)
    assert "думаю" in message.answer.call_args.args[0]
    edit = message.answer.return_value.edit_text.call_args
    assert "Ешь рыбу 2 раза" in edit.args[0]
    assert edit.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "wsum:on"
