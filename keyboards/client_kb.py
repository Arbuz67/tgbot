"""Клавиатуры для клиента."""

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


def client_main_keyboard() -> ReplyKeyboardMarkup:
    """Основная клавиатура клиента."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Записаться")],
            [KeyboardButton(text="Мои записи")],
            [KeyboardButton(text="Портфолио")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выберите действие",
    )
