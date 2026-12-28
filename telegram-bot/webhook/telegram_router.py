"""Telegram webhook entry point.

Все запросы идут в legacy aiogram dispatcher (то есть в основной aiogram-бот),
где BotkinClaw (in-process AI-агент) обрабатывает свободно-формулированные
вопросы через `handlers/text.py`.

Раньше здесь была развилка: пользователи с провижненым NanoClaw-контейнером
получали forward в их container, остальные — fallback на legacy aiogram.
После сноса NanoClaw (см. ADR-0002, 21.05.2026) все ходят через legacy,
поэтому forward-ветка удалена. История в git, при желании посмотреть —
коммит `0af69dd` (feat: NanoClaw deploy Phase 1-3).

IMPORTANT: Этот роутер НЕ парсит текст. Он только определяет:
- message.from.id → identify user
- message type (photo/voice vs text)
- onboarding-state → routing decision (новый юзер → onboarding wizard, иначе legacy)
"""

import asyncio
import hmac
import logging
import os

import httpx
from fastapi import APIRouter, Header, HTTPException

from bot_token import resolve_bot_token
from database import SessionLocal
from database.rls import set_current_user
from database.models import User

logger = logging.getLogger(__name__)
router = APIRouter()


def _verify_webhook_secret(secret_header: str | None) -> None:
    """Проверяет X-Telegram-Bot-Api-Secret-Token против TELEGRAM_WEBHOOK_SECRET.

    Telegram шлёт этот заголовок, если секрет передан в setWebhook. Без проверки
    любой в docker-сети может слать поддельные Update от чужого user_id.
    Секрет не сконфигурирован → отказываем (fail-closed). Раньше пропускали всё,
    и потеря переменной в .env открывала подделку апдейтов от любого user_id,
    включая владельца (security review 11.2026, F14).
    """
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not expected:
        logger.error("TELEGRAM_WEBHOOK_SECRET не задан — /telegram/webhook отклоняет все апдейты")
        raise HTTPException(status_code=503, detail="Webhook secret not configured")
    if not secret_header or not hmac.compare_digest(secret_header, expected):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")


async def handle_onboarding(payload: dict) -> None:
    """Dispatch new user to the onboarding wizard.

    Sprint 1a stub: onboarding wizard (handlers.onboarding) is not yet implemented.
    Logs the new user and returns gracefully. Sprint 1b will add the full wizard.
    """
    try:
        from handlers.onboarding import process_onboarding_message

        await process_onboarding_message(payload)
    except ModuleNotFoundError:
        chat_id = (payload.get("message") or {}).get("chat", {}).get("id")
        from_id = (payload.get("message") or {}).get("from", {}).get("id")
        logger.info(f"Onboarding stub: new user {from_id} in chat {chat_id} — wizard not yet implemented (Sprint 1b)")


async def _feed_legacy_bot(payload: dict) -> bool:
    """Feed a Telegram update to the legacy aiogram dispatcher.

    Returns True if the dispatcher was available, False otherwise.
    """
    try:
        from aiogram.types import Update as TgUpdate
        from webhook.apple_health import _tg_bot, _tg_dp

        if _tg_bot is None or _tg_dp is None:
            logger.warning("Legacy aiogram dispatcher not initialised — cannot fall back")
            return False
        update = TgUpdate(**payload)
        await _tg_dp.feed_update(_tg_bot, update)
        return True
    except Exception as e:
        logger.error(f"Failed to feed update to legacy bot: {e}")
        return False


# Ссылки на фоновые задачи: без них event loop держит задачу слабой ссылкой и GC может её убить.
_background_tasks: set[asyncio.Task] = set()


def _log_background_result(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Фоновая обработка update упала: %s", exc, exc_info=exc)


async def _feed_legacy_for_message(payload: dict, msg: dict) -> None:
    """Альбом (media_group_id) отдаём в обработку фоном, остальное — синхронно.

    Webhook обрабатывает update внутри HTTP-запроса, а Telegram не шлёт следующий
    update, пока не получит ответ на текущий. Части альбома приходят подряд, и если
    держать первую до конца обработки, MediaGroupMiddleware не дождётся соседей:
    каждое фото разбирается отдельно. Фон + мгновенный 200 позволяют собрать альбом.
    _feed_legacy_bot сам глотает исключения, так что ретраев Telegram и здесь нет.
    """
    if msg.get("media_group_id"):
        task = asyncio.create_task(_feed_legacy_bot(payload))
        _background_tasks.add(task)
        task.add_done_callback(_log_background_result)
        return
    await _feed_legacy_bot(payload)


async def _send_fallback(chat_id: int, text: str) -> None:
    """Send a fallback message via Telegram Bot API."""
    bot_token = resolve_bot_token()
    if not bot_token:
        logger.warning("No BOT_TOKEN set, cannot send fallback message")
        return
    async with httpx.AsyncClient() as client:
        try:
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=10.0,
            )
        except Exception as e:
            logger.error(f"Failed to send fallback message: {e}")


