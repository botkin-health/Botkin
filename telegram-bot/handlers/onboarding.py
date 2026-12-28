"""Onboarding wizard — 7-question health profile setup.

До первого вопроса — приветствие с кнопками «Начать» и «Показать пример» (handle_button).

State machine stored in users.onboarding_step + users.onboarding_data (jsonb).
Steps: goal → sex → age → height → weight → activity → smoking → done.
Сразу после последнего вопроса — одно сообщение: норма калорий и просьба прислать еду.
Тон общения анкета не спрашивает (по умолчанию «заботливый врач», сменить — /persona);
шаг "persona" остался только для тех, кто застрял на нём в старой версии.
Курение спрашивается (влияет на PhenoAge/биовозраст) — последний квиз-вопрос.

LEGACY_STEP_MAP remaps users stuck on old steps (name/birth_date/chronic/
wearables) from the previous 10-step wizard onto the new flow.

On completion: computes BMR/TDEE/calorie goal, generates health_token, sends summary.

Public API:
- process_onboarding_message(payload) — wizard state machine entrypoint (called by router)
- handle_setup_command(payload) — /setup command for existing users to fill missing fields
- start_wizard(payload) — alias for process_onboarding_message (back-compat)
"""

import asyncio
import html
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx

from bot_token import resolve_bot_token
from core.health.quiz_tdee import mifflin_bmr
from core.reminders.onboarding_nudge import LAST_ANSWER_KEY
from database import SessionLocal
from database.models import NutritionLog, User, UserSettings, Weight, log_event

logger = logging.getLogger(__name__)


# ─── Configuration ────────────────────────────────────────────────────────

GOAL_MAP = {
    # label_match_substring: (display, calorie_goal_pct)
    "похудеть": ("Похудеть", -15),
    "удержать": ("Удержать форму", 0),
    "набрать": ("Набрать мышцы", 10),
    "долголетие": ("Долголетие/профилактика", 0),
}

ACTIVITY_MAP = {
    # label_match_substring: (db_value, mifflin_multiplier)
    "почти нет": ("sedentary", 1.2),
    # подписи кнопок до 12.2026 — могли остаться у пользователя на экране
    "сидячий": ("sedentary", 1.2),
    "лёгкий": ("light", 1.375),
    "легкий": ("light", 1.375),
    "умеренный": ("moderate", 1.55),
    "высокий": ("high", 1.725),
}


def _match_activity(text: str) -> Optional[tuple[str, float]]:
    """Ответ на «сколько тренировок в неделю»: подпись кнопки или просто число."""
    t = text.lower()
    for key, value in ACTIVITY_MAP.items():
        if key in t:
            return value
    m = re.fullmatch(r"\D*(\d{1,2})(?:\s*[-–—]\s*\d{1,2})?\D*", t)
    if not m:
        return None
    n = int(m.group(1))
    if n == 0:
        return ("sedentary", 1.2)
    if n <= 3:
        return ("light", 1.375)
    if n <= 5:
        return ("moderate", 1.55)
    return ("high", 1.725)


def _match_smoking(text: str) -> Optional[str]:
    """never / former / current. «да» и «нет» — только целиком: «никогда» содержит «да»."""
    t = text.lower().strip(" .!")
    if t == "нет" or "никогда" in t or "не кур" in t:
        return "never"
    if "раньше" in t or "бросил" in t:
        return "former"
    if t == "да" or "курю" in t:
        return "current"
    return None


# ─── Telegram helpers ─────────────────────────────────────────────────────


SEND_ATTEMPTS = 3
SEND_RETRY_DELAY = 1.0


