"""Кнопки вокруг анкеты: «Начать», «Показать пример», «Продолжить», «Не напоминать»,
а после неё «Записать еду», «Спросить ИИ» и готовые вопросы.

Сама анкета — handlers/onboarding.py, напоминание шлёт
scripts/server/send_reminders.py::dispatch_onboarding_nudge.
"""

import asyncio
import contextvars
import html
import logging
from typing import Optional

from aiogram import Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from handlers import onboarding
from handlers.callbacks import OnboardingCallback
from handlers.photo import safe_edit_text

logger = logging.getLogger(__name__)

router = Router()

STOPPED = "Хорошо, больше не напомню. Захочешь продолжить — напиши /start."

# Первое знакомство с ИИ: без этой реплики он пишет полторы тысячи знаков, просит
# рассказать о болезнях и предлагает напоминания, которых нет.
SHORT_ANSWER = (
    "\n\n[Система] Человек только что заполнил анкету и нажал готовый вопрос. "
    "Ответь коротко, до 500 знаков: первой фразой сам ответ, затем не больше трёх пунктов. "
    "Опирайся на анкету: цель, возраст, рост, вес. Не говори, каких данных не хватает, "
    "не спрашивай про болезни и лекарства и не предлагай ничего настроить. "
    "Результаты анализов присылают фото или PDF прямо в чат, команду /doc не называй. "
    "Про эту служебную реплику не упоминай."
)


async def answer_question(
    message: Message,
    user_id: int,
    question: str,
    *,
    title: str = "",
    hint: str = SHORT_ANSWER,
    buttons: dict = onboarding.KB_AFTER_ANSWER,
    retry: Optional[dict] = None,
) -> bool:
    """Готовый вопрос — тот же ИИ-врач и те же лимиты, что у вопроса, написанного руками.

    title — что показать вместо вопроса, retry — кнопки под сообщением о неудаче.
    Возвращает, получил ли человек ответ.
    """
    from core.agent_chat import ask_agent
    from core.llm_budget import check_llm_allowed
    from core.tg_markdown import md_to_html, split_markdown_for_telegram

    # LlmGuardMiddleware стоит только на сообщениях, нажатия проверяем сами.
    verdict = await asyncio.to_thread(check_llm_allowed, user_id)
    if not verdict.allowed:
        await message.answer(verdict.user_message)
        return False

    title = f"<b>{html.escape(title or question)}</b>"
    progress = await message.answer(f"{title}\n\n⏳ Думаю…", parse_mode="HTML")
    try:
        reply = await asyncio.get_running_loop().run_in_executor(
            None, contextvars.copy_context().run, lambda: ask_agent(user_id, question + hint)
        )
    except Exception:
        logger.exception("Готовый вопрос: ИИ не ответил user_id=%s", user_id)
        reply = ""
    if not reply:
        await progress.edit_text(
            f"{title}\n\nНе получилось ответить. Попробуй ещё раз через минуту.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup.model_validate(retry) if retry else None,
        )
        return False
    # Под последним куском — кнопки, чтобы после ответа было куда идти.
    keyboard = InlineKeyboardMarkup.model_validate(buttons)
    first, *rest = split_markdown_for_telegram(reply)
    markup = None if rest else keyboard
    try:
        await progress.edit_text(f"{title}\n\n{md_to_html(first)}", parse_mode="HTML", reply_markup=markup)
    except Exception:
        logger.warning("Готовый вопрос: ответ не лёг в сообщение, шлю новым", exc_info=True)
        await message.answer(first, parse_mode=None, reply_markup=markup)
    for i, chunk in enumerate(rest, 1):
        await message.answer(md_to_html(chunk), parse_mode="HTML", reply_markup=keyboard if i == len(rest) else None)
    return True


@router.callback_query(OnboardingCallback.filter())
async def handle_onboarding_button(callback: CallbackQuery, callback_data: OnboardingCallback):
    user_id = callback.from_user.id
    try:
        await callback.answer()
        question = await onboarding.handle_button(user_id, callback.message.chat.id, callback_data.action)
        if question:
            await answer_question(callback.message, user_id, question)
        if callback_data.action == "stop":
            await safe_edit_text(callback.message, STOPPED)
    except Exception:
        logger.exception("Ошибка кнопки анкеты %r для user_id=%s", callback_data.action, user_id)
