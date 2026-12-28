"""Тесты extract_date_from_text — относительная/явная дата в тексте еды.

Прецедент 30.05.2026: «Обед вчера: …» не распознавал дату → запись на сегодня.
"""

from datetime import datetime, timedelta, timezone

import pytest
from handlers.text import extract_date_from_text
from support.clock import freeze

MSK = timezone(timedelta(hours=3))


@pytest.fixture(autouse=True)
def _fixed_today():
    """Часы стоят: год у «29 января» зависит от сегодняшнего дня (дата не дальше
    30 дней вперёд, иначе прошлый год), и с 30 декабря тесты падали бы сами."""
    with freeze("2026-11-20 12:00"):
        yield


def _ago(days: int) -> str:
    return (datetime.now(MSK) - timedelta(days=days)).strftime("%Y-%m-%d")


def test_vchera_midstring_keeps_prefix():
    """«Обед вчера: рыбные шарики» → вчера, без слова 'вчера', еда сохранена."""
    date_str, clean = extract_date_from_text("Обед вчера: рыбные шарики")
    assert date_str == _ago(1)
    assert "вчера" not in clean.lower()
    assert "рыбные шарики" in clean.lower()
    assert "обед" in clean.lower()  # префикс не потерян


def test_vchera_at_start():
    date_str, clean = extract_date_from_text("вчера ужин: омлет")
    assert date_str == _ago(1)
    assert "вчера" not in clean.lower()
    assert "омлет" in clean.lower()


def test_pozavchera():
    date_str, clean = extract_date_from_text("позавчера обед")
    assert date_str == _ago(2)
    assert "позавчера" not in clean.lower()


def test_month_name_still_works():
    """Регрессия: «29 мая ужин» уже работал — не сломать."""
    date_str, clean = extract_date_from_text("ужин 29 мая: салат")
    assert date_str is not None
    assert date_str.endswith("-05-29")
    assert "салат" in clean.lower()


def test_dd_mm_still_works():
    """Регрессия: DD.MM."""
    date_str, clean = extract_date_from_text("15.03 завтрак")
    assert date_str is not None
    assert date_str.endswith("-03-15")
    assert "завтрак" in clean.lower()


def test_no_date_returns_none():
    date_str, clean = extract_date_from_text("омлет 300 ккал")
    assert date_str is None
    assert clean == "омлет 300 ккал"


# Кейсы перенесены из tests/test_date_extraction.py (файл печатал ✅/❌ без
# единого assert — физически не мог упасть; удалён при аудите 11.06.2026).


@pytest.mark.parametrize(
    "text, expected_date, expected_clean",
    [
        # Абсолютная дата ПЕРЕД названием приёма (классика)
        ("29 января: каша", "2026-01-29", "каша"),
        ("29-го января обед: суп", "2026-01-29", "обед: суп"),
        # Регрессия: название приёма ПЕРЕД датой (исходный баг)
        ("ужин 19-е апреля: сыр и тунец", "2026-04-19", "ужин сыр и тунец"),
        ("завтрак 19-го апреля: омлет", "2026-04-19", "завтрак омлет"),
        ("обед 19 апреля: суп", "2026-04-19", "обед суп"),
    ],
)
def test_absolute_dates(text, expected_date, expected_clean):
    date_str, clean = extract_date_from_text(text)
    assert date_str == expected_date
    assert clean == expected_clean


@pytest.mark.parametrize(
    "today, text, expected_date",
    [
        ("2027-01-01 00:10", "вчера обед", "2026-12-31"),
        ("2027-01-01 12:00", "позавчера обед", "2026-12-30"),
        ("2027-01-01 12:00", "31 декабря ужин", "2026-12-31"),
        ("2027-01-01 12:00", "31.12 ужин", "2026-12-31"),
        ("2026-12-29 12:00", "29 января обед", "2026-01-29"),  # 31 день вперёд — это прошлый январь
        ("2026-12-30 12:00", "29 января обед", "2027-01-29"),  # 30 дней — уже план на будущее
        ("2027-03-01 12:00", "вчера обед", "2027-02-28"),
        ("2028-03-01 12:00", "вчера обед", "2028-02-29"),
    ],
)
def test_dates_around_year_and_month_boundary(today, text, expected_date):
    with freeze(today):
        assert extract_date_from_text(text)[0] == expected_date


def test_english_yesterday():
    date_str, clean = extract_date_from_text("yesterday breakfast")
    assert date_str == _ago(1)
    assert clean == "breakfast"


def test_no_date_passthrough():
    assert extract_date_from_text("Просто текст") == (None, "Просто текст")
    assert extract_date_from_text("Сегодня ужин") == (None, "Сегодня ужин")