async def send_message(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> None:
    """Send a message via Telegram Bot API."""
    bot_token = resolve_bot_token()
    if not bot_token:
        logger.warning("No BOT_TOKEN — cannot send message")
        return
    body = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        body["reply_markup"] = reply_markup
    # Без повтора один сетевой сбой обрывал анкету: ответ принят, а следующий вопрос не пришёл.
    # Все попытки вместе короче 15 с — дольше Postgres не держит открытую транзакцию.
    async with httpx.AsyncClient() as client:
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                response = await client.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json=body,
                    timeout=4.0,
                )
                if response.status_code == 200:
                    return
                problem = f"HTTP {response.status_code}: {response.text[:200]}"
                retriable = response.status_code == 429 or response.status_code >= 500
            except httpx.TransportError as e:
                # У сетевых ошибок httpx текст часто пустой — пишем тип.
                problem, retriable = type(e).__name__, True
            logger.error(f"Failed to send message to {chat_id}, attempt {attempt}/{SEND_ATTEMPTS}: {problem}")
            if not retriable:
                return
            if attempt < SEND_ATTEMPTS:
                await asyncio.sleep(SEND_RETRY_DELAY)


def _kb(rows: list[list[str]], one_time: bool = True) -> dict:
    return {"keyboard": rows, "one_time_keyboard": one_time, "resize_keyboard": True}


KB_SEX = _kb([["Мужской", "Женский"]])
KB_GOAL = _kb([["🔻 Похудеть", "⚖ Удержать вес"], ["💪 Набрать мышцы", "🛡 Здоровье и долголетие"]])
KB_WEIGHT = _kb([["Напишу позже"]])
KB_ACTIVITY = _kb([["🪑 Почти нет", "🚶 1–3"], ["🏃 4–5", "🏋 6 и больше"]])
KB_SMOKING = _kb([["Нет", "Раньше да", "Да"]])
KB_PERSONA = _kb(
    [
        ["🩺 Заботливый врач", "💪 Строгий тренер"],
        ["🔬 Дотошный профессор", "🧘 Спокойный наставник"],
        ["Пропустить"],
    ]
)

# Тексты вопросов — один источник и для первого показа, и для повтора.
QUESTIONS = {
    "goal": "<b>1 из 7.</b> Чего хочешь добиться? Выбери кнопку внизу 👇",
    "sex": "<b>2 из 7.</b> Твой пол? От него зависит норма калорий.",
    "age": "<b>3 из 7.</b> Сколько тебе лет? Напиши числом.",
    "height": "<b>4 из 7.</b> Какой у тебя рост в сантиметрах? Например, 172.",
    "weight": "<b>5 из 7.</b> Сколько весишь сейчас, в килограммах? Можно примерно.",
    "activity": "<b>6 из 7.</b> Сколько тренировок у тебя в обычную неделю?",
    "smoking": "<b>7 из 7.</b> Последний вопрос: куришь? Это нужно для расчёта биологического возраста.",
}
QUESTION_KEYBOARDS = {
    "goal": KB_GOAL,
    "sex": KB_SEX,
    "weight": KB_WEIGHT,
    "activity": KB_ACTIVITY,
    "smoking": KB_SMOKING,
}


KB_WELCOME = {
    "inline_keyboard": [
        [
            {"text": "Начать", "callback_data": "onb:start"},
            {"text": "Показать пример", "callback_data": "onb:example"},
        ]
    ]
}
KB_START = {"inline_keyboard": [[{"text": "Начать", "callback_data": "onb:start"}]]}

# Карточка-образец — одна и та же в примере до анкеты и в сообщении после неё.
SAMPLE_CARD = "<i>Омлет, тост, кофе · около 350 ккал\nБелки 18 г · жиры 22 г · углеводы 20 г</i>"
# Готовый текст: без вызова ИИ и без записи в дневник.
EXAMPLE_TEXT = (
    "Представь: ты завтракаешь и присылаешь мне фото тарелки. Я отвечаю:\n"
    f"<blockquote>{SAMPLE_CARD}</blockquote>\n"
    "Ты проверяешь карточку, нажимаешь «✅ Сохранить», и завтрак в дневнике.\n\n"
    "Потом спрашиваешь: «Чего не хватает в моём завтраке?» Я отвечаю:\n"
    "<blockquote><i>Клетчатки: в омлете её нет, в тосте мало. "
    "Добавь овощи или ягоды, а тост возьми цельнозерновой.</i></blockquote>\n"
    "Это был пример, в твой дневник ничего не записано. "
    "Попробуем на твоей еде? Сначала семь коротких вопросов."
)

