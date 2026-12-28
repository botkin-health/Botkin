#!/usr/bin/env python3
"""Диспетчер напоминаний (еда + добавки). Запускается host-cron'ом через docker exec.

Cron на сервере (каждые 15 мин в дневном окне):
    */15 8-23 * * * docker exec <bot_container> python /app/scripts/server/send_reminders.py >> /var/log/botkin_reminders.log 2>&1

- Multi-user: каждому в его локальной TZ (core.infra.tz.get_user_tz).
- Идемпотентно: по каждому слоту/добавке шлём максимум раз в день (last_sent в UserSettings).
- Питание: фиксированные слоты (meal_reminder_times). Если приём уже залогирован рядом — пропускаем.
- Добавки: оживляет ранее «мёртвый» тумблер supplement_reminders_enabled.
  Если приём уже отмечен в supplements_log за сегодня — не напоминаем.

Запуск вручную:
    python scripts/server/send_reminders.py            # боевой прогон
    python scripts/server/send_reminders.py --dry-run  # ничего не шлёт, только лог
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

# Cron-процесс межпользовательский (ADR-0014): БД — ролью hv_system, если она
# заведена на стенде. Должно стоять ДО импорта database (движок строится при импорте).
if os.getenv("SYSTEM_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["SYSTEM_DATABASE_URL"]

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover - dotenv опционален
    pass

import requests  # noqa: E402

from core.health import weekly_nutrition  # noqa: E402
from core.infra.tz import get_user_tz  # noqa: E402
from core.reminders.meal_reminders import (  # noqa: E402
    DEFAULT_GRACE_MINUTES,
    build_reminder_text,
    due_slots,
    normalize_times,
    parse_hhmm,
)
from core.reminders import day_check, first_week, onboarding_nudge  # noqa: E402
from core.reminders.plan_close import (  # noqa: E402
    PLAN_CLOSE_KEY,
    build_keyboard,
    build_question,
    should_ask,
)

logger = logging.getLogger("send_reminders")

TELEGRAM_API_BASE = "https://api.telegram.org"
REQUEST_TIMEOUT = 15
SUPPLEMENT_KEY = "__supplement__"  # ключ дедупа добавок внутри meal_reminder_last_sent
SUPPLEMENT_WINDOW_MIN = 120  # окно после supplement_reminder_time
LOGGED_PRE_MINUTES = 90  # «приём залогирован», если запись в [slot-90, slot+grace]


def _send(token: str, chat_id: int, text: str, dry: bool, reply_markup: dict | None = None, html: bool = False) -> bool:
    if dry:
        logger.info("[dry] -> %s: %s", chat_id, text.replace("\n", " ")[:80])
        return True
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}
    if html:
        payload["parse_mode"] = "HTML"
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    resp = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    body = resp.json()
    if resp.status_code != 200 or not body.get("ok"):
        logger.error("Telegram error chat=%s: %s", chat_id, body.get("description", resp.text))
        return False
    return True


def _logged_labels(db, NutritionLog, uid, today, tz, meal_times, grace=DEFAULT_GRACE_MINUTES):
    """Метки слотов, для которых приём уже залогирован рядом по времени → не напоминаем."""
    logs = db.query(NutritionLog).filter(NutritionLog.user_id == uid, NutritionLog.date == today).all()
    logged_minutes: list[int] = []
    for lg in logs:
        if lg.meal_time is not None:
            logged_minutes.append(lg.meal_time.hour * 60 + lg.meal_time.minute)
        elif lg.created_at is not None:
            local = lg.created_at.astimezone(tz)
            logged_minutes.append(local.hour * 60 + local.minute)
    labels: set[str] = set()
    for label, hhmm in meal_times.items():
        t = parse_hhmm(hhmm)
        slot_min = t.hour * 60 + t.minute
        if any(slot_min - LOGGED_PRE_MINUTES <= m <= slot_min + grace for m in logged_minutes):
            labels.add(label)
    return labels


def _supplement_taken_today(db, SupplementLog, uid, today) -> bool:
    """Отмечен ли сегодня (локальная дата пользователя) хоть один приём добавок/лекарств.

    Напоминание о добавках одно в день, поэтому любая отметка за сегодня означает
    «уже принял» — напоминать не надо. Дата в supplements_log пишется локальная.
    """
    return (
        db.query(SupplementLog.id).filter(SupplementLog.user_id == uid, SupplementLog.date == today).first() is not None
    )


def dispatch_plan_close(db, token: str, dry: bool = False, now_fn=None) -> int:
    """Вечерний вопрос «план доеден целиком?» (#407) — отдельный проход по ВСЕМ
    пользователям с открытыми планами на сегодня (не только тем, у кого включены
    meal_reminders_enabled/supplement_reminders_enabled — это отдельная фича).

    now_fn(tz) -> datetime — инжектируемый источник времени для тестов
    (по умолчанию datetime.now(tz)).
    """
    from core.infra.tz import get_user_tz  # lazy: патчится в тестах поверх модуля
    from database.crud import get_open_plans
    from database.models import NutritionLog, UserSettings

    if now_fn is None:

        def now_fn(tz):
            return datetime.now(tz)

    sent = 0
    changed_any = False

    # Дата тоже из now_fn — иначе тесты с фиксированной датой ломаются на следующий день.
    today_utc = now_fn(timezone.utc).date()
    date_window = [today_utc - timedelta(days=1), today_utc, today_utc + timedelta(days=1)]
    candidate_uids = [
        row[0]
        for row in (
            db.query(NutritionLog.user_id)
            .filter(NutritionLog.status == "plan", NutritionLog.date.in_(date_window))
            .distinct()
            .all()
        )
        if row[0] is not None
    ]

    for uid in candidate_uids:
        try:
            tz = get_user_tz(uid)
            now_local = now_fn(tz)
            today = now_local.date()

            plans = get_open_plans(db, uid, today)
            if not plans:
                continue

            settings = db.query(UserSettings).filter(UserSettings.user_id == uid).first()
            if settings is None:
                settings = UserSettings(user_id=uid)
                db.add(settings)
                db.flush()

            today_iso = today.isoformat()
            last_sent = dict(settings.meal_reminder_last_sent or {})
            if not should_ask(now_local, last_sent, today_iso):
                continue

            kcal_total = sum(float((plan.totals or {}).get("calories", 0) or 0) for plan in plans)
            text = build_question(len(plans), kcal_total)
            keyboard = build_keyboard(today_iso)

            if _send(token, uid, text, dry, reply_markup=keyboard):
                last_sent[PLAN_CLOSE_KEY] = today_iso
                settings.meal_reminder_last_sent = last_sent
                sent += 1
                changed_any = True
                if not dry:
                    # Коммит на каждого пользователя: rollback при ошибке следующего
                    # не должен стирать уже проставленный дедуп-ключ (иначе повторный вопрос).
                    db.commit()

        except Exception:  # noqa: BLE001 — один пользователь не должен срывать рассылку остальным
            logger.exception("plan_close: ошибка для user_id=%s, пропускаю", uid)
            db.rollback()
            continue

    if changed_any and not dry:
        db.commit()

    return sent


def dispatch_day_check(db, token: str, dry: bool = False, now_fn=None) -> int:
    """Утренний вопрос «вчера внёс всё?» (ADR-0015) — всем, у кого вчера есть лог
    заметно меньше обычного и ещё нет отметки в nutrition_day_status."""
    from core.infra.tz import get_user_tz  # lazy: патчится в тестах поверх модуля
    from database.crud import get_daily_calories_by_period, get_day_statuses_by_period
    from database.models import NutritionLog, UserSettings

    if now_fn is None:

        def now_fn(tz):
            return datetime.now(tz)

    sent = 0
    today_utc = now_fn(timezone.utc).date()
    date_window = [today_utc - timedelta(days=2), today_utc - timedelta(days=1), today_utc]
    candidate_uids = [
        row[0]
        for row in db.query(NutritionLog.user_id).filter(NutritionLog.date.in_(date_window)).distinct().all()
        if row[0] is not None
    ]

    for uid in candidate_uids:
        try:
            tz = get_user_tz(uid)
            now_local = now_fn(tz)
            today = now_local.date()
            today_iso = today.isoformat()

            settings = db.query(UserSettings).filter(UserSettings.user_id == uid).first()
            last_sent = dict((settings.meal_reminder_last_sent if settings else None) or {})
            if not day_check.in_window(now_local, last_sent, today_iso):
                continue

            yesterday = today - timedelta(days=1)
            start = today - timedelta(days=day_check.HISTORY_DAYS + 1)
            intake = get_daily_calories_by_period(db, uid, start, yesterday)
            statuses = get_day_statuses_by_period(db, uid, start, yesterday)
            typical = day_check.typical_day_kcal(intake, statuses, before=yesterday)
            y_kcal = intake.get(yesterday, 0.0)
            ask = day_check.should_ask_about(y_kcal, typical, yesterday in statuses)

            if ask:
                text = day_check.build_question(yesterday, y_kcal, typical)
                if not _send(token, uid, text, dry, reply_markup=day_check.build_keyboard(yesterday.isoformat())):
                    continue
                sent += 1

            # Дедуп ставим и когда не спросили: решение на сегодня принято,
            # не пересчитывать каждые 15 минут окна.
            if settings is None:
                settings = UserSettings(user_id=uid)
                db.add(settings)
            last_sent[day_check.DAY_CHECK_KEY] = today_iso
            settings.meal_reminder_last_sent = last_sent
            if not dry:
                db.commit()
        except Exception:  # noqa: BLE001 — один пользователь не должен срывать рассылку остальным
            logger.exception("day_check: ошибка для user_id=%s, пропускаю", uid)
            db.rollback()
            continue

    return sent


def dispatch_onboarding_nudge(db, token: str, dry: bool = False, now_fn=None) -> int:
    """Одно напоминание тем, кто бросил анкету сутки назад.

    Отметку ставим ДО отправки: если Telegram не принял сообщение, человек его не
    получит, зато никто не получит два.
    """
    from core.infra.tz import get_user_tz  # lazy: патчится в тестах поверх модуля
    from database.models import User, log_event

    if now_fn is None:

        def now_fn(tz):
            return datetime.now(tz)

    # health_token появляется в конце анкеты: с ним человек уже прошёл её раньше
    # и сейчас дозаполняет поля через /setup.
    candidate_uids = [
        row[0]
        for row in db.query(User.telegram_id)
        .filter(
            User.onboarding_step.in_(onboarding_nudge.STEPS),
            User.is_active.is_(True),
            User.health_token.is_(None),
        )
        .all()
    ]
    sent = 0
    for uid in candidate_uids:
        try:
            now_local = now_fn(get_user_tz(uid))
            # Перечитываем под блокировкой: человек мог ответить, пока шла рассылка.
            user = db.query(User).filter(User.telegram_id == uid).with_for_update().populate_existing().one()
            data = dict(user.onboarding_data or {})
            step = user.onboarding_step
            if not onboarding_nudge.should_nudge(now_local, step, user.registered_at, data):
                db.rollback()
                continue
            text = onboarding_nudge.build_text(user.first_name, step)
            if dry:
                db.rollback()
            else:
                user.onboarding_data = {**data, onboarding_nudge.SENT_KEY: now_local.isoformat()}
                log_event(
                    db,
                    user_id=uid,
                    event="nudge_sent",
                    track=data.get("track"),
                    source=data.get("source") or None,
                    meta={"step": step},
                )
                db.commit()
            if _send(token, uid, text, dry, reply_markup=onboarding_nudge.build_keyboard()):
                sent += 1
        except Exception:  # noqa: BLE001 — один пользователь не должен срывать рассылку остальным
            logger.exception("onboarding_nudge: ошибка для user_id=%s, пропускаю", uid)
            db.rollback()
    return sent


def dispatch_first_week(db, token: str, dry: bool = False, now_fn=None) -> int:
    """«Неделя знакомства»: дни, записанные мимо карточки (мини-апп, ИИ), и одно напоминание.

    Отметка — до отправки, как в dispatch_onboarding_nudge: лучше потерять сообщение, чем прислать два.
    """
    from core.infra.tz import get_user_tz  # lazy: патчится в тестах поверх модуля
    from database.models import NutritionLog, User, log_event

    if now_fn is None:

        def now_fn(tz):
            return datetime.now(tz)

    def state_of(data) -> dict:
        return (data or {}).get(first_week.KEY) or {}

    query = db.query(User.telegram_id, User.onboarding_data).filter(User.is_active.is_(True))
    candidate_uids = [
        uid
        for uid, data in query.all()
        if state_of(data).get("status") == "on" and not first_week.is_ready(state_of(data))
    ]
    sent = 0
    for uid in candidate_uids:
        try:
            tz = get_user_tz(uid)
            now_local = now_fn(tz)
            user = db.query(User).filter(User.telegram_id == uid).with_for_update().populate_existing().one()
            data = dict(user.onboarding_data or {})
            state = state_of(data)
            if state.get("status") != "on" or first_week.is_ready(state):
                db.rollback()
                continue
            start = datetime.fromisoformat(state["start"]).replace(tzinfo=tz)
            saved = db.query(NutritionLog.created_at).filter(
                NutritionLog.user_id == uid, NutritionLog.created_at >= start
            )
            days = {(at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(tz).date() for (at,) in saved}
            fresh = first_week.add_days(state, days)
            if fresh:
                event, text, keyboard = (
                    "week_day",
                    first_week.progress_text(fresh),
                    first_week.progress_keyboard(fresh),
                )
            elif first_week.should_remind(state, now_local):
                fresh = {**state, "reminded": True}
                event, text, keyboard = "week_reminded", first_week.remind_text(state), None
            else:
                db.rollback()
                continue
            if dry:
                db.rollback()
            else:
                user.onboarding_data = {**data, first_week.KEY: fresh}
                log_event(
                    db,
                    user_id=uid,
                    event=event,
                    track=data.get("track"),
                    source=data.get("source") or None,
                    meta={"days": len(fresh["days"])},
                )
                db.commit()
            if _send(token, uid, text, dry, reply_markup=keyboard, html=True):
                sent += 1
        except Exception:  # noqa: BLE001 — один пользователь не должен срывать рассылку остальным
            logger.exception("first_week: ошибка для user_id=%s, пропускаю", uid)
            db.rollback()
    return sent


def dispatch_week_summary(db, token: str, dry: bool = False, now_fn=None) -> int:
    """Итог недели в воскресенье вечером — всем, у кого записей хватает и кто не отказался.

    Отметка — до ИИ и отправки, как в dispatch_onboarding_nudge: лучше потерять сообщение, чем прислать два.
    """
    from core.infra.tz import get_user_tz  # lazy: патчится в тестах поверх модуля
    from database.models import NutritionLog, User

    if now_fn is None:

        def now_fn(tz):
            return datetime.now(tz)

    since = now_fn(timezone.utc).date() - timedelta(days=7)
    people = (
        db.query(User.telegram_id, User.onboarding_data)
        .filter(
            User.is_active.is_(True),
            User.telegram_id.in_(db.query(NutritionLog.user_id).filter(NutritionLog.date >= since)),
        )
        .all()
    )
    db.rollback()  # дальше ИИ: транзакцию через сеть не держим
    sent = 0
    for uid, data in people:
        try:
            now_local = now_fn(get_user_tz(uid))
            if not weekly_nutrition.is_sunday_time((data or {}).get(weekly_nutrition.KEY) or {}, now_local):
                continue
            week = weekly_nutrition.build_week(uid, now_local)
            if not week.enough:
                continue
            step = None
            if not dry:
                weekly_nutrition.update_state(uid, "week_summary_sent", sent=now_local.date().isoformat())
                try:
                    step = weekly_nutrition.week_step(uid, week)
                except Exception:  # noqa: BLE001 — итог полезен и без совета
                    logger.exception("week_summary: ИИ не ответил user_id=%s", uid)
            if _send(token, uid, week.with_step(step), dry, reply_markup=weekly_nutrition.KB_SUNDAY, html=True):
                sent += 1
        except Exception:  # noqa: BLE001 — один пользователь не должен срывать рассылку остальным
            logger.exception("week_summary: ошибка для user_id=%s, пропускаю", uid)
    return sent


def run(dry: bool = False) -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token and not dry:
        logger.error("TELEGRAM_BOT_TOKEN env var not set")
        return 1

    from database import SessionLocal
    from database.models import NutritionLog, SupplementLog, User, UserSettings

    db = SessionLocal()
    sent_total = 0
    try:
        rows = (
            db.query(UserSettings, User)
            .join(User, User.telegram_id == UserSettings.user_id)
            .filter(
                (UserSettings.meal_reminders_enabled.is_(True)) | (UserSettings.supplement_reminders_enabled.is_(True))
            )
            .all()
        )
        for settings, user in rows:
            uid = user.telegram_id
            tz = get_user_tz(uid)
            now_local = datetime.now(tz)
            today = now_local.date()
            today_iso = today.isoformat()
            last_sent = dict(settings.meal_reminder_last_sent or {})
            changed = False

            # --- Питание ---
            if settings.meal_reminders_enabled:
                meal_times = normalize_times(settings.meal_reminder_times or {})
                if meal_times:
                    logged = _logged_labels(db, NutritionLog, uid, today, tz, meal_times)
                    for slot in due_slots(
                        now_local=now_local,
                        meal_times=meal_times,
                        last_sent=last_sent,
                        logged_labels=logged,
                    ):
                        if _send(token, uid, build_reminder_text(slot.label), dry):
                            last_sent[slot.label] = today_iso
                            sent_total += 1
                            changed = True

            # --- Добавки (оживляем мёртвый тумблер) ---
            if settings.supplement_reminders_enabled and settings.supplement_reminder_time:
                if last_sent.get(SUPPLEMENT_KEY) != today_iso:
                    st = settings.supplement_reminder_time
                    slot_dt = now_local.replace(hour=st.hour, minute=st.minute, second=0, microsecond=0)
                    mins_since = (now_local - slot_dt).total_seconds() / 60.0
                    if 0 <= mins_since <= SUPPLEMENT_WINDOW_MIN:
                        if _supplement_taken_today(db, SupplementLog, uid, today):
                            # Уже отметил приём сегодня — не напоминаем и закрываем день,
                            # чтобы не дёргать БД каждые 15 минут окна.
                            last_sent[SUPPLEMENT_KEY] = today_iso
                            changed = True
                        else:
                            text = "💊 Напоминание: не забудьте принять добавки/лекарства и отметить приём."
                            if _send(token, uid, text, dry):
                                last_sent[SUPPLEMENT_KEY] = today_iso
                                sent_total += 1
                                changed = True

            if changed:
                settings.meal_reminder_last_sent = last_sent

        if not dry:
            db.commit()

        # --- Вечерний вопрос «план доеден целиком?» (#407) — отдельный проход,
        # для ВСЕХ пользователей с открытыми планами (не только тех, у кого
        # включены meal_reminders_enabled/supplement_reminders_enabled выше). ---
        plan_close_sent = dispatch_plan_close(db, token, dry)
        sent_total += plan_close_sent

        # --- Утренний вопрос «вчера внёс всё?» (ADR-0015) — тоже для всех. ---
        sent_total += dispatch_day_check(db, token, dry)

        # --- Одно напоминание бросившим анкету. ---
        sent_total += dispatch_onboarding_nudge(db, token, dry)

        # --- «Неделя знакомства»: счётчик и одно напоминание согласившимся. ---
        sent_total += dispatch_first_week(db, token, dry)

        # --- Итог недели в воскресенье вечером. ---
        sent_total += dispatch_week_summary(db, token, dry)
    finally:
        db.close()

    logger.info("Reminders dispatch done, sent=%d", sent_total)
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Диспетчер напоминаний еда+добавки")
    parser.add_argument("--dry-run", action="store_true", help="ничего не отправлять, только логировать")
    args = parser.parse_args()
    return run(dry=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
