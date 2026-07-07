from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from html import escape as html_escape
from typing import Final
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)


# ---------------------------------------------------------------------------
# Конфігурація
# ---------------------------------------------------------------------------

load_dotenv()


def get_bot_token() -> str:
    token: str | None = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Змінна середовища BOT_TOKEN не встановлена. "
            "Локально: створи файл .env з рядком BOT_TOKEN=твій_токен. "
            "На хостингу: додай BOT_TOKEN у Variables/Environment у налаштуваннях сервісу."
        )
    return token


BOT_TOKEN: Final[str] = get_bot_token()

NOTE_MAX_LENGTH: Final[int] = 300

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger: logging.Logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Стани FSM
# ---------------------------------------------------------------------------


class OrderStates(StatesGroup):
    choosing_table = State()
    choosing_taste = State()
    choosing_category = State()
    choosing_strength = State()
    choosing_cooling = State()
    confirming = State()
    entering_note = State()


# ---------------------------------------------------------------------------
# Довідкові дані
# ---------------------------------------------------------------------------

# Ідентифікатори столиків/секцій, згруповані по сторінках.
# Остання сторінка — це не номери, а іменні позиції.
TABLE_PAGES: Final[tuple[tuple[str, ...], ...]] = (
    tuple(str(n) for n in range(1, 17)),   # сторінка 0: столики 1-16
    tuple(str(n) for n in range(21, 29)),  # сторінка 1: столики 21-28
    tuple(str(n) for n in range(31, 43)),  # сторінка 2: столики 31-42
    ("Настя", "Віктор", "Проработка"),     # сторінка 3: іменні позиції
)

# Кількість кнопок у рядку для кожної сторінки (індекс = номер сторінки).
TABLE_PAGE_COLUMNS: Final[tuple[int, ...]] = (4, 4, 4, 1)

TASTES: Final[dict[str, str]] = {
    "sour": "Кислий",
    "sweet_sour": "Кисло-солодкий",
    "sweet": "Солодкий",
    "berry": "Ягідний",
    "dessert": "Десертний",
    "fruit": "Фруктовий",
}

CATEGORIES: Final[dict[str, str]] = {
    "classic": "Класик",
    "premium": "Преміум",
}

STRENGTH_LEVELS: Final[dict[str, str]] = {
    "light": "Легкий",
    "medium": "Середній",
    "strong": "Важкий",
}

COOLING_TYPES: Final[dict[str, str]] = {
    "regular": "Звичайна трубка",
    "cold": "Холодна трубка",
}

# Порядок кроків замовлення та відповідні ключі даних у FSM-стані.
STEP_DATA_KEYS_IN_ORDER: Final[tuple[str, ...]] = (
    "table",
    "taste",
    "category",
    "strength",
    "cooling",
)

STEP_TARGET_TO_INDEX: Final[dict[str, int]] = {
    "table": 0,
    "taste": 1,
    "category": 2,
    "strength": 3,
    "cooling": 4,
    "confirm": len(STEP_DATA_KEYS_IN_ORDER),
}

FIELD_LABELS: Final[dict[str, str]] = {
    "table": "🪑 Столик",
    "taste": "👅 Смак",
    "category": "💨 Кальян",
    "strength": "🔥 Тяжкість",
    "cooling": "❄️ Трубка",
}


# ---------------------------------------------------------------------------
# Callback data фабрики (типобезпечні callback_data)
# ---------------------------------------------------------------------------


class TablePageCallback(CallbackData, prefix="tablepage"):
    page: int


class TableCallback(CallbackData, prefix="table"):
    identifier: str


class TasteCallback(CallbackData, prefix="taste"):
    code: str


class CategoryCallback(CallbackData, prefix="category"):
    code: str


class StrengthCallback(CallbackData, prefix="strength"):
    code: str


class CoolingCallback(CallbackData, prefix="cooling"):
    code: str


class ConfirmCallback(CallbackData, prefix="confirm"):
    action: str


class NoteCallback(CallbackData, prefix="note"):
    action: str


class BackCallback(CallbackData, prefix="back"):
    target: str


# ---------------------------------------------------------------------------
# Модель замовлення та допоміжні функції відображення
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class OrderData:
    table: str
    taste: str
    category: str
    strength: str
    cooling: str
    note: str | None = None

    def to_summary_text(self) -> str:
        lines: list[str] = format_progress_lines(
            {
                "table": self.table,
                "taste": self.taste,
                "category": self.category,
                "strength": self.strength,
                "cooling": self.cooling,
            }
        )
        text: str = "<b>Нове замовлення</b>\n\n" + "\n".join(lines)
        if self.note:
            text += f"\n\n📝 <b>Нотатка:</b> {self.note}"
        return text