@router.post("/telegram/webhook")
async def telegram_webhook(
    payload: dict,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    """Main Telegram webhook handler."""
    _verify_webhook_secret(x_telegram_bot_api_secret_token)

    # callback_query (button press) — always forward to legacy aiogram dispatcher
    if "callback_query" in payload:
        cb = payload["callback_query"]
        from_id = cb.get("from", {}).get("id")
        logger.info(f"Callback query from {from_id} — forwarding to legacy bot")
        await _feed_legacy_bot(payload)
        return {"status": "ok", "action": "legacy_callback"}

    msg = payload.get("message") or payload.get("edited_message") or {}
    if not msg:
        return {"status": "ok", "action": "ignored_no_message"}

    from_id = msg.get("from", {}).get("id")
    if not from_id:
        return {"status": "ok", "action": "ignored_no_from_id"}

    # RLS-контекст (ADR-0014) на весь запрос: _load_user_flags, онбординг и
    # /setup идут мимо aiogram и его RLSContextMiddleware. Секрет вебхука уже
    # проверен выше, from_id пришёл от Telegram.
    set_current_user(int(from_id))

    # Сессия БД живёт только на время чтения профиля и закрывается ДО передачи
    # обновления в обработчики: они делают долгие сетевые вызовы (LLM, фото),
    # а idle_in_transaction_session_timeout=15с рвёт соединение → 500 → Telegram
    # повторяет доставку → дубль разбора (прецедент 08.09.2026, класс #347).
    user_exists, onboarding_done = _load_user_flags(from_id, msg.get("from", {}) or {})

    try:
        action = await route_to_wizard(payload, msg, user_exists, onboarding_done)
        if action:
            return {"status": "ok", "action": action}

        # Photo or voice — forward to legacy aiogram dispatcher
        if "photo" in msg or "voice" in msg:
            logger.info("Media message received — forwarding to legacy bot")
            await _feed_legacy_for_message(payload, msg)
            return {"status": "ok", "action": "legacy_media"}

        # All other text — legacy aiogram dispatcher (BotkinClaw lives there)
        await _feed_legacy_for_message(payload, msg)
        return {"status": "ok", "action": "legacy_text"}
    except Exception:
        # 5xx заставит Telegram повторить update и обработать его дважды.
        # Ошибку логируем, Telegram отвечаем 200.
        logger.exception("telegram_webhook: обработчик упал, update не будет повторён (from_id=%s)", from_id)
        return {"status": "error_logged"}


async def route_to_wizard(payload: dict, msg: dict, user_exists: bool, onboarding_done: bool) -> str | None:
    """Отдать сообщение анкете, если оно для неё. None — сообщение для обычных обработчиков.

    Общая развилка для webhook и polling (middlewares/polling_onboarding.py).
    """
    # Фото и голос разбираем и без анкеты
    if "photo" in msg or "voice" in msg:
        return None

    if not user_exists:
        await handle_onboarding(payload)
        return "onboarding"

    if not onboarding_done:
        await handle_onboarding(payload)
        return "onboarding_continue"

    # /setup — дозаполнить профиль после анкеты
    text = (msg.get("text") or "").strip().lower()
    if text == "/setup" or text.startswith("/setup "):
        from handlers.onboarding import handle_setup_command

        await handle_setup_command(payload)
        return "setup"
    return None


def _load_user_flags(from_id: int, tg_from: dict) -> tuple[bool, bool]:
    """(user_exists, onboarding_done) + синхронизация username из Telegram.
    Сессия закрывается до возврата — транзакция не переживает вызов обработчиков."""
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(telegram_id=from_id).first()
        if user is None:
            return False, False
        tg_username = tg_from.get("username")
        if tg_username and tg_username != user.username:
            logger.info(f"User {from_id} username updated: {user.username!r} -> {tg_username!r}")
            user.username = tg_username
            db.commit()
        return True, user.onboarding_step == "done"
    finally:
        db.close()
