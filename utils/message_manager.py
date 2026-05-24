"""Утилиты безопасного редактирования/удаления сообщений."""

from __future__ import annotations

from aiogram.types import CallbackQuery, Message


async def edit_or_answer(message: Message, text, reply_markup=None, parse_mode: str = "HTML"):
    """
    Пытается отредактировать текущее сообщение.
    Если не получается (сообщение слишком старое или уже удалено) — отправляет новое.
    Старое сообщение в этом случае удаляет.
    """
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception:
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)


async def edit_or_answer_callback(
    callback: CallbackQuery,
    text,
    reply_markup=None,
    parse_mode: str = "HTML",
):
    """
    Для callback_query: редактирует сообщение к которому привязана кнопка.
    Всегда отвечает на callback чтобы убрать часики на кнопке.
    """
    try:
        await callback.answer()
    except Exception:
        pass
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception:
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)


async def safe_delete(message: Message):
    """Удаляет сообщение, игнорирует ошибку если уже удалено."""
    try:
        await message.delete()
    except Exception:
        pass
