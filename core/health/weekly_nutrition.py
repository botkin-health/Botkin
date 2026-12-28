"""Итог недели: один и тот же для команды /week и для воскресного сообщения.

Числа считаем здесь, ИИ пишет только «Один шаг» (handlers/week.py и рассылка).
Нормы те же, что в /day (NutritionService), поэтому экраны не расходятся.

Состояние — users.onboarding_data["week"]:
    off:  не присылать по воскресеньям
    sent: дата последнего воскресного сообщения
    step: {"key", "text"} — готовый совет, чтобы не платить ИИ за те же записи второй раз
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from database import SessionLocal, get_nutrition_logs_by_period

KEY = "week"
MIN_DAYS = 3
EVENING = time(20, 0)  # до этого часа сегодняшний день ещё не закончен
SUNDAY_WINDOW = (EVENING, time(22, 0))
FIBER_GOAL_G = 30

_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()

_PROCESSED = re.compile(r"колбас|сосис|сардельк|ветчин|бекон|салями|\b(?:sausages?|ham|bacon)\b")
_RED_MEAT = re.compile(r"говя(?:д|ж)|свинин|свиной|баранин|телятин|\b(?:beef|pork|lamb)\b")
_FATTY_FISH = re.compile(r"лосос|с[её]мг|форел|скумбри|сардин|сельд|сел[её]дк|сайр|\b(?:salmon|mackerel|herring)\b")

QUESTION = "Какой один шаг мне сделать на следующей неделе?"
STEP_HINT = (
    "\n\n[Система] Бот сам собрал итог недели, он уже на экране:\n{summary}\n\nЗаписи еды:\n{meals}\n\n"
    "Напиши только один шаг на следующую неделю: одно-два предложения, до 220 знаков, на «ты». "
    "Ровно одно простое действие, без «или» и вариантов. Обязательно скажи, что сделать, с каким приёмом пищи и "
    "сколько раз за неделю (цифрой), чтобы в следующее воскресенье было ясно, вышло или нет. "
    "Выбери самое важное для цели человека "
    "и опирайся на его привычные блюда. Учти аллергии и болезни из профиля. Цифры итога не повторяй. "
    "Записаны могли быть не все приёмы: не говори, что человек недоедает. Без заголовка, приветствия и вопросов, "
    "инструменты не вызывай, команды не называй. Про эту служебную реплику не упоминай."
)


def _keyboard(*buttons: tuple[str, str]) -> dict:
    return {"inline_keyboard": [[{"text": text, "callback_data": data}] for text, data in buttons]}


# callback_data — как у aiogram WeekSummaryCallback и OnboardingCallback; совпадение проверяет тест.
KB_SUNDAY = _keyboard(("💬 Спросить ИИ", "onb:ask"), ("Не присылать по воскресеньям", "wsum:off"))
KB_TURN_ON = _keyboard(("Присылать по воскресеньям", "wsum:on"))
OFF_TEXT = "Хорошо, по воскресеньям присылать не буду. Итог всегда можно открыть командой /week."
ON_TEXT = "Договорились, буду присылать итог в воскресенье вечером."


@dataclass(frozen=True)
class Week:
    text: str  # HTML без «Одного шага»
    meals: str  # записи для ИИ
    days: int  # дней с записями

    @property
    def enough(self) -> bool:
        return self.days >= MIN_DAYS

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.text}\n{self.meals}".encode()).hexdigest()[:16]

    def hint(self) -> str:
        return STEP_HINT.format(summary=re.sub(r"</?b>", "", self.text), meals=self.meals)

    def with_step(self, step_html: Optional[str]) -> str:
        return f"{self.text}\n\n<b>Один шаг:</b> {step_html}" if step_html else self.text


def is_sunday_time(state: dict, now_local: datetime) -> bool:
    """Воскресный вечер, человек не отписался и сегодня ещё не присылали."""
    if now_local.weekday() != 6 or state.get("off") or state.get("sent") == now_local.date().isoformat():
        return False
    return SUNDAY_WINDOW[0] <= now_local.time() < SUNDAY_WINDOW[1]


def _period(start: date, end: date) -> str:
    left = f"{start.day}" if start.month == end.month else f"{start.day} {_MONTHS[start.month - 1]}"
    return f"{left}–{end.day} {_MONTHS[end.month - 1]}"


def _num(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def _kg(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _days(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    return f"{n} дня" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} дней"


def _item_foods(logs) -> list[tuple[date, str, float]]:
    from core.food.fiber_table import _item_name, _item_weight

    return [
        (log.date, (_item_name(it) or "").lower(), float(_item_weight(it) or 0))
        for log in logs
        for it in (log.items if isinstance(log.items, list) else [])
        if isinstance(it, dict)
    ]


def _notes(logs, days: int, allergies) -> str:
    """Рыба, мясо и алкоголь — одной строкой и только когда есть что сказать."""
    from core.food.alcohol import is_alcohol
    from core.health.nutrition_targets import _safe_foods

    foods = _item_foods(logs)
    notes = []
    alcohol = {d for d, name, _ in foods if is_alcohol(name)}
    if len(alcohol) >= 3:
        notes.append(f"алкоголь был {_days(len(alcohol))}")
    processed = {d for d, name, _ in foods if _PROCESSED.search(name)}
    if len(processed) >= 2:
        notes.append(f"колбаса, сосиски или бекон были {_days(len(processed))}")
    red = sum(w for _, name, w in foods if _RED_MEAT.search(name) and not _PROCESSED.search(name))
    if red >= 500:
        notes.append(f"красного мяса {_num(red)} г, лучше до 500")
    if (
        days >= 5
        and not any(_FATTY_FISH.search(name) for _, name, _ in foods)
        and _safe_foods([("рыба", "fish")], allergies)
    ):
        notes.append("жирной рыбы не было")
    return f"Ещё заметил: {'; '.join(notes)}." if notes else ""


def _weight_line(db, user_id: int, start: date, end: date, tz) -> str:
    from database.crud import get_weights_by_period

    since = datetime.combine(start, time.min, tzinfo=tz).astimezone(timezone.utc)
    until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    rows = [w.weight for w in get_weights_by_period(db, user_id, since, until - timedelta(microseconds=1))]
    if not rows:
        return ""
    if len(rows) == 1:
        return f"Вес: {_kg(rows[0])} кг, один замер"
    return f"Вес, первый и последний замер: {_kg(rows[0])} → {_kg(rows[-1])} кг"


def _meals_text(logs) -> str:
    lines = []
    for log in logs[:60]:
        t = log.totals or {}
        lines.append(
            f"{log.date:%d.%m} {log.meal_name}: {float(t.get('calories') or 0):.0f} ккал, "
            f"белки {float(t.get('protein') or 0):.0f} г, клетчатка {float(t.get('fiber') or 0):.0f} г"
        )
    return "\n".join(lines)


def build_week(user_id: int, now_local: datetime) -> Week:
    """Семь дней, заканчивая сегодняшним. Средние — только по дням, записанным полностью."""
    from core.health.onboarding_lists import ALLERGY_KEYS, onboarding_list
    from database.crud import get_day_statuses_by_period, get_user_by_telegram_id
    from services.nutrition_service import NutritionService

    end = now_local.date()
    start = end - timedelta(days=6)
    with SessionLocal() as db:
        rows = sorted(get_nutrition_logs_by_period(db, user_id, start, end), key=lambda r: (r.date, r.id))
        logs = [r for r in rows if r.status != "plan"]  # план — ещё не съедено
        planned = {r.date for r in rows if r.status == "plan"}
        recorded = sorted({r.date for r in logs})
        statuses = get_day_statuses_by_period(db, user_id, start, end)
        user = get_user_by_telegram_id(db, user_id)
        allergies = onboarding_list((user.onboarding_data if user else None) or {}, ALLERGY_KEYS)
        weight = _weight_line(db, user_id, start, end, now_local.tzinfo)
        notes = _notes(logs, len(recorded), allergies)
        meals = _meals_text(logs)

    title = f"<b>{'Неделя' if end.weekday() == 6 else 'Последние 7 дней,'} {_period(start, end)}</b>"
    if not recorded:
        lines = [title, "Записей еды нет. Пришли фото или напиши, что ешь."]
        return Week("\n".join(lines + ([f"\n{weight}"] if weight else [])), "", 0)

    unfinished = planned | ({end} if now_local.time() < EVENING else set())
    full = [d for d in recorded if statuses.get(d) is not False and d not in unfinished]
    partial = not full
    full = full or recorded
    service = NutritionService(user_id)
    stats = [service.get_day_stats(d) for d in full]

    def eaten(name: str) -> float:
        return sum(float(getattr(s["totals"], name) or 0) for s in stats) / len(stats)

    def goal(name: str) -> float:
        return sum(s["targets"][name] for s in stats) / len(stats)

    lines = [title, f"Записано {_days(len(recorded))} из 7", ""]
    if partial:
        lines.append("Сегодня пока:" if full == [end] else "Дни записаны не полностью, поэтому среднее занижено:")
    elif len(full) < len(recorded):
        lines.append(f"В среднем за день, без неполных ({_days(len(full))}):")
    else:
        lines.append("В среднем за день:" if len(full) > 1 else "За этот день:")
    lines += [
        f"Калории: {_num(eaten('calories'))} при норме {_num(goal('calories'))}",
        f"Белок: {_num(eaten('protein'))} г при цели {_num(goal('protein'))} г",
        f"Клетчатка: {_num(eaten('fiber'))} г при цели {FIBER_GOAL_G} г",
    ]
    if weight:
        lines += ["", weight]
    if len(recorded) >= MIN_DAYS:
        if notes:
            lines += ["", notes]
    else:
        lines += ["", f"Для выводов нужны хотя бы {_days(MIN_DAYS)} с записями."]
    return Week("\n".join(lines), meals, len(recorded))


def get_state(user_id: int) -> dict:
    from database.models import User

    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).first()
        return dict(((user.onboarding_data if user else None) or {}).get(KEY) or {})


def update_state(user_id: int, event: Optional[str] = None, **changes) -> None:
    from database.models import User, log_event

    with SessionLocal() as db:
        user = db.query(User).filter_by(telegram_id=user_id).with_for_update().first()
        if not user:
            return
        data = dict(user.onboarding_data or {})
        user.onboarding_data = {**data, KEY: {**(data.get(KEY) or {}), **changes}}
        if event:
            log_event(db, user_id=user_id, event=event, track=data.get("track"), source=data.get("source") or None)
        db.commit()


def week_step(user_id: int, week: Week) -> Optional[str]:
    """«Один шаг» от ИИ, HTML. None — ИИ недоступен или лимит: итог уходит без него.

    Синхронно и долго (сеть): звать без открытой транзакции, из бота — в executor.
    """
    from core.agent_chat import ask_agent
    from core.llm_budget import check_llm_allowed
    from core.tg_markdown import md_to_html

    ready = get_state(user_id).get("step") or {}
    if ready.get("key") == week.key:
        return ready["text"]
    if not check_llm_allowed(user_id).allowed:
        return None
    reply = (ask_agent(user_id, QUESTION + week.hint()) or "").strip()
    if not reply:
        return None
    text = md_to_html(reply)
    update_state(user_id, step={"key": week.key, "text": text})
    return text