class IncompleteOrderError(Exception):
    """Виникає, якщо у стані бракує обов'язкових полів замовлення."""


def build_order_from_state_data(data: dict[str, object]) -> OrderData:
    try:
        raw_note: object | None = data.get("note")
        return OrderData(
            table=str(data["table"]),
            taste=str(data["taste"]),
            category=str(data["category"]),
            strength=str(data["strength"]),
            cooling=str(data["cooling"]),
            note=str(raw_note) if raw_note else None,
        )
    except (KeyError, ValueError, TypeError) as error:
        raise IncompleteOrderError(str(error)) from error


def format_progress_lines(data: dict[str, object]) -> list[str]:
    lines: list[str] = []
    for key in STEP_DATA_KEYS_IN_ORDER:
        if key in data:
            lines.append(f"{FIELD_LABELS[key]}: {data[key]}")
    return lines


def render_table_prompt() -> str:
    return "Оберіть столик:"


def render_taste_prompt(data: dict[str, object]) -> str:
    lines: list[str] = format_progress_lines(data)
    return "\n".join(lines) + "\n\nОберіть смак:"


def render_category_prompt(data: dict[str, object]) -> str:
    lines: list[str] = format_progress_lines(data)
    return "\n".join(lines) + "\n\nОберіть кальян:"


def render_strength_prompt(data: dict[str, object]) -> str:
    lines: list[str] = format_progress_lines(data)
    return "\n".join(lines) + "\n\nОберіть тяжкість:"


def render_cooling_prompt(data: dict[str, object]) -> str:
    lines: list[str] = format_progress_lines(data)
    return "\n".join(lines) + "\n\nОберіть тип трубки:"


def render_note_prompt(existing_note: str | None) -> str:
    if existing_note:
        return (
            f"Поточна нотатка:\n{existing_note}\n\n"
            "Надішліть новий текст одним повідомленням, щоб замінити її:"
        )
    return "Надішліть текст нотатки одним повідомленням:"


async def clear_data_from_step(state: FSMContext, target: str) -> dict[str, object]:
    """Повертає стан назад до кроку `target`, очищаючи всі наступні поля."""
    data: dict[str, object] = await state.get_data()
    target_index: int = STEP_TARGET_TO_INDEX[target]
    for key in STEP_DATA_KEYS_IN_ORDER[target_index:]:
        data.pop(key, None)
    await state.set_data(data)
    return data


# ---------------------------------------------------------------------------
# Побудова клавіатур
# ---------------------------------------------------------------------------


def build_back_button(target: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="⬅️ Назад",
        callback_data=BackCallback(target=target).pack(),
    )


def build_table_keyboard(page: int) -> InlineKeyboardMarkup:
    identifiers: tuple[str, ...] = TABLE_PAGES[page]
    columns: int = TABLE_PAGE_COLUMNS[page]

    identifier_buttons: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text=identifier,
            callback_data=TableCallback(identifier=identifier).pack(),
        )
        for identifier in identifiers
    ]
    rows: list[list[InlineKeyboardButton]] = [
        identifier_buttons[i : i + columns]
        for i in range(0, len(identifier_buttons), columns)
    ]

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="◀️",
                callback_data=TablePageCallback(page=page - 1).pack(),
            )
        )
    if page < len(TABLE_PAGES) - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="▶️",
                callback_data=TablePageCallback(page=page + 1).pack(),
            )
        )
    if nav_row:
        rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_taste_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=label,
                callback_data=TasteCallback(code=code).pack(),
            )
        ]
        for code, label in TASTES.items()
    ]
    rows.append([build_back_button("table")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_category_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=label,
                callback_data=CategoryCallback(code=code).pack(),
            )
        ]
        for code, label in CATEGORIES.items()
    ]
    rows.append([build_back_button("taste")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_strength_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=label,
                callback_data=StrengthCallback(code=code).pack(),
            )
        ]
        for code, label in STRENGTH_LEVELS.items()
    ]
    rows.append([build_back_button("category")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_cooling_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=label,
                callback_data=CoolingCallback(code=code).pack(),
            )
        ]
        for code, label in COOLING_TYPES.items()
    ]
    rows.append([build_back_button("strength")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_confirm_keyboard(has_note: bool) -> InlineKeyboardMarkup:
    note_button_text: str = "✏️ Змінити нотатку" if has_note else "📝 Додати нотатку"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Зберегти замовлення",
                    callback_data=ConfirmCallback(action="save").pack(),
                )
            ],
            [
                InlineKeyboardButton(
                    text=note_button_text,
                    callback_data=NoteCallback(action="add").pack(),
                )
            ],
            [build_back_button("cooling")],
        ]
    )


def build_note_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[build_back_button("confirm")]])


