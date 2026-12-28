"""Подмена «сейчас» в тестах.

`freeze("2027-01-01 12:00")` — часы стоят, `shift_to(...)` — часы идут, но от
заданного момента (нужно для прогона всего набора «как будто сегодня 1 января»,
см. BOTKIN_TEST_NOW в tests/conftest.py).

Меняются только `datetime.now/utcnow/today` и `date.today` — в модулях проекта и в
самом модуле `datetime`. Не меняются `time.time()`, таймеры asyncio и часы
Postgres (`NOW()`, `CURRENT_DATE`): если запрос берёт дату из базы, тест обязан
сам положить данные относительно неё.
"""

from __future__ import annotations

import datetime as _dt
import sys
from contextlib import contextmanager
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
_REAL_DATETIME = _dt.datetime
_REAL_DATE = _dt.date


def _parse(moment: str) -> _dt.datetime:
    """Момент без пояса считаем московским — это пояс пользователя по умолчанию."""
    parsed = _REAL_DATETIME.fromisoformat(moment)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone(_dt.timedelta(hours=3)))
    return parsed


def _fake_classes(now_utc):
    """Подклассы, которые при создании отдают НАСТОЯЩИЕ datetime/date: наружу
    подделка не утекает, и isinstance/адаптеры psycopg2 работают как обычно."""

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, cls._real)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, cls._real)

    class FakeDatetime(_REAL_DATETIME, metaclass=_Meta):
        _real = _REAL_DATETIME

        def __new__(cls, *args, **kwargs):
            return _REAL_DATETIME(*args, **kwargs)

        @classmethod
        def now(cls, tz=None):
            moment = now_utc()
            return moment.astimezone(tz) if tz else moment.astimezone().replace(tzinfo=None)

        @classmethod
        def today(cls):
            return cls.now()

        @classmethod
        def utcnow(cls):
            return now_utc().replace(tzinfo=None)

    class FakeDate(_REAL_DATE, metaclass=_Meta):
        _real = _REAL_DATE

        def __new__(cls, *args, **kwargs):
            return _REAL_DATE(*args, **kwargs)

        @classmethod
        def today(cls):
            return FakeDatetime.now().date()

    return FakeDatetime, FakeDate


def _is_project_module(module) -> bool:
    path = getattr(module, "__file__", None) or ""
    # Сами часы не трогаем; site-packages внутри репо (.venv) — тоже.
    return path.startswith(_ROOT) and "site-packages" not in path and path != __file__


def _swap(mapping: dict) -> None:
    for module in list(sys.modules.values()):
        if module is None or not _is_project_module(module):
            continue
        for name, value in list(vars(module).items()):
            replacement = mapping.get(id(value))
            if replacement is not None:
                setattr(module, name, replacement)


def _install(now_utc):
    # Эти модули при импорте запоминают класс даты (наследуются от него, вешают на
    # него адаптер) и на подделке ломаются — загружаем их заранее, с настоящим.
    import sqlite3.dbapi2  # noqa: F401

    import matplotlib.dates  # noqa: F401
    import pydantic.v1  # noqa: F401

    # Вложенная подмена: запоминаем то, что стояло, и возвращаем ровно его.
    prev_datetime, prev_date = _dt.datetime, _dt.date
    fake_datetime, fake_date = _fake_classes(now_utc)
    _swap({id(prev_datetime): fake_datetime, id(prev_date): fake_date})
    _dt.datetime, _dt.date = fake_datetime, fake_date

    def undo():
        # Второй проход нужен модулям, впервые импортированным при подменённых часах.
        _dt.datetime, _dt.date = prev_datetime, prev_date
        _swap({id(fake_datetime): prev_datetime, id(fake_date): prev_date})

    return undo


@contextmanager
def freeze(moment: str):
    """Остановить часы на `moment` (ISO, без пояса — московское время)."""
    fixed = _parse(moment).astimezone(_dt.timezone.utc)
    undo = _install(lambda: fixed)
    try:
        yield fixed
    finally:
        undo()


def shift_to(moment: str):
    """Сдвинуть часы: сейчас = `moment`, дальше идут с обычной скоростью. Возвращает undo."""
    delta = _parse(moment) - _REAL_DATETIME.now(_dt.timezone.utc)
    return _install(lambda: _REAL_DATETIME.now(_dt.timezone.utc) + delta)
