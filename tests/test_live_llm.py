"""Живая проверка: настоящая модель разбирает настоящие фото еды. Стоит денег.

Запуск вручную:

    BOTKIN_LIVE_FOOD_PHOTOS=/путь/к/папке ANTHROPIC_API_KEY=... \\
      pytest tests/test_live_llm.py -m live -s

В папке — от двух фото одного обеда: на одном рыба, на другом салат или брокколи.
Фото держим вне репозитория (он публичный). Нет папки, фото или ключа — тест
пропускается с причиной, а не «проходит». Качество распознавания в целом
измеряет scripts/eval/, см. docs/testing.md.
"""

import os
from pathlib import Path

import pytest

from core.llm.router import analyze_message

pytestmark = pytest.mark.live

# Читаем при импорте: conftest подменяет ключи на заглушки в каждом тесте.
_REAL_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
_PHOTOS_DIR = os.environ.get("BOTKIN_LIVE_FOOD_PHOTOS", "")


@pytest.fixture
def food_photos(monkeypatch) -> list[str]:
    if not _PHOTOS_DIR:
        pytest.skip("BOTKIN_LIVE_FOOD_PHOTOS не задана — нет фото для живой проверки")
    photos = sorted(str(p) for p in Path(_PHOTOS_DIR).glob("*.jp*g"))
    if len(photos) < 2:
        pytest.skip(f"В BOTKIN_LIVE_FOOD_PHOTOS нужно минимум 2 фото, найдено {len(photos)}")
    if not _REAL_KEY or "dummy" in _REAL_KEY:
        pytest.skip("ANTHROPIC_API_KEY не задан — живая модель недоступна")

    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "anthropic_api_key", _REAL_KEY)
    return photos


def test_multiple_dishes_photo(food_photos):
    """Несколько блюд на разных фото распознаются раздельно."""
    result = analyze_message(text="", image_paths=food_photos)

    assert result and result.get("type") == "food", f"Модель не увидела еду: {result}"
    items = result["data"]["items"]
    names = " ".join((i.get("name") or "").lower() for i in items)
    assert len(items) >= 2, f"Блюда склеены: {names}"
    assert "лосос" in names or "рыб" in names, names
    assert "салат" in names or "брокколи" in names, names
    assert sum(i.get("weight") or 0 for i in items) > 200
