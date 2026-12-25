"""Расход энергии по ответам анкеты: Mifflin-St Jeor × множитель активности.

Источник нормы для людей без носимых устройств, пока не набралось данных для
adaptive_tdee. Одна формула на анкету, дневник и /day: раньше дневник брал для
всех 2150 ккал, а анкета показывала другое число.
"""

from datetime import date as date_type
from typing import Any, Optional

ACTIVITY_MULTIPLIERS = {"sedentary": 1.2, "light": 1.375, "moderate": 1.55, "high": 1.725}


def mifflin_bmr(sex: str, weight_kg: float, height_cm: float, age: int) -> float:
    """Базовый обмен, ккал/сутки, без округления. sex: 'male' | 'female'."""
    return 10 * weight_kg + 6.25 * height_cm - 5 * age + (5 if sex == "male" else -161)


def estimate_quiz_tdee(db, user: Any, settings: Any = None, on_date: Optional[date_type] = None) -> Optional[dict]:
    """{'bmr': float, 'tdee': float} по данным, которые человек сообщил сам, иначе None.

    Нужны все пять: вес, рост, возраст, пол, активность. Недостающее не додумываем.
    Вес — последний замер, поэтому норма следует за весом. Пол — только указанный
    явно: `users.sex` по умолчанию 'male' (см. explicit_sex).
    """
    from core.health.ref_ranges import explicit_sex
    from database.crud import get_latest_weight

    if user is None:
        return None
    data = user.onboarding_data if isinstance(user.onboarding_data, dict) else {}

    sex = explicit_sex(data)
    height = user.height_cm or data.get("height_cm")
    # Настройки новее анкеты: активность можно поменять в мини-приложении.
    mult = ACTIVITY_MULTIPLIERS.get(getattr(settings, "activity_level", None)) or data.get("activity_multiplier")
    if not (sex and height and mult and user.birth_date):
        return None

    latest = get_latest_weight(db, user.telegram_id)
    weight = latest.weight if latest and latest.weight else data.get("weight_kg")
    if not weight:
        return None

    today, born = on_date or date_type.today(), user.birth_date
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    bmr = mifflin_bmr(sex, float(weight), float(height), age)
    return {"bmr": bmr, "tdee": bmr * float(mult)}