# Сразу после анкеты человек сам выбирает, с чего начать.
NEXT_TEXT = "С чего начнём?"
KB_NEXT = {
    "inline_keyboard": [
        [
            {"text": "🍽 Записать еду", "callback_data": "onb:food"},
            {"text": "💬 Спросить ИИ", "callback_data": "onb:ask"},
        ]
    ]
}
# Про «Сохранить» говорим обязательно (#436): без нажатия запись пропадает.
FOOD_TEXT = (
    "Сфоткай, что ешь сейчас, или напиши, что было в последний раз. "
    "Например: «омлет из двух яиц, тост с маслом, кофе с молоком».\n\n"
    "В ответ придёт карточка:\n"
    f"{SAMPLE_CARD}\n\n"
    "Проверь её и нажми «✅ Сохранить», иначе запись пропадёт."
)
KB_AFTER_ANSWER = {
    "inline_keyboard": [
        [
            {"text": "🍽 Записать еду", "callback_data": "onb:food"},
            {"text": "💬 Ещё вопрос", "callback_data": "onb:ask"},
        ]
    ]
}
KB_ASK = {"inline_keyboard": [[{"text": "💬 Спросить ИИ", "callback_data": "onb:ask"}]]}
ASK_TEXT = "Выбери вопрос или напиши свой. А еду можно прислать в любой момент."

QUESTION_BY_GOAL = {
    "Похудеть": "Почему вес иногда стоит на месте?",
    "Удержать форму": "Как не набрать лишнего?",
    "Набрать мышцы": "Сколько раз в неделю тренироваться?",
}


def starter_questions(data: dict) -> list[str]:
    """Три готовых вопроса ИИ: про белок, про анализы по возрасту и один под цель."""
    age = data.get("age")
    return [
        "Сколько мне нужно белка?",
        f"Какие анализы сдать в {age}?" if age else "Какие анализы сдать в первую очередь?",
        QUESTION_BY_GOAL.get(data.get("goal"), "Что важнее: сон, еда или спорт?"),
    ]


def _kb_questions(questions: list[str]) -> dict:
    return {"inline_keyboard": [[{"text": q, "callback_data": f"onb:q{i}"}] for i, q in enumerate(questions)]}


async def _ask(chat_id: int, step: str) -> None:
    await send_message(chat_id, QUESTIONS[step], reply_markup=QUESTION_KEYBOARDS.get(step))


# Users who were mid-wizard on the old 10-step flow (name/birth_date/…/smoking/
# chronic/wearables) get remapped onto the nearest equivalent new-flow step.
LEGACY_STEP_MAP = {
    "name": "goal",
    "birth_date": "age",
    "chronic": "artifact",
    "wearables": "artifact",
}

# Human-readable (RU) labels for step keys shown to users in /setup messages —
# raw keys like "goal, birth_date" must never leak into user-facing text.
STEP_LABELS = {
    "name": "имя",
    "birth_date": "возраст",
    "age": "возраст",
    "sex": "пол",
    "height": "рост",
    "weight": "вес",
    "goal": "цель",
    "activity": "активность",
    "smoking": "курение",
}


# ─── Public entry points ──────────────────────────────────────────────────


async def start_wizard(payload: dict) -> None:
    """Back-compat alias."""
    await process_onboarding_message(payload)


