"""Норма калорий без носимых устройств: анкета, дневник и /day дают одно число.

Раньше дневник брал для всех 2150 ккал, /day — «обмен + 250» и всегда −15%,
а анкета считала по ответам: новичок видел 1688, а через минуту 1828.
"""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "telegram-bot"))

from core.health.caloric_budget import format_budget_line, get_daily_budget  # noqa: E402
from core.health.quiz_tdee import estimate_quiz_tdee  # noqa: E402
from database.models import ActivityLog, User, UserSettings, Weight  # noqa: E402

UID = 555001


def _person(db, goal_pct=-15, sex="female", weight=70.0, level="light", mult=1.375, **user_kw):
    data = {
        "sex": sex,
        "age": 35,
        "height_cm": 168,
        "weight_kg": weight,
        "activity_level": level,
        "activity_multiplier": mult,
        "goal_pct": goal_pct,
    }
    fields = dict(
        telegram_id=UID,
        first_name="Т",
        sex=sex,
        height_cm=168,
        birth_date=date(date.today().year - 35, 1, 1),
        onboarding_data=data,
    )
    fields.update(user_kw)
    user = User(**fields)
    db.add(user)
    db.flush()
    db.add(UserSettings(user_id=UID, calorie_goal_pct=goal_pct, activity_level=level))
    db.add(Weight(user_id=UID, measured_at=datetime.now(timezone.utc), weight=weight, source="onboarding"))
    db.commit()
    return user


def _budget(db, back=0):
    with (
        patch("database.SessionLocal", return_value=db),
        patch("core.health.caloric_budget.get_user_tz", return_value=timezone.utc),
        patch.object(db, "close"),
    ):
        return get_daily_budget(UID, datetime.now(timezone.utc).date() - timedelta(days=back))


def _day(db, back=0):
    from services.nutrition_service import NutritionService

    with (
        patch("services.nutrition_service.SessionLocal", return_value=db),
        patch("database.SessionLocal", return_value=db),
        patch("core.health.caloric_budget.get_user_tz", return_value=timezone.utc),
        patch("core.infra.tz.get_user_tz", return_value=timezone.utc),
        patch.object(db, "close"),
    ):
        return NutritionService(user_id=UID).get_day_stats(datetime.now(timezone.utc).date() - timedelta(days=back))


@pytest.mark.parametrize("goal_pct", [-15, 0, 10])
@pytest.mark.parametrize("sex", ["female", "male"])
@pytest.mark.parametrize("level,mult", [("sedentary", 1.2), ("high", 1.725)])
def test_quiz_diary_and_day_agree(test_db, goal_pct, sex, level, mult):
    from handlers.onboarding import _compute_goal

    user = _person(test_db, goal_pct=goal_pct, sex=sex, level=level, mult=mult)
    quiz = _compute_goal(user.onboarding_data, user)
    user.bmr = float(quiz["bmr"])  # так делает анкета
    test_db.commit()

    budget = _budget(test_db)
    assert budget["target"] == quiz["goal_kcal"]
    assert budget["bmr_source"] == "quiz"
    assert budget["bmr_avg"] == quiz["bmr"]
    assert _day(test_db)["targets"]["calories"] == quiz["goal_kcal"]


def test_norm_follows_latest_weight(test_db):
    _person(test_db)
    before = _budget(test_db)["target"]
    test_db.add(
        Weight(user_id=UID, measured_at=datetime.now(timezone.utc) + timedelta(minutes=1), weight=60.0, source="manual")
    )
    test_db.commit()
    assert _budget(test_db)["target"] == pytest.approx(before - 100 * 1.375 * 0.85, abs=1)


def test_unknown_answers_keep_default(test_db):
    """Пол не указан явно (users.sex по умолчанию male) — не додумываем."""
    user = _person(test_db, sex="male")
    user.onboarding_data = {k: v for k, v in user.onboarding_data.items() if k != "sex"}
    test_db.commit()
    assert estimate_quiz_tdee(test_db, user) is None
    b = _budget(test_db)
    assert (b["bmr_source"], b["target"]) == ("default", round(2150 * 0.85))


def test_wearable_wins_over_quiz(test_db):
    _person(test_db)
    today = datetime.now(timezone.utc).date()
    for i in range(1, 8):
        test_db.add(
            ActivityLog(
                user_id=UID,
                date=today - timedelta(days=i),
                total_calories=2600,
                bmr_calories=1500,
                active_calories=1100,
                source="garmin",
            )
        )
    test_db.commit()
    b = _budget(test_db)
    assert (b["bmr_source"], b["target"]) == ("garmin", round(2600 * 0.85))


