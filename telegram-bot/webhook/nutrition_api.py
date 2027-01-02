"""FastAPI router for the nutrition day editor.

All endpoints require a valid Telegram WebApp initData in `Authorization: tma <initData>`.
User scope is enforced by extracting user_id from verified initData.
"""

import asyncio
import logging
from datetime import date as date_type
from datetime import time as time_type
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from database import SessionLocal
from database.models import NutritionLog
from database.crud import (
    create_nutrition_log,
    get_activity_by_date,
    get_nutrition_log_by_key,
    get_nutrition_logs_by_date,
    get_nutrition_totals_by_date,
    update_nutrition_item_weight,
    update_nutrition_meal_fields,
    delete_nutrition_item,
    delete_nutrition_log,
    get_recent_product_names,
    set_meal_status,
)
from core.health.garmin_data import sync_today_garmin
from webhook.tg_auth import get_tg_user
from webhook.nutrition_slots import SLOTS, slot_center_time, slot_from_meal, slot_label_ru
from webhook.nutrition_goals import compute_goals
from core.food.nutrition import process_llm_food_data
from core.food.fiber_table import enrich_items_with_fiber, meal_fiber
from core.llm_budget import check_llm_allowed
from helpers.db_save import MAX_SAME_MEAL_ROWS, MEAL_NAME_MAX_LEN, normalize_item_to_canonical

logger = logging.getLogger(__name__)
router = APIRouter()


def _item_to_wire(idx: int, it: dict) -> dict:
    # drinks (алкоголь) и note отдаём, только если есть: приложение вернёт их при сохранении.
    extra = {k: it[k] for k in ("drinks", "note") if it.get(k)}
    return {
        "idx": idx,
        "name": it.get("product") or it.get("name") or it.get("food") or "",
        "weight": round(float(it.get("weight_g") or it.get("amount") or 0), 1),
        "kcal": round(float(it.get("calories") or 0), 1),
        "p": round(float(it.get("protein") or 0), 1),
        "f": round(float(it.get("fats") or 0), 1),
        "c": round(float(it.get("carbs") or 0), 1),
        "fib": int(round(float(it.get("fiber") or 0))),
        **extra,
    }


def _totals_to_wire(t: dict) -> dict:
    return {
        "kcal": round(float(t.get("calories") or 0), 1),
        "p": round(float(t.get("protein") or 0), 1),
        "f": round(float(t.get("fats") or 0), 1),
        "c": round(float(t.get("carbs") or 0), 1),
        "fib": int(round(float(t.get("fiber") or 0))),
    }


@router.get("/api/day")
async def get_day(
    date: str = Query(..., description="YYYY-MM-DD"),
    tg_user: dict = Depends(get_tg_user),
):
    try:
        for_date = date_type.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date {date!r}, use YYYY-MM-DD")

    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")

    db = SessionLocal()
    try:
        db.expire_all()
        rows = get_nutrition_logs_by_date(db, user_id=user_id, date=for_date)
        meals = []
        total_fiber_enriched = 0.0
        for r in rows:
            slot = slot_from_meal(r.meal_name, r.meal_time)
            # Enrich items with fiber fallback for legacy records that lack it.
            # Mutates a copy of the JSONB list — safe, not persisted to DB here.
            items_enriched = enrich_items_with_fiber([dict(it) for it in (r.items or [])])
            # Prefer enriched fiber over stored totals.fiber (which is often 0 for
            # historical records written before fiber was tracked consistently).
            meal_totals = dict(r.totals or {})
            # Правило то же, что в get_nutrition_totals_by_date, иначе /day и приложение разойдутся.
            meal_totals["fiber"] = meal_fiber(r)
            total_fiber_enriched += meal_totals["fiber"]
            meals.append(
                {
                    "id": r.id,
                    "meal_name": r.meal_name,
                    "meal_time": r.meal_time.strftime("%H:%M") if r.meal_time else None,
                    "slot": slot,
                    "items": [_item_to_wire(i, it) for i, it in enumerate(items_enriched)],
                    "totals": _totals_to_wire(meal_totals),
                    "status": r.status,
                }
            )
        open_plans = sum(1 for r in rows if r.status == "plan")
        # Override daily fiber with enriched sum (keeps kcal/p/f/c from DB).
        totals_raw = get_nutrition_totals_by_date(db, user_id=user_id, date=for_date)
        totals_raw["fiber"] = round(total_fiber_enriched, 1)
        totals_day = _totals_to_wire(totals_raw)
        # Today's actual activity. Compute as (total - bmr) for math consistency
        # — DO NOT trust active_calories field directly (Apple Health may overwrite it).
        # «Сегодня» — в таймзоне пользователя (как в db_save.py; сервер крутится в UTC).
        # ВАЖНО: синк сегодняшнего Garmin идёт ДО compute_goals — чтобы today-boost
        # считал цель по свежему фактическому расходу, а не по стейлу из БД.
        from core.infra.tz import now_in_user_tz

        real_today = now_in_user_tz(user_id).date()
        if for_date == real_today:
            # sync_today_garmin pulls fresh Garmin data (15-min cache). Returns active_calories,
            # but for past days we recompute from total-bmr; for today we use this directly
            # since Garmin sync just wrote consistent values.
            activity_today, _ = sync_today_garmin(user_id, for_date)
        else:
            act_row = get_activity_by_date(db, user_id, for_date)
            if act_row and act_row.total_calories and act_row.bmr_calories:
                activity_today = max(0, float(act_row.total_calories) - float(act_row.bmr_calories))
            else:
                activity_today = float(act_row.active_calories or 0) if act_row else None

        goals = compute_goals(user_id=user_id, for_date=for_date)
        goals["activity_today"] = round(activity_today) if activity_today is not None else None
    finally:
        db.close()

    return {
        "date": for_date.isoformat(),
        "meals": meals,
        "open_plans": open_plans,
        "totals_day": totals_day,
        "goals": goals,
    }