async def process_onboarding_message(payload: dict) -> None:
    """Process one message in the onboarding state machine."""
    msg = payload.get("message") or payload.get("edited_message") or {}
    from_id = msg.get("from", {}).get("id")
    chat_id = msg.get("chat", {}).get("id")
    text = (msg.get("text") or "").strip()

    db = SessionLocal()
    try:
        user = db.query(User).filter_by(telegram_id=from_id).first()

        if not user:
            # deep-link: "/start <payload>" → track (b2c|b2b) + source-атрибуция
            payload_arg = ""
            if text.startswith("/start"):
                parts = text.split(maxsplit=1)
                payload_arg = parts[1].strip() if len(parts) > 1 else ""
            is_coach = payload_arg.startswith("coach")
            track = "b2b" if is_coach else "b2c"
            source = "" if is_coach else payload_arg

            if track == "b2b":
                from handlers.onboarding_coach import start_coach_onboarding

                await start_coach_onboarding(payload)
                return

            user = User(
                telegram_id=from_id,
                username=msg.get("from", {}).get("username"),
                first_name=(msg.get("from", {}) or {}).get("first_name") or "",
                cohort="external",
                pack_name="generic",
                onboarding_step="goal",
                onboarding_data={"track": track, "source": source},
                is_active=True,
            )
            db.add(user)
            db.commit()
            log_event(db, user_id=from_id, event="onboarding_started", track=track, source=source or None)
            db.commit()
            await _send_greeting(chat_id, user)
            return

        # Повторный /start посреди анкеты — не ответ на вопрос: показываем, где остановились.
        if text.split(maxsplit=1)[:1] == ["/start"]:
            if user.onboarding_step == "goal":
                await _send_greeting(chat_id, user)
            else:
                await _run_step(user, "", chat_id, db, prompt_only=True)
            return

        # От этого времени отсчитываются сутки до напоминания (core/reminders/onboarding_nudge.py).
        user.onboarding_data = {
            **(user.onboarding_data or {}),
            LAST_ANSWER_KEY: datetime.now(timezone.utc).isoformat(),
        }
        db.commit()
        await _run_step(user, text, chat_id, db)
    finally:
        db.close()


BUTTON_EVENTS = {
    "start": "questions_started",
    "example": "example_shown",
    "resume": "onboarding_resumed",
    "stop": "nudge_declined",
    # после анкеты
    "food": "next_food_chosen",
    "ask": "next_ask_chosen",
    "q0": "next_question_chosen",
    "q1": "next_question_chosen",
    "q2": "next_question_chosen",
}
AFTER_QUIZ = {"food", "ask", "q0", "q1", "q2"}


async def handle_button(user_id: int, chat_id: int, action: str) -> Optional[str]:
    """Кнопки вокруг анкеты. Возвращает вопрос для ИИ, если человек выбрал готовый."""
    db = SessionLocal()
    try:
        user = db.query(User).filter_by(telegram_id=user_id).first()
        if not user:
            await send_message(chat_id, "Напиши /start, и начнём.")
            return None
        done = user.onboarding_step == "done"
        if done and action not in AFTER_QUIZ | {"stop"}:
            db.rollback()
            await send_message(chat_id, "Анкета уже заполнена. Пришли фото еды или задай вопрос.")
            return None
        if not done and action in AFTER_QUIZ:
            # Старые кнопки, а анкета начата заново: возвращаем к текущему вопросу.
            await _run_step(user, "", chat_id, db, prompt_only=True)
            return None
        data = dict(user.onboarding_data or {})
        questions = starter_questions(data)
        question = questions[int(action[1])] if action in ("q0", "q1", "q2") else None
        log_event(
            db,
            user_id=user_id,
            event=BUTTON_EVENTS[action],
            track=data.get("track"),
            source=data.get("source") or None,
            meta={"question": action} if question else None,
        )
        db.commit()
        if action == "example":
            await send_message(chat_id, EXAMPLE_TEXT, reply_markup=KB_START)
        elif action == "food":
            await send_message(chat_id, FOOD_TEXT)
        elif action == "ask":
            await send_message(chat_id, ASK_TEXT, reply_markup=_kb_questions(questions))
        elif action in ("start", "resume"):
            await _run_step(user, "", chat_id, db, prompt_only=True)
        return question
    finally:
        db.close()


