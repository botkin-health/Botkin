"""Регрессии по внешнему ревью расчётов здоровья и добавок (28.12.2026).

Все значения синтетические. По одному блоку на находку: единицы из бланка, аллергии
в советах /day, доза при миграции, кардиориск без статуса курения, креатин и дата
анализа, утренняя/вечерняя доза, транзакция «добавка + еда», окно TDEE, цель в /week.
"""

import re
from datetime import date, time, timedelta
from unittest.mock import patch

import pytest

from core.health.doc_to_blood_test import build_blood_test_row, build_blood_test_rows
from core.health.kb_schema import to_canonical

UID = 1001
STORED = "2026-07-25_a1b2c3d4.pdf"


# ── №1. Единицы показателей из бланка ────────────────────────────────────────


def _canon_from_doc(values, units):
    res = build_blood_test_row(
        {"date": "2026-04-13", "doc_kind": "lab_panel", "values": values, "units": units},
        stored_name=STORED,
        user_id=UID,
    )
    assert res.row is not None, res.reason
    return to_canonical(res.row["values"])[0]


def test_glucose_mgdl_without_hemoglobin_is_converted():
    canon = _canon_from_doc({"glucose": 90}, {"glucose": "мг/дл"})
    assert canon["glucose"] == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize(
    "key,value,unit,canon_key,expected",
    [
        ("LDL", 116, "mg/dL", "LDL", 3.0),
        ("creatinine", 1.0, "mg/dL", "creatinine", 88.4),
        ("uric_acid", 0.3, "ммоль/л", "uric_acid", 300),
        ("lipoprotein_a", 30, "мг/дл", "lipoprotein_a", 0.3),
        ("ApoB", 90, "mg/dl", "ApoB", 0.9),
        ("vitamin_B12", 300, "пмоль/л", "vitamin_B12", 406.6),
        ("folic_acid", 20, "нмоль/л", "folic_acid", 8.83),
        ("vitamin_D", 75, "нмоль/л", "vitamin_D", 30.05),
        ("magnesium", 2.0, "мг/дл", "magnesium", 0.823),
        ("zinc", 85, "мкг/дл", "zinc", 13.0),
        ("cortisol", 12, "мкг/дл", "cortisol", 331),
        ("insulin", 60, "пмоль/л", "insulin", 8.64),
        ("glucose", 5.1, "ммоль/л", "glucose", 5.1),
        ("ALT", 22, "Ед/л", "ALT", 22),
        ("HbA1c", 5.4, "%", "HbA1c", 5.4),
        ("lymphocytes", 30, "% (отн.)", "lymphocytes", 30),
    ],
)
def test_marker_unit_survives_doc_import(key, value, unit, canon_key, expected):
    canon = _canon_from_doc({key: value}, {key: unit})
    assert canon[canon_key] == pytest.approx(expected, rel=0.005)


def test_unit_inside_string_value_is_used():
    canon = _canon_from_doc({"glucose": "90 мг/дл"}, {})
    assert canon["glucose"] == pytest.approx(5.0, abs=0.01)


def test_incompatible_unit_is_not_shown_as_canonical():
    """Lp(a) в нмоль/л в г/л не переводится: 75 нмоль/л — не 75 г/л."""
    canon = _canon_from_doc({"lipoprotein_a": 75, "LDL": 3.0}, {"lipoprotein_a": "нмоль/л", "LDL": "ммоль/л"})
    assert "lipoprotein_a" not in canon
    assert canon["LDL"] == 3.0


def test_series_rows_keep_units():
    """Сводная таблица: общая единица и своя единица строки доезжают до каждой даты."""
    doc = {
        "doc_kind": "lab_panel",
        "units": {"glucose": "мг/дл"},
        "series": [
            {"date": "2026-01-10", "values": {"glucose": 90, "LDL": 116}, "units": {"LDL": "мг/дл"}},
            {"date": "2026-02-10", "values": {"glucose": 99}},
        ],
    }
    rows = build_blood_test_rows(doc, stored_name=STORED, user_id=UID).rows
    canon = [to_canonical(r["values"])[0] for r in rows]
    assert canon[0]["glucose"] == pytest.approx(5.0, abs=0.01)
    assert canon[0]["LDL"] == pytest.approx(3.0, abs=0.01)
    assert canon[1]["glucose"] == pytest.approx(5.5, abs=0.01)


