"""Временный Postgres для интеграционных и сквозных тестов.

Адрес — в TEST_POSTGRES_URL (роль-владелец схемы, `healthvault`). Нет адреса —
тесты пропускаются с причиной; в CI пропуск запрещён и превращается в падение,
иначе сломанная настройка выглядела бы как зелёная проверка.

Тесты создают и удаляют данные и меняют пароли ролей, поэтому адрес принимаем
только локальный: стенд и прод так не заденешь даже случайно.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
ROLE_PASSWORD = "test_only"
_SKIP_REASON = (
    "TEST_POSTGRES_URL не задан — нужен временный Postgres 15 (как поднять: docs/testing.md, раздел «Как запустить»)"
)

_ready_url: str | None = None


def owner_url() -> str:
    """Адрес владельца со схемой на последней миграции. Нет базы — skip (в CI — fail)."""
    global _ready_url
    if _ready_url:
        return _ready_url
    url = os.environ.get("TEST_POSTGRES_URL", "")
    if not url:
        if os.environ.get("CI"):
            pytest.fail(_SKIP_REASON + ". В CI пропускать эти тесты нельзя.", pytrace=False)
        pytest.skip(_SKIP_REASON)
    host = make_url(url).host
    if host not in _LOCAL_HOSTS:
        pytest.fail(
            f"TEST_POSTGRES_URL указывает на {host}: тесты пишут в базу, разрешён только localhost", pytrace=False
        )

    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
    )
    if done.returncode:
        pytest.fail(f"alembic upgrade head не прошёл:\n{done.stderr[-2000:]}", pytrace=False)

    # Рантайм-роли миграция создаёт без права входа — для тестов выдаём пароль.
    engine = create_engine(url)
    with engine.begin() as conn:
        for role in ("hv_app", "hv_system"):
            conn.execute(text(f"ALTER ROLE {role} LOGIN PASSWORD '{ROLE_PASSWORD}'"))
    engine.dispose()
    _ready_url = url
    return url


def role_url(role: str) -> str:
    """Адрес той же базы под рантайм-ролью (hv_app — с RLS, hv_system — без)."""
    return make_url(owner_url()).set(username=role, password=ROLE_PASSWORD).render_as_string(hide_password=False)