async def handle_setup_command(payload: dict) -> bool:
    """Handle /setup command for users with onboarding_step='done'.

    Detects which required fields are missing and resumes the wizard from
    the first missing step. Returns True if /setup was handled (wizard
    started), False if everything is already filled.
    """
    msg = payload.get("message") or {}
    from_id = msg.get("from", {}).get("id")
    chat_id = msg.get("chat", {}).get("id")

    db = SessionLocal()
    try:
        user = db.query(User).filter_by(telegram_id=from_id).first()
        if not user:
            await send_message(chat_id, "Сначала напиши /start — пройдём знакомство.")
            return True

        missing = _detect_missing_steps(user, db)
        if not missing:
            await send_message(
                chat_id,
                "✅ Профиль уже заполнен полностью. Поменять что-то можно в /profile.",
            )
            return True

        # Resume from first missing step
        # Анкета спросит только эти шаги (_advance), а не всё после первого пропуска.
        queue = [LEGACY_STEP_MAP.get(m, m) for m in missing]
        user.onboarding_step = queue[0]
        user.onboarding_data = {**(user.onboarding_data or {}), SETUP_QUEUE_KEY: queue}
        db.commit()
        await send_message(
            chat_id,
            f"Догоним пропущенные поля ({len(missing)} шт.): {', '.join(STEP_LABELS.get(m, m) for m in missing)}.",
        )
        # Trigger the question for the first missing step with empty input
        await _run_step(user, "", chat_id, db, prompt_only=True)
        return True
    finally:
        db.close()


# ─── State machine ────────────────────────────────────────────────────────


def _compute_goal(data: dict, user) -> dict:
    """BMR/TDEE/goal_kcal. Возвращает {} если веса нет."""
    w = data.get("weight_kg")
    if not w:
        return {}
    h = data.get("height_cm") or user.height_cm or 170
    age = data.get("age") or 30
    is_male = (data.get("sex") or user.sex or "male").lower() in ("male", "m")
    mult = data.get("activity_multiplier", 1.375)
    goal_pct = data.get("goal_pct", 0)
    bmr = mifflin_bmr("male" if is_male else "female", w, h, age)
    tdee = bmr * mult
    goal_kcal = round(tdee * (1 + goal_pct / 100))
    return {"bmr": round(bmr), "tdee": round(tdee), "goal_kcal": goal_kcal}


def _weight_forecast(goal_pct: int, tdee: float) -> dict:
    """Простая проекция: суточный дефицит ккал → кг/нед → дата −4 кг.
    7700 ккал ≈ 1 кг жира. Нулевой/положительный дефицит для похудения → 0."""
    daily_deficit = -tdee * (goal_pct / 100) if goal_pct < 0 else 0
    kg_per_week = round(daily_deficit * 7 / 7700, 2) if daily_deficit > 0 else 0
    target_date = None
    if kg_per_week > 0:
        from datetime import date as _date, timedelta

        weeks = 4 / kg_per_week
        target_date = (_date.today() + timedelta(weeks=weeks)).strftime("%d.%m")
    return {"kg_per_week": kg_per_week, "target_date": target_date}


def _norm_line(goal: dict, goal_pct: int) -> str:
    """Первая строка сообщения после анкеты: норма калорий, для похудения — темп."""
    if not goal:
        return "Готово! Норму посчитаю, когда узнаю вес. Напиши, например, «вес 74»."
    line = f"Готово! Твоя норма — <b>{goal['goal_kcal']} ккал в день</b>."
    kg_per_week = _weight_forecast(goal_pct, goal["tdee"])["kg_per_week"]
    if kg_per_week:
        pace = f"{kg_per_week:.1f}".replace(".", ",")
        line += f" Если её держаться, уйдёт примерно {pace} кг в неделю."
    return line


