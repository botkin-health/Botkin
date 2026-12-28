#!/usr/bin/env python3
"""
Обработчик фото для бота с поддержкой нескольких фото и извлечения весов
"""

from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest

from core.health.blood_pressure import bp_recheck_message, is_plausible_bp  # noqa: E402
from core.infra.tz import now_in_user_tz  # noqa: E402  (время в TZ пользователя)
from datetime import datetime
from pathlib import Path
import asyncio
import contextvars
import html
import math
import os
import logging
import re

logger = logging.getLogger(__name__)

# #440: типы ответа LLM-роутера, при которых фото ТОЧНО не еда — legacy-цепочку
# распознавания меню (ChatGPT Vision → Gemini → OCR) для них не запускаем.
NON_FOOD_ROUTER_TYPES = frozenset({"medical", "other", "weight", "vitamins", "bp", "body_measurements"})

# Issue #115: лимиты на пользовательский ввод/вывод vision при сборке items.
MAX_CAPTION_HINT_LEN = 200  # подпись юзера → dish_name (Telegram caption ≤ 1024)
MAX_COMPONENT_NAME_LEN = 100
MAX_COMPONENTS = 20  # верхняя граница числа items из одного фото


_HEALTH_APP_SCREEN_RE = re.compile(
    r"garmin|гармин|apple\s*health|oura|whoop|\bhrv\b|\bвсп\b|\bвчп\b|body\s*battery|"
    r"пульс|стресс|сатурац|spo2|пульсоксиметр|показател\w*\s+сна",
    re.IGNORECASE,
)


def _looks_like_health_app_screenshot(caption: str, recognized_reply: str) -> bool:
    """Скрин показателей из Garmin/Apple Health/кольца, а не документ для архива."""
    text = f"{caption or ''} {recognized_reply or ''}"
    return bool(_HEALTH_APP_SCREEN_RE.search(text))


def _safe_float(value: object) -> float | None:
    """Числовое поле из vision/LLM → конечный float или None.

    Не падаем на 'много'/None и не пропускаем inf/nan дальше в арифметику ккал.
    """
    try:
        result = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    if result is None or not math.isfinite(result):
        return None
    return result


async def safe_edit_text(message: Message, text: str, **kwargs):
    """Безопасная обёртка для edit_text — игнорирует ошибку 'message is not modified'"""
    try:
        return await message.edit_text(text, **kwargs)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            logger.debug("Сообщение не изменилось, пропускаем edit_text")
        else:
            raise


from services.state import UserState, state_manager
from services.state_helpers import build_meal_state_data, create_photo_state
from core.vision.menu_parser import parse_menu_photo

router = Router()


from handlers.callbacks import MealConfirmationCallback, SupplementConfirmationCallback, WeightConfirmationCallback
from handlers.first_food import record_first_food, record_food_card_shown
from core.vision.image_convert import needs_jpeg, to_jpeg
from handlers.meal_preview import CONFIRM_HINT
from webhook.nutrition_slots import SLOTS, slot_center_time, slot_from_time, slot_label_ru

from typing import Any, List, Optional

# Карточки добавок и весов хранят содержимое по id своего сообщения: состояние одно
# на пользователя, и кнопка под первой карточкой сохраняла содержимое последней.
_CARD_STATES = {
    "supplement_cards": "waiting_supplement_confirmation",
    "weight_cards": "waiting_weight_confirmation",
}


def _remember_card(user_state: UserState, kind: str, message_id: int, payload: list) -> None:
    cards = {**(user_state.data.get(kind) or {}), str(message_id): payload}
    user_state.data[kind] = cards
    state_manager.set_state(user_state.user_id, user_state)


def _take_card(user_state: Optional[UserState], kind: str, legacy_key: str, message_id: int) -> Optional[Any]:
    """Забрать содержимое карточки (повторное нажатие его уже не найдёт).

    Остальные открытые карточки остаются в чистом состоянии: подпись и флаги
    прошлых фото за ними не тянем. legacy_key — состояния, сохранённые на диск
    до появления привязки к карточке.
    """
    if not user_state:
        return None
    data = user_state.data
    if kind not in data:
        payload = data.get(legacy_key)
        if payload is not None:
            state_manager.clear_state(user_state.user_id)
        return payload
    if str(message_id) not in data[kind]:
        return None
    payload = data[kind][str(message_id)]
    left = {
        k: {mid: v for mid, v in (data.get(k) or {}).items() if (k, mid) != (kind, str(message_id))}
        for k in _CARD_STATES
    }
    left = {k: v for k, v in left.items() if v}
    if left:
        state_manager.set_state(
            user_state.user_id,
            UserState(user_id=user_state.user_id, state=_CARD_STATES[next(iter(left))], data=left),
        )
    else:
        state_manager.clear_state(user_state.user_id)
    return payload


def _clear_if_current(user_state: UserState) -> None:
    """Сбросить состояние, если за время записи в БД его не заняла новая карточка."""
    if state_manager.get_state(user_state.user_id) is user_state:
        state_manager.clear_state(user_state.user_id)


def _bind_meal_card(user_state: UserState, card: Any) -> None:
    """Запомнить id сообщения-карточки еды: чужая кнопка её не сохранит."""
    message_id = getattr(card, "message_id", None)
    if isinstance(message_id, int):
        user_state.data["preview_message_id"] = message_id
        state_manager.set_state(user_state.user_id, user_state)


async def _read_scale_photos(photo_paths: list, api_key: Optional[str], caption: Optional[str]) -> tuple[list, list]:
    """Прочитать весы на каждом фото отдельно → (данные весов, остальные фото)."""
    from core.vision.ocr_weight import parse_weight_screenshot

    weights, rest = [], []
    for path in photo_paths:
        try:
            data = await asyncio.to_thread(parse_weight_screenshot, [Path(path)], api_key, description=caption or "")
        except Exception as e:
            logger.error(f"Ошибка чтения весов на фото: {e}")
            data = None
        if data and data.get("weight"):
            weights.append(data)
        else:
            rest.append(path)
    return weights, rest


def _weight_date(raw: Any, caption: Optional[str], user_id: int) -> tuple[str, str]:
    """Дата замера → (для save_weight_to_db, для карточки).

    Нет даты на экране — берём из подписи («вчера»), иначе сейчас в TZ пользователя.
    """
    try:
        on_screen = datetime.fromisoformat(str(raw))
        return on_screen.isoformat(), on_screen.strftime("%d.%m.%Y")
    except ValueError:
        pass
    from handlers.text import extract_date_from_text
    from helpers.db_save import user_measured_at

    caption_date, _ = extract_date_from_text(caption or "", user_tz=now_in_user_tz(user_id).tzinfo)
    measured_at = user_measured_at(user_id, caption_date)
    return measured_at.isoformat(), measured_at.strftime("%d.%m.%Y") if caption_date else "Сегодня"


