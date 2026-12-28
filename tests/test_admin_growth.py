"""Раздел «Рост» в админке: недели, когортная воронка, остановившиеся."""

import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))

from database.models import AgentConversation, FunnelEvent, NutritionLog, User

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)  # понедельник


def _user(db, uid, cohort="external"):
    db.add(User(telegram_id=uid, first_name=f"u{uid}", cohort=cohort))


def _event(db, uid, event, days_ago):
    db.add(FunnelEvent(user_id=uid, event=event, ts=NOW - timedelta(days=days_ago), meta={}))


def _food(db, uid, days_ago):
    ts = NOW - timedelta(days=days_ago)
    db.add(
        NutritionLog(
            user_id=uid,
            date=ts.date(),
            meal_time=time(12, days_ago % 60),
            meal_name="еда",
            items=[],
            totals={},
            created_at=ts,
        )
    )


def _growth(db, weeks=12):
    from webhook.admin import _growth

    db.commit()
    return _growth(db, weeks=weeks, now=NOW)


def test_owner_is_excluded_and_weeks_count_people_once(test_db):
    _user(test_db, 1, cohort="owner")
    _user(test_db, 2)
    _food(test_db, 1, 3)
    _food(test_db, 2, 3)
    _food(test_db, 2, 4)
    weeks = _growth(test_db)["weeks"]
    assert len(weeks) == 12
    assert (weeks[-2]["week"], weeks[-2]["any"], weeks[-2]["food"]) == ("2026-12-21", 1, 1)
    assert weeks[-1]["partial"] and not weeks[-2]["partial"]


def test_funnel_follows_same_people(test_db):
    """Человек из прошлого периода, записавший еду сейчас, не попадает в воронку."""
    for uid in (2, 3, 4):
        _user(test_db, uid)
    _event(test_db, 2, "onboarding_started", 200)  # до окна
    _food(test_db, 2, 5)
    _event(test_db, 3, "onboarding_started", 30)
    _event(test_db, 3, "quiz_completed", 30)
    _food(test_db, 3, 30)
    _food(test_db, 3, 20)  # 10-й день — вторая неделя
    _event(test_db, 4, "onboarding_started", 5)
    funnel = _growth(test_db)["funnel"]
    assert funnel["started"] == 2
    assert funnel["quiz_completed"] == 1
    assert funnel["logged_food"] == 1
    assert (funnel["returned_week2"], funnel["matured"]) == (1, 1)


def test_stalled_explains_where_person_stopped(test_db):
    for uid in (2, 3, 4, 5):
        _user(test_db, uid)
        _event(test_db, uid, "onboarding_started", 40)
    for uid in (3, 4, 5):
        _event(test_db, uid, "quiz_completed", 40)
    _food(test_db, 4, 38)
    _food(test_db, 5, 2)  # активен — писать не нужно
    stalled = {r["user_id"]: r["stage"] for r in _growth(test_db)["stalled"]}
    assert stalled == {
        2: "не закончил анкету",
        3: "анкета есть, действий нет",
        4: "пользовался и перестал",
    }


def test_food_text_is_not_an_agent_question(test_db):
    _user(test_db, 2)
    _event(test_db, 2, "onboarding_started", 5)
    ts = NOW - timedelta(days=4)
    for i, source in enumerate(("router_food", "e2e_test")):
        test_db.add(AgentConversation(id=i + 1, user_id=2, role="user", content={}, source=source, created_at=ts))
    result = _growth(test_db)
    assert result["funnel"]["asked_agent"] == 0
    assert (result["weeks"][-2]["any"], result["weeks"][-2]["agent"]) == (1, 0)


def test_activation_repeat_and_comeback(test_db):
    """Доли считаются только по тем, у кого срок наблюдения уже вышел."""
    for uid in (2, 3, 4, 5):
        _user(test_db, uid)
    _event(test_db, 2, "onboarding_started", 30)
    _event(test_db, 2, "quiz_completed", 30)
    _food(test_db, 2, 30)
    _food(test_db, 2, 27)  # второй день первой недели
    _event(test_db, 3, "onboarding_started", 30)
    _food(test_db, 3, 27)  # позже первых суток, один день
    _event(test_db, 4, "onboarding_started", 0)  # только что пришёл
    _food(test_db, 5, 60)
    _food(test_db, 5, 1)  # вернулся после долгой паузы
    funnel = _growth(test_db)["funnel"]
    assert (funnel["activated_24h"], funnel["had_day"]) == (1, 2)
    assert (funnel["repeated_week1"], funnel["had_week"]) == (1, 2)
    assert funnel["resurrected"] == 1


def test_first_question_uses_onboarding_step(test_db):
    from database.models import User as U

    for uid, step in ((2, "goal"), (3, "sex"), (4, "done")):
        test_db.add(U(telegram_id=uid, first_name="x", cohort="external", onboarding_step=step))
        _event(test_db, uid, "onboarding_started", 5)
    assert _growth(test_db)["funnel"]["passed_first_question"] == 2


def test_short_pause_is_not_a_comeback(test_db):
    _user(test_db, 2)
    _food(test_db, 2, 12)
    _food(test_db, 2, 2)
    assert _growth(test_db)["funnel"]["resurrected"] == 0