async def _show_artifact(user, data: dict, chat_id: int, db) -> None:
    """Считает норму, логирует E4 goal_computed и завершает анкету."""
    goal = _compute_goal(data, user)
    if goal:
        try:
            user.bmr = float(goal["bmr"])
        except Exception:
            pass
        data["weight_forecast"] = _weight_forecast(data.get("goal_pct", 0), goal["tdee"])
    log_event(
        db,
        user_id=user.telegram_id,
        event="goal_computed",
        track=data.get("track"),
        source=data.get("source") or None,
        meta={"goal_kcal": goal.get("goal_kcal")},
    )
    user.onboarding_data = data
    await _finish_onboarding(user, db, chat_id)


async def _send_greeting(chat_id: int, user: "User") -> None:
    hello = f"Привет, {html.escape(user.first_name)}!" if user.first_name else "Привет!"
    await send_message(
        chat_id,
        f"{hello} Я Botkin. Пришли мне фото тарелки, и я посчитаю калории и белок. "
        "Ещё можно спросить меня о здоровье, обычными словами.\n\n"
        "Сначала семь коротких вопросов, это около минуты. По ним я посчитаю твою норму на день, "
        "и сразу попробуем на твоей еде.",
        reply_markup=KB_WELCOME,
    )


SETUP_QUEUE_KEY = "setup_queue"


async def _advance(user, data: dict, chat_id: int, db, step: str) -> None:
    """Сохранить ответ и задать следующий вопрос; после /setup — только из пропущенных."""
    queue = data.pop(SETUP_QUEUE_KEY, None)
    if queue is not None:
        queue = queue[1:]
        step = queue[0] if queue else "done"
        if queue:
            data[SETUP_QUEUE_KEY] = queue
    user.onboarding_step = step
    user.onboarding_data = data
    db.commit()
    if step == "done":
        await send_message(
            chat_id, "✅ Готово, профиль заполнен. Норма на сегодня: /day", reply_markup={"remove_keyboard": True}
        )
        return
    await _ask(chat_id, step)