async def process_photos_list(
    message: Message, photo_paths: List[Path], media_group_id: str = None, state: FSMContext = None
):
    """Обрабатывает список фото (одиночное или группа)"""
    import logging

    logger = logging.getLogger(__name__)

    user_id = str(message.from_user.id)

    # Если это медиа-группа, проверяем, не ответили ли уже
    if media_group_id:
        user_state = state_manager.get_state(user_id)
        if user_state and user_state.data.get("answered", False):
            return

        # Отмечаем, что ответили
        if user_state:
            user_state.data["answered"] = True
            state_manager.set_state(user_id, user_state)

            # Актуализируем caption из состояния, если в текущем сообщении его нет
            if not message.caption and user_state.data.get("caption"):
                # Создаем копию сообщения с caption из состояния (для обработки)
                # Note: message.caption is immutable usually, we just use local var
                pass

    photo_count = len(photo_paths)
    # ИЗМЕНЕНО: Новое сообщение по просьбе пользователя
    processing_msg = await message.answer(
        f"📸 Получено {photo_count} фото! Идет ИИ-анализ: еда, меню, весы, КБЖУ, скрины, витамины..."
    )

    # Получаем API ключ для OCR
    try:
        from core.infra.api_key_loader import get_google_vision_api_key

        api_key = get_google_vision_api_key()
    except ImportError:
        api_key = os.getenv("GOOGLE_VISION_API_KEY")

    # Извлекаем caption ДО вызова парсера, чтобы передать контекст
    user_state = state_manager.get_state(user_id)
    caption = message.caption
    if user_state and user_state.data.get("caption"):
        caption = user_state.data.get("caption")

    from core.llm.router import analyze_message

    async def _route(paths: list) -> Optional[dict]:
        """Роутер по фото; None — не ответил (сеть/лимит/ошибка)."""
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None,
                contextvars.copy_context().run,
                lambda: analyze_message(
                    text=(caption or "").strip() or "Что на фото? Название продукта или блюда, вес и КБЖУ.",
                    image_paths=[Path(p) for p in paths],
                    user_id=int(user_id),
                ),
            )
        except Exception as e:
            logger.warning(f"LLM по фото не сработал, fallback на parse_menu_photo: {e}")
            return None

    router_result = await _route(photo_paths)

    # Весы читаем отдельным OCR, только если роутер сам увидел вес или не ответил:
    # запрос «это весы?» перед каждым фото стоил ~2 с и за 706 фото не нашёл ничего.
    # OCR нужен ради времени замера, состава тела и альбома из нескольких скринов.
    recognized_weights = []
    remaining_photos = list(photo_paths)
    if not router_result or router_result.get("type") == "weight":
        recognized_weights, remaining_photos = await _read_scale_photos(photo_paths, api_key, caption)
        if router_result and not recognized_weights:
            data = router_result.get("data") or {}
            weight = _safe_float(data.get("weight"))
            if weight is not None and 20 <= weight <= 400:
                recognized_weights = [{**data, "weight": weight, "water": data.get("water_percent")}]
                remaining_photos = []
            else:
                router_result = {**router_result, "type": "other"}
        elif router_result and remaining_photos:
            router_result = await _route(remaining_photos)

    # Если нашли весы - формируем отчет
    if recognized_weights:
        w_response_lines = ["⚖️ <b>Распознал вес</b>\n"]
        for i, wd in enumerate(recognized_weights, 1):
            wd["date"], date_label = _weight_date(wd.get("date"), caption, int(user_id))
            line = f"{i}. 📅 <b>{date_label}</b>: 🏋️‍♂️ <b>{wd.get('weight')} кг</b>"
            if wd.get("body_fat"):
                line += f", 💧 {wd.get('body_fat')}%"
            w_response_lines.append(line)

        # Показываем количество записей только если их больше одной
        if len(recognized_weights) > 1:
            w_response_lines.append(f"\n📂 <i>Всего записей: {len(recognized_weights)}</i>")
        w_response_lines.append("\nСохранить запись в журнал?")
        w_response_lines.append(f"\n{CONFIRM_HINT}")

        # Создаем кнопки подтверждения
        w_builder = InlineKeyboardBuilder()
        w_builder.button(text="✅ Сохранить вес", callback_data=WeightConfirmationCallback(action="save").pack())
        w_builder.button(text="❌ Отмена", callback_data=WeightConfirmationCallback(action="cancel").pack())

        # Сохраняем данные весов в состояние (временно)
        if not user_state:
            user_state = UserState(
                user_id=user_id, state="waiting_weight_confirmation", data={"weights": recognized_weights}
            )
        else:
            user_state.state = "waiting_weight_confirmation"
            user_state.data["weights"] = recognized_weights
        state_manager.set_state(user_id, user_state)

        # Если были только весы - отправляем и выходим
        if not remaining_photos:
            final_text = "\n".join(w_response_lines)
            if processing_msg:
                await processing_msg.edit_text(final_text, parse_mode="HTML", reply_markup=w_builder.as_markup())
                w_card = processing_msg
            else:
                w_card = await message.answer(final_text, parse_mode="HTML", reply_markup=w_builder.as_markup())
            _remember_card(user_state, "weight_cards", w_card.message_id, recognized_weights)
            return
        else:
            # Если есть и весы и что-то еще - отправляем запрос по весам отдельным сообщением
            w_card = await message.answer(
                "\n".join(w_response_lines), parse_mode="HTML", reply_markup=w_builder.as_markup()
            )
            _remember_card(user_state, "weight_cards", w_card.message_id, recognized_weights)

    # ---------------------------

    # Если остались фото, которые не весы - это еда/меню
    if not remaining_photos:
        return

    # Обновляем список для обработки еды
    photo_paths = remaining_photos
    photo_count = len(photo_paths)

    # Ответ роутера по фото — основной путь распознавания
    menu_data = None

    try:
        if router_result and router_result.get("type") == "food" and router_result.get("data"):
            menu_data = menu_data_from_router_data(router_result["data"])
            if menu_data and (menu_data.get("calories") or menu_data.get("protein") is not None):
                logger.info(f"Распознано через LLM: {menu_data.get('dish_name')}, {menu_data.get('calories')} ккал")
        else:
            if router_result is not None:
                logger.info(f"LLM по фото вернул type={router_result.get('type')}, не еда")
            else:
                logger.warning("LLM по фото вернул None (сеть/лимит/ошибка)")
        # Витамины — не считать едой, обработать сразу
        if router_result and router_result.get("type") == "vitamins":
            data = router_result.get("data", {})
            items = data.get("items", [])
            if items:

                def _fmt_supplement(i) -> str:
                    if isinstance(i, dict):
                        name = html.escape(i.get("name", ""))
                        dosage = i.get("dosage")
                        return f"• {name} — <i>{html.escape(dosage)}</i>" if dosage else f"• {name}"
                    return f"• {html.escape(str(i))}"

                items_list = "\n".join([_fmt_supplement(i) for i in items])
                s_builder = InlineKeyboardBuilder()
                s_builder.button(
                    text="✅ Записать как приём",
                    callback_data=SupplementConfirmationCallback(action="save").pack(),
                )
                s_builder.button(
                    text="❌ Не сейчас",
                    callback_data=SupplementConfirmationCallback(action="cancel").pack(),
                )

                if not user_state:
                    user_state = UserState(
                        user_id=user_id,
                        state="waiting_supplement_confirmation",
                        data={"supplements": items},
                    )
                else:
                    user_state.state = "waiting_supplement_confirmation"
                    user_state.data["supplements"] = items
                _remember_card(user_state, "supplement_cards", processing_msg.message_id, items)

                await processing_msg.edit_text(
                    f"💊 <b>Распознал добавки:</b>\n{items_list}\n\nЗаписать как приём сейчас?\n\n👉 Нажми «Записать как приём», иначе запись не попадёт в журнал.",
                    parse_mode="HTML",
                    reply_markup=s_builder.as_markup(),
                )
                return
        # 🩺 BP (task #53): LLM распознал фото тонометра или текст замера АД.
        # Прецедент 25.05.2026: пользователь прислал фото тонометра + текст "151/92 пульс 65" —
        # бот 4 раза «не еда» подряд. Теперь LLM возвращает type='bp' → пишем напрямую.
        if router_result and router_result.get("type") == "bp":
            data = router_result.get("data", {})
            sys_v, dia_v, pulse_v = data.get("systolic"), data.get("diastolic"), data.get("pulse")
            if is_plausible_bp(sys_v, dia_v):
                from helpers.db_save import save_bp_to_db, user_measured_at

                telegram_user_id = int(message.from_user.id)
                # Дата — из подписи («вчера», «12.11»), как в тексте; время — из ответа роутера.
                from handlers.text import extract_date_from_text

                bp_date, _ = extract_date_from_text(caption or "", user_tz=now_in_user_tz(telegram_user_id).tzinfo)
                hh = mm = None
                time_str = data.get("measured_at_time")
                if time_str and ":" in time_str:
                    try:
                        hh, mm = map(int, time_str.split(":")[:2])
                    except (ValueError, IndexError):
                        hh = mm = None
                has_time = hh is not None and 0 <= hh <= 23 and 0 <= mm <= 59
                measured_at = user_measured_at(telegram_user_id, bp_date, hh, mm) if (has_time or bp_date) else None
                date_part = f" за {measured_at.strftime('%d.%m')}" if bp_date else ""

                saved = save_bp_to_db(
                    systolic=sys_v,
                    diastolic=dia_v,
                    pulse=pulse_v,
                    user_id=telegram_user_id,
                    measured_at=measured_at,
                    source="llm_photo",
                )
                if saved:
                    pulse_part = f" пульс {pulse_v}" if pulse_v else ""
                    time_part = f" в {time_str}" if time_str else ""
                    await processing_msg.edit_text(
                        f"🩺 <b>АД:</b> {sys_v}/{dia_v}{pulse_part}{date_part}{time_part}\n✅ Записано",
                        parse_mode="HTML",
                    )
                else:
                    await processing_msg.edit_text(
                        f"🩺 Распознано: {sys_v}/{dia_v} (сохранение не удалось)", parse_mode="HTML"
                    )
                return
            if sys_v and dia_v:
                await processing_msg.edit_text(bp_recheck_message(sys_v, dia_v), parse_mode=None)
                return
    except Exception as e:
        logger.warning(f"Не обработал ответ LLM по фото, fallback на parse_menu_photo: {e}")

    # #440: роутер уверенно сказал «не еда» (medical/other/weight/vitamins/bp/
    # body_measurements) — legacy-цепочку ChatGPT Vision → Gemini → OCR не гоняем:
    # она умеет только меню/еду и на медицинском документе или скриншоте лишь
    # сжигает 3 платных вызова и секунды ожидания (dev-стенд 2026-09-10: ChatGPT
    # «это медицинский документ», Gemini 404, OCR недоступен). Оставляем её как
    # страховку только когда роутер не ответил вовсе (None: сеть/лимит/исключение)
    # или ответил food без извлечённых данных.
    router_type = router_result.get("type") if isinstance(router_result, dict) else None
    router_definite_non_food = router_type in NON_FOOD_ROUTER_TYPES
    if router_definite_non_food:
        logger.info(f"#440: type={router_type} — legacy-цепочку распознавания меню пропускаем")

    # Fallback: старое распознавание меню (не удаляем)
    if not router_definite_non_food and (
        not menu_data or not (menu_data.get("calories") or menu_data.get("protein") is not None)
    ):
        all_menu_data = []
        if photo_count > 1:
            logger.info(f"📸 Обрабатываю {photo_count} фото еды по отдельности...")
            for idx, photo_path in enumerate(photo_paths, 1):
                logger.info(f"  Анализирую фото еды {idx}/{photo_count}: {photo_path.name}")
                menu_item = parse_menu_photo([photo_path], api_key, description=caption)
                if menu_item:
                    all_menu_data.append(menu_item)
                    logger.info(f"  ✅ Фото {idx}: распознано '{menu_item.get('dish_name')}'")
                else:
                    logger.info(f"  ⚠️ Фото {idx}: ничего не распознано")
            if len(all_menu_data) > 1:
                menu_data = {
                    "dish_name": ", ".join([item.get("dish_name", "Неизвестно") for item in all_menu_data]),
                    "calories": sum([item.get("calories", 0) for item in all_menu_data]),
                    "protein": sum([item.get("protein", 0) for item in all_menu_data]),
                    "fats": sum([item.get("fats", 0) for item in all_menu_data]),
                    "carbs": sum([item.get("carbs", 0) for item in all_menu_data]),
                    "weight": None,
                    "multiple_items": True,
                    "items": all_menu_data,
                }
                logger.info(f"✅ Объединено {len(all_menu_data)} блюд: {menu_data['dish_name']}")
            elif len(all_menu_data) == 1:
                menu_data = all_menu_data[0]
            else:
                menu_data = None
        else:
            menu_data = parse_menu_photo(photo_paths, api_key, description=caption)

    # Логируем результат распознавания меню
    if menu_data:
        logger.info(f"Распознано меню/еда: {menu_data.get('dish_name')}, КБЖУ: {menu_data.get('calories')} ккал")

        # Если LLM вернул 0 ккал для не-напитка (например салат) — пересчитываем через БД/оценку
        from core.food.description_parser import is_zero_calorie_drink

        dish_name = menu_data.get("dish_name") or ""
        if (
            (menu_data.get("calories") or 0) == 0
            and (menu_data.get("protein") or 0) == 0
            and not is_zero_calorie_drink(dish_name)
            and router_result
            and router_result.get("type") == "food"
        ):
            from core.food.nutrition import process_llm_food_data

            # Долю съеденного здесь не применяем, а несём дальше в menu_data: её один
            # раз применит handle_description. Иначе «съел половину» делило дважды.
            _food = router_result["data"]
            whole_dish = {**router_result, "data": {**_food, "eaten_fraction": None}}
            meal_items, meal_totals = process_llm_food_data(whole_dish, caption or "")
            if meal_items and (meal_totals.get("calories") or 0) > 0:
                menu_data = {
                    "dish_name": dish_name or (meal_items[0].get("product") if meal_items else "Блюдо"),
                    "calories": meal_totals.get("calories", 0),
                    "protein": meal_totals.get("protein", 0),
                    "fats": meal_totals.get("fats", 0),
                    "carbs": meal_totals.get("carbs", 0),
                    "weight": dish_weight_from_components(meal_items, "weight_g") or menu_data.get("weight"),
                    "eaten_fraction": _food.get("eaten_fraction"),
                }
                logger.info(
                    f"Пересчитаны КБЖУ (LLM вернул 0): {menu_data.get('dish_name')}, {menu_data.get('calories')} ккал"
                )

        # --- ЛОГИКА РЕЦЕПТУРНОЙ КАРТОЧКИ (Elementaree и т.п.) ---
        if menu_data.get("is_recipe_card"):
            dish_name = menu_data.get("dish_name", "Блюдо по рецепту")
            servings = menu_data.get("servings", 2)
            cal = menu_data.get("calories", 0)
            prot = menu_data.get("protein", 0)
            fat = menu_data.get("fats", 0)
            carb = menu_data.get("carbs", 0)
            weight_g = menu_data.get("weight_grams", 0)
            source = menu_data.get("source", "recipe_card")

            logger.info(f"📋 Рецептурная карточка: {dish_name}, {cal} ккал/порция, на {servings}")

            # КБЖУ уже на 1 порцию — GPT разделил
            # Перезаписываем menu_data чтобы дальнейшая логика использовала эти значения
            menu_data = {
                "dish_name": f"{dish_name} (1/{servings} рецепта)",
                "calories": cal,
                "protein": prot,
                "fats": fat,
                "carbs": carb,
                "weight": weight_g,
                "source": source,
                "is_recipe_card": True,
            }
            # Не return — пусть дальше идёт стандартная логика сохранения

        # --- ЛОГИКА ДОБАВОК ---
        if menu_data.get("is_supplement"):
            dish_name = menu_data.get("dish_name", "")
            logger.info(f"💊 Распознаны добавки по фото: {dish_name}")

            # from core.health.supplements import supplement_service
            # logged_items, remaining_items = supplement_service.log_intake(dish_name)
            pass

            response = f"💊 <b>По фото распознано:</b> {html.escape(dish_name)}\n"
            if logged_items:
                response += f"✅ <b>Записано в журнал:</b> {', '.join(logged_items)}\n\n"
            else:
                response += "⚠️ <b>Не удалось сопоставить с вашим планом.</b> Проверьте названия.\n\n"

            if remaining_items:
                response += "⏳ <b>Осталось принять сегодня:</b>\n" + "\n".join(remaining_items)
            else:
                response += "🎉 <b>На сегодня все витамины приняты!</b>"

            if processing_msg:
                await processing_msg.edit_text(response, parse_mode="HTML")
            else:
                await message.answer(response, parse_mode="HTML")
            return
        # ----------------------

    else:
        logger.info("Меню/еда не распознано")

    has_nutrition = menu_data and (menu_data.get("calories") is not None or menu_data.get("protein") is not None)
    if has_nutrition:
        # Это меню или еда с распознанными КБЖУ (в т.ч. 0 ккал — напитки типа Cola Zero)
        logger.info(f"Распознано: {menu_data.get('dish_name')}")

        # Получаем caption из состояния или сообщения
        user_state = state_manager.get_state(user_id)
        caption = message.caption
        if user_state and user_state.data.get("caption"):
            caption = user_state.data.get("caption")

        # Если есть caption - обрабатываем его как описание с учетом данных меню
        if caption:
            logger.info(f"Есть caption, обрабатываем с учетом распознанного: {caption}")

            # Используем безопасный helper для создания/обновления состояния
            user_state = create_photo_state(
                user_id=user_id,
                photo_paths=photo_paths,
                photo_file_ids=[message.photo[-1].file_id if message.photo else ""],
                caption=caption,
                menu_data=menu_data,  # Новый menu_data
                existing_state=user_state,  # Сохранит другие данные если есть
            )
            state_manager.set_state(user_id, user_state)

            # Обрабатываем описание с учетом меню
            # Caption уже в state, передаем None чтобы функция взяла caption из состояния
            await handle_description(message, None, processing_message=processing_msg, state=state)
            # Без return выполнение проваливалось в общий блок ниже: состояние
            # пересоздавалось уже без menu_data и handle_description вызывался второй
            # раз с новым LLM-разбором, перезаписывая правильный (якорный) итог.
            # Прецеденты 08.09.2026: 564 → 744/787/886 (#427).
            return
        else:
            # Нет caption - используем данные как есть
            logger.info(f"Используем данные без caption: {menu_data.get('dish_name')}")
            # Для handle_menu_photo передаем первое фото как "основное" для отображения
            await handle_menu_photo(message, menu_data, photo_paths[0], processing_message=processing_msg)
            return

    elif menu_data and menu_data.get("nutrition_not_found") and menu_data.get("raw_text"):
        # КБЖУ не найдены, но есть текст - пробуем найти продукт в базе по названию
        logger.info("КБЖУ не найдены в меню, ищем продукт в базе по OCR тексту...")

        from core.food.product_search import find_product_in_text

        found_product = find_product_in_text(menu_data["raw_text"])

        if found_product:
            p_name = found_product.get("name", "Продукт")
            logger.info(f"✅ Продукт найден в базе по OCR: {p_name}")

            # Определяем вес (дефолтный или 100г)
            weight = found_product.get("weight_g", 100.0)
            multiplier = weight / 100.0

            # Считаем итоги
            meal_totals = {
                "calories": round(found_product.get("calories_per_100g", 0) * multiplier, 1),
                "protein": round(found_product.get("protein_per_100g", 0) * multiplier, 1),
                "fats": round(found_product.get("fats_per_100g", 0) * multiplier, 1),
                "carbs": round(found_product.get("carbs_per_100g", 0) * multiplier, 1),
            }

            meal_items = [
                {
                    "product": p_name,
                    "weight_g": weight,
                    "weight_source": "db_default",
                    "calories": meal_totals["calories"],
                    "protein": meal_totals["protein"],
                    "fats": meal_totals["fats"],
                    "carbs": meal_totals["carbs"],
                    "source": "ocr_db_lookup",
                    "note": found_product.get("note"),
                }
            ]

            # Создаем состояние
            new_state = UserState(
                user_id=user_id,
                state="waiting_confirmation",
                data=build_meal_state_data(
                    description=f"Фото: {p_name}",
                    meal_items=meal_items,
                    meal_totals=meal_totals,
                    meal_time=now_in_user_tz(user_id).strftime("%H:%M"),
                    meal_name=p_name,
                    photo_paths=[str(p) for p in photo_paths],
                ),
            )
            state_manager.set_state(user_id, new_state)

            # Формируем ответ
            safe_p_name = html.escape(p_name)
            response = f"🍽️ <b>{safe_p_name}</b> (найдено в базе)\n\n"
            response += "⚠️ Распознано по фото\n"
            response += f"• {safe_p_name} ({weight}г) — {int(meal_totals['calories'])} ккал\n"
            response += f"\n📊 <b>Итого: {int(meal_totals['calories'])} ккал</b>\n"
            response += (
                f"Б: {int(meal_totals['protein'])} | Ж: {int(meal_totals['fats'])} | У: {int(meal_totals['carbs'])}"
            )
            from core.food.nutrition import format_kcal_warning

            response += format_kcal_warning(meal_totals)
            response += f"\n\n{CONFIRM_HINT}"

            # Buttons
            builder = InlineKeyboardBuilder()
            builder.button(
                text="✅ Сохранить", callback_data=MealConfirmationCallback(action="save", meal_type="regular").pack()
            )
            builder.button(
                text="❌ Отмена", callback_data=MealConfirmationCallback(action="cancel", meal_type="regular").pack()
            )

            if processing_msg:
                await processing_msg.edit_text(response, parse_mode="HTML", reply_markup=builder.as_markup())
                card = processing_msg
            else:
                card = await message.answer(response, parse_mode="HTML", reply_markup=builder.as_markup())
            _bind_meal_card(new_state, card)
            await record_food_card_shown(int(user_id), "photo")
            return

        else:
            logger.info("Продукт не найден в базе по OCR тексту")
            # Fallthrough to ask description

    # Получаем caption
    user_state = state_manager.get_state(user_id)
    caption = message.caption
    if user_state and user_state.data.get("caption"):
        caption = user_state.data.get("caption")

    if caption:
        # Если есть caption - обрабатываем сразу
        logger.info(f"Обрабатываем описание: {caption}")

        # Если это одиночное фото (или состояние не подходит), инициализируем состояние
        # Это критично, так как handle_description берет пути к фото из состояния
        if not user_state or user_state.state != "waiting_description":
            # Используем безопасный helper - он АВТОМАТИЧЕСКИ сохранит menu_data
            user_state = create_photo_state(
                user_id=user_id,
                photo_paths=photo_paths,
                photo_file_ids=[message.photo[-1].file_id if message.photo else ""],
                caption=caption,
                menu_data=None,  # Не передаём - возьмёт из existing_state
                existing_state=user_state,  # ← Отсюда сохранится menu_data!
            )
            state_manager.set_state(user_id, user_state)

        # Caption уже в state, передаем None чтобы функция взяла caption из состояния.
        # Роутер уже видел эти фото с этой подписью — второй вызов не нужен.
        await handle_description(
            message, None, processing_message=processing_msg, state=state, prior_router_result=router_result
        )
    else:
        # Issue #439/#441: фото анализа/заключения БЕЗ подписи — маршрутизация
        # в doc-пайплайн через единую `is_medical_document` (полное правило и
        # история бага — в её docstring, handlers/doc_upload.py).
        from handlers.doc_upload import is_medical_document, log_doc_routing_decision

        route_to_doc_pipeline = is_medical_document(router_result)
        log_doc_routing_decision(router_result, route_to_doc_pipeline)

        routed_to_doc_pipeline = False
        if photo_paths and state is not None and route_to_doc_pipeline:
            if len(photo_paths) > 1:
                from handlers.doc_upload import queue_photo_pages

                if await queue_photo_pages(message, state, photo_paths, processing_msg=processing_msg):
                    return
            first_photo = Path(photo_paths[0])
            try:
                doc_content = first_photo.read_bytes()
            except Exception:
                logger.exception("Не удалось прочитать фото для doc-пайплайна (user %s)", user_id)
                doc_content = b""
            if doc_content:
                from handlers.doc_upload import run_doc_pipeline

                await run_doc_pipeline(
                    message,
                    state,
                    content=doc_content,
                    ext=first_photo.suffix or ".jpg",
                    is_pdf=False,
                    intro="📎 Похоже на медицинский документ — читаю.",
                    processing_msg=processing_msg,
                    auto=True,
                )
                routed_to_doc_pipeline = True

        _reply = ((router_result or {}).get("data") or {}).get("reply") or ""
        _rtype = (router_result or {}).get("type")
        if (
            not routed_to_doc_pipeline
            and _rtype in ("other", "medical")
            and _looks_like_health_app_screenshot("", _reply)
        ):
            # Скрин Garmin/Apple Health без подписи — это вопрос «что со мной?»,
            # а не «не распознал еду»: агент разбирает картинку (аудит, задача 6).
            state_manager.set_state(
                user_id,
                create_photo_state(
                    user_id=user_id,
                    photo_paths=photo_paths,
                    photo_file_ids=[message.photo[-1].file_id if message.photo else ""],
                    caption="",
                ),
            )
            await handle_description(
                message, None, processing_message=processing_msg, state=state, prior_router_result=router_result
            )
            return

        if not routed_to_doc_pipeline:
            # 🐛 FIX 26.05.2026: фото которое LLM-роутер НЕ распознал как еду
            # (тонометр, скриншот, добавки, документ, etc) — НЕ ставим waiting_description
            # state. Иначе юзер залипает в food-handler на каждое следующее сообщение.
            # Прецедент: Александр прислал 2 скрина Garmin → попали сюда → state=
            # waiting_description → вопрос «Ты видишь сон?» уходит в food-flow → «не еда» 3 раза.
            # Решение: явное сообщение что фото не еда + предложение задать вопрос текстом.
            # Не ставим state вообще — следующее сообщение пойдёт через нормальный
            # routing (BP regex / vitamins regex / BotkinClaw).
            prompt_text = (
                "📎 Фото получил, но не распознал еду.\n\n"
                "Если это <b>анализы, документ или медданные</b> — "
                "пришли фото ещё раз и напиши вопрос в подписи к нему.\n\n"
                "Если это <b>еда</b> — пришли фото ещё раз с подписью "
                "(название блюда, компоненты, вес)."
            )
            if processing_msg:
                await processing_msg.edit_text(prompt_text, parse_mode="HTML")
            else:
                await message.answer(prompt_text, parse_mode="HTML")