# ── №2. Аллергии в советах /day ──────────────────────────────────────────────

FOODS = ("креветк", "белок яйца", "грудк", "треск", "творог", "тунец", "протеин на воде")


def _advice(kcal, protein, allergies):
    from core.health.nutrition_targets import check_feasibility

    return check_feasibility(kcal, protein, allergies=allergies).lower()


def test_shrimp_allergy_removes_shrimp_keeps_others():
    text = _advice(100, 20, ["Аллергия на креветки"])
    assert "креветк" not in text
    assert "грудк" in text


@pytest.mark.parametrize(
    "allergies,banned",
    [
        (["морепродукты"], ("креветк", "треск", "тунец")),
        (["рыба"], ("треск", "тунец")),
        (["непереносимость лактозы"], ("творог", "протеин на воде")),
        (["белок коровьего молока"], ("творог", "протеин на воде")),
        (["яйца; курица"], ("белок яйца", "грудк")),
    ],
)
@pytest.mark.parametrize("kcal,protein", [(100, 20), (100, 60)])
def test_known_allergy_filters_both_messages(allergies, banned, kcal, protein):
    text = _advice(kcal, protein, allergies)
    for food in banned:
        assert food not in text


@pytest.mark.parametrize("allergies", [["поллиноз"], ["креветки и что-то ещё"], ["молоко", "непонятно"]])
@pytest.mark.parametrize("kcal,protein", [(100, 20), (100, 60)])
def test_unclear_allergy_names_no_product(allergies, kcal, protein):
    text = _advice(kcal, protein, allergies)
    assert not any(food in text for food in FOODS)


@pytest.mark.parametrize("allergies", [None, [], ["нет"], ["не выявлено"]])
def test_no_allergy_keeps_advice(allergies):
    assert "креветк" in _advice(100, 20, allergies)


class _Msg:
    def __init__(self, text):
        self.text = text
        self.from_user = type("U", (), {"id": UID, "first_name": "Тест"})()
        self.answers = []

    async def answer(self, text, **_kw):
        self.answers.append(text)


@pytest.mark.asyncio
async def test_day_command_respects_allergy(mock_session_local):
    """Сквозной /day: 100 ккал и 20 г белка осталось, аллергия на креветки во втором ключе профиля."""
    from database.models import User
    from handlers import commands

    db = mock_session_local
    db.add(
        User(
            telegram_id=UID,
            first_name="Тест",
            onboarding_data={"allergies": ["молоко"], "food_allergies": "креветки"},
        )
    )
    db.commit()

    class _Totals:
        calories, protein, fats, carbs, fiber, water_ml = 1900, 100, 50, 200, 0, 0

    stats = {
        "totals": _Totals(),
        "targets": {"calories": 2000, "protein": 120, "fats": 60, "carbs": 200, "goal_pct": -15},
        "remaining": {"calories": 100, "protein": 20, "fats": 10, "carbs": 0},
    }
    service = type("S", (), {"get_day_stats": lambda self, d: stats})()
    msg = _Msg("/day")
    with (
        patch("services.nutrition_service.get_nutrition_service", return_value=service),
        patch.object(commands, "sync_today_garmin", return_value=(0, "ok")),
    ):
        await commands.cmd_day(msg, user_id=UID)
    text = msg.answers[-1].lower()
    assert "нужно наедать белок" in text, text
    assert "креветк" not in text


# ── №4. Доза при просмотре расписания ────────────────────────────────────────


def _add_schedule(db, supplements):
    from database.models import User, UserSettings

    db.add(User(telegram_id=UID, first_name="Тест"))
    db.add(UserSettings(user_id=UID, supplements=supplements))
    db.commit()