async def _run_step(user: User, text: str, chat_id: int, db, prompt_only: bool = False) -> None:
    """Execute one step of the wizard. If prompt_only=True, only re-prompts the question."""
    step = user.onboarding_step or "goal"
    if step in LEGACY_STEP_MAP:
        step = LEGACY_STEP_MAP[step]
        user.onboarding_step = step
        db.commit()
        if step == "artifact":
            await _show_artifact(user, dict(user.onboarding_data or {}), chat_id, db)
            return
    data = dict(user.onboarding_data or {})

    # ── Цель · 1/7 ───────────────────────────────────────────────
    if step == "goal":
        if prompt_only:
            await _ask(chat_id, "goal")
            return
        t = text.lower()
        match = next(((label, pct) for key, (label, pct) in GOAL_MAP.items() if key in t), None)
        if not match:
            await send_message(
                chat_id,
                "Пока понимаю только четыре варианта, они на кнопках внизу. Выбери самый близкий, потом можно поменять.",
                reply_markup=KB_GOAL,
            )
            return
        goal_label, goal_pct = match
        data["goal"] = goal_label
        data["goal_pct"] = goal_pct
        _ensure_user_settings(db, user.telegram_id, calorie_goal_pct=goal_pct)
        await _advance(user, data, chat_id, db, "sex")
        return

    # ── Пол · 2/7 ────────────────────────────────────────────────
    if step == "sex":
        if prompt_only:
            await _ask(chat_id, "sex")
            return
        t = text.upper().strip()
        if t.startswith("М") or t.startswith("M"):
            sex = "male"
        elif t.startswith("Ж") or t.startswith("F"):
            sex = "female"
        else:
            await send_message(chat_id, "Нажми одну из двух кнопок внизу.", reply_markup=KB_SEX)
            return
        user.sex = sex
        data["sex"] = sex
        await _advance(user, data, chat_id, db, "age")
        return

    # ── Возраст · 3/7 ────────────────────────────────────────────
    if step == "age":
        if prompt_only or not text:
            await _ask(chat_id, "age")
            return
        try:
            age = int(text)
            if not (10 <= age <= 100):
                raise ValueError
        except ValueError:
            await send_message(chat_id, "Нужно число от 10 до 100, например 42.")
            return
        data["age"] = age
        from datetime import date as _date

        user.birth_date = _date(_date.today().year - age, 1, 1)  # приблизительно, ±1 год
        await _advance(user, data, chat_id, db, "height")
        return

    # ── Рост · 4/7 ───────────────────────────────────────────────
    if step == "height":
        if prompt_only or not text:
            await _ask(chat_id, "height")
            return
        try:
            h = int(text)
            if not (100 <= h <= 230):
                raise ValueError
        except ValueError:
            await send_message(chat_id, "Нужно число от 100 до 230, например 172.")
            return
        user.height_cm = h
        data["height_cm"] = h
        await _advance(user, data, chat_id, db, "weight")
        return

    # ── Вес · 5/7 ────────────────────────────────────────────────
    if step == "weight":
        if prompt_only or not text:
            await _ask(chat_id, "weight")
            return
        if text.lower() in ("напишу позже", "позже", "не знаю", "later", "skip", "-", "пропустить"):
            w = None
        else:
            try:
                w = float(text.replace(",", "."))
                if not (30 <= w <= 300):
                    raise ValueError
            except ValueError:
                await send_message(
                    chat_id,
                    "Нужно число от 30 до 300, например 74,5. Или нажми «Напишу позже».",
                    reply_markup=KB_WEIGHT,
                )
                return
        data["weight_kg"] = w
        if w is not None:
            # Save as a Weight measurement point
            try:
                weight_entry = Weight(
                    user_id=user.telegram_id,
                    measured_at=datetime.now(timezone.utc),
                    weight=w,
                    source="onboarding",
                )
                db.add(weight_entry)
            except Exception as e:
                logger.warning(f"Could not save Weight for {user.telegram_id}: {e}")
        await _advance(user, data, chat_id, db, "activity")
        return

    # ── Активность · 6/7 ─────────────────────────────────────────
    if step == "activity":
        if prompt_only:
            await _ask(chat_id, "activity")
            return
        match = _match_activity(text)
        if not match:
            await send_message(chat_id, "Выбери самый близкий вариант на кнопках.", reply_markup=KB_ACTIVITY)
            return
        level, mult = match
        data["activity_level"] = level
        data["activity_multiplier"] = mult
        _ensure_user_settings(db, user.telegram_id, activity_level=level)
        await _advance(user, data, chat_id, db, "smoking")
        return

    # ── Курение · 7/7 → норма и просьба о еде (влияет на PhenoAge) ──
    if step == "smoking":
        if prompt_only:
            await _ask(chat_id, "smoking")
            return
        sm = _match_smoking(text)
        if not sm:
            await send_message(chat_id, "Выбери один из трёх вариантов внизу.", reply_markup=KB_SMOKING)
            return
        user.smoking_status = sm
        data["smoking"] = sm
        if SETUP_QUEUE_KEY in data:
            await _advance(user, data, chat_id, db, "done")
            return
        log_event(
            db,
            user_id=user.telegram_id,
            event="quiz_completed",
            track=data.get("track"),
            source=data.get("source") or None,
        )
        await _show_artifact(user, data, chat_id, db)  # логирует E4 и завершает анкету
        return

    # ── Артефакт (self-heal, если onboarding_step застрял на "artifact") ──
    if step == "artifact":
        await _show_artifact(user, data, chat_id, db)
        return

    # ── Персона: в новой анкете не спрашиваем, шаг для застрявших ──
    if step == "persona":
        from core.personas import PERSONAS, DEFAULT_PERSONA

        t = text.strip().lower()
        if prompt_only:
            await send_message(chat_id, "Каким тоном мне с тобой общаться?", reply_markup=KB_PERSONA)
            return
        skipped = t in ("пропустить", "skip", "-")
        chosen = (
            DEFAULT_PERSONA
            if skipped
            else next(
                (
                    p.key
                    for p in PERSONAS.values()
                    if p.display.lower() == t or p.display.split(maxsplit=1)[-1].lower() in t
                ),
                None,
            )
        )
        if chosen is None:
            await send_message(chat_id, "Выбери одну из кнопок или «Пропустить»", reply_markup=KB_PERSONA)
            return
        data["persona"] = chosen
        user.onboarding_data = data
        log_event(
            db,
            user_id=user.telegram_id,
            event="persona_selected",
            track=data.get("track"),
            source=data.get("source") or None,
            meta={"persona": chosen, "skipped": skipped},
        )
        db.commit()
        await _finish_onboarding(user, db, chat_id)
        return

    # already done
    if step == "done":
        logger.info(f"User {user.telegram_id} already done; router shouldn't route here")
        return


