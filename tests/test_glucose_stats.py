"""Расчёт статистики глюкозы: TIR / avg / std (#96)."""

from datetime import datetime, timedelta, timezone

import pytest

from core.health.glucose_stats import compute_glucose_stats, glucose_coverage_pct


def test_empty():
    assert compute_glucose_stats([]) == {"count": 0}


def test_all_in_range():
    # Все в целевом диапазоне 3.9–10.0 → TIR 100%.
    stats = compute_glucose_stats([5.0, 6.0, 7.0, 8.0])
    assert stats["count"] == 4
    assert stats["avg"] == 6.5
    assert stats["min"] == 5.0
    assert stats["max"] == 8.0
    assert stats["tir_pct"] == 100.0
    assert stats["below_pct"] == 0.0
    assert stats["above_pct"] == 0.0


def test_mixed_ranges():
    # 1 ниже (3.0), 2 в диапазоне (5,9), 1 выше (12) → 25/50/25.
    stats = compute_glucose_stats([3.0, 5.0, 9.0, 12.0])
    assert stats["below_pct"] == 25.0
    assert stats["tir_pct"] == 50.0
    assert stats["above_pct"] == 25.0


def test_boundaries_inclusive():
    # Границы 3.9 и 10.0 считаются в диапазоне (consensus ADA/EASD).
    stats = compute_glucose_stats([3.9, 10.0])
    assert stats["tir_pct"] == 100.0


def test_std_zero_for_constant():
    stats = compute_glucose_stats([6.0, 6.0, 6.0])
    assert stats["std"] == 0.0


# ── Время в диапазоне по длительности, а не по числу точек ───────────────────

T0 = datetime(2026, 3, 10, 6, 0, tzinfo=timezone.utc)


def _pts(start_min, step, values):
    return [(T0 + timedelta(minutes=start_min + step * i), v) for i, v in enumerate(values)]


def _stats(points):
    return compute_glucose_stats([v for _, v in points], [t for t, _ in points])


def test_tir_weighted_by_duration_not_by_count():
    # Час по 5 мин в норме (12 точек) + час по 15 мин выше (4 точки) → 50/50, а не 75/25.
    s = _stats(_pts(0, 5, [6.0] * 12) + _pts(60, 15, [12.0] * 4))
    assert (s["tir_pct"], s["above_pct"], s["below_pct"]) == (50.0, 50.0, 0.0)


@pytest.mark.parametrize("step", [1, 5, 15, 30, 60])
def test_uniform_data_gives_same_numbers_as_count(step):
    values = [3.0, 5.0, 9.0, 12.0, 6.0, 6.5, 11.0]
    assert _stats(_pts(0, step, values)) == compute_glucose_stats(values)


def test_uniform_data_with_hole_gives_same_numbers_as_count():
    """Дыра в 8 часов не «растягивает» последнюю точку перед ней."""
    points = _pts(0, 5, [6.0] * 9 + [13.0]) + _pts(8 * 60, 5, [6.0] * 10)
    assert _stats(points) == compute_glucose_stats([v for _, v in points])


def test_order_and_naive_timestamps_do_not_matter():
    """SQLite отдаёт naive, порядок строк из БД не гарантирован."""
    points = _pts(0, 5, [6.0] * 12) + _pts(60, 15, [12.0] * 4)
    shuffled = [(t.replace(tzinfo=None), v) for t, v in reversed(points)]
    assert _stats(shuffled)["tir_pct"] == 50.0


@pytest.mark.parametrize("step", [5, 15])
def test_full_day_is_full_coverage_for_any_sensor(step):
    ts = [t for t, _ in _pts(0, step, [6.0] * (24 * 60 // step))]
    assert glucose_coverage_pct(ts, timedelta(days=1)) == 100.0


def test_coverage_counts_time_with_data_only():
    ts = [t for t, _ in _pts(0, 15, [6.0] * 24)]  # 6 часов из 24
    assert glucose_coverage_pct(ts, timedelta(days=1)) == 25.0
    assert glucose_coverage_pct([], timedelta(days=1)) == 0.0


def test_rare_manual_scans_are_low_coverage():
    ts = [t for t, _ in _pts(0, 120, [6.0] * 12)]  # скан раз в 2 часа
    assert glucose_coverage_pct(ts, timedelta(days=1)) < 10