def test_viewing_schedule_keeps_long_dose(mock_session_local):
    from core.health.supplements import SupplementService
    from database.models import UserSettings

    db = mock_session_local
    _add_schedule(db, [{"name": "Магний", "slot": "evening", "dose": "500 мг через день"}])
    text = SupplementService(UID).get_detailed_schedule()
    db.expire_all()
    stored = db.query(UserSettings).filter_by(user_id=UID).one().supplements
    assert stored[0]["dose"] == "500 мг через день"
    assert "500 мг через день" in text


# ── №5. Кардиориск без статуса курения ───────────────────────────────────────

RISK = dict(age=60, sex="male", sbp_mmhg=120, tchol_mmolL=6.0, hdl_mmolL=1.3)


@pytest.mark.parametrize("status", [None, "", "мусор"])
def test_unknown_smoking_gives_no_category(status):
    from core.health.cv_risk import build_cv_risk_panels

    score2, ascvd = build_cv_risk_panels(**RISK, smoking_status=status)
    for panel in (score2, ascvd):
        assert panel["available"] is False
        assert "category" not in panel and "risk_pct" not in panel
        assert "курени" in panel["no_data_reason"]


@pytest.mark.parametrize(
    "status,smoking",
    [("never", False), ("former", False), ("former_lt1", False), ("current", True), ("occasional", True)],
)
def test_known_smoking_status_is_used(status, smoking):
    from core.health.cv_risk import build_cv_risk_panels

    score2, ascvd = build_cv_risk_panels(**RISK, smoking_status=status)
    assert score2["available"] and ascvd["available"]
    assert score2["inputs"]["smoking"] is smoking and ascvd["inputs"]["smoking"] is smoking


def test_calculators_refuse_unknown_smoking():
    from core.health.cv_risk import calc_ascvd_lifetime, calc_score2

    assert calc_score2(**RISK, smoking=None) is None
    assert calc_ascvd_lifetime(**RISK, smoking=None) is None


@pytest.mark.parametrize("age", [45, 60, 69])
@pytest.mark.parametrize("smoking", [False, True])
@pytest.mark.parametrize("sbp,tchol", [(110, 4.0), (125, 5.5), (165, 8.0)])
def test_risk_text_never_prescribes_drugs(age, smoking, sbp, tchol):
    from core.health.cv_risk import calc_ascvd_lifetime, calc_score2

    kw = dict(age=age, sex="male", smoking=smoking, sbp_mmhg=sbp, tchol_mmolL=tchol, hdl_mmolL=1.3)
    for result in (calc_score2(**kw), calc_ascvd_lifetime(**kw)):
        text = result["interpretation"].lower()
        assert "статин" not in text and "показан" not in text
        assert "врач" in text


# ── №6. Креатин и дата анализа ───────────────────────────────────────────────

TEST_DAY = date(2026, 5, 20)


def _log_creatine(db, day):
    from database.crud import create_supplement_log

    create_supplement_log(db, user_id=UID, date=day, time=time(9, 0), supplement_name="креатин", dosage="5 г")


@pytest.mark.parametrize("offset", [0, 1, 30])
def test_creatine_after_blood_draw_does_not_flag_it(test_db, offset):
    from core.health.supplements import check_lab_artefacts_for_user

    _log_creatine(test_db, TEST_DAY + timedelta(days=offset))
    assert check_lab_artefacts_for_user(test_db, UID, {"creatinine": TEST_DAY.isoformat()}) == {}


def test_creatine_before_blood_draw_flags_it(test_db):
    from core.health.supplements import check_lab_artefacts_for_user

    _log_creatine(test_db, TEST_DAY - timedelta(days=3))
    _log_creatine(test_db, TEST_DAY + timedelta(days=3))
    art = check_lab_artefacts_for_user(test_db, UID, {"creatinine": TEST_DAY.isoformat()})["creatine"]
    assert art["last_date"] == (TEST_DAY - timedelta(days=3)).isoformat()
    assert art["doses_in_window"] == 1
    # Числовой поправки нет: коэффициент ничем не подтверждён.
    assert "correction_factor" not in art["affects"]["creatinine"]
    assert "0.78" not in art["affects"]["creatinine"]["explanation"]


