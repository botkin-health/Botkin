"""Чужая установка не должна вести ни Telegram, ни пользователей на домен автора.

До правки bot.py при пустом TELEGRAM_WEBHOOK_URL регистрировал webhook на
botkin.health: сообщения пользователей чужого бота уходили бы на чужой сервер.
"""

import asyncio
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import telegram_updates
from config.settings import telegram_webhook_url

HOST = "https://bot.example.org"
WEBAPP_JS = Path(__file__).resolve().parent.parent / "telegram-bot" / "webapp" / "settings.js"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in (
        "TELEGRAM_WEBHOOK_URL",
        "TELEGRAM_WEBHOOK_SECRET",
        "BOTKIN_PUBLIC_URL",
        "BOTKIN_FORCE_POLLING",
        "BOTKIN_API_BASE",
        "WHOOP_REDIRECT_URI",
    ):
        monkeypatch.delenv(key, raising=False)


def _bot(current_url=""):
    bot = MagicMock()
    bot.get_webhook_info = AsyncMock(return_value=MagicMock(url=current_url))
    bot.set_webhook = AsyncMock()
    bot.delete_webhook = AsyncMock()
    return bot


# ── адрес webhook ────────────────────────────────────────────────────────────


def test_webhook_url_has_no_default():
    assert telegram_webhook_url() is None


def test_webhook_url_from_public_url(monkeypatch):
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", HOST + "/")
    assert telegram_webhook_url() == f"{HOST}/telegram/webhook"


def test_explicit_webhook_url_wins(monkeypatch):
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", HOST)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", "https://hook.example.org/x")
    assert telegram_webhook_url() == "https://hook.example.org/x"


def test_public_url_without_https_is_not_a_webhook(monkeypatch):
    """Telegram принимает webhook только по https: с http://localhost нужен polling."""
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", "http://localhost:8081")
    assert telegram_webhook_url() is None


# ── регистрация ──────────────────────────────────────────────────────────────


def test_nothing_configured_uses_polling_and_logs_error(caplog):
    bot = _bot()
    with caplog.at_level(logging.INFO):
        assert asyncio.run(telegram_updates.setup_updates(bot, webhook_enabled=True)) is True
    bot.set_webhook.assert_not_awaited()
    bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("TELEGRAM_WEBHOOK_URL" in m and "BOTKIN_PUBLIC_URL" in m for m in errors)


def test_explicit_url_registers_with_secret(monkeypatch):
    """Прод: адрес и секрет заданы явно, вызов set_webhook ровно прежний."""
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", f"{HOST}/telegram/webhook")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cret")
    bot = _bot(current_url="https://old.example.org/hook")
    assert asyncio.run(telegram_updates.setup_updates(bot, webhook_enabled=True)) is False
    bot.set_webhook.assert_awaited_once_with(
        url=f"{HOST}/telegram/webhook",
        secret_token="s3cret",
        allowed_updates=["message", "callback_query"],
    )
    bot.delete_webhook.assert_not_awaited()


def test_same_url_is_not_reregistered(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", f"{HOST}/telegram/webhook")
    bot = _bot(current_url=f"{HOST}/telegram/webhook")
    assert asyncio.run(telegram_updates.setup_updates(bot, webhook_enabled=True)) is False
    bot.set_webhook.assert_not_awaited()
    bot.delete_webhook.assert_not_awaited()


def test_telegram_failure_keeps_webhook_mode(monkeypatch):
    """Сбой Telegram API не переводит прод в polling и не роняет запуск."""
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", f"{HOST}/telegram/webhook")
    bot = _bot()
    bot.get_webhook_info.side_effect = RuntimeError("timeout")
    assert asyncio.run(telegram_updates.setup_updates(bot, webhook_enabled=True)) is False
    bot.delete_webhook.assert_not_awaited()


def test_force_polling_removes_webhook(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_URL", f"{HOST}/telegram/webhook")
    monkeypatch.setenv("BOTKIN_FORCE_POLLING", "1")
    bot = _bot()
    assert asyncio.run(telegram_updates.setup_updates(bot, webhook_enabled=True)) is True
    bot.set_webhook.assert_not_awaited()
    bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)


# ── адреса, которые видит пользователь ───────────────────────────────────────


def test_hae_instruction_uses_own_host(monkeypatch):
    from handlers.apple_health_connect import hae_setup_text

    assert "https://botkin.health/apple_health_v2" in hae_setup_text("t")  # дефолт прода
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", HOST)
    text = hae_setup_text("t")
    assert f"{HOST}/apple_health_v2" in text
    assert "https://botkin.health" not in text


def test_connector_api_base(monkeypatch):
    from handlers.connect_claude import connector_api_base

    assert connector_api_base() == "https://botkin.health"
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", HOST)
    assert connector_api_base() == HOST
    monkeypatch.setenv("BOTKIN_API_BASE", "https://api.example.org")
    assert connector_api_base() == "https://api.example.org"


def test_whoop_redirect_uri(monkeypatch):
    from webhook import whoop_oauth

    assert whoop_oauth._redirect_uri() == "https://botkin.health/whoop/callback"
    monkeypatch.setenv("BOTKIN_PUBLIC_URL", HOST)
    assert whoop_oauth._redirect_uri() == f"{HOST}/whoop/callback"
    monkeypatch.setenv("WHOOP_REDIRECT_URI", "https://w.example.org/whoop/callback")
    assert whoop_oauth._redirect_uri() == "https://w.example.org/whoop/callback"


def test_webapp_has_no_hardcoded_host():
    """Мини-приложение отдаёт тот же сервер, что и API: адрес берём из location.origin."""
    js = WEBAPP_JS.read_text(encoding="utf-8")
    assert not re.findall(r"https://botkin\.health\S*", js)
    assert "${location.origin}/apple_health_v2" in js
    assert "${location.origin}/android_health_v1" in js
