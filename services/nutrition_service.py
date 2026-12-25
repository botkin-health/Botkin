"""
Nutrition Service - PostgreSQL Version

Сервис для работы с данными о питании через PostgreSQL.
Заменяет JsonNutritionRepository на database CRUD operations.
"""

import logging
from datetime import date
from typing import Dict, Optional

from database import (
    SessionLocal,
    get_nutrition_logs_by_date,
    get_nutrition_totals_by_date,
    get_user_by_telegram_id,
)
from core.health.nutrition_targets import calculate_targets

logger = logging.getLogger(__name__)


class NutritionService:
    """Service for nutrition data operations using PostgreSQL"""

    def __init__(self, user_id: int):
        """
        Initialize service for specific user

        Args:
            user_id: Telegram ID of the user
        """
        self.user_id = user_id

    def get_day_stats(self, day: date) -> Dict:
        """
        Возвращает полную статистику за день для UI:
        - Totals (кбжу)
        - Targets (цели)
        - Remaining (остаток)

        Args:
            day: Дата для статистики

        Returns:
            Dict with totals, targets, remaining, meals_count
        """
        from core.health.caloric_budget import get_daily_budget

        # До открытия своей сессии: у бюджета своя, вложенные коннекты не нужны.
        budget = get_daily_budget(self.user_id, for_date=day)

        db = SessionLocal()
        try:
            # Get nutrition totals for the day
            totals_dict = get_nutrition_totals_by_date(db, self.user_id, day)

            # Get meal count
            meals = get_nutrition_logs_by_date(db, self.user_id, day)
            meals_count = len(meals)

            user = get_user_by_telegram_id(db, self.user_id)
            # Норма — та же, что в дневнике: один источник, чтобы цифры не расходились.
            targets_dict = calculate_targets(user=user, budget=budget)
            data_incomplete = budget.get("data_incomplete", False)
            targets_dict["goal_pct"] = budget.get("calorie_goal_pct")
            # Источник TDEE для подписи в UI («по вашим данным за N дней»)
            targets_dict["tdee_source"] = "adaptive" if budget.get("bmr_source") == "adaptive" else None
            targets_dict["tdee_days"] = budget.get("tdee_days")

            # Calculate remaining
            remaining = {
                "calories": targets_dict["calories"] - totals_dict["calories"],
                "protein": targets_dict["protein"] - totals_dict["protein"],
                "fats": targets_dict["fats"] - totals_dict["fats"],
                "carbs": targets_dict["carbs"] - totals_dict["carbs"],
            }

            # Create MacroStats-like object for compatibility
            class MacroStats:
                def __init__(self, data):
                    self.calories = data["calories"]
                    self.protein = data["protein"]
                    self.fats = data["fats"]
                    self.carbs = data["carbs"]
                    self.fiber = data.get("fiber", 0)
                    self.water_ml = data.get("water_ml", 0)

            return {
                "date": day,
                "totals": MacroStats(totals_dict),
                "targets": targets_dict,
                "remaining": remaining,
                "meals_count": meals_count,
                # Прошедший день с частичным Garmin-синком: цель оценочная,
                # вердикт «перебор» показывать нельзя.
                "data_incomplete": data_incomplete,
                "from_day_fact": budget.get("from_day_fact", False),
            }

        finally:
            db.close()


# Singleton
_service_instance: Optional[NutritionService] = None


def get_nutrition_service(user_id: int) -> NutritionService:
    """
    Get or create nutrition service instance

    Args:
        user_id: Telegram ID of the user

    Returns:
        NutritionService instance
    """
    global _service_instance
    if _service_instance is None or _service_instance.user_id != user_id:
        _service_instance = NutritionService(user_id=user_id)
    return _service_instance
