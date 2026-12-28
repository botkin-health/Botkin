"""«Неделя знакомства»: еда в любые три дня → личный разбор питания.

Здесь состояние, тексты и решение о напоминании, без БД и сети. Нажатия обрабатывает
handlers/first_week.py, счётчик двигают handlers/first_food.py (карточка еды) и
scripts/server/send_reminders.py (еда, записанная мимо карточки, и напоминание).

Состояние — users.onboarding_data["first_week"]:
    status: offered | on | declined | done
    start:  день первой записи
    days:   дни, в которые человек что-то записал. Именно дни записи, а не дни еды:
            три дня, внесённые за один вечер, — ещё не привычка.
    reminded: напоминание уже было (оно одно)
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterable, Optional

KEY = "first_week"
GOAL = 3
WEEK = 7
REMIND_AFTER_DAYS = 2
DAYTIME = (time(10, 0), time(20, 0))

_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_UNTIL = ("понедельника", "вторника", "среды", "четверга", "пятницы", "субботы", "воскресенья")
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()

OFFER_TEXT = (
    "🎉 Первая запись есть!\n\n"
    "Запиши еду ещё в два любых дня на этой неделе, и я сделаю личный разбор: "
    "что в твоём питании уже хорошо и что стоит поправить."
)
# Болезни и лекарства в анкете не спрашиваем, поэтому просим здесь.
HEALTH_TEXT = (
    "Чтобы советы были точнее, напиши, если есть хронические болезни или постоянные лекарства. "
    "Анализы можно прислать фото или PDF прямо в чат."
)
DECLINED_TEXT = f"Хорошо. Записывай, когда удобно: фото, текст или голосовое.\n\n{HEALTH_TEXT}"


def _keyboard(*buttons: tuple[str, str]) -> dict:
    """callback_data — как у aiogram WeekCallback; совпадение проверяет тест."""
    return {"inline_keyboard": [[{"text": text, "callback_data": f"week:{action}"} for text, action in buttons]]}


KB_OFFER = _keyboard(("Давай", "yes"), ("Не сейчас", "no"))
KB_REVIEW = _keyboard(("📋 Получить разбор", "review"))


def new_state(today: date) -> dict:
    return {"status": "offered", "start": today.isoformat(), "days": [today.isoformat()]}


def add_days(state: dict, days: Iterable[date]) -> Optional[dict]:
    """Состояние с новыми днями или None, если новых нет."""
    known = set(state["days"])
    fresh = {d.isoformat() for d in days if d.isoformat() >= state["start"]} - known
    return {**state, "days": sorted(known | fresh)} if fresh else None


def is_ready(state: dict) -> bool:
    return len(state["days"]) >= GOAL


def _strip(state: dict) -> str:
    """«Пн ✓ · Вт · Ср ✓ · …» — семь дней, начиная с первой записи."""
    start = date.fromisoformat(state["start"])
    week = [start + timedelta(days=i) for i in range(WEEK)]
    if state["days"][-1] > week[-1].isoformat():  # третий день пришёлся уже на следующую неделю
        week = [date.fromisoformat(d) for d in state["days"]]
    return " · ".join(_SHORT[d.weekday()] + (" ✓" if d.isoformat() in state["days"] else "") for d in week)


def accepted_text(state: dict) -> str:
    last = date.fromisoformat(state["start"]) + timedelta(days=WEEK - 1)
    until = f"{_UNTIL[last.weekday()]}, {last.day} {_MONTHS[last.month - 1]}"
    return (
        f"Договорились! Первый день уже есть.\n\n{_strip(state)}\n\n"
        f"Запиши еду ещё в два любых дня до {until}. Пропуски ничего не обнуляют. "
        f"Если забудешь, напомню один раз.\n\n{HEALTH_TEXT}"
    )


def progress_text(state: dict) -> str:
    done = min(len(state["days"]), GOAL)
    if done == GOAL:
        return f"🎉 <b>3 дня из 3</b>\n{_strip(state)}\n\nЗаписей хватает. Разобрать твоё питание?"
    if done == 1:
        return f"<b>1 день из 3</b>\n{_strip(state)}\n\nНужны ещё два любых дня. Пропуски ничего не обнуляют."
    return (
        f"<b>{done} дня из 3</b>\n{_strip(state)}\n\n"
        "Ещё один любой день, и сделаю личный разбор. Пропуски ничего не обнуляют."
    )


def progress_keyboard(state: dict) -> Optional[dict]:
    return KB_REVIEW if is_ready(state) else None


def should_remind(state: dict, now_local: datetime) -> bool:
    """Один раз, только согласившимся: больше суток без записей и неделя ещё идёт."""
    if state["status"] != "on" or state.get("reminded") or is_ready(state):
        return False
    if not DAYTIME[0] <= now_local.time() < DAYTIME[1]:
        return False
    today = now_local.date()
    if today >= date.fromisoformat(state["start"]) + timedelta(days=WEEK):
        return False
    return (today - date.fromisoformat(state["days"][-1])).days >= REMIND_AFTER_DAYS


def remind_text(state: dict) -> str:
    left = "ещё один любой день" if len(state["days"]) == GOAL - 1 else "ещё два любых дня"
    return (
        f"До личного разбора питания осталось записать еду в {left}. "
        "Пришли фото или напиши, что было сегодня. Больше напоминать не буду."
    )