def test_setup_calories_wins_over_quiz_everywhere(test_db):
    """/setup_calories (обмен + активные вручную) важнее анкеты и в /day, и в дневнике."""
    _person(test_db, goal_pct=0, bmr=1700.0, avg_active_calories=300.0)
    b = _budget(test_db)
    assert (b["bmr_source"], b["target"]) == ("manual", 2000)
    assert _day(test_db)["targets"]["calories"] == 2000


@pytest.mark.parametrize("goal_pct", [-15, 0, 10])
@pytest.mark.parametrize("back", [0, 1])
def test_day_respects_goal_with_wearable(test_db, goal_pct, back):
    """С часами /day всегда вычитал 15%, какую бы цель человек ни выбрал."""
    _person(test_db, goal_pct=goal_pct, bmr=1400.0)
    today = datetime.now(timezone.utc).date()
    for i in range(1, 8):
        test_db.add(
            ActivityLog(
                user_id=UID,
                date=today - timedelta(days=i),
                total_calories=2600,
                bmr_calories=1500,
                active_calories=1100,
                source="garmin",
            )
        )
    test_db.commit()
    targets = _day(test_db, back)["targets"]
    assert targets["calories"] == round(2600 * (1 + goal_pct / 100))
    assert targets["goal_pct"] == goal_pct


@pytest.mark.parametrize("goal_pct", [-15, 0, 10])
def test_day_equals_diary_without_quiz(test_db, goal_pct):
    """Анкета неполная: в /day та же цифра, что в дневнике, а не 1402 на всех."""
    user = _person(test_db, goal_pct=goal_pct)
    user.height_cm = None
    user.onboarding_data = {"goal_pct": goal_pct}
    test_db.commit()
    b = _budget(test_db)
    assert b["bmr_source"] == "default"
    assert _day(test_db)["targets"]["calories"] == b["target"]


def test_quiz_norm_is_not_labelled_average(test_db):
    _person(test_db)
    budget = _budget(test_db)
    with (
        patch("core.health.caloric_budget.get_daily_budget", return_value=budget),
        patch("core.health.caloric_budget.get_user_tz", return_value=timezone.utc),
    ):
        assert "среднее" not in format_budget_line(UID)


@pytest.mark.parametrize("quiz_filled", [True, False])
def test_past_day_without_wearable_is_not_incomplete(test_db, quiz_filled):
    """Часов нет — «данные с часов неполные» писать нельзя, и «факта дня» тоже нет."""
    user = _person(test_db)
    if not quiz_filled:
        user.height_cm = None
        user.onboarding_data = {}
        test_db.commit()
    b = _budget(test_db, back=1)
    assert b["data_incomplete"] is False
    assert b["from_day_fact"] is False
    assert _day(test_db, back=1)["from_day_fact"] is False


def _garmin_days(db, first, last):
    today = datetime.now(timezone.utc).date()
    for i in range(first, last + 1):
        db.add(
            ActivityLog(
                user_id=UID,
                date=today - timedelta(days=i),
                total_calories=2600,
                bmr_calories=1500,
                active_calories=1100,
                source="garmin",
            )
        )
    db.commit()


def test_past_day_with_wearable_gap_stays_incomplete(test_db):
    """Часы есть, но вчера не синхронизировались — предупреждение остаётся."""
    _person(test_db)
    _garmin_days(test_db, 2, 8)
    b = _budget(test_db, back=1)
    assert (b["data_incomplete"], b["from_day_fact"]) == (True, False)
    b = _budget(test_db, back=2)
    assert (b["data_incomplete"], b["from_day_fact"]) == (False, True)


def test_incomplete_label_does_not_name_garmin(test_db):
    """Часы бывают не только Garmin: Apple Health даёт те же данные."""
    _person(test_db)
    _garmin_days(test_db, 2, 8)
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    budget = _budget(test_db, back=1)
    with (
        patch("core.health.caloric_budget.get_daily_budget", return_value=budget),
        patch("core.health.caloric_budget.get_user_tz", return_value=timezone.utc),
    ):
        line = format_budget_line(UID, yesterday)
    assert "Garmin" not in line
    assert "данные с часов" in line.lower()