# --- Эвристика «вечером → вчера» (F-004, 02.07.2026) -------------------------


def _tz_with_local_hour(hour: int) -> timezone:
    """Фиксированный offset-tz, в котором СЕЙЧАС локально ~hour часов."""
    utc_hour = datetime.now(timezone.utc).hour
    return timezone(timedelta(hours=(hour - utc_hour) % 24))


def test_evening_marker_in_the_morning_means_yesterday():
    tz = _tz_with_local_hour(8)  # у юзера утро
    date_str, clean = extract_date_from_text("Я вечером ещё 500 мл кефира выпила", user_tz=tz)
    assert date_str == (datetime.now(tz) - timedelta(days=1)).strftime("%Y-%m-%d")
    assert "кефира" in clean


def test_evening_marker_in_the_evening_stays_today():
    tz = _tz_with_local_hour(20)  # у юзера вечер — «вечером» это сегодня
    assert extract_date_from_text("вечером съел салат", user_tz=tz) == (None, "вечером съел салат")


def test_evening_marker_with_segodnya_stays_today():
    tz = _tz_with_local_hour(8)
    text = "сегодня вечером буду есть рыбу"
    assert extract_date_from_text(text, user_tz=tz) == (None, text)


# --- Явное вечернее время, отправленное после полуночи (#629) -----------------


def _yesterday(tz) -> str:
    return (datetime.now(tz) - timedelta(days=1)).strftime("%Y-%m-%d")


def test_explicit_evening_time_after_midnight_means_yesterday():
    tz = _tz_with_local_hour(1)
    text = "ел это в 23:00, сэндвич с тунцом"
    assert extract_date_from_text(text, user_tz=tz) == (_yesterday(tz), text)


def test_explicit_time_after_midnight_hour_form():
    tz = _tz_with_local_hour(2)
    assert extract_date_from_text("в 9 вечера паста", user_tz=tz)[0] == _yesterday(tz)


def test_explicit_morning_time_at_night_stays_today():
    tz = _tz_with_local_hour(2)  # «в 4:30» — ранний сегодняшний час, не вчерашний вечер
    assert extract_date_from_text("в 4:30 перекус", user_tz=tz) == (None, "в 4:30 перекус")


def test_explicit_past_time_at_night_stays_today():
    tz = _tz_with_local_hour(3)
    assert extract_date_from_text("в 0:30 кефир", user_tz=tz) == (None, "в 0:30 кефир")


def test_explicit_evening_time_with_segodnya_stays_today():
    tz = _tz_with_local_hour(1)
    text = "сегодня в 23:00 ужин"
    assert extract_date_from_text(text, user_tz=tz) == (None, text)


def test_explicit_evening_time_in_daytime_stays_today():
    tz = _tz_with_local_hour(14)  # днём «в 18:00» — сегодняшний вечер (или план)
    assert extract_date_from_text("в 18:00 ужин", user_tz=tz) == (None, "в 18:00 ужин")


# ── «1/2 банана» — порция, «1/2 обед» — дата ─────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "1/2 банана",
        "1/2 авокадо и яйцо",
        "3/4 пачки творога",
        "1/3 пиццы 150 г",
        "1/2 обеда",
        "2/3 стакана кефира",
    ],
)
def test_fraction_before_food_is_not_a_date(text):
    assert extract_date_from_text(text) == (None, text)


def test_fraction_survives_relative_date():
    assert extract_date_from_text("вчера 1/2 банана") == (_ago(1), "1/2 банана")


@pytest.mark.parametrize(
    "text, day_month, clean",
    [
        ("12/11 обед", "11-12", "обед"),
        ("1/2 обед", "02-01", "обед"),
        ("1/2 Обед: суп", "02-01", "Обед: суп"),
        ("1/2: суп", "02-01", "суп"),
        ("1/2", "02-01", ""),
        ("1/2 съел суп", "02-01", "съел суп"),
        ("1/2 на завтрак каша", "02-01", "на завтрак каша"),
        ("1/2 утром каша", "02-01", "утром каша"),
        ("1/2 давление 120/80", "02-01", "давление 120/80"),
        ("1/2 120/80", "02-01", "120/80"),
        ("01/02 суп", "02-01", "суп"),
        ("01.02 суп", "02-01", "суп"),
        ("1.2 суп", "02-01", "суп"),
        ("5/6 суп", "06-05", "суп"),
    ],
)
def test_slash_date_stays_a_date(text, day_month, clean):
    date_str, clean_text = extract_date_from_text(text)
    assert date_str is not None and date_str[5:] == day_month
    assert clean_text == clean