async def _try_save_on_request(message: Message, user_id: str, file_paths: List[Path], caption: str) -> bool:
    """Явная просьба «сохрани про запас» в подписи (issue #370, фаза 3) —
    сохраняет файлы без разбора и отвечает пользователю одним подтверждением.

    Возвращает True, если подпись содержала просьбу сохранить (обработано
    здесь, дальше по обычному пайплайну еды/анализа файлы не идут) — вне
    зависимости от того, сохранился ли реально новый файл (дедуп мог
    пропустить все как недавние повторы).
    """
    from core.health.profile_documents import detect_save_intent

    if not detect_save_intent(caption):
        return False

    from handlers.doc_upload import save_files_on_request

    titles = save_files_on_request(int(user_id), file_paths, caption)
    if not titles:
        await message.answer("⚠️ Этот файл я уже сохранил недавно — повторно не стал.")
        return True

    title = titles[0]
    count_note = f" ({len(titles)} файлов)" if len(titles) > 1 else ""
    await message.answer(
        f"📁 Сохранил в документы{count_note}: {title}.\nПопросить обратно — «покажи мои документы» или /my_docs."
    )
    return True


@router.message(F.photo)
async def handle_photo_message(message: Message, bot: Bot, user_id: int, album: list = None, state: FSMContext = None):
    """Обработка фото с описанием блюда"""

    import logging

    logger = logging.getLogger(__name__)

    messages_to_process = album if album else [message]
    logger.info(f"📸 Получено {len(messages_to_process)} фото от пользователя {message.from_user.id}")

    photo_paths = []

    for msg in messages_to_process:
        # Получаем фото
        photo = msg.photo[-1]  # Берем фото наибольшего размера
        photo_file_id = photo.file_id

        # Сохраняем фото
        photo_path = await save_photo(msg, photo_file_id)
        if photo_path:
            photo_paths.append(photo_path)

    if not photo_paths:
        await message.answer("❌ Ошибка при сохранении фото")
        return

    # Ищем caption в сообщениях альбома, используем самый первый найденный, или пустую строку
    caption = next((msg.caption for msg in messages_to_process if msg.caption), "")

    # Issue #370, фаза 3: явная просьба «сохрани про запас» — не гоним фото в
    # распознавание еды/давления/разговорный разбор, сохраняем как есть.
    if await _try_save_on_request(message, str(user_id), photo_paths, caption):
        return

    # Подменяем message.caption для downstream логики
    message_with_caption = message
    if caption and not message.caption:
        # Берем сообщение в котором был настоящий caption
        message_with_caption = next((msg for msg in messages_to_process if msg.caption), message)

    await process_photos_list(message_with_caption, photo_paths, message.media_group_id, state=state)


async def _handle_libreview_csv(message: Message, msg: Message) -> bool:
    """CSV-экспорт глюкозы из LibreView → импорт в glucose_readings (#163 follow-up).

    Возвращает True, если документ распознан и обработан как LibreView CSV.
    """
    import asyncio
    import logging
    import os
    from zoneinfo import ZoneInfo

    logger = logging.getLogger(__name__)
    user_id = message.from_user.id

    processing = await message.answer("📄 Получил CSV, читаю историю глюкозы…")
    try:
        buf = await message.bot.download(msg.document)
        raw_bytes = buf.read()
        # Русскоязычный экспорт LibreView бывает в cp1251, не UTF-8 → пробуем оба.
        try:
            content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = raw_bytes.decode("cp1251", errors="replace")
    except Exception as e:
        logger.error(f"LibreView CSV download error: {e}")
        await processing.edit_text("⚠️ Не удалось скачать файл. Попробуй отправить ещё раз.", parse_mode=None)
        return True

    # TZ пользователя для корректной конверсии наивного локального времени LibreView → UTC.
    tz = ZoneInfo("Europe/Moscow")
    try:
        from database import SessionLocal
        from database.models import User

        db = SessionLocal()
        try:
            u = db.query(User).filter(User.telegram_id == user_id).first()
            if u and getattr(u, "timezone", None):
                tz = ZoneInfo(u.timezone)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"LibreView CSV: TZ lookup failed, using MSK: {e}")

    # Импортёр грузим через importlib — scripts/import/ не пакет (import зарезервирован).
    import importlib.util

    mod_path = Path(__file__).resolve().parents[2] / "scripts" / "import" / "libreview_csv.py"
    spec = importlib.util.spec_from_file_location("libreview_csv_import", mod_path)
    libreview = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(libreview)

    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        await processing.edit_text("⚠️ Внутренняя ошибка: нет доступа к базе. Сообщи разработчику.", parse_mode=None)
        return True

    try:
        result = await asyncio.to_thread(libreview.import_libreview_csv, content, user_id, tz, db_url)
    except libreview.LibreViewParseError:
        # Не похоже на экспорт глюкозы LibreView — отдаём обычному пайплайну (картинка/PDF/агент).
        await processing.delete()
        return False
    except Exception as e:
        logger.error(f"LibreView CSV import error: {e}")
        await processing.edit_text(
            "⚠️ Не смог разобрать файл как экспорт LibreView. Проверь, что это CSV из выгрузки глюкозы.",
            parse_mode=None,
        )
        return True

    skipped_future = result.get("skipped_future", 0)
    if result.get("glucose_points", 0) == 0 and skipped_future:
        await processing.edit_text(
            "⚠️ Все даты в файле получаются из будущего, поэтому ничего не загрузил. "
            "Проверь дату и часовой пояс на устройстве и выгрузи файл ещё раз.",
            parse_mode=None,
        )
        return True

    if result.get("glucose_points", 0) == 0:
        await processing.edit_text("В файле не нашёл точек глюкозы. Это точно выгрузка из LibreView?", parse_mode=None)
        return True

    # Диапазон дат — чтобы пользователь сразу заметил, если перепутан порядок день/месяц.
    first = (result.get("first_ts") or "")[:10]
    last = (result.get("last_ts") or "")[:10]
    inserted = result.get("inserted", 0)
    total = result.get("total_in_file", result.get("glucose_points", 0))
    await processing.edit_text(
        f"✅ Загрузил историю глюкозы из LibreView.\n\n"
        f"Точек в файле: {total}\n"
        f"Новых добавлено: {inserted}\n"
        f"Период: {first} — {last}\n"
        + (f"Пропустил точек с датой из будущего: {skipped_future}\n" if skipped_future else "")
        + "\n"
        "Теперь могу анализировать эти дни — спрашивай про сахар за любой день и про реакцию на еду.",
        parse_mode=None,
    )
    logger.info(f"LibreView CSV импорт для {user_id}: {result}")
    return True


