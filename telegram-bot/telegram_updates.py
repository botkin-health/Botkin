"""Как бот получает обновления Telegram: webhook или polling."""

import logging
import os

from config.settings import telegram_webhook_url

logger = logging.getLogger(__name__)


async def _drop_webhook(bot) -> bool:
    """Снять webhook. С ним Telegram отвечает на getUpdates 409, и бот «молчит»."""
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        return True
    except Exception as e:
        logger.error(f"❌ Не удалось снять webhook: {e}")
        return False


async def setup_updates(bot, *, webhook_enabled: bool) -> bool:
    """Настроить доставку обновлений. True — вызывающий должен запустить polling.

    webhook_enabled — поднят ли FastAPI-сервер, который принимает /telegram/webhook.
    """
    # Дев-стенд без публичного TLS-эндпойнта: Telegram-апдейты тянем polling'ом,
    # но FastAPI-сервер (/health, дашборд, /api/agent) ВСЁ РАВНО поднимаем.
    # Включается переменной BOTKIN_FORCE_POLLING=1 (см. docker-compose.dev.yml).
    if os.getenv("BOTKIN_FORCE_POLLING") == "1":
        if await _drop_webhook(bot):
            logger.info("⚙️ BOTKIN_FORCE_POLLING=1 — webhook снят, Telegram через polling")
        return True
    if not webhook_enabled:
        return True

    webhook_url = telegram_webhook_url()
    if not webhook_url:
        # Дефолтного адреса нет намеренно: с ним чужая установка отправляла бы
        # сообщения своих пользователей на сервер автора.
        logger.error(
            "❌ Адрес webhook не задан: укажи TELEGRAM_WEBHOOK_URL или BOTKIN_PUBLIC_URL (https://…) в .env."
            " Webhook не зарегистрирован, бот получает сообщения через polling."
        )
        await _drop_webhook(bot)
        return True

    # Регистрируем webhook у Telegram. Идемпотентно: ставим только если
    # текущий URL отличается. Без этого после смены TELEGRAM_BOT_TOKEN
    # (или первого деплоя) Telegram не знает куда слать апдейты — сообщения
    # копятся в очереди и бот «молчит». Прецедент: 12.05.2026 при свитче
    # @HealthVault_bot → @Botkin_md_bot webhook не зарегистрировали вручную.
    try:
        info = await bot.get_webhook_info()
        if info.url != webhook_url:
            # secret_token ОБЯЗАТЕЛЕН: без него set_webhook сбрасывает секрет на
            # стороне Telegram, а /telegram/webhook продолжает требовать
            # TELEGRAM_WEBHOOK_SECRET → все апдейты получают 403 "Invalid webhook
            # secret". Прецедент #387 (24.08.2026): смена URL при выводе
            # health.orangegate.cc уронила приём сообщений на ~2 минуты, пока не
            # переустановили webhook вручную через Telegram API с secret_token.
            await bot.set_webhook(
                url=webhook_url,
                secret_token=os.getenv("TELEGRAM_WEBHOOK_SECRET") or None,
                allowed_updates=["message", "callback_query"],
            )
            logger.info(f"✅ Webhook зарегистрирован: {webhook_url}")
        else:
            logger.info(f"✅ Webhook уже актуален: {webhook_url}")
    except Exception as e:
        logger.error(f"❌ Не удалось установить webhook: {e}")
    return False