def _recompute_totals(items: list) -> dict:
    out = {"calories": 0.0, "protein": 0.0, "fats": 0.0, "carbs": 0.0, "fiber": 0.0}
    for it in items:
        for k in out:
            out[k] += float(it.get(k) or 0)
    return {k: round(v, 1) for k, v in out.items()}


class EstimatePayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


NOT_FOOD = "Не понял, что это за еда. Напиши проще, например: «борщ 300 г и кусок хлеба»."
ESTIMATE_FAILED = "Не получилось посчитать. Попробуй ещё раз через минуту, текст сохранился."


def _estimate_items(text: str, user_id: int) -> list[dict]:
    """Свободный текст → позиции с весом и КБЖУ, тем же разбором, что и в чате. Ничего не сохраняет."""
    from core.food.verified_products import match_and_apply_verified_products
    from core.llm.router import analyze_message

    try:
        answer = analyze_message(text=text, user_id=user_id)
    except Exception:
        logger.exception("meal estimate: router failed")
        answer = None
    if not answer:
        raise HTTPException(status_code=502, detail=ESTIMATE_FAILED)

    data = answer.get("data") or {}
    # «Курица, а ещё рис» роутер может вернуть двумя приёмами — приём пользователь уже выбрал сам.
    if answer.get("type") == "multi_food":
        meals = data.get("meals") or []
    elif answer.get("type") == "food":
        meals = [data]
    else:
        raise HTTPException(status_code=422, detail=NOT_FOOD)

    items: list[dict] = []
    try:
        for meal in meals:
            meal_items, totals = process_llm_food_data(
                {"type": "food", "data": meal}, text, anchor_stated_total=len(meals) == 1
            )
            if len(meal_items) == 1:
                # У одного продукта итог точнее позиции: в нём этикетка или число из текста.
                for key in ("calories", "protein", "fats", "carbs"):
                    if totals.get(key) is not None:
                        meal_items[0][key] = totals[key]
            items.extend(meal_items)
    except Exception:
        logger.exception("meal estimate: processing failed")
        raise HTTPException(status_code=502, detail=ESTIMATE_FAILED)
    if not items:
        raise HTTPException(status_code=422, detail=NOT_FOOD)

    try:
        match_and_apply_verified_products(items, user_id)
    except Exception as e:
        logger.warning("verified_products match failed, keeping LLM estimates: %s", e)
    return enrich_items_with_fiber(items)


@router.post("/api/meal/estimate")
async def estimate_meal(payload: EstimatePayload, tg_user: dict = Depends(get_tg_user)):
    """Оценить еду по тексту, чтобы человек увидел и поправил её до сохранения."""
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail=NOT_FOOD)
    verdict = await asyncio.to_thread(check_llm_allowed, int(user_id))
    if not verdict.allowed:
        raise HTTPException(status_code=429, detail=verdict.user_message)
    items = await asyncio.to_thread(_estimate_items, text, int(user_id))
    return {"items": [_item_to_wire(i, it) for i, it in enumerate(items)]}


class NewItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    weight: float = Field(..., ge=0, le=5000)  # 0 — у старых записей, когда их возвращают
    kcal: float = Field(..., ge=0, le=20000)
    p: float = Field(0, ge=0, le=5000)
    f: float = Field(0, ge=0, le=5000)
    c: float = Field(0, ge=0, le=5000)
    fib: float = Field(0, ge=0, le=5000)
    drinks: Optional[float] = Field(None, ge=0, le=100)
    note: Optional[str] = Field(None, max_length=1000)


class AddItemsPayload(BaseModel):
    date: str
    slot: str
    items: list[NewItem] = Field(..., min_length=1, max_length=40)
    # Возврат удалённого: в ту же запись, а если она исчезла — с прежними названием и временем.
    meal_id: Optional[int] = None
    meal_name: Optional[str] = Field(None, max_length=255)
    meal_time: Optional[str] = None
    status: Literal["eaten", "plan"] = "eaten"


def _append_items(db, meal_id: int, user_id: int, items: list[dict]) -> bool:
    """Дописать позиции в запись под блокировкой строки. False — записи уже нет."""
    row = (
        db.query(NutritionLog)
        .filter(NutritionLog.id == meal_id, NutritionLog.user_id == user_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if row is None:
        db.rollback()
        return False
    # Прибавляем к сохранённому итогу, а не пересчитываем: у старых записей он точнее состава.
    totals = dict(row.totals or {})
    for key in ("calories", "protein", "fats", "carbs", "fiber"):
        totals[key] = round(float(totals.get(key) or 0) + sum(float(it[key]) for it in items), 1)
    row.items = [*(row.items or []), *items]
    row.totals = totals
    db.commit()
    return True


@router.post("/api/meal/items", status_code=201)
async def add_meal_items(payload: AddItemsPayload, tg_user: dict = Depends(get_tg_user)):
    """Записать в приём позиции, которые человек видел на экране: КБЖУ не пересчитываются."""
    if payload.slot not in SLOTS:
        raise HTTPException(status_code=400, detail=f"Invalid slot {payload.slot!r}. Must be one of {SLOTS}.")
    try:
        for_date = date_type.fromisoformat(payload.date)
        meal_time = time_type.fromisoformat(payload.meal_time) if payload.meal_time else slot_center_time(payload.slot)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD, meal_time HH:MM")
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")

    items = [
        normalize_item_to_canonical(
            {
                "name": it.name.strip() or it.name,
                "weight_g": round(it.weight, 1),
                "calories": it.kcal,
                "protein": it.p,
                "fats": it.f,
                "carbs": it.c,
                "fiber": it.fib,
                "drinks": it.drinks,
                "note": it.note,
            }
        )
        for it in payload.items
    ]

    base_name = payload.meal_name or slot_label_ru(payload.slot)
    db = SessionLocal()
    try:
        if payload.meal_id and _append_items(db, payload.meal_id, user_id, items):
            return {"meal_id": payload.meal_id}
        # Своя запись приёма — «Обед» в 13:00. Еду из чата («Шакшука», 11:37) не трогаем:
        # в /day она подписана названием, и чужой продукт внутри был бы не виден.
        for attempt in range(1, MAX_SAME_MEAL_ROWS + 1):
            suffix = f" ({attempt})" if attempt > 1 else ""
            name = base_name[: MEAL_NAME_MAX_LEN - len(suffix)] + suffix
            row = get_nutrition_log_by_key(db, user_id, for_date, meal_time, name)
            if row is None:
                try:
                    row = create_nutrition_log(
                        db=db,
                        user_id=user_id,
                        date=for_date,
                        meal_time=meal_time,
                        meal_name=name,
                        items=items,
                        totals=_recompute_totals(items),
                        status=payload.status,
                    )
                    return {"meal_id": row.id}
                except IntegrityError:  # запись с этим именем только что создал параллельный запрос
                    db.rollback()
                    row = get_nutrition_log_by_key(db, user_id, for_date, meal_time, name)
                    if row is None:
                        raise
            # Съеденное не дописываем в план и наоборот: у записи один статус на всё.
            if row.status == payload.status and _append_items(db, row.id, user_id, items):
                return {"meal_id": row.id}
    finally:
        db.expire_all()
        db.close()
    raise HTTPException(status_code=409, detail="Слишком много записей в этом приёме")


class PatchItemPayload(BaseModel):
    meal_id: int
    idx: int = Field(..., ge=0)
    weight: float = Field(..., gt=0, le=5000)


@router.patch("/api/meal/item")
async def patch_meal_item(payload: PatchItemPayload, tg_user: dict = Depends(get_tg_user)):
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")
    db = SessionLocal()
    try:
        db.expire_all()
        try:
            item, totals = update_nutrition_item_weight(
                db=db,
                meal_id=payload.meal_id,
                user_id=user_id,
                idx=payload.idx,
                new_weight=payload.weight,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="meal not found")
        except IndexError:
            raise HTTPException(status_code=400, detail="item index out of range")
    finally:
        db.expire_all()
        db.close()
    return {"item": _item_to_wire(payload.idx, item), "totals": _totals_to_wire(totals)}


class PatchMealPayload(BaseModel):
    meal_id: int
    meal_name: Optional[str] = None
    meal_time: Optional[str] = None  # "HH:MM"
    status: Optional[str] = None


@router.patch("/api/meal")
async def patch_meal(payload: PatchMealPayload, tg_user: dict = Depends(get_tg_user)):
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")
    mt = None
    if payload.meal_time:
        try:
            from datetime import time as _time

            h, m = payload.meal_time.split(":")
            mt = _time(int(h), int(m))
        except Exception:
            raise HTTPException(status_code=400, detail="meal_time must be HH:MM")
    db = SessionLocal()
    try:
        try:
            row = update_nutrition_meal_fields(
                db=db,
                meal_id=payload.meal_id,
                user_id=user_id,
                meal_name=payload.meal_name,
                meal_time=mt,
            )
            if payload.status is not None:
                row = set_meal_status(db=db, meal_id=payload.meal_id, user_id=user_id, status=payload.status)
        except LookupError:
            raise HTTPException(status_code=404, detail="meal not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        result = {
            "meal_id": row.id,
            "meal_name": row.meal_name,
            "meal_time": row.meal_time.strftime("%H:%M") if row.meal_time else None,
            "status": row.status,
        }
    finally:
        db.expire_all()
        db.close()
    return result


@router.delete("/api/meal/item")
async def delete_item(
    meal_id: int = Query(...),
    idx: int = Query(..., ge=0),
    tg_user: dict = Depends(get_tg_user),
):
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")
    db = SessionLocal()
    try:
        try:
            removed, new_totals = delete_nutrition_item(
                db=db,
                meal_id=meal_id,
                user_id=user_id,
                idx=idx,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="meal not found")
        except IndexError:
            raise HTTPException(status_code=400, detail="item index out of range")
    finally:
        db.expire_all()
        db.close()
    return {
        "removed": _item_to_wire(idx, removed),
        "totals": _totals_to_wire(new_totals) if new_totals else None,
    }


@router.delete("/api/meal", status_code=204)
async def delete_meal(
    meal_id: int = Query(...),
    tg_user: dict = Depends(get_tg_user),
):
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")
    db = SessionLocal()
    try:
        # Snapshot before delete — if this meal is a supplement mirror,
        # the paired supplements_log row needs to go too.
        from database.models import NutritionLog
        from core.health.supplements import delete_mirror_supplement_for

        meal = db.query(NutritionLog).filter(NutritionLog.id == meal_id, NutritionLog.user_id == user_id).first()
        snapshot = (meal.date, meal.meal_time, meal.meal_name) if meal else None

        ok = delete_nutrition_log(db=db, log_id=meal_id, user_id=user_id)
        if not ok:
            raise HTTPException(status_code=404, detail="meal not found")
        if snapshot:
            d, t, name = snapshot
            delete_mirror_supplement_for(db, user_id, d, t, name)
    finally:
        db.expire_all()
        db.close()
    return Response(status_code=204)


@router.get("/api/favorites")
async def get_favorites(
    limit: int = Query(15, ge=1, le=50, description="Max number of products to return"),
    tg_user: dict = Depends(get_tg_user),
):
    user_id = tg_user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="No user id in initData")

    db = SessionLocal()
    try:
        db.expire_all()
        favorites = get_recent_product_names(db=db, user_id=user_id, limit=limit)
    finally:
        db.close()

    return favorites