@router.message(F.document)
async def handle_document_image(message: Message, album: list = None, state: FSMContext = None):
    """Обработка документов с изображениями (например, при перетаскивании из приложения 'Фото' macOS)"""

    import logging

    logger = logging.getLogger(__name__)

    messages_to_process = album if album else [message]
    logger.info(f"📸 Получено {len(messages_to_process)} документов-изображений от пользователя {message.from_user.id}")

    # ZIP (так Windows пакует группу файлов) разбирает очередь документов.
    if state is not None and any(
        m.document and (m.document.file_name or "").lower().endswith(".zip") for m in messages_to_process
    ):
        from handlers.doc_upload import doc_received

        await doc_received(message, state, album=messages_to_process, auto=True)
        return

    photo_paths = []
    has_pdf = False
    unsupported_names = []

    # Issue #441 п.3: если в альбоме больше одного PDF, каждый из которых похож
    # на медицинский документ, раньше цикл ниже обрабатывал их НЕЗАВИСИМО —
    # каждый PDF заводил свой run_doc_pipeline/DocUpload.waiting, и pending
    # одного тут же затирался pending следующего (общий FSM-state на юзера).
    # "Похоже на анализ" нельзя определить без скачивания и извлечения текста,
    # поэтому скачиваем и проверяем ВСЕ PDF альбома заранее; если кандидатов
    # на doc-пайплайн больше одного — весь альбом идёт в очередь, как в /doc.
    # `pdf_cache` переиспользуется ниже в основном цикле, чтобы не скачивать
    # и не парсить те же PDF повторно.
    pdf_cache: dict[int, tuple[Optional[Path], str]] = {}
    if state is not None and len(messages_to_process) > 1:
        from core.health.doc_detect import looks_like_medical_document as _looks_like_medical

        medical_candidates = 0
        for idx, msg in enumerate(messages_to_process):
            if not msg.document:
                continue
            mime_type = (msg.document.mime_type or "").lower()
            file_name = (msg.document.file_name or "").lower()
            if mime_type != "application/pdf" and not file_name.endswith(".pdf"):
                continue
            pdf_path = await _download_pdf(msg)
            pdf_text = _extract_pdf_text(pdf_path) if pdf_path else ""
            pdf_cache[idx] = (pdf_path, pdf_text)
            if pdf_path and pdf_text and _looks_like_medical(pdf_text):
                medical_candidates += 1

        if medical_candidates > 1:
            from handlers.doc_upload import doc_received

            await doc_received(message, state, album=messages_to_process, auto=True)
            return

    for idx, msg in enumerate(messages_to_process):
        # Проверяем, является ли документ изображением
        if not msg.document:
            continue

        # Проверяем MIME-тип или расширение файла
        mime_type = msg.document.mime_type or ""
        file_name = msg.document.file_name or ""

        # CSV → возможный экспорт глюкозы LibreView. Пробуем импортировать; если это не
        # LibreView-CSV, helper вернёт False и документ пойдёт обычным пайплайном.
        is_csv = mime_type.lower() in ("text/csv", "text/comma-separated-values") or file_name.lower().endswith(".csv")
        if is_csv:
            handled = await _handle_libreview_csv(message, msg)
            if handled:
                continue

        # Список поддерживаемых типов изображений
        image_mime_types = [
            "image/jpeg",
            "image/jpg",
            "image/png",
            "image/gif",
            "image/webp",
            "image/heic",
            "image/heif",
        ]
        image_extensions = [".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"]

        is_image = mime_type.lower() in image_mime_types or any(
            file_name.lower().endswith(ext) for ext in image_extensions
        )
        is_pdf = mime_type.lower() == "application/pdf" or file_name.lower().endswith(".pdf")

        if not is_image and not is_pdf:
            unsupported_names.append(file_name or mime_type or "файл")
            continue

        if is_pdf:
            has_pdf = True
            processing_msg = await message.answer("📄 Получил PDF, читаю…")

            cached = pdf_cache.get(idx)
            if cached is not None:
                # Уже скачан и распарсен в пред-проверке альбома на несколько
                # PDF-кандидатов (issue #441 п.3) — не делаем это дважды.
                pdf_path, pdf_text = cached
            else:
                pdf_path = await _download_pdf(msg)
                pdf_text = _extract_pdf_text(pdf_path) if pdf_path else ""

            if not pdf_path:
                await processing_msg.edit_text(
                    "⚠️ Не удалось скачать PDF. Возможно, файл слишком большой (лимит Telegram — 20 МБ). "
                    "Попробуй отправить скриншот страницы."
                )
                continue

            # Issue #370, фаза 3: явная просьба «сохрани про запас» в подписи —
            # сохраняем PDF как есть, без разбора на анализ/скан, приоритетнее
            # эвристики "похоже на анализ" ниже.
            pdf_caption = msg.caption or ""
            try:
                from core.health.profile_documents import detect_save_intent

                if detect_save_intent(pdf_caption):
                    from handlers.doc_upload import save_files_on_request

                    titles = save_files_on_request(int(message.from_user.id), [pdf_path], pdf_caption)
                    if not titles:
                        await processing_msg.edit_text("⚠️ Этот файл я уже сохранил недавно — повторно не стал.")
                    else:
                        await processing_msg.edit_text(
                            f"📁 Сохранил в документы: {titles[0]}.\n"
                            "Попросить обратно — «покажи мои документы» или /my_docs."
                        )
                    continue
            except Exception:
                logger.exception("Не удалось сохранить PDF по явной просьбе (user %s)", message.from_user.id)

            # Issue #439: PDF с лабораторными маркерами, присланный БЕЗ /doc, раньше
            # уходил в ask_agent как «вот содержимое документа» — бот комментировал,
            # но ничего не сохранял (ни blood_tests, ни аллергии/диагнозы в профиль).
            # Дешёвая regex-эвристика перед дорогим ask_agent: похоже на анализ —
            # ведём тем же пайплайном, что /doc (превью + подтверждение сохранения).
            #
            # Issue #504: эвристику раньше даже не запускали, если `state is None` —
            # документ, распознанный (или НЕ распознанный из-за этого же условия)
            # как анализ, тихо уходил в ask_agent, а пользователь получал осмысленный
            # ответ и был уверен, что анализ сохранён в карту (реальный инцидент
            # 25.08.2026, #503: 4 анализа семьи ни разу не попали в blood_tests).
            # Теперь эвристика считается независимо от наличия state — run_doc_pipeline
            # запускаем только когда state реально есть (ему нужен FSM для
            # pending/confirm), а если анализ распознан, но state недоступен —
            # НЕ прикидываемся, что всё сохранено: прямо говорим пользователю,
            # что показатели не записаны, и просим прислать документ ещё раз.
            is_medical_pdf = False
            if pdf_text:
                from core.health.doc_detect import looks_like_medical_document

                is_medical_pdf = looks_like_medical_document(pdf_text)

            if is_medical_pdf and state is not None:
                from handlers.doc_upload import run_doc_pipeline

                try:
                    await processing_msg.delete()
                except Exception:
                    pass
                await run_doc_pipeline(
                    msg,
                    state,
                    content=pdf_path.read_bytes(),
                    ext=".pdf",
                    is_pdf=True,
                    intro="📄 Похоже на анализ или заключение — читаю.",
                    auto=True,
                )
                continue

            if is_medical_pdf and state is None:
                # Структурно не можем провести через run_doc_pipeline (ему нужен
                # FSM, чтобы удержать pending до кнопки «Сохранить») — но и
                # тихо отвечать через ask_agent нельзя: пользователь решит, что
                # анализ сохранён в карту, а он не сохранён нигде.
                logger.warning(
                    "handle_document_image: медицинский PDF распознан, но FSM state недоступен "
                    "(user %s) — показатели НЕ будут сохранены в blood_tests",
                    message.from_user.id,
                )
                await processing_msg.edit_text(
                    "📄 Похоже, это анализ или медицинское заключение — но сейчас я не смог "
                    "начать его сохранение в карту здоровья (техническая заминка).\n\n"
                    "Показатели пока НЕ записаны. Пришли, пожалуйста, этот файл ещё раз."
                )
                continue

            if pdf_text:
                import asyncio
                from core.agent_chat import ask_agent
                from core.tg_markdown import md_to_html
                from handlers import doc_dedup

                user_id = message.from_user.id
                caption = msg.caption or ""

                # Issue #503: разговорный путь (документ, не опознанный
                # looks_like_medical_document() и потому не ушедший в
                # run_doc_pipeline) не имел дедупа по содержимому — тот же
                # PDF, присланный несколько раз подряд разными сообщениями
                # (реальный инцидент 25.08.2026), каждый раз уходил в
                # полноценный LLM-разбор и слал пользователю повторный ответ.
                # Переиспользуем тот же контент-хэш + кэш из doc_dedup, что и
                # /doc-очередь, вместо параллельного механизма.
                pdf_content = pdf_path.read_bytes()
                dedup_status = doc_dedup.status(user_id, pdf_content)
                if dedup_status == doc_dedup.STATUS_SAVED:
                    await processing_msg.edit_text(
                        "⚠️ Этот файл я уже разбирал недавно — повторный разбор не потребовался."
                    )
                    continue
                if dedup_status == doc_dedup.STATUS_IN_PROGRESS:
                    await processing_msg.edit_text(
                        "⚠️ Этот документ я уже сейчас разбираю — подожди немного, пожалуйста."
                    )
                    continue

                doc_dedup.mark_in_progress(user_id, pdf_content)

                prompt = f"Вот содержимое PDF-документа:\n\n{pdf_text}"
                if caption:
                    prompt = f"{caption}\n\n{prompt}"

                await processing_msg.edit_text("⏳ Анализирую документ…")
                loop = asyncio.get_event_loop()
                try:
                    reply = await loop.run_in_executor(
                        None, contextvars.copy_context().run, lambda: ask_agent(int(user_id), prompt)
                    )
                    if reply:
                        # Помечаем «разобрано» только ПОСЛЕ успешного ответа
                        # (урок #516/P6): отменённый/упавший разбор не должен
                        # блокировать повторную отправку того же файла.
                        doc_dedup.mark_saved(user_id, pdf_content)
                        await processing_msg.edit_text(md_to_html(reply), parse_mode="HTML")
                    else:
                        doc_dedup.clear(user_id, pdf_content)
                        await processing_msg.edit_text(
                            "Получил документ, но не смог разобрать содержимое. Напиши вопрос текстом."
                        )
                except Exception as e:
                    doc_dedup.clear(user_id, pdf_content)
                    logger.error(f"PDF agent error: {e}")
                    await processing_msg.edit_text("Получил PDF — напиши текстом что хочешь узнать, и я разберу.")
            else:
                # Сканированный PDF — конвертируем в изображения для vision-пайплайна
                pages = _pdf_to_images(pdf_path)
                photo_paths.extend(pages)
                total_pages = _pdf_page_count(pdf_path)
                if pages and total_pages > len(pages):
                    await message.answer(
                        f"📄 Это скан на {total_pages} стр., читаю первые {len(pages)}. "
                        "Если это анализы, отправь /doc и пришли файл ещё раз: так прочитаю до 10 страниц."
                    )
                await processing_msg.delete()
            continue

        # Сохраняем документ как изображение
        photo_file_id = msg.document.file_id
        photo_path = await save_document_as_image(msg, photo_file_id, file_name)
        if photo_path:
            photo_paths.append(photo_path)

    if not photo_paths:
        if unsupported_names and not has_pdf:
            # Раньше неподдерживаемые типы игнорировались молча — пользователь не
            # понимал, дошёл ли файл (прецедент 27.06.2026: .docx-обследования,
            # бот не ответил). Теперь отвечаем с подсказкой.
            names = ", ".join(unsupported_names[:3])
            await message.answer(
                f"📎 Получил файл ({names}), но такой формат пока не умею.\n"
                "Поддерживаю: PDF, фото (JPG/PNG/HEIC), ZIP с ними и CSV из LibreView.\n"
                "Если это .doc/.docx, сохрани как PDF или пришли фото страниц."
            )
        return

    # Ищем caption в сообщениях альбома
    caption = next((msg.caption for msg in messages_to_process if msg.caption), "")

    # Issue #370, фаза 3: явная просьба «сохрани про запас» — те же правила,
    # что и для обычных фото в handle_photo_message.
    if await _try_save_on_request(message, str(message.from_user.id), photo_paths, caption):
        return

    message_with_caption = message
    if caption and not message.caption:
        message_with_caption = next((msg for msg in messages_to_process if msg.caption), message)

    await process_photos_list(message_with_caption, photo_paths, message.media_group_id, state=state)


async def save_photo(message: Message, file_id: str) -> Path:
    """Сохраняет фото на диск"""
    try:
        # Получаем файл
        file = await message.bot.get_file(file_id)

        # Создаем директорию для медиа
        date_str = now_in_user_tz(message.from_user.id).strftime("%Y-%m-%d")
        media_dir = Path(__file__).parent.parent.parent / "data" / "media" / "nutrition" / date_str
        media_dir.mkdir(parents=True, exist_ok=True)

        # Сохраняем фото
        photo_path = media_dir / f"{file_id}.jpg"
        await message.bot.download_file(file.file_path, photo_path)

        return photo_path
    except Exception:
        logger.exception("Ошибка при сохранении фото")
        return None


async def _download_pdf(message: Message) -> Path | None:
    """Скачивает PDF-документ из Telegram на диск."""
    try:
        file = await message.bot.get_file(message.document.file_id)
        date_str = now_in_user_tz(message.from_user.id).strftime("%Y-%m-%d")
        media_dir = Path(__file__).parent.parent.parent / "data" / "media" / "nutrition" / date_str
        media_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = media_dir / f"{message.document.file_unique_id}.pdf"
        await message.bot.download_file(file.file_path, pdf_path)
        return pdf_path
    except Exception as e:
        logging.getLogger(__name__).error(f"PDF download error: {e}")
        return None


def _extract_pdf_pages(pdf_path: Path, max_pages: int = 10) -> list[str]:
    """Текст PDF по страницам (текстовые PDF, не сканы). [] если текста нет."""
    try:
        import fitz  # PyMuPDF

        doc = fitz.open(str(pdf_path))
        parts = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            parts.append(page.get_text())
        doc.close()
        return parts if len("\n".join(parts).strip()) > 50 else []
    except Exception as e:
        logging.getLogger(__name__).error(f"PDF text extract error: {e}")
        return []