# ─── Finalisation ─────────────────────────────────────────────────────────


async def _finish_onboarding(user, db, chat_id: int) -> None:
    """Финал онбординга: токены, step=done, first_food_pending, норма калорий
    и выбор: записать еду или спросить ИИ.

    Анализы, болезни и лекарства спрашиваем позже, после первой сохранённой еды
    (handlers.first_food).
    """
    data = dict(user.onboarding_data or {})
    if not user.health_token:
        user.health_token = f"hvt_{user.telegram_id}_{secrets.token_hex(16)}"
    if not user.share_token:
        user.share_token = str(uuid.uuid4()).replace("-", "")[:32]
    if not db.query(NutritionLog.id).filter_by(user_id=user.telegram_id).first():
        data["first_food_pending"] = True
    user.onboarding_step = "done"
    user.onboarding_data = data
    db.commit()
    norm = _norm_line(_compute_goal(data, user), data.get("goal_pct", 0))
    db.rollback()  # чтение профиля открыло транзакцию, а дальше сеть
    # Два сообщения: убрать нижние кнопки и показать новые одним Telegram не даёт.
    await send_message(chat_id, norm, reply_markup={"remove_keyboard": True})
    await send_message(chat_id, NEXT_TEXT, reply_markup=KB_NEXT)


# ─── Helpers ──────────────────────────────────────────────────────────────


def _ensure_user_settings(db, user_id: int, **fields) -> None:
    """Upsert user_settings row with given fields."""
    us = db.query(UserSettings).filter_by(user_id=user_id).first()
    if us is None:
        us = UserSettings(user_id=user_id, **fields)
        db.add(us)
    else:
        for k, v in fields.items():
            setattr(us, k, v)


def _detect_missing_steps(user: User, db) -> list[str]:
    """Return list of onboarding steps with missing data, in canonical order."""
    data = user.onboarding_data or {}
    missing = []

    # birth_date
    if not user.birth_date:
        missing.append("birth_date")
    # sex
    if not user.sex or user.sex == "":
        missing.append("sex")
    # height
    if not user.height_cm:
        missing.append("height")
    # weight — check if any Weight record exists
    weight_count = db.query(Weight).filter_by(user_id=user.telegram_id).count()
    if weight_count == 0 and "weight_kg" not in data:
        missing.append("weight")
    # goal — calorie_goal_pct must be in user_settings
    us = db.query(UserSettings).filter_by(user_id=user.telegram_id).first()
    if not data.get("goal"):
        missing.append("goal")
    # activity
    if not (us and us.activity_level):
        missing.append("activity")
    # smoking (нужно для PhenoAge/биовозраста)
    if not user.smoking_status:
        missing.append("smoking")

    return missing
