"""Еда: от сообщения до журнала и /day."""

import asyncio

import pytest

from .conftest import food

pytestmark = pytest.mark.asyncio

SAVE = "✅ Сохранить"


async def test_text_meal_reaches_journal_and_day(alice, ai):
    ai.answers("гречка", food("Гречка", 200, 220, protein=8, fats=2, carbs=43))

    card = await alice.sends("гречка 200 г")
    assert "Гречка" in card and "220" in card
    assert alice.rows("nutrition_log") == [], "до нажатия «Сохранить» в журнале ничего быть не должно"

    await alice.taps(SAVE)

    (meal,) = alice.rows("nutrition_log")
    assert meal["totals"]["calories"] == 220
    assert (meal["totals"]["protein"], meal["totals"]["fats"], meal["totals"]["carbs"]) == (8, 2, 43)
    assert str(meal["date"]) == "2026-11-10"
    assert await alice.day_kcal() == 220


@pytest.mark.parametrize(
    "caption, fraction, kcal",
    [
        ("съел половину", 0.5, 400),  # долю видят и модель, и код по подписи: не поделить дважды
        ("доел остатки за ребёнком", 0.25, 200),  # долю знает только модель
    ],
)
async def test_part_of_photographed_meal_is_counted_as_part(alice, ai, caption, fraction, kcal):
    """Модель оценила всю тарелку в 800 ккал, человек съел только часть."""
    ai.answers(caption, food("Паста", 400, 800, protein=30, fats=30, carbs=100, eaten_fraction=fraction))

    card = await alice.sends_photo(caption)
    assert f"{kcal} ккал" in card and "800" not in card

    await alice.taps(SAVE)

    (meal,) = alice.rows("nutrition_log")
    assert meal["totals"]["calories"] == kcal
    assert sum(item["calories"] for item in meal["items"]) == kcal, "позиции должны сходиться с итогом"
    assert await alice.day_kcal() == kcal


async def test_button_of_previous_card_does_not_save_new_meal(alice, ai):
    ai.answers("яблоко", food("Яблоко", 150, 78))
    ai.answers("пицца", food("Пицца", 300, 810))

    await alice.sends("яблоко 150 г")
    old_card = alice.card()
    await alice.sends("пицца 300 г")
    new_card = alice.card()
    assert old_card["message_id"] != new_card["message_id"]

    await alice.taps(SAVE, old_card)
    assert alice.rows("nutrition_log") == [], "старая кнопка сохранила то, чего на её карточке нет"

    await alice.taps(SAVE, new_card)
    (meal,) = alice.rows("nutrition_log")
    assert meal["totals"]["calories"] == 810


async def test_redelivered_message_is_processed_once(alice, ai):
    """Telegram повторяет update, если не дождался ответа."""
    ai.answers("суп", food("Суп", 300, 150))
    update = alice.message(text="суп 300 г")

    await alice.deliver(update)
    chat = [m["message_id"] for m in alice.world.telegram.bot_messages(alice.uid)]
    await alice.deliver(update)

    assert [m["message_id"] for m in alice.world.telegram.bot_messages(alice.uid)] == chat
    assert ai.asked == ["суп"], "за повтор заплатили второй раз"


async def test_repeated_and_double_taps_save_one_meal(alice, ai):
    ai.answers("суп", food("Суп", 300, 150))
    await alice.sends("суп 300 г")
    card = alice.card()
    first, second = alice.tap(SAVE, card), alice.tap(SAVE, card)

    await asyncio.gather(alice.deliver(first), alice.deliver(second))  # двойное нажатие
    await alice.deliver(first)  # повтор от Telegram
    saved = alice.sees()
    assert saved.startswith("✅") and "150 ккал" in saved
    await alice.taps(SAVE, card)  # запоздавшее нажатие, когда всё уже сохранено

    assert alice.sees() == saved, "подтверждение пропало — человек решит, что еда не записана"
    assert len(alice.rows("nutrition_log")) == 1
    assert await alice.day_kcal() == 150


async def test_two_people_at_once_do_not_see_each_other(alice, bob, ai):
    ai.answers("омлет", food("Омлет", 200, 310))
    ai.answers("плов", food("Плов", 350, 640))

    await asyncio.gather(alice.sends("омлет 200 г"), bob.sends("плов 350 г"))
    assert "Омлет" in alice.sees() and "Плов" not in alice.sees()
    assert "Плов" in bob.sees() and "Омлет" not in bob.sees()
    await asyncio.gather(alice.taps(SAVE), bob.taps(SAVE))

    assert [m["totals"]["calories"] for m in alice.rows("nutrition_log")] == [310]
    assert [m["totals"]["calories"] for m in bob.rows("nutrition_log")] == [640]
    assert await asyncio.gather(alice.day_kcal(), bob.day_kcal()) == [310, 640]