def _extract_pdf_text(pdf_path: Path, max_pages: int = 10) -> str:
    """Извлекает текст из PDF (работает для текстовых PDF, не сканов). Возвращает '' если текста нет."""
    return "\n".join(_extract_pdf_pages(pdf_path, max_pages)).strip()


def _pdf_page_count(pdf_path: Path) -> int:
    try:
        import fitz  # PyMuPDF

        with fitz.open(str(pdf_path)) as doc:
            return len(doc)
    except Exception:
        logging.getLogger(__name__).exception("не удалось посчитать страницы PDF")
        return 0


def _pdf_to_images(pdf_path: Path, max_pages: int = 3) -> list[Path]:
    """Конвертирует первые max_pages страниц PDF в PNG через PyMuPDF."""
    try:
        import fitz  # PyMuPDF

        doc = fitz.open(str(pdf_path))
        out_paths = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            pix = page.get_pixmap(dpi=150)
            out_path = pdf_path.with_name(f"{pdf_path.stem}_p{i + 1}.png")
            pix.save(str(out_path))
            out_paths.append(out_path)
        doc.close()
        return out_paths
    except Exception as e:
        logging.getLogger(__name__).error(f"PDF→image error: {e}")
        return []


async def save_document_as_image(message: Message, file_id: str, file_name: str = None) -> Path:
    """Сохраняет документ-изображение на диск"""
    try:
        # Получаем файл
        file = await message.bot.get_file(file_id)

        # Создаем директорию для медиа
        date_str = now_in_user_tz(message.from_user.id).strftime("%Y-%m-%d")
        media_dir = Path(__file__).parent.parent.parent / "data" / "media" / "nutrition" / date_str
        media_dir.mkdir(parents=True, exist_ok=True)

        # Определяем расширение файла
        if file_name:
            ext = Path(file_name).suffix.lower()
            if not ext or ext not in [".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"]:
                ext = ".jpg"  # По умолчанию jpg
        else:
            ext = ".jpg"

        # Сохраняем документ как изображение
        photo_path = media_dir / f"{file_id}{ext}"
        await message.bot.download_file(file.file_path, photo_path)
        if needs_jpeg(ext):
            # Модели читают снимки как JPEG, а айфон файлом отдаёт HEIC.
            jpeg_path = photo_path.with_suffix(".jpg")
            jpeg_path.write_bytes(to_jpeg(photo_path.read_bytes()))
            photo_path.unlink()
            photo_path = jpeg_path

        return photo_path
    except Exception as e:
        import logging

        logger = logging.getLogger(__name__)
        logger.error(f"Ошибка при сохранении документа-изображения: {e}")
        return None


# УБРАНО: обработчик текста перенесен в handlers/text.py
# Это нужно, чтобы текстовые сообщения без фото обрабатывались правильно


def merge_caption_and_description(caption: str, description: str) -> str:
    """Склеить подпись к фото и текст описания в один запрос к LLM.

    Голосовой путь (voice.py) кладёт транскрипт и в caption, и в description —
    тогда без этой проверки текст дублировался («план: суп\nплан: суп»), и
    префикс «план:» вырезался только из первой копии (#407).
    """
    cap = (caption or "").strip()
    desc = (description or "").strip()
    if not cap or cap == desc:
        return desc
    return f"{cap}\n{desc}".strip()


def _log_meal_tracker(user_id: int, data: dict, meal_name: str, kcal, is_plan: bool = False) -> None:
    """Сохранённая по кнопке еда → пара ходов в историю агента (задача 5 аудита).

    Без этого агент через две минуты говорил «шампанское ты упоминал пару дней назад».
    """
    from core.agent_chat import log_tracker_event

    when_date = data.get("date") or now_in_user_tz(user_id).strftime("%Y-%m-%d")
    when = f"{when_date[8:10]}.{when_date[5:7]} {data.get('meal_time') or ''}".strip()
    what = "план" if is_plan else "приём пищи"
    user_text = data.get("description") or "[фото еды]"
    log_tracker_event(user_id, user_text, f"✅ записал {what}: {meal_name}, {float(kcal or 0):.0f} ккал — {when}")


