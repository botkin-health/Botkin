"""Стенд сквозных тестов: сообщение приходит в вебхук, как от Telegram, проходит
настоящий диспетчер из telegram-bot/bot.py и пишет в Postgres под ролью hv_app (RLS).

    async def test_...(alice, ai):
        ai.answers("гречка", food("Гречка", 200, 220))
        await alice.sends("гречка 200 г")
        await alice.taps("✅ Сохранить")
        assert alice.rows("nutrition_log")[0]["totals"]["calories"] == 220
"""

from __future__ import annotations

import asyncio
import logging
import re
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text
from support import pg
from support.clock import freeze

from .fakes import FakeAI, FakeTelegram

NOW = "2026-11-10 13:00"  # вторник, день: никаких границ суток, если тест не просит сам
WEBHOOK_SECRET = "e2e-webhook-secret"
ALICE, BOB = 100001, 100002


def pytest_collection_modifyitems(items):
    for item in items:
        if "/tests/e2e/" in str(item.path):
            item.add_marker(pytest.mark.e2e)


def food(name: str, grams: float, kcal: float, *, protein=10, fats=5, carbs=20, **extra) -> dict:
    """Ответ модели «это еда» с одной позицией."""
    macros = {"calories": kcal, "protein": protein, "fats": fats, "carbs": carbs}
    return {
        "type": "food",
        "data": {
            "dish_name": name,
            "meal_type": "lunch",
            "items": [{"name": name, "weight": grams, **macros}],
            "total_nutrition": macros,
            **extra,
        },
    }


# ── База ─────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def owner_engine():
    engine = create_engine(pg.owner_url())
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def runtime_roles(owner_engine):
    """Бот работает с базой так же, как на сервере: hv_app с RLS, hv_system для служебного."""
    import database

    app = create_engine(pg.role_url("hv_app"), hide_parameters=True)
    system = create_engine(pg.role_url("hv_system"), hide_parameters=True)
    saved = database.engine, database.system_engine
    database.engine, database.system_engine = app, system
    database.SessionLocal.configure(bind=app)
    database.SystemSessionLocal.configure(bind=system)
    yield
    database.engine, database.system_engine = saved
    database.SessionLocal.configure(bind=saved[0])
    database.SystemSessionLocal.configure(bind=saved[1])
    app.dispose()
    system.dispose()


def _forget_users(engine) -> None:
    """Удалить следы тестовых пользователей. Только их: TRUNCATE стёр бы чужую локальную базу."""
    ids = {"ids": [ALICE, BOB]}
    with engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT c.table_name FROM information_schema.columns c "
                "JOIN information_schema.tables t USING (table_schema, table_name) "
                "WHERE c.table_schema = 'public' AND c.column_name = 'user_id' AND t.table_type = 'BASE TABLE'"
            )
        ).scalars()
        # food_interactions ссылается на nutrition_log — первой.
        for table in sorted(tables, key=lambda name: name != "food_interactions"):
            conn.execute(text(f'DELETE FROM "{table}" WHERE user_id = ANY(:ids)'), ids)
        conn.execute(text("DELETE FROM users WHERE telegram_id = ANY(:ids)"), ids)


