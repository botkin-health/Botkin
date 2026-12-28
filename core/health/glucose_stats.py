"""Статистика глюкозы CGM: TIR, среднее, разброс (#96).

Чистые функции без зависимостей от БД/FastAPI — отсюда вся тестируемая арифметика.
Единицы — mmol/L. Целевой диапазон (Time-in-Range) — международный консенсус ADA/EASD:
3.9–10.0 mmol/L.
"""

from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional, Sequence

TIR_LOW = 3.9  # mmol/L — нижняя граница целевого диапазона
TIR_HIGH = 10.0  # mmol/L — верхняя граница целевого диапазона

# Порог устаревания CGM (#156). Libre 3 через LibreLinkUp подтягивает точку ~каждые
# 5 мин — разрыв >30 мин это уверенно реальный пробел (сенсор снят / синк лёг / бан
# LLU), а не джиттер. Влияет ТОЛЬКО на формулировки агента о свежести, не на данные.
GLUCOSE_STALE_THRESHOLD_MIN = 30

# Точка «из будущего» — ошибка разбора дат или часов устройства. 10 минут запаса —
# на расхождение часов сенсора и сервера. В raw-SQL тот же порог: INTERVAL '10 minutes'.
GLUCOSE_FUTURE_TOLERANCE = timedelta(minutes=10)

# Вес одиночной точки, рядом с которой нет соседей ближе 30 минут (ручной скан).
_ISOLATED_POINT_MIN = 5.0


def _utc(ts: datetime) -> datetime:
    """SQLite (тесты) теряет tzinfo; прод-Postgres отдаёт aware."""
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts


def _point_minutes(ts_sorted: Sequence[datetime]) -> list[float]:
    """Сколько минут «отвечает» каждая точка (вход отсортирован по времени).

    Точка действует до следующей. Разрыв больше порога устаревания — дыра в данных:
    её никому не приписываем, а точка перед ней (и последняя) получает свой обычный
    шаг, то есть расстояние до предыдущей. Поэтому на равномерных данных, даже с
    дырами, все веса равны и проценты совпадают с подсчётом по числу точек.
    """
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(ts_sorted, ts_sorted[1:])]
    small = [g for g in gaps if g <= GLUCOSE_STALE_THRESHOLD_MIN]
    fallback = median(small) if small else _ISOLATED_POINT_MIN
    out = []
    for i in range(len(ts_sorted)):
        if i < len(gaps) and gaps[i] <= GLUCOSE_STALE_THRESHOLD_MIN:
            out.append(gaps[i])
        elif i > 0 and gaps[i - 1] <= GLUCOSE_STALE_THRESHOLD_MIN:
            out.append(gaps[i - 1])
        else:
            out.append(fallback)
    return out


def glucose_coverage_pct(timestamps: Sequence[datetime], window: timedelta) -> float:
    """Доля окна, за которую есть данные, % — по времени, а не по числу точек.

    Сенсоры пишут с разным шагом (Libre 3 — 5 мин, Libre 2 и CSV LibreView — 15):
    сравнение с «288 точек в сутки» давало полной 15-минутной истории 33 %.
    """
    minutes = sum(_point_minutes(sorted(_utc(t) for t in timestamps)))
    return round(min(100.0, 100 * minutes / (window.total_seconds() / 60)), 1)


def glucose_staleness(last_ts, now, refresh_skipped: bool = False, threshold_min: int = GLUCOSE_STALE_THRESHOLD_MIN):
    """Признак устаревания свежей глюкозы (#156).

    `last_ts` — время последней точки в окне (tz-aware) или None если точек нет.
    Данные «устарели», если: точек нет; разрыв `now - last_ts` > порога; либо
    on-demand refresh был пропущен (cooldown/бан LLU) — тогда то, что в БД, заведомо
    не дотянуто до «сейчас». Возвращает `{is_stale, last_point_age_min}`.
    """
    if last_ts is None:
        return {"is_stale": True, "last_point_age_min": None}

    # SQLite (тесты) теряет tzinfo у DateTime(timezone=True); прод-Postgres отдаёт
    # aware. Нормализуем naive → UTC, чтобы вычитание не падало TypeError.
    if last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=timezone.utc)

    age_min = int((now - last_ts).total_seconds() // 60)
    is_stale = refresh_skipped or age_min > threshold_min
    return {"is_stale": is_stale, "last_point_age_min": age_min}


def compute_glucose_stats(values: list[float], timestamps: Optional[Sequence[datetime]] = None) -> dict:
    """Сводка по списку значений глюкозы (mmol/L).

    `timestamps` (по одному на значение) — тогда проценты взвешены по длительности:
    час с точками раз в 5 минут и час раз в 15 минут весят одинаково. Без них —
    по числу точек, что верно только для равномерных данных.

    Возвращает count и (если есть данные) avg/min/max/std и проценты времени
    ниже/в диапазоне/выше целевого (TIR). std — выборочное (делим на n-1, для %CV).
    """
    n = len(values)
    if n == 0:
        return {"count": 0}

    avg = sum(values) / n
    # Выборочная дисперсия (n-1): международный консенсус CGM (Danne 2017) считает
    # %CV = SD/mean по sample std. Для n=1 std не определена → 0.
    variance = sum((v - avg) ** 2 for v in values) / (n - 1) if n > 1 else 0.0
    std = variance**0.5

    if timestamps is None:
        weighted = [(v, 1.0) for v in values]
    else:
        points = sorted(zip((_utc(t) for t in timestamps), values, strict=True), key=lambda p: p[0])
        weighted = list(zip((v for _, v in points), _point_minutes([t for t, _ in points])))
    total = sum(w for _, w in weighted)
    below = sum(w for v, w in weighted if v < TIR_LOW)
    above = sum(w for v, w in weighted if v > TIR_HIGH)
    in_range = sum(w for v, w in weighted if TIR_LOW <= v <= TIR_HIGH)

    return {
        "count": n,
        "avg": round(avg, 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
        "std": round(std, 2),
        "tir_pct": round(100 * in_range / total, 1),
        "below_pct": round(100 * below / total, 1),
        "above_pct": round(100 * above / total, 1),
    }
