"""Правдоподобие замера давления — одно правило на все пути записи.

Границы широкие: задача не оценить давление, а отсечь опечатку («120 на 800»),
перепутанные местами числа и сбой распознавания. Единицы — мм рт. ст.
"""

import math

SYSTOLIC_RANGE = (60, 260)
DIASTOLIC_RANGE = (30, 160)

BP_RECHECK_TEXT = (
    "Верхнее должно быть от 60 до 260, нижнее от 30 до 160, и верхнее больше нижнего. "
    "Перепроверь цифры и пришли ещё раз, например: 120/80"
)


def is_plausible_bp(systolic, diastolic) -> bool:
    """True, если пара похожа на настоящий замер. None, строки и NaN → False."""
    for value in (systolic, diastolic):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return False
    return (
        SYSTOLIC_RANGE[0] <= systolic <= SYSTOLIC_RANGE[1]
        and DIASTOLIC_RANGE[0] <= diastolic <= DIASTOLIC_RANGE[1]
        and systolic > diastolic
    )


def bp_recheck_message(systolic, diastolic) -> str:
    """Ответ человеку на неправдоподобный замер (без разметки)."""
    return f"⚠️ Давление {systolic}/{diastolic} не записал: похоже на опечатку. {BP_RECHECK_TEXT}"