# ── Бот ──────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def bot_app(runtime_roles):
    """Настоящий бот: импорт telegram-bot/bot.py и его register_handlers()."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    import bot as bot_module  # настраивает корневой логгер — ниже возвращаем как было

    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:], root.level = handlers, level

    telegram = FakeTelegram()
    bot_module.bot.session = telegram
    bot_module.register_handlers(bot_module.dp)

    from webhook import apple_health

    apple_health.set_telegram_dispatcher(bot_module.bot, bot_module.dp)
    return SimpleNamespace(web=apple_health.app, telegram=telegram, dp=bot_module.dp)


@pytest.fixture
def clock():
    """Остановленные часы. Тест про границу суток просит `clock("2027-01-01 00:30")`."""
    active = []

    def set_to(moment: str):
        while active:
            active.pop().__exit__(None, None, None)
        frozen = freeze(moment)
        frozen.__enter__()
        active.append(frozen)

    set_to(NOW)
    yield set_to
    while active:
        active.pop().__exit__(None, None, None)


@pytest.fixture
def ai(monkeypatch):
    fake = FakeAI()
    fake.install(monkeypatch)
    yield fake
    assert not fake.unexpected, f"Запросы наружу, которых сценарий не ждал: {fake.unexpected}"


@pytest.fixture
def world(bot_app, owner_engine, ai, clock, monkeypatch):
    """Чистые пользователи, чаты и память бота перед каждым сценарием."""
    from core import llm_budget
    from services.state import state_manager

    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", WEBHOOK_SECRET)
    bot_app.telegram.reset()
    llm_budget._rate_limiter.reset()
    for uid in (ALICE, BOB):
        state_manager.clear_state(str(uid))
    _forget_users(owner_engine)

    yield SimpleNamespace(web=bot_app.web, telegram=bot_app.telegram, engine=owner_engine)

    _forget_users(owner_engine)
    for photo in (pg.ROOT / "data" / "media" / "nutrition").glob("*/e2e-*.jpg"):
        photo.unlink()
    assert not bot_app.telegram.unknown, f"Бот вызвал неизвестные методы Telegram: {bot_app.telegram.unknown}"


# ── Пользователь ─────────────────────────────────────────────────────────────


class Person:
    """Человек в чате с ботом: пишет, жмёт кнопки, видит ответы."""

    _update_ids = count(1)
    _tap_ids = count(1)

    def __init__(self, world, uid: int):
        self.world, self.uid = world, uid
        self.add_profile()

    def add_profile(self, **onboarding_data) -> None:
        import json

        with self.world.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (telegram_id, first_name, is_active, onboarding_step, timezone, "
                    "onboarding_data, sex, height_cm) VALUES (:u, 'Тест', true, 'done', 'Europe/Moscow', "
                    "CAST(:d AS jsonb), 'male', 180) "
                    "ON CONFLICT (telegram_id) DO UPDATE SET onboarding_data = EXCLUDED.onboarding_data"
                ),
                {"u": self.uid, "d": json.dumps(onboarding_data, ensure_ascii=False)},
            )

    # — отправка —

    async def post(self, path: str, payload: dict, headers: dict) -> httpx.Response:
        async def call():
            transport = httpx.ASGITransport(app=self.world.web)
            async with httpx.AsyncClient(transport=transport, base_url="http://bot") as client:
                return await client.post(path, json=payload, headers=headers)

        # Отдельная задача = отдельный contextvar-контекст, как у запросов на сервере:
        # иначе app.user_id одного запроса достался бы следующему и скрыл ошибку RLS.
        return await asyncio.create_task(call())

    async def deliver(self, update: dict) -> None:
        """Доставить update в вебхук. Тот же update второй раз — повтор от Telegram."""
        answer = await self.post("/telegram/webhook", update, {"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET})
        assert answer.status_code == 200, answer.text
        assert answer.json().get("status") == "ok", answer.json()

    def message(self, **fields) -> dict:
        body = self.world.telegram.put(self.uid, from_bot=False, **fields)
        return {"update_id": next(self._update_ids), "message": body}

    async def sends(self, words: str) -> str:
        """Отправить текст; вернуть последнее сообщение бота."""
        await self.deliver(self.message(text=words))
        return self.sees()

    async def sends_photo(self, caption: str) -> str:
        update_id = next(self._update_ids)
        size = {"file_id": f"e2e-{self.uid}-{update_id}", "file_unique_id": "x", "width": 9, "height": 9}
        await self.deliver(self.message(photo=[size], caption=caption))
        return self.sees()

    def tap(self, button: str, card: dict) -> dict:
        """Update «нажата кнопка» под карточкой (каждое нажатие — новый id)."""
        rows = card.get("reply_markup", {}).get("inline_keyboard", [])
        data = next((b["callback_data"] for row in rows for b in row if b["text"] == button), None)
        assert data, f"Под карточкой нет кнопки {button!r}: {card}"
        query = {
            "id": f"tap-{next(self._tap_ids)}",
            "from": {"id": self.uid, "is_bot": False, "first_name": "Тест"},
            "chat_instance": "1",
            "message": dict(card),
            "data": data,
        }
        return {"update_id": next(self._update_ids), "callback_query": query}

    async def taps(self, button: str, card: dict | None = None) -> str:
        await self.deliver(self.tap(button, card or self.card()))
        return self.sees()

    # — что видно в чате —

    def _messages(self) -> list[dict]:
        found = self.world.telegram.bot_messages(self.uid)
        assert found, "Бот ничего не ответил"
        return found

    def sees(self) -> str:
        return self._messages()[-1]["text"]

    def card(self) -> dict:
        """Последнее сообщение с кнопками (копия: нажать можно и на устаревший вид)."""
        cards = [m for m in self._messages() if m.get("reply_markup")]
        assert cards, f"Нет карточки с кнопками, последнее сообщение: {self.sees()}"
        return dict(cards[-1])

    async def day_kcal(self, when: str = "") -> int:
        """Сколько калорий за день показывает /day."""
        shown = await self.sends(f"/day {when}".strip())
        found = re.search(r"(\d+) / \d+ ккал", shown)
        assert found, f"/day без строки калорий: {shown}"
        return int(found[1])

    # — что лежит в базе —

    def rows(self, table: str) -> list[dict]:
        """Записи пользователя в базе глазами владельца схемы (мимо RLS и кода бота)."""
        with self.world.engine.connect() as conn:
            found = conn.execute(text(f"SELECT * FROM {table} WHERE user_id = :u ORDER BY id"), {"u": self.uid})
            return [dict(row) for row in found.mappings()]


@pytest.fixture
def alice(world) -> Person:
    return Person(world, ALICE)


@pytest.fixture
def bob(world) -> Person:
    return Person(world, BOB)
