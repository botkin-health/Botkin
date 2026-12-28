#!/usr/bin/env python3
"""
Integration smoke tests — требуют живой PostgreSQL на сервере.
Запуск: pytest tests/smoke_test.py -m integration
НЕ запускаются автоматически в CI (нет реальной БД).
"""

import pytest

from database import SessionLocal, get_nutrition_logs_by_period, get_last_activity_date
from datetime import date, timedelta

pytestmark = pytest.mark.integration


@pytest.mark.integration
def test_database_connection():
    """Test Postgres connection"""
    db = SessionLocal()
    try:
        from sqlalchemy import text

        result = db.execute(text("SELECT 1"))
        assert result.fetchone()[0] == 1
        print("✅ Database connection OK")
    finally:
        db.close()


@pytest.mark.integration
def test_garmin_last_date():
    """Test get_last_activity_date function"""
    db = SessionLocal()
    try:
        last_date = get_last_activity_date(db, 895655)
        print(f"✅ Last Garmin date: {last_date}")
        assert last_date is not None
    finally:
        db.close()


@pytest.mark.integration
def test_nutrition_logs():
    """Test nutrition log retrieval"""
    db = SessionLocal()
    try:
        today = date.today()
        week_ago = today - timedelta(days=7)
        logs = get_nutrition_logs_by_period(db, 895655, week_ago, today)
        print(f"✅ Nutrition logs OK: {len(logs)} entries found")
        assert isinstance(logs, list)
    finally:
        db.close()


if __name__ == "__main__":
    print("\n🧪 Running Bot Smoke Tests...\n")

    results = [test_database_connection(), test_garmin_last_date(), test_nutrition_logs()]

    passed = sum(results)
    total = len(results)

    print(f"\n📊 Results: {passed}/{total} tests passed")

    if passed == total:
        print("\n🎉 All tests passed!\n")
        exit(0)
    else:
        print(f"\n⚠️  {total - passed} test(s) failed!\n")
        exit(1)