async def handle_description(
    message: Message,
    description: str = None,
    processing_message: Message = None,
    custom_date: str = None,
    state: FSMContext = None,
    prior_router_result: dict = None,
):
    """
    Обработка описания блюда после получения фото.

    prior_router_result — ответ роутера, уже полученный на эти же фото с этой же
    подписью (process_photos_list); тогда повторно роутер не зовём.

    Args:
        message: Исходное сообщение
        description: Текст описания
        processing_message: Сообщение "Анализирую...", которое нужно отредактировать (опционально)
        custom_date: Кастомная дата в формате YYYY-MM-DD (опционально)
        state: FSMContext вызывающего хендлера (issue #439) — нужен, чтобы завести
            doc-пайплайн (DocUpload.waiting) для нераспознанных медицинских фото.
            Опционален: без него (старые вызовы) поведение как раньше — архив.
    """

    import logging

    logger = logging.getLogger(__name__)

    user_id = str(message.from_user.id)
    user_state = state_manager.get_state(user_id)

    if not user_state or user_state.state != "waiting_description":
        return

    # Новый текст пришёл от вызывающего (ответ после фото) — тогда ответ роутера
    # на одни фото с подписью уже не подходит.
    has_new_text = description is not None

    # Если description не передан, берем из сообщения или из состояния (для фото с caption)
    if description is None:
        if message.text:
            description = message.text.strip()
        elif user_state and user_state.data.get("caption"):
            description = user_state.data.get("caption").strip()
        else:
            description = ""

    if not description and prior_router_result is None:
        await message.answer("Пожалуйста, отправь описание блюда")
        return

    # Получаем данные о фото
    photo_paths = user_state.data.get("photo_paths", [])
    caption = user_state.data.get("caption", "")
    menu_data = user_state.data.get("menu_data")  # Данные меню, если есть

    logger.info(f"🔍 [DEBUG] handle_description - menu_data in state: {menu_data}")
    logger.info(f"🔍 [DEBUG] user_state.data keys: {list(user_state.data.keys())}")

    # Объединяем caption и description
    full_description = merge_caption_and_description(caption, description)

    # Извлекаем дату из описания (поддержка "вчера")
    # Если custom_date не был передан, пытаемся извлечь из текста
    if not custom_date:
        from handlers.text import extract_date_from_text

        extracted_date, clean_description = extract_date_from_text(
            full_description, user_tz=now_in_user_tz(user_id).tzinfo
        )
        if extracted_date:
            custom_date = extracted_date
            full_description = clean_description
            logger.info(f"Извлечена дата из описания: {custom_date}, очищенное описание: '{clean_description[:50]}...'")

    # #407: префикс «план:» / «на день:» / «планирую …» — запись вносится
    # авансом, факт сводится позже. Снимаем ПОСЛЕ извлечения даты, чтобы
    # "план: вчера ужин ..." парсился как обычно, без слова "план".
    from core.food.plan_prefix import strip_plan_prefix

    full_description, is_plan = strip_plan_prefix(full_description)

    # --- LLM Router Logic ---
    from core.llm.router import analyze_message
    from core.food.nutrition import process_llm_food_data, router_eaten_fraction

    # ИСПРАВЛЕНИЕ: Если menu_data уже распознаны (parse_menu_photo или LLM извлек КБЖУ),
    # используем их напрямую. Учитываем и 0 ккал (напитки типа Cola Zero).
    # НО только если это ОДНО фото. Если это медиагруппа (альбом), ВСЕГДА
    # анализируем все фото вместе через LLM Router, чтобы не терять блюда.
    use_menu_data = False
    if menu_data and (menu_data.get("calories") is not None or menu_data.get("protein") is not None):
        if len(photo_paths) <= 1:
            use_menu_data = True

    if use_menu_data:
        logger.info(f"✅ Используем ранее распознанные КБЖУ из меню: {menu_data}")

        # Issue #115: если зрение вернуло покомпонентную разбивку — раскладываем
        # на несколько items, подпись используем как уточнение названия блюда,
        # а не схлопываем всё в один item.
        router_result = build_router_result_from_menu_data(menu_data, caption=full_description)
    else:
        # Нет распознанных КБЖУ из меню - используем LLM Router
        # Готовим пути к фото
        paths_to_analyze = [Path(p) for p in photo_paths] if photo_paths else None

        if processing_message:
            await processing_message.edit_text("🤖 Думаю... (AI анализирует контекст) 🧠")
        else:
            processing_message = await message.answer("🤖 Думаю... 🧠")

        if prior_router_result is not None and not has_new_text:
            router_result = prior_router_result
        else:
            try:
                uid_int = int(message.from_user.id) if message and message.from_user else None
                router_result = analyze_message(text=full_description, image_paths=paths_to_analyze, user_id=uid_int)
            except Exception as e:
                logger.error(f"LLM Router Error: {e}")
                router_result = None

    # Упоминание добавки без приёма («кончился магний») и нереалистичный вес — не
    # запись: такие сообщения идут ниже по пути «не еда» к агенту.
    if router_result and router_result.get("type") in ("vitamins", "weight"):
        _rd = router_result.get("data") or {}
        _w = _rd.get("weight")
        if (router_result["type"] == "vitamins" and (_rd.get("action") == "metadata" or not _rd.get("items"))) or (
            router_result["type"] == "weight" and (not isinstance(_w, (int, float)) or not (20 <= _w <= 400))
        ):
            router_result = {**router_result, "type": "other"}

    if not router_result or router_result.get("type") != "food":
        # Fallback или ошибка
        # Если Router решил что это НЕ еда, но мы в хендлере описания еды?
        # Возможно это витамины или весы?
        # Если type='vitamins', надо обработать.

        if router_result and router_result.get("type") == "vitamins":
            # Обработка витаминов
            data = router_result.get("data", {})
            items = data.get("items", [])
            from core.health.supplements import save_supplements

            telegram_user_id = int(message.from_user.id)
            saved = save_supplements(items, user_id=telegram_user_id, date_str=custom_date)

            # Формируем красивый список
            items_list = "\n".join([f"• {html.escape(i['name'] if isinstance(i, dict) else str(i))}" for i in items])

            status_text = "✅ <b>Записано</b>" if saved else "⚠️ <b>Ошибка записи</b>"

            response = f"💊 <b>Витамины:</b>\n{items_list}\n\n{status_text}"

            await processing_message.edit_text(response, parse_mode="HTML")
            state_manager.clear_state(user_id)
            return

        elif router_result and router_result.get("type") == "weight":
            # Обработка веса
            data = router_result.get("data", {})
            w_val = data.get("weight")
            from helpers.db_save import save_weight_to_db, user_measured_at

            telegram_user_id = int(message.from_user.id)
            measured_at = user_measured_at(telegram_user_id, custom_date)
            # Раньше ветка отвечала «✅ Записано», ничего не сохраняя: голосовое
            # «вес 82,5» терялось.
            saved = save_weight_to_db(
                {"weight": w_val, "date": measured_at.isoformat(), "source": "llm_text"},
                user_id=telegram_user_id,
            )
            date_part = f" за {measured_at.strftime('%d.%m')}" if custom_date else ""
            status = "✅ Записано" if saved else "⚠️ Ошибка записи"
            await processing_message.edit_text(f"⚖️ <b>Вес:</b> {w_val} кг{date_part}\n{status}", parse_mode="HTML")
            state_manager.clear_state(user_id)
            return

        elif router_result and router_result.get("type") == "body_measurements":
            # Обработка замеров тела
            data = router_result.get("data", {})
            from helpers.db_save import save_body_measurement_to_db

            telegram_user_id = int(message.from_user.id)
            saved = save_body_measurement_to_db(data, user_id=telegram_user_id)

            # Формируем ответ
            m_parts = []
            if data.get("waist_cm"):
                m_parts.append(f"Талия: {data['waist_cm']} см")
            if data.get("neck_cm"):
                m_parts.append(f"Шея: {data['neck_cm']} см")
            if data.get("hips_cm"):
                m_parts.append(f"Бедра: {data['hips_cm']} см")
            if data.get("chest_cm"):
                m_parts.append(f"Грудь: {data['chest_cm']} см")
            if data.get("thigh_cm"):
                m_parts.append(f"Бедро: {data['thigh_cm']} см")
            if data.get("biceps_cm"):
                m_parts.append(f"Бицепс: {data['biceps_cm']} см")

            m_list = "\n".join([f"• {p}" for p in m_parts])
            status_text = "✅ <b>Записано</b>" if saved else "⚠️ <b>Ошибка записи</b>"

            response = f"📏 <b>Замеры тела:</b>\n{m_list}\n\n{status_text}"

            await processing_message.edit_text(response, parse_mode="HTML")
            state_manager.clear_state(user_id)
            return

        elif router_result and router_result.get("type") == "bp":
            # 🩺 BP — фото тонометра + caption, или текст-описание после фото
            data = router_result.get("data", {})
            sys_v, dia_v, pulse_v = data.get("systolic"), data.get("diastolic"), data.get("pulse")
            if is_plausible_bp(sys_v, dia_v):
                from helpers.db_save import save_bp_to_db, user_measured_at

                telegram_user_id = int(message.from_user.id)
                hh = mm = None
                time_str = data.get("measured_at_time")
                if time_str and ":" in time_str:
                    try:
                        hh, mm = map(int, time_str.split(":")[:2])
                    except (ValueError, IndexError):
                        hh = mm = None
                has_time = hh is not None and 0 <= hh <= 23 and 0 <= mm <= 59
                measured_at = (
                    user_measured_at(telegram_user_id, custom_date, hh, mm) if (has_time or custom_date) else None
                )
                date_part = f" за {measured_at.strftime('%d.%m')}" if custom_date else ""

                saved = save_bp_to_db(
                    systolic=sys_v,
                    diastolic=dia_v,
                    pulse=pulse_v,
                    user_id=telegram_user_id,
                    measured_at=measured_at,
                    source="llm_photo",
                )
                pulse_part = f" пульс {pulse_v}" if pulse_v else ""
                time_part = f" в {time_str}" if time_str else ""
                status = "✅ Записано" if saved else "⚠️ Ошибка записи"
                await processing_message.edit_text(
                    f"🩺 <b>АД:</b> {sys_v}/{dia_v}{pulse_part}{date_part}{time_part}\n{status}",
                    parse_mode="HTML",
                )
                state_manager.clear_state(user_id)
                return

            # Раньше здесь не было ответа вовсе — человек думал, что замер записан.
            await processing_message.edit_text(
                bp_recheck_message(sys_v, dia_v)
                if sys_v and dia_v
                else "🩺 Не разобрал цифры давления. Напиши их текстом, например: 120/80",
                parse_mode=None,
            )
            state_manager.clear_state(user_id)
            return

        else:
            # 🐛 FIX 26.05.2026: фото + caption где роутер не распознал ни food/
            # vitamins/weight/bp/body_measurements — НЕ выдавать stock-message.
            # Передать в BotkinClaw как conversational с описанием контекста.
            # Прецедент: Александр прислал скриншот Garmin Connect + caption
            # «приложение показывает 6:27» — бот сказал «не еда», хотя caption
            # явно про сон → должен был дёрнуть get_recent_sleep и ответить.
            #
            # Логика: если есть caption — это явный сигнал что пользователь
            # хочет ОБСУДИТЬ фото (вопрос/комментарий), а не залогировать его.
            # BotkinClaw через tools сам решит что нужно.
            state_manager.clear_state(user_id)

            actual_caption = (caption or "").strip()
            # 🐛 FIX (#медфото): раньше здесь БЕЗУСЛОВНО подставлялась фраза
            # «LLM-vision не распознал…», даже если vision реально прочитала
            # текст с фото (например, упаковку лекарства — SCENARIO 5.1 в
            # core/llm/router.py) и положила распознанное в data.reply.
            # Прецедент: фото упаковки «Омник» с вопросом «есть данные по
            # препарату?» — router вернул reply с названием/дозировкой, но код
            # это выбрасывал и говорил агенту, что вообще ничего не увидел.
            recognized_reply = ""
            if isinstance(router_result, dict) and isinstance(router_result.get("data"), dict):
                recognized_reply = (router_result["data"].get("reply") or "").strip()

            # Issue #439/#441: та же маршрутизация, что и в process_photos_list —
            # через единую `is_medical_document` (правило и история бага — в
            # её docstring, handlers/doc_upload.py). `recognized_reply` выше
            # используется отдельно, для vision_note ниже, если в doc-пайплайн
            # НЕ пошли (например subtype=="medication_package").
            from handlers.doc_upload import is_medical_document, log_doc_routing_decision

            route_to_doc_pipeline = is_medical_document(router_result)
            log_doc_routing_decision(router_result, route_to_doc_pipeline)
            if photo_paths and state is not None and route_to_doc_pipeline:
                if len(photo_paths) > 1:
                    from handlers.doc_upload import queue_photo_pages

                    if await queue_photo_pages(
                        message, state, photo_paths, question=full_description, processing_msg=processing_message
                    ):
                        return
                first_photo = Path(photo_paths[0])
                try:
                    doc_content = first_photo.read_bytes()
                except Exception:
                    logger.exception("Не удалось прочитать фото для doc-пайплайна (user %s)", user_id)
                    doc_content = b""
                if doc_content:
                    from handlers.doc_upload import run_doc_pipeline

                    # Issue #441 п.4/п.6: переиспользуем уже показанное
                    # processing_message («🤔 думаю...») вместо второго
                    # сообщения, и передаём вопрос пользователя (из текста/
                    # голоса, а не только caption с фото) в doc-пайплайн, чтобы
                    # BotkinClaw ответил на него после сохранения.
                    await run_doc_pipeline(
                        message,
                        state,
                        content=doc_content,
                        ext=first_photo.suffix or ".jpg",
                        is_pdf=False,
                        intro="📎 Похоже на медицинский документ — читаю.",
                        processing_msg=processing_message,
                        auto=True,
                        question=full_description,
                    )
                    return

            # Не распознали как еду/вес/добавки/АД/замеры и не похоже на документ —
            # прежде фото просто терялось (issue #370: пользователь прислал фото
            # страховки, BotkinClaw мог только посоветовать /doc). Архивируем сразу.
            # Скриншот приложения здоровья (Garmin, Apple Health, кольцо) — это
            # вопрос о показателях, а не документ: в архив не кладём (E2E
            # 01.11.2026 — скрин «Отклонений: 2» из Garmin ушёл в документы).
            is_health_app_screen = _looks_like_health_app_screenshot(actual_caption, recognized_reply)
            archived_names: list[str] = []
            try:
                from handlers.doc_upload import archive_photo_as_document

                for ph_path in [] if is_health_app_screen else photo_paths:
                    archived_names.append(
                        archive_photo_as_document(
                            int(user_id), Path(ph_path), reason="не распознано как еда/вес/добавки/АД/замеры"
                        )
                    )
            except Exception:
                logger.exception("Не удалось авто-архивировать нераспознанное фото (user %s)", user_id)

            if actual_caption or recognized_reply:
                # Передаём агенту — он умнее stock-message
                try:
                    from core.agent_chat import ask_agent
                    from core.tg_markdown import md_to_html, split_markdown_for_telegram
                    import asyncio

                    caption_line = (
                        f"[Пользователь прислал фото с подписью]: {actual_caption}\n\n"
                        if actual_caption
                        else "[Пользователь прислал фото без подписи]\n\n"
                    )
                    if recognized_reply:
                        vision_note = f"(Vision прочитала на фото: {recognized_reply})"
                    else:
                        vision_note = (
                            "(LLM-vision не распознал на фото еду/вес/добавки/АД/замеры тела. "
                            "Это вероятно скриншот приложения, медицинский документ, фото объекта "
                            "или вопрос с контекстом.)"
                        )
                    if archived_names:
                        storage_note = (
                            " Фото уже сохранено в архив документов профиля — "
                            "НЕ предлагай пользователю /doc или другое хранилище, оно уже сохранено."
                        )
                    else:
                        storage_note = (
                            " Это скриншот приложения здоровья: в документы НЕ сохранён и не нужно. "
                            "Сверь показатели со скрина с данными через свои tools."
                        )
                    user_text_for_agent = (
                        caption_line + vision_note + storage_note + " Разберись через свои tools и ответь по существу."
                    )

                    await processing_message.edit_text("🤔 думаю...")
                    loop = asyncio.get_running_loop()
                    # Скрин приложения здоровья агент получает картинкой: пересказ
                    # роутера теряет цифры и подписи графиков (аудит обвязки, задача 6).
                    agent_images = list(photo_paths) if is_health_app_screen and photo_paths else None
                    reply = await loop.run_in_executor(
                        None, lambda: ask_agent(int(user_id), user_text_for_agent, images=agent_images)
                    )

                    if reply:
                        chunks = split_markdown_for_telegram(reply)
                        first = True
                        for chunk in chunks:
                            chunk_html = md_to_html(chunk)
                            try:
                                if first:
                                    await processing_message.edit_text(chunk_html, parse_mode="HTML")
                                    first = False
                                else:
                                    await message.answer(chunk_html, parse_mode="HTML")
                            except Exception:
                                # HTML render failed — отправим как plain text
                                if first:
                                    await processing_message.edit_text(chunk)
                                    first = False
                                else:
                                    await message.answer(chunk)
                        # Issue #370: фото уже молча заархивировано выше — если ответ
                        # агента об этом не упомянул, пользователь не поймёт, что файл
                        # вообще куда-то делся. Короткая приписка отдельным сообщением.
                        if archived_names and not any(kw in reply.lower() for kw in ("документ", "архив")):
                            await message.answer("📁 (сохранил фото в документы)")
                    else:
                        context_snippet = actual_caption[:80] or recognized_reply[:80]
                        note = " Фото сохранил в документы." if archived_names else ""
                        await processing_message.edit_text(
                            "🤔 Понял контекст фото («" + context_snippet + "»), "
                            "но не смог сформулировать ответ. Попробуй переформулировать вопрос текстом." + note
                        )
                    return
                except Exception as agent_err:
                    logger.warning(f"BotkinClaw fallback for non-food photo failed: {agent_err}")
                    # Дальше — обычный stock-message

            # Caption нет ИЛИ агент упал — обычный понятный ответ без state
            archive_note = "\n\n📁 Фото на всякий случай сохранил в архив документов профиля." if archived_names else ""
            await processing_message.edit_text(
                "❌ Не удалось распознать что это за еда."
                + archive_note
                + "\n\n💡 Если это не еда — напиши текстом что хотел сказать "
                "(вопрос про здоровье, замер «120/80 пульс 70», вес и т.п.). Я разберусь."
            )
            return

    # Это ЕДА
    llm_data = router_result
    # Не логируем сырой dict целиком: dish_name/items из LLM могут содержать \n
    # (log injection). Логируем только тип и число позиций.
    _ld_data = llm_data.get("data", {}) if isinstance(llm_data, dict) else {}
    logger.info(
        f"📊 Calling process_llm_food_data: type={llm_data.get('type')}, items={len(_ld_data.get('items', []))}"
    )
    meal_items, meal_totals = process_llm_food_data(llm_data, description=full_description)
    logger.info(
        f"📊 process_llm_food_data returned: items={len(meal_items) if meal_items else 0}, totals={meal_totals}"
    )

    if not meal_items:
        await processing_message.edit_text("❌ Продукты не найдены в ответе нейросети.")
        return

    # #427: модификаторы в подписи к фото-карточке («Без кускуса», «половину») —
    # применяем к уже посчитанным items/totals этой карточки.
    from core.food.modifiers import apply_modifiers, describe_applied, parse_modifiers

    # Долю («съел половину») модель могла вернуть сама — тогда process_llm_food_data
    # её уже применил, второй раз по подписи не делим (800 → 400, а не 200).
    applied_note = None
    mods = parse_modifiers(full_description)
    router_fraction = router_eaten_fraction(llm_data)
    if mods.fraction is not None and router_fraction is not None:
        applied_note = f"× {router_fraction:g}"
    elif mods.is_modifier:
        mod_res = apply_modifiers(meal_items, meal_totals, mods)
        if mod_res.removed or mod_res.fraction is not None or mod_res.items != meal_items:
            meal_items, meal_totals = mod_res.items, mod_res.totals
        applied_note = describe_applied(mod_res)

    # Извлекаем метаданные из ответа LLM
    data = llm_data.get("data", {})
    meal_name = data.get("dish_name") or data.get("meal_type")

    # Если название так себе, пробуем определить по времени
    if not meal_name or meal_name in ["breakfast", "lunch", "dinner"]:
        from handlers.text import extract_meal_name

        meal_time = now_in_user_tz(message.from_user.id).strftime("%H:%M")
        meal_name_ru = extract_meal_name(full_description, meal_time)
        if meal_name_ru:
            meal_name = meal_name_ru

    # Если в подписи к фото есть явный префикс слота — приклеиваем его к названию
    from handlers.text import apply_slot_prefix

    meal_name = apply_slot_prefix(full_description, meal_name)

    # Переходим в waiting_confirmation. Пересобираем data целиком (не мутируем
    # in-place — coding-style.md) через build_meal_state_data(): предыдущее
    # состояние ("waiting_description") несло PhotoStateData-поля (caption,
    # photo_file_ids, menu_data), которые в meal-confirmation уже не читаются;
    # сохраняем из него только photo_paths.
    # #427: карточка-якорь (этикетка/рецепт с явным total_nutrition на ≥2
    # компонента) — сохраняем итог "на порцию" отдельно, чтобы
    # core.food.nutrition мог отмасштабировать items вместо суммирования
    # ингредиентов набора (иначе видим 744 ккал вместо заявленных на карточке 564).
    card_totals = None
    if use_menu_data and menu_data and menu_data.get("calories") is not None:
        card_totals = {
            "calories": menu_data.get("calories"),
            "protein": menu_data.get("protein"),
            "fats": menu_data.get("fats"),
            "carbs": menu_data.get("carbs"),
        }

    new_data = build_meal_state_data(
        description=full_description,
        meal_items=meal_items,
        meal_totals=meal_totals,
        portion_multiplier=1.0,  # Deprecated
        meal_time=now_in_user_tz(message.from_user.id).strftime("%H:%M"),
        meal_name=meal_name,
        photo_paths=user_state.data.get("photo_paths", []),
        date=custom_date,
        # #255: этикетка из свежего LLM-ответа, иначе — из menu_data
        # (первый проход зрения), иначе — что уже лежало в state.
        product_label=(router_result.get("data") or {}).get("product_label")
        or (menu_data or {}).get("product_label")
        or user_state.data.get("product_label"),
        is_plan=is_plan or None,
        card_totals=card_totals,
        # #427: id уже отправленного "Анализирую..." сообщения — правим его же
        # текстом, когда пользователь потом уточняет вес/позицию до сохранения.
        preview_message_id=processing_message.message_id if processing_message else None,
    )
    user_state = UserState(user_id=user_id, state="waiting_confirmation", data=new_data)
    state_manager.set_state(user_id, user_state)

    # Формируем ответ через единый рендер карточки (#427) — фото не показывает
    # макросы по позициям и никогда не показывает дату в заголовке.
    from handlers.meal_preview import meal_confirm_keyboard, render_meal_preview

    response = render_meal_preview(
        meal_name,
        meal_items,
        meal_totals,
        is_plan=is_plan,
        date_style="none",
        with_macros=False,
        product_label=new_data.get("product_label"),
        applied_note=applied_note,
    )
    keyboard = meal_confirm_keyboard(is_plan=is_plan)

    await safe_edit_text(processing_message, response, parse_mode="HTML", reply_markup=keyboard)
    await record_food_card_shown(int(user_id), "photo")