# ---------------------------------------------------------------------------
# Роутер та хендлери
# ---------------------------------------------------------------------------

router: Router = Router(name=__name__)


async def start_new_order(message: Message, state: FSMContext) -> None:
    """Скидає стан і надсилає нове повідомлення з вибором столика."""
    await state.clear()
    await state.update_data(table_page=0)
    await state.set_state(OrderStates.choosing_table)
    await message.answer(
        render_table_prompt(),
        reply_markup=build_table_keyboard(0),
    )


@router.message(CommandStart())
async def handle_start(message: Message, state: FSMContext) -> None:
    await start_new_order(message, state)


@router.callback_query(OrderStates.choosing_table, TablePageCallback.filter())
async def handle_table_page_change(
    callback: CallbackQuery,
    callback_data: TablePageCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    page: int = callback_data.page
    if page < 0 or page >= len(TABLE_PAGES):
        await callback.answer()
        return

    await state.update_data(table_page=page)

    try:
        await callback.message.edit_text(
            render_table_prompt(),
            reply_markup=build_table_keyboard(page),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (перемикання сторінки): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.choosing_table, TableCallback.filter())
async def handle_table_chosen(
    callback: CallbackQuery,
    callback_data: TableCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    await state.update_data(table=callback_data.identifier)
    await state.set_state(OrderStates.choosing_taste)
    data: dict[str, object] = await state.get_data()

    try:
        await callback.message.edit_text(
            render_taste_prompt(data),
            reply_markup=build_taste_keyboard(),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (вибір столика): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.choosing_taste, TasteCallback.filter())
async def handle_taste_chosen(
    callback: CallbackQuery,
    callback_data: TasteCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    taste_label: str | None = TASTES.get(callback_data.code)
    if taste_label is None:
        await callback.answer("Невідомий смак, спробуйте ще раз.", show_alert=True)
        return

    await state.update_data(taste=taste_label)
    await state.set_state(OrderStates.choosing_category)
    data: dict[str, object] = await state.get_data()

    try:
        await callback.message.edit_text(
            render_category_prompt(data),
            reply_markup=build_category_keyboard(),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (вибір смаку): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.choosing_category, CategoryCallback.filter())
async def handle_category_chosen(
    callback: CallbackQuery,
    callback_data: CategoryCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    category_label: str | None = CATEGORIES.get(callback_data.code)
    if category_label is None:
        await callback.answer("Невідома категорія, спробуйте ще раз.", show_alert=True)
        return

    await state.update_data(category=category_label)
    await state.set_state(OrderStates.choosing_strength)
    data: dict[str, object] = await state.get_data()

    try:
        await callback.message.edit_text(
            render_strength_prompt(data),
            reply_markup=build_strength_keyboard(),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (вибір кальяну): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.choosing_strength, StrengthCallback.filter())
async def handle_strength_chosen(
    callback: CallbackQuery,
    callback_data: StrengthCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    strength_label: str | None = STRENGTH_LEVELS.get(callback_data.code)
    if strength_label is None:
        await callback.answer("Невідома тяжкість, спробуйте ще раз.", show_alert=True)
        return

    await state.update_data(strength=strength_label)
    await state.set_state(OrderStates.choosing_cooling)
    data: dict[str, object] = await state.get_data()

    try:
        await callback.message.edit_text(
            render_cooling_prompt(data),
            reply_markup=build_cooling_keyboard(),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (вибір тяжкості): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.choosing_cooling, CoolingCallback.filter())
async def handle_cooling_chosen(
    callback: CallbackQuery,
    callback_data: CoolingCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    cooling_label: str | None = COOLING_TYPES.get(callback_data.code)
    if cooling_label is None:
        await callback.answer("Невідомий тип трубки, спробуйте ще раз.", show_alert=True)
        return

    await state.update_data(cooling=cooling_label)
    data: dict[str, object] = await state.get_data()

    try:
        order: OrderData = build_order_from_state_data(data)
    except IncompleteOrderError as error:
        logger.error("Неповні дані замовлення: %s", error)
        await callback.answer(
            "Сталася помилка, почніть спочатку через /start.", show_alert=True
        )
        await state.clear()
        return

    await state.set_state(OrderStates.confirming)

    try:
        await callback.message.edit_text(
            order.to_summary_text(),
            reply_markup=build_confirm_keyboard(has_note=bool(order.note)),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (вибір трубки): %s", error)

    await callback.answer()


@router.callback_query(OrderStates.confirming, NoteCallback.filter(F.action == "add"))
async def handle_note_request(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    data: dict[str, object] = await state.get_data()
    existing_note: object | None = data.get("note")

    await state.update_data(note_prompt_message_id=callback.message.message_id)
    await state.set_state(OrderStates.entering_note)

    try:
        await callback.message.edit_text(
            render_note_prompt(str(existing_note) if existing_note else None),
            reply_markup=build_note_cancel_keyboard(),
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (запит нотатки): %s", error)

    await callback.answer()


@router.message(OrderStates.entering_note, F.text)
async def handle_note_entered(message: Message, state: FSMContext) -> None:
    note_text: str = html_escape(message.text.strip())[:NOTE_MAX_LENGTH]
    await state.update_data(note=note_text)
    data: dict[str, object] = await state.get_data()

    try:
        order: OrderData = build_order_from_state_data(data)
    except IncompleteOrderError as error:
        logger.error("Неповні дані замовлення при додаванні нотатки: %s", error)
        await message.answer("Сталася помилка, почніть спочатку через /start.")
        await state.clear()
        return

    await state.set_state(OrderStates.confirming)

    summary_text: str = order.to_summary_text()
    keyboard: InlineKeyboardMarkup = build_confirm_keyboard(has_note=True)
    prompt_message_id: object | None = data.get("note_prompt_message_id")

    if prompt_message_id is not None:
        try:
            await message.bot.edit_message_text(
                text=summary_text,
                chat_id=message.chat.id,
                message_id=int(prompt_message_id),  # type: ignore[arg-type]
                reply_markup=keyboard,
            )
            return
        except TelegramBadRequest as error:
            logger.warning("Не вдалося оновити повідомлення (нотатка): %s", error)

    await message.answer(summary_text, reply_markup=keyboard)


@router.message(OrderStates.entering_note)
async def handle_note_invalid_content(message: Message) -> None:
    await message.answer("Будь ласка, надішліть нотатку звичайним текстом.")


@router.callback_query(BackCallback.filter())
async def handle_back(
    callback: CallbackQuery,
    callback_data: BackCallback,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    target: str = callback_data.target
    if target not in STEP_TARGET_TO_INDEX:
        await callback.answer()
        return

    data: dict[str, object] = await clear_data_from_step(state, target)

    text: str
    keyboard: InlineKeyboardMarkup

    if target == "table":
        page: int = int(data.get("table_page", 0))  # type: ignore[arg-type]
        await state.set_state(OrderStates.choosing_table)
        text = render_table_prompt()
        keyboard = build_table_keyboard(page)
    elif target == "taste":
        await state.set_state(OrderStates.choosing_taste)
        text = render_taste_prompt(data)
        keyboard = build_taste_keyboard()
    elif target == "category":
        await state.set_state(OrderStates.choosing_category)
        text = render_category_prompt(data)
        keyboard = build_category_keyboard()
    elif target == "strength":
        await state.set_state(OrderStates.choosing_strength)
        text = render_strength_prompt(data)
        keyboard = build_strength_keyboard()
    elif target == "cooling":
        await state.set_state(OrderStates.choosing_cooling)
        text = render_cooling_prompt(data)
        keyboard = build_cooling_keyboard()
    elif target == "confirm":
        try:
            order: OrderData = build_order_from_state_data(data)
        except IncompleteOrderError as error:
            logger.error("Неповні дані замовлення при поверненні до підтвердження: %s", error)
            await callback.answer(
                "Сталася помилка, почніть спочатку через /start.", show_alert=True
            )
            await state.clear()
            return
        await state.set_state(OrderStates.confirming)
        text = order.to_summary_text()
        keyboard = build_confirm_keyboard(has_note=bool(order.note))
    else:
        await callback.answer()
        return

    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (кнопка Назад): %s", error)

    await callback.answer()


@router.callback_query(
    OrderStates.confirming, ConfirmCallback.filter(F.action == "save")
)
async def handle_order_saved(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    if callback.message is None:
        await callback.answer()
        return

    data: dict[str, object] = await state.get_data()

    try:
        order: OrderData = build_order_from_state_data(data)
    except IncompleteOrderError as error:
        logger.error("Неповні дані замовлення при збереженні: %s", error)
        await callback.answer(
            "Сталася помилка, почніть спочатку через /start.", show_alert=True
        )
        await state.clear()
        return

    try:
        await callback.message.edit_text(
            f"{order.to_summary_text()}\n\n✅ <b>Замовлення збережено</b>",
            reply_markup=None,
        )
    except TelegramBadRequest as error:
        logger.warning("Не вдалося оновити повідомлення (збереження): %s", error)

    await callback.answer("Замовлення збережено!")
    await start_new_order(callback.message, state)


# ---------------------------------------------------------------------------
# Точка входу
# ---------------------------------------------------------------------------


async def main() -> None:
    bot: Bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher: Dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Бот запущено. Очікування оновлень...")
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот зупинено вручну.")