@pytest.mark.parametrize("marker_date", [None, "", "—"])
def test_creatine_without_test_date_is_not_flagged(test_db, marker_date):
    from core.health.supplements import check_lab_artefacts_for_user

    _log_creatine(test_db, date.today() - timedelta(days=1))
    assert check_lab_artefacts_for_user(test_db, UID, {"creatinine": marker_date}) == {}


def test_creatine_long_before_blood_draw_is_not_flagged(test_db):
    from core.health.supplements import check_lab_artefacts_for_user

    _log_creatine(test_db, TEST_DAY - timedelta(days=15))
    assert check_lab_artefacts_for_user(test_db, UID, {"creatinine": TEST_DAY.isoformat()}) == {}


# ── №9. Один приём закрывает одну дозу ───────────────────────────────────────

TWICE = [
    {"name": "Магний", "slot": "morning_with", "dose": "200 мг"},
    {"name": "Магний", "slot": "evening", "dose": "200 мг"},
]


def _marks(db, plan, logs):
    from core.health.supplements import SupplementService
    from database.crud import create_supplement_log

    _add_schedule(db, plan)
    for name, t in logs:
        create_supplement_log(db, user_id=UID, date=TEST_DAY, time=t, supplement_name=name)
    text = SupplementService(UID).get_detailed_schedule(for_date=TEST_DAY.isoformat())
    return "".join(re.findall("[✅⬜]", text))


@pytest.mark.parametrize(
    "logs,expected",
    [
        ([], "⬜⬜"),
        ([("Магний", time(8, 0))], "✅⬜"),
        ([("Магний", time(20, 0))], "⬜✅"),
        ([("Магний", time(8, 0)), ("Магний", time(20, 0))], "✅✅"),
        # два приёма подряд утром — всё равно две дозы
        ([("Магний", time(8, 0)), ("Магний", time(9, 0))], "✅✅"),
        # записи без времени считаются: одна — одна доза, две — обе
        ([("Магний", None)], "✅⬜"),
        ([("Магний", None), ("Магний", None)], "✅✅"),
        ([("Магний", None), ("Магний", time(20, 0))], "✅✅"),
        # явная пометка в названии важнее часов
        ([("Магний (Вечер)", time(8, 0))], "⬜✅"),
    ],
)
def test_one_intake_closes_one_dose(mock_session_local, logs, expected):
    assert _marks(mock_session_local, TWICE, logs) == expected


def test_named_slots_are_matched(mock_session_local):
    plan = [
        {"name": "Plant Sterols (Утро)", "slot": "morning_with", "dose": "1"},
        {"name": "Plant Sterols (Вечер)", "slot": "evening", "dose": "1"},
    ]
    assert _marks(mock_session_local, plan, [("Plant Sterols (Утро)", time(21, 0))]) == "✅⬜"


@pytest.mark.parametrize("t", [None, time(8, 0), time(22, 0)])
def test_single_dose_is_closed_at_any_time(mock_session_local, t):
    plan = [{"name": "Магний", "slot": "evening", "dose": "1"}]
    assert _marks(mock_session_local, plan, [("магний", t)]) == "✅"


def test_combo_intake_still_closes_different_supplements(mock_session_local):
    plan = [
        {"name": "Витамин D3", "slot": "morning_with", "dose": "1"},
        {"name": "K2", "slot": "morning_with", "dose": "1"},
    ]
    assert _marks(mock_session_local, plan, [("Витамин D3 + K2", None)]) == "✅✅"


# ── №10. Добавка и её еда — одна транзакция ──────────────────────────────────


def _counts(db):
    from database.models import NutritionLog, SupplementLog

    db.expire_all()
    return db.query(SupplementLog).count(), db.query(NutritionLog).count()


def test_failed_food_mirror_leaves_no_supplement(mock_session_local):
    from core.health import supplements as s

    db = mock_session_local
    _add_schedule(db, [])
    with patch.object(s, "create_nutrition_log", side_effect=RuntimeError("сбой записи еды")):
        assert s.save_supplements(["Магний", "Псиллиум"], UID) is False
    assert _counts(db) == (0, 0)
    assert s.save_supplements(["Магний", "Псиллиум"], UID) is True
    assert _counts(db) == (2, 1)