def dish_weight_from_components(items: list, key: str) -> Optional[float]:
    """Вес блюда = сумма весов компонентов (раньше брали вес первого: «курица с гречкой 120 г»).

    Компоненты без веса пропускаем; если веса нет ни у одного — None.
    """
    total = 0.0
    for it in items or []:
        try:
            w = float(it.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if w > 0:
            total += w
    return round(total, 1) if total > 0 else None


def menu_data_from_router_data(data: dict) -> Optional[dict]:
    """Ответ роутера (type=food) по фото → menu_data; None, если ни итога, ни items."""
    items = data.get("items") or []
    total_nutrition = data.get("total_nutrition")
    if total_nutrition:
        menu_data = {
            "dish_name": data.get("dish_name") or (items[0].get("name") if items else "Блюдо"),
            "calories": total_nutrition.get("calories", 0),
            "protein": total_nutrition.get("protein", 0),
            "fats": total_nutrition.get("fats", 0),
            "carbs": total_nutrition.get("carbs", 0),
        }
    elif items:
        menu_data = {
            "dish_name": data.get("dish_name") or items[0].get("name", "Блюдо"),
            "calories": sum(i.get("calories", 0) for i in items),
            "protein": sum(i.get("protein", 0) for i in items),
            "fats": sum(i.get("fats", 0) for i in items),
            "carbs": sum(i.get("carbs", 0) for i in items),
        }
    else:
        return None
    menu_data.update(
        {
            "weight": dish_weight_from_components(items, "weight"),
            # Issue #115: сохраняем покомпонентную разбивку зрения, чтобы не
            # схлопывать фото-блюдо в один item при наличии подписи.
            "components": items,
            # #255: этикетка продукта → предложение «Запомнить продукт»
            "product_label": data.get("product_label"),
            # «съел 35% этой кучи» по фото с подписью: без проброса доля терялась,
            # и в превью шёл итог всего стола (1887 ккал вместо ~660, 30.10.2026).
            "eaten_fraction": data.get("eaten_fraction"),
        }
    )
    return menu_data


def build_router_result_from_menu_data(menu_data: dict, caption: str = "") -> dict:
    """Собирает router_result из ранее распознанного menu_data (issue #115).

    Если зрение вернуло покомпонентную разбивку (`components`, ≥2 шт.) — отдаём
    несколько items по компонентам, а подпись используем как уточнение названия
    блюда, НЕ схлопывая всё в один item. Иначе — один item из итогов menu_data
    (прежнее поведение для меню/чеков с одним блюдом).
    """
    components = (menu_data.get("components") or [])[:MAX_COMPONENTS]
    base_dish = menu_data.get("dish_name", "Блюдо из меню")
    # Подпись храним сырой (она идёт в БД как часть meal_name); HTML-экранирование —
    # на рендере сообщения, не здесь, чтобы не пачкать данные сущностями.
    caption_hint = (caption or "").strip()[:MAX_CAPTION_HINT_LEN]

    if len(components) >= 2:
        # #427: LLM уже могла вписать модификатор в dish_name сама (промпт CASE B +
        # MODIFIER просит именно так) — не приклеивать его второй раз («… (без
        # кускуса) (без кускуса)»). Сравниваем без регистра и без учёта пробелов.
        already_in_name = bool(caption_hint) and caption_hint.strip().lower() in base_dish.lower()
        dish_name = base_dish if already_in_name else (f"{base_dish} ({caption_hint})" if caption_hint else base_dish)
        items = [
            {
                "name": str(c.get("name", "компонент"))[:MAX_COMPONENT_NAME_LEN],
                "weight": _safe_float(c.get("weight")),
                "quantity": c.get("quantity"),
                "calories": _safe_float(c.get("calories")),
                "protein": _safe_float(c.get("protein")),
                "fats": _safe_float(c.get("fats")),
                "carbs": _safe_float(c.get("carbs")),
            }
            for c in components
        ]
    else:
        dish_name = base_dish
        items = [
            {
                "name": base_dish,
                "weight": menu_data.get("weight"),
                "quantity": None,
                "calories": menu_data.get("calories"),
                "protein": menu_data.get("protein"),
                "fats": menu_data.get("fats"),
                "carbs": menu_data.get("carbs"),
            }
        ]

    data = {
        "dish_name": dish_name,
        "meal_type": "meal",
        "items": items,
        "product_label": menu_data.get("product_label"),
    }
    if menu_data.get("eaten_fraction") is not None:
        data["eaten_fraction"] = menu_data["eaten_fraction"]

    # #427: карточка с покомпонентной разбивкой несёт СВОЙ заявленный итог
    # (menu_data["calories"] и т.д.) — до этой правки он терялся здесь, и
    # process_llm_food_data досчитывал items по ингредиентам набора, давая
    # больше заявленной карточкой суммы (764 ккал вместо 564). Пробрасываем
    # итог + флаг якоря, чтобы core.food.nutrition отмасштабировал items к
    # заявленному итогу вместо суммирования ингредиентов.
    if len(components) >= 2 and menu_data.get("calories") is not None:
        data["total_nutrition"] = {
            "calories": menu_data.get("calories"),
            "protein": menu_data.get("protein"),
            "fats": menu_data.get("fats"),
            "carbs": menu_data.get("carbs"),
        }
        data["totals_anchor"] = "card"

    return {
        "type": "food",
        "data": data,
    }


def build_menu_meal_item(menu_data: dict) -> dict:
    """Собирает canonical meal item из результата распознавания меню/чека.

    Главное: НЕ теряем вес. GPT-vision возвращает weight/weight_grams —
    если его проигнорировать, в БД записывается amount=0 и мини-апп
    показывает "0 г". Если LLM не вернул вес (или вернул 0/None) —
    ставим 100г как стандартную порцию, а не теряем данные.
    """
    dish_name = menu_data.get("dish_name", "Блюдо из меню")
    weight_raw = menu_data.get("weight") or menu_data.get("weight_grams")
    try:
        weight_val = float(weight_raw) if weight_raw else 0.0
    except (TypeError, ValueError):
        weight_val = 0.0

    if weight_val > 0:
        weight_g = weight_val
        weight_source = "llm"
    else:
        weight_g = 100.0
        weight_source = "default_100g"

    return {
        "product": dish_name,
        "weight_g": weight_g,
        "weight_source": weight_source,
        "calories": menu_data.get("calories", 0),
        "protein": menu_data.get("protein", 0),
        "fats": menu_data.get("fats", 0),
        "carbs": menu_data.get("carbs", 0),
        "source": "menu_ocr",
    }


def _meal_confirm_keyboard(meal_type: str, selected_slot: str = ""):
    """Клавиатура подтверждения приёма пищи.

    При заданном selected_slot добавляет ряд выбора слота (Завтрак/Обед/Ужин/
    Перекус) с пометкой активного — для фото без подписи, где слот иначе
    молча выводится по времени суток (#181, баг 4). Помимо слот-ряда — штатные
    кнопки Сохранить / Отмена.
    """
    builder = InlineKeyboardBuilder()
    if selected_slot:
        for slot in SLOTS:
            mark = "🔘 " if slot == selected_slot else ""
            builder.button(
                text=f"{mark}{slot_label_ru(slot)}",
                callback_data=MealConfirmationCallback(action="set_slot", meal_type=meal_type, slot=slot).pack(),
            )
    builder.button(
        text="✅ Сохранить", callback_data=MealConfirmationCallback(action="save", meal_type=meal_type).pack()
    )
    cancel_text = "❌ Не сохранять" if meal_type == "menu" else "❌ Отмена"
    builder.button(
        text=cancel_text, callback_data=MealConfirmationCallback(action="cancel", meal_type=meal_type).pack()
    )
    builder.adjust(4, 2) if selected_slot else builder.adjust(2)
    return builder.as_markup()


async def handle_menu_photo(message: Message, menu_data: dict, photo_path: Path, processing_message: Message = None):
    """Обработка распознанной по фото еды/продукта с КБЖУ"""

    user_id = str(message.from_user.id)

    dish_name = menu_data.get("dish_name", "Блюдо из меню")
    calories = menu_data.get("calories", 0)
    protein = menu_data.get("protein", 0)
    fats = menu_data.get("fats", 0)
    carbs = menu_data.get("carbs", 0)
    weight_raw = menu_data.get("weight") or menu_data.get("weight_grams")
    try:
        weight_display = float(weight_raw) if weight_raw else 0.0
    except (TypeError, ValueError):
        weight_display = 0.0
    weight_str = f"{int(weight_display)} г" if weight_display > 0 else "~100 г (не определён)"

    # Формируем ответ
    response = (
        f"🍽️ <b>Распознано по фото</b>\n\n"
        f"<b>{html.escape(dish_name)}</b>\n"
        f"⚖️ Вес: {weight_str}\n\n"
        f"📊 КБЖУ:\n"
        f"• Калории: {calories:.0f} ккал\n"
        f"• Белки: {protein:.0f} г\n"
        f"• Жиры: {fats:.0f} г\n"
        f"• Углеводы: {carbs:.0f} г\n\n"
        f"{CONFIRM_HINT}"
    )

    # Фото без подписи — слот иначе молча выводится по времени суток и часто
    # промахивается (боул в 16:00 → «перекус» вместо обеда, #181 баг 4).
    # Показываем ряд выбора слота с дефолтом по времени; юзер правит одним тапом.
    now_local = now_in_user_tz(user_id)
    default_slot = slot_from_time(now_local.time())
    keyboard = _meal_confirm_keyboard("menu", selected_slot=default_slot)

    # Сохраняем данные в состояние для подтверждения
    # #256: было "photo_path" (ед.ч.) — save_meal_to_db() читает "photo_paths"
    # (мн.ч.), из-за чего фото терялось. build_meal_state_data() (typed schema,
    # extra="forbid") ловит такую опечатку в момент создания состояния.
    user_state = UserState(
        user_id=user_id,
        state="waiting_confirmation",
        data=build_meal_state_data(
            dish_name=dish_name,
            meal_items=[build_menu_meal_item(menu_data)],
            meal_totals={
                "calories": calories,
                "protein": protein,
                "fats": fats,
                "carbs": carbs,
            },
            photo_paths=[str(photo_path)],
            meal_time=now_local.strftime("%H:%M"),
            menu_ocr=True,  # Флаг, что это меню
            product_label=menu_data.get("product_label"),  # #255
            slot=default_slot,  # #181: подсвеченный дефолт слот-пикера
        ),
    )
    state_manager.set_state(user_id, user_state)

    if processing_message:
        await processing_message.edit_text(response, parse_mode="HTML", reply_markup=keyboard)
        card = processing_message
    else:
        card = await message.answer(response, parse_mode="HTML", reply_markup=keyboard)
    _bind_meal_card(user_state, card)
    await record_food_card_shown(int(user_id), "photo")


# Импортируем logger
import logging

# Импортируем функцию сохранения


async def _maybe_record_first_food(telegram_user_id: int, message) -> None:
    """Тонкая обёртка над record_first_food (E5 + демо-празднование).

    Вынесена, чтобы (1) тесты могли замокать её точечно и (2) не дублировать
    вызов в multi- и single-путях сохранения. Это ВНУТРЕННИЙ хелпер, не хендлер —
    вызывается из handle_meal_confirmation после сохранения (см. #322: декоратор
    ниже должен оставаться на handle_meal_confirmation, иначе кнопка «Сохранить»
    падает с TypeError и еда не сохраняется)."""
    await record_first_food(telegram_user_id, message)


# Карточки еды, которые сохраняются прямо сейчас: (user_id, message_id).
_saving_meal_cards: set = set()


@router.callback_query(MealConfirmationCallback.filter())
async def handle_meal_confirmation(callback: CallbackQuery, callback_data: MealConfirmationCallback):
    """Кнопки карточки еды; второе нажатие, пока первое ещё пишет в БД, гасим."""
    card = (callback.from_user.id, callback.message.message_id)
    if card in _saving_meal_cards:
        await callback.answer("Уже сохраняю…")
        return
    if callback_data.action != "save":
        await _process_meal_confirmation(callback, callback_data)
        return
    _saving_meal_cards.add(card)
    try:
        await _process_meal_confirmation(callback, callback_data)
    finally:
        _saving_meal_cards.discard(card)


async def _process_meal_confirmation(callback: CallbackQuery, callback_data: MealConfirmationCallback):
    user_id = str(callback.from_user.id)
    user_state = state_manager.get_state(user_id)

    # Логируем
    logger = logging.getLogger(__name__)
    logger.info(
        f"Обработка callback: action={callback_data.action}, meal_type={callback_data.meal_type}, user_id={user_id}"
    )

    if not user_state or user_state.state != "waiting_confirmation":
        # Сюда попадает и запоздавшее второе нажатие «Сохранить», когда еда уже в
        # журнале: удаление стирало подтверждение «✅ …», а совет прислать фото
        # заново вёл к дублю. Поэтому текст оставляем и отправляем свериться с /day.
        await callback.answer(
            "⚠️ Эта карточка уже обработана или устарела. Проверь журнал: /day. Если еды там нет, отправь её ещё раз.",
            show_alert=True,
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass  # кнопок уже нет
        return

    # Состояние уже принадлежит более новой карточке: старая кнопка не должна ни
    # сохранить её содержимое, ни сбросить. Текст старой карточки оставляем.
    card_id = user_state.data.get("preview_message_id")
    if card_id is not None and card_id != callback.message.message_id:
        await callback.answer(
            "⚠️ Карточка устарела: после неё появилась новая. Эта еда не записана — отправь её ещё раз.",
            show_alert=True,
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return

    # Выбор слота на карточке фото без подписи (#181, баг 4): фиксируем слот через
    # meal_time = центр слота (слот в БД не хранится, выводится из meal_name+time —
    # тот же приём, что edit_meal(new_slot=…)). Перерисовываем клавиатуру, не сохраняя.
    if callback_data.action == "set_slot":
        slot = callback_data.slot
        if slot in SLOTS:
            user_state.data["slot"] = slot
            user_state.data["meal_time"] = slot_center_time(slot).strftime("%H:%M")
            state_manager.set_state(user_id, user_state)
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=_meal_confirm_keyboard(callback_data.meal_type, selected_slot=slot)
                )
            except TelegramBadRequest:
                pass  # клавиатура не изменилась — Telegram отклоняет no-op edit
            await callback.answer(f"Слот: {slot_label_ru(slot)}")
        else:
            await callback.answer()
        return

    if callback_data.action == "save":
        telegram_user_id = int(callback.from_user.id)

        # Гасим спиннер кнопки СРАЗУ, до любой блокирующей записи в БД. Иначе при
        # медленной/залоченной nutrition_log (прецедент 16.07.2026: лок дев-БД от
        # ночного sync-prod-to-dev) кнопка висит дольше ~15с окна коллбэка
        # Telegram, а синхронный save_meal_to_db морозит event-loop бота для всех
        # пользователей. Итог сохранения показываем ниже через edit сообщения.
        await callback.answer()

        # Метка переживает рестарт: если запись прошла, а ответ упал, повторное
        # нажатие этой же карточки save_meal_to_db отличит от новой еды в том же слоте.
        save_marks = {"preview_message_id": card_id, "save_attempted": bool(user_state.data.get("save_attempted"))}
        user_state.data["save_attempted"] = True
        state_manager.set_state(user_id, user_state)

        # Multi-meal path (from multi_food router type — issue #53)
        if user_state.data.get("multi_meals"):
            from helpers.db_save import save_meal_to_db
            from core.food.interaction_log import log_food_interaction

            multi_meals = user_state.data["multi_meals"]
            saved_count = 0
            total_kcal = 0
            failed = []
            for m in multi_meals:
                meal_data = {
                    "meal_items": m["meal_items"],
                    "meal_totals": m["meal_totals"],
                    "date": user_state.data.get("date"),
                    **save_marks,
                }
                # to_thread: блокирующий save не должен морозить event-loop
                meal_nutrition_log_id = await asyncio.to_thread(
                    save_meal_to_db, meal_data, m["meal_name"], user_id=telegram_user_id
                )
                if meal_nutrition_log_id is not None:
                    saved_count += 1
                    total_kcal += int(m["meal_totals"].get("calories", 0))
                    log_food_interaction(
                        user_id=telegram_user_id,
                        source=user_state.data.get("source", "text"),
                        raw_text=user_state.data.get("description"),
                        recognized={"items": m["meal_items"], "totals": m["meal_totals"]},
                        bot_reply=f"✅ {m['meal_name']} · {int(m['meal_totals'].get('calories', 0))} ккал",
                        nutrition_log_id=meal_nutrition_log_id,
                        status="saved",
                    )
                else:
                    failed.append(m["meal_name"])
                    logger.error(
                        "multi_food: save_meal_to_db failed for %r (user %s)", m["meal_name"], telegram_user_id
                    )

            if saved_count:
                names = ", ".join(m["meal_name"] for m in multi_meals if m["meal_name"] not in failed)
                _log_meal_tracker(telegram_user_id, user_state.data, names, total_kcal)
            confirm = f"✅ <b>Сохранено приёмов: {saved_count}</b> · {total_kcal} ккал"
            if failed:
                confirm += "\n⚠️ Не удалось сохранить: " + ", ".join(failed) + " — отправь их отдельно."
            await safe_edit_text(callback.message, confirm, parse_mode="HTML")
            if saved_count:
                await _maybe_record_first_food(telegram_user_id, callback.message)
            _clear_if_current(user_state)
            return

        # Single-meal path (existing code — unchanged below this point)
        # Сохраняем блюдо
        # Для меню используем dish_name, для обычных блюд - используем meal_name из состояния
        if callback_data.meal_type == "menu":
            meal_name = user_state.data.get("dish_name", "Приём пищи")
        else:
            # Для обычных блюд (regular или description) используем meal_name из состояния
            meal_name = user_state.data.get("meal_name")
            if not meal_name or meal_name == "Приём пищи":
                # Если не найдено, пробуем извлечь из описания
                description = user_state.data.get("description", "")
                meal_time = user_state.data.get("meal_time", now_in_user_tz(user_id).strftime("%H:%M"))
                from handlers.text import extract_meal_name

                meal_name = extract_meal_name(description, meal_time)
                logger.info(f"Извлечено название приёма пищи при сохранении: '{meal_name}' из '{description[:50]}...'")
            else:
                logger.info(f"Используется meal_name из состояния: '{meal_name}'")

        logger.info(f"Сохранение блюда: meal_name='{meal_name}', meal_type='{callback_data.meal_type}'")

        # === ИЗМЕНЕНО: Используем PostgreSQL вместо JSON ===
        from helpers.db_save import save_meal_to_db

        logger.info(f"[BEFORE SAVE] user_state.data keys: {list(user_state.data.keys())}")
        logger.info(f"[BEFORE SAVE] meal_totals: {user_state.data.get('meal_totals')}")
        logger.info(f"[BEFORE SAVE] meal_items count: {len(user_state.data.get('meal_items', []))}")

        # to_thread: блокирующий save не должен морозить event-loop (коллбэк уже отвечен)
        nutrition_log_id = await asyncio.to_thread(
            save_meal_to_db, {**user_state.data, **save_marks}, meal_name, user_id=telegram_user_id
        )
        if nutrition_log_id is not None:
            logger.info("[AFTER SAVE] save_meal_to_db returned id=%s", nutrition_log_id)

            totals = user_state.data.get("meal_totals", {})
            meal_kcal = totals.get("calories", 0)

            from core.health.caloric_budget import format_budget_line
            from datetime import date as date_type
            from database import SessionLocal as _SessionLocal
            from database.crud import get_user_settings as _get_user_settings

            meal_date_str = user_state.data.get("date")
            meal_date = date_type.fromisoformat(meal_date_str) if meal_date_str else None
            _db = _SessionLocal()
            try:
                _settings = _get_user_settings(_db, telegram_user_id)
                _show_bar = _settings.show_calorie_budget_bar if _settings else True
            finally:
                _db.close()
            budget = format_budget_line(telegram_user_id, for_date=meal_date, show_bar=_show_bar)

            is_plan = bool(user_state.data.get("is_plan"))
            confirm_first_line = (
                f"📋 <b>План: {meal_name}</b> · {meal_kcal:.0f} ккал\n"
                if is_plan
                else f"✅ <b>{meal_name}</b> · {meal_kcal:.0f} ккал\n"
            )
            confirm_text = (
                f"{confirm_first_line}"
                f"Б {totals.get('protein', 0):.0f}г · "
                f"Ж {totals.get('fats', 0):.0f}г · "
                f"У {totals.get('carbs', 0):.0f}г"
                f"{budget}"
            )
            if is_plan:
                confirm_text += (
                    "\n<i>Считаю как съеденное. Когда доешь или что-то останется — "
                    "напиши мне, например «минус 2 яйца» или «съела всё».</i>"
                )
            await safe_edit_text(callback.message, confirm_text, parse_mode="HTML")
            _log_meal_tracker(telegram_user_id, user_state.data, meal_name, meal_kcal, is_plan=is_plan)

            await _maybe_record_first_food(telegram_user_id, callback.message)

            from core.food.interaction_log import log_food_interaction

            log_food_interaction(
                user_id=telegram_user_id,
                source=user_state.data.get("source", "photo"),
                raw_text=user_state.data.get("description"),
                media_path=user_state.data.get("media_path")
                or next(iter(user_state.data.get("photo_paths") or []), None),
                recognized={"items": user_state.data.get("meal_items"), "totals": totals},
                bot_reply=confirm_text,
                nutrition_log_id=nutrition_log_id,
                status="saved",
            )
            # #255: LLM прочитал этикетку продукта — предлагаем запомнить
            # в справочник verified_products (после успешного сохранения).
            product_label = user_state.data.get("product_label")
            if product_label:
                try:
                    from handlers.verified_products import offer_remember_product

                    await offer_remember_product(callback.message, telegram_user_id, product_label)
                except Exception as e:
                    logger.warning(f"offer_remember_product failed: {e}")
        else:
            logger.error("[AFTER SAVE] save_meal_to_db returned None!")
            # Коллбэк уже отвечен вверху — ошибку показываем через edit сообщения
            await safe_edit_text(
                callback.message,
                "❌ Не удалось сохранить приём пищи. Попробуй ещё раз.",
                parse_mode="HTML",
            )
            logger.error("Ошибка при сохранении в save_meal_to_db")
    else:
        # Не сохраняем
        cancel_text = _card_text(callback) + "\n\n❌ Не сохранено"
        await callback.answer("❌ Не сохранено", show_alert=False)
        await safe_edit_text(callback.message, cancel_text, parse_mode="HTML")

        from core.food.interaction_log import log_food_interaction

        log_food_interaction(
            user_id=int(callback.from_user.id),
            source=user_state.data.get("source", "photo"),
            raw_text=user_state.data.get("description"),
            media_path=user_state.data.get("media_path") or next(iter(user_state.data.get("photo_paths") or []), None),
            recognized={"items": user_state.data.get("meal_items"), "totals": user_state.data.get("meal_totals")},
            bot_reply=cancel_text,
            nutrition_log_id=None,
            status="cancelled",
        )

    # Очищаем состояние
    _clear_if_current(user_state)


@router.callback_query(WeightConfirmationCallback.filter())
async def handle_weight_confirmation(callback: CallbackQuery, callback_data: WeightConfirmationCallback):
    """Обработчик подтверждения сохранения веса"""

    user_id = str(callback.from_user.id)
    user_state = state_manager.get_state(user_id)
    logger = logging.getLogger(__name__)

    weights = _take_card(user_state, "weight_cards", "weights", callback.message.message_id)
    if weights is None:
        await callback.answer("⚠️ Данные устарели", show_alert=True)
        await callback.message.delete()
        return

    if callback_data.action == "save":
        # === ИЗМЕНЕНО: Используем PostgreSQL вместо JSON ===
        from helpers.db_save import save_weight_to_db

        telegram_user_id = int(callback.from_user.id)

        saved_count = 0
        for wd in weights:
            wd["source"] = "screenshot_ocr"
            if save_weight_to_db(wd, user_id=telegram_user_id):
                saved_count += 1

        await callback.answer(f"✅ Сохранено записей: {saved_count}", show_alert=False)
        await safe_edit_text(
            callback.message,
            _card_text(callback).replace("Сохранить запись в журнал?", f"\n✅ <b>Сохранено записей: {saved_count}</b>"),
            parse_mode="HTML",
        )
    else:
        await callback.answer("❌ Отменено", show_alert=False)
        await safe_edit_text(
            callback.message,
            _card_text(callback).replace("Сохранить запись в журнал?", "\n❌ <b>Сохранение отменено</b>"),
            parse_mode="HTML",
        )


def _card_text(callback: CallbackQuery) -> str:
    """Текст карточки без просьбы нажать кнопку: кнопок после ответа уже нет."""
    lines = (callback.message.text or "").split("\n")
    return html.escape("\n".join(x for x in lines if not x.startswith("👉 Нажми")).rstrip())


@router.callback_query(SupplementConfirmationCallback.filter())
async def handle_supplement_confirmation(callback: CallbackQuery, callback_data: SupplementConfirmationCallback):
    """Обработчик подтверждения записи добавок из фото"""

    user_id = str(callback.from_user.id)
    user_state = state_manager.get_state(user_id)
    logger = logging.getLogger(__name__)

    items = _take_card(user_state, "supplement_cards", "supplements", callback.message.message_id)
    if items is None:
        await callback.answer("⚠️ Данные устарели", show_alert=True)
        await callback.message.delete()
        return

    if callback_data.action == "save":
        from core.health.supplements import save_supplements

        telegram_user_id = int(callback.from_user.id)
        saved = save_supplements(items, user_id=telegram_user_id)
        status_text = "✅ <b>Записано как приём!</b>" if saved else "⚠️ Ошибка записи"
        await callback.answer("✅ Записано" if saved else "⚠️ Ошибка", show_alert=False)
        await safe_edit_text(
            callback.message,
            _card_text(callback).replace("Записать как приём сейчас?", status_text),
            parse_mode="HTML",
        )
        logger.info(f"Supplements confirmed by user {telegram_user_id}: {items}")
    else:
        await callback.answer("Окей", show_alert=False)
        await safe_edit_text(
            callback.message,
            _card_text(callback).replace("Записать как приём сейчас?", "❌ <b>Не записано</b>"),
            parse_mode="HTML",
        )
