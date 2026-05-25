"""Клавиатуры для панели мастера."""

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


def master_main_keyboard() -> ReplyKeyboardMarkup:
    """Главное меню мастера."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Расписание сегодня")],
            [KeyboardButton(text="Расписание на неделю")],
            [KeyboardButton(text="Заблокировать дату")],
            [KeyboardButton(text="Управление услугами")],
            [KeyboardButton(text="Настроить рабочие часы")],
            [KeyboardButton(text="Портфолио")],
            [KeyboardButton(text="➕ Добавить портфолио")],
            [KeyboardButton(text="Статистика")],
            [KeyboardButton(text="Заметки о клиенте")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Панель мастера",
    )