def test_two_mirrored_names_in_one_message_are_saved(mock_session_local):
    """Оба имени — один и тот же «Whey (БАД)»: уникальный ключ еды не должен ронять всю пачку."""
    from core.health.supplements import save_supplements

    db = mock_session_local
    _add_schedule(db, [])
    assert save_supplements(["Whey", "Протеин"], UID) is True
    assert _counts(db) == (2, 2)


@pytest.mark.asyncio
async def test_miniapp_take_is_atomic(mock_session_local):
    from core.health import supplements as s
    from webhook import supplements_api as api

    db = mock_session_local
    _add_schedule(db, [{"name": "Псиллиум", "slot": "evening", "dose": "2 ч.л."}])
    payload = api.SupplementTakePayload(date=TEST_DAY.isoformat(), name="Псиллиум")
    with patch.object(api, "SessionLocal", return_value=db):
        with patch.object(s, "create_nutrition_log", side_effect=RuntimeError("сбой")):
            with pytest.raises(RuntimeError):
                await api.take_supplement(payload, tg_user={"id": UID})
        db.rollback()
        assert _counts(db) == (0, 0)
        assert (await api.take_supplement(payload, tg_user={"id": UID}))["status"] == "created"
    assert _counts(db) == (1, 1)


# ── №11. Питание и вес — за один период ──────────────────────────────────────


def test_tdee_refuses_intake_outside_weighings():
    from core.health.adaptive_tdee import compute_adaptive_tdee

    start = date(2026, 3, 1)
    intake = {start + timedelta(days=i): 2000 for i in range(21)}
    weights = [(start + timedelta(days=27), 80.0), (start + timedelta(days=41), 81.0)]
    assert compute_adaptive_tdee(intake, weights, start + timedelta(days=41)) is None


def test_tdee_ignores_intake_before_first_weighing():
    from core.health.adaptive_tdee import compute_adaptive_tdee

    start = date(2026, 3, 1)
    intake = {start + timedelta(days=i): (3000 if i < 14 else 2000) for i in range(42)}
    weights = [(start + timedelta(days=14), 80.0), (start + timedelta(days=41), 80.0)]
    r = compute_adaptive_tdee(intake, weights, start + timedelta(days=41))
    assert r["tdee"] == 2000


# ── №12. Процент цели в /week ────────────────────────────────────────────────


async def _week_text(db, goal_pct, consumed):
    from database.models import User, UserSettings
    from handlers import commands

    db.add(User(telegram_id=UID, first_name="Тест"))
    if goal_pct is not None:
        db.add(UserSettings(user_id=UID, calorie_goal_pct=goal_pct))
    db.commit()
    weekly = {
        "totals": {"calories": consumed * 7, "avg_tdee": 2000, "avg_bmr": 1600, "avg_active_cal": 400},
        "days_with_data": 7,
        "recommendations": [],
    }
    msg = _Msg("/week")
    with patch.object(commands, "analyze_weekly_nutrition", return_value=weekly):
        await commands.cmd_week(msg, user_id=UID)
    return msg.answers[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("goal,consumed,target", [(10, 2200, 2200), (0, 2000, 2000), (-20, 1600, 1600)])
async def test_week_uses_user_goal(mock_session_local, goal, consumed, target):
    text = await _week_text(mock_session_local, goal, consumed)
    assert f"{target} ккал" in text
    assert "1700" not in text
    assert "✅" in text and "Дефицита нет" not in text


@pytest.mark.asyncio
async def test_week_gain_goal_not_reached(mock_session_local):
    text = await _week_text(mock_session_local, 10, 1900)
    assert "✅" not in text
    assert "~300 ккал в день больше" in text


@pytest.mark.asyncio
async def test_week_without_settings_uses_default_goal(mock_session_local):
    text = await _week_text(mock_session_local, None, 1700)
    assert "дефицит 15%" in text and "1700 ккал" in text and "✅" in text
