"""Админ-панель: мастера, перенос записей и служебные разделы."""

from __future__ import annotations

import csv
import io
import sqlite3
import asyncio
from datetime import datetime, timedelta
from io import BytesIO

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
try:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
except ModuleNotFoundError:  # pragma: no cover
    openpyxl = None
    Alignment = Border = Font = PatternFill = Side = None

from config import load_config
from database import (
    create_master,
    find_clients_by_name_or_username,
    get_admin_overall_stats,
    get_bookings_export_rows,
    get_all_clients_for_export,
    get_client_admin_card,
    get_master,
    get_master_rankings,
    get_masters,
    get_masters_admin_overview,
    get_clients_admin_page,
    get_mailing_recipients,
    get_setting,
    transfer_bookings_to_master_by_date,
    set_setting,
    update_client,
    update_master,
)
from utils.message_manager import edit_or_answer_callback, safe_delete

router = Router(name="admin")

# Фильтруем доступ на уровне роутера:
# не-админы вообще не попадают в хендлеры (молчаливый игнор).
_ADMIN_IDS = set(load_config().admin_ids)
router.message.filter(F.from_user.id.in_(_ADMIN_IDS))
router.callback_query.filter(F.from_user.id.in_(_ADMIN_IDS))


class AdminStates(StatesGroup):
    """FSM-состояния для диалогов админ-панели."""

    add_master_tg_id = State()
    add_master_name = State()
    add_master_speciality = State()
    edit_master_name = State()
    edit_master_speciality = State()
    edit_master_bio = State()
    transfer_choose_source = State()
    transfer_choose_target = State()
    transfer_enter_date = State()
    mailing_text_input = State()
    welcome_text_input = State()
    tech_reason_input = State()
    add_admin_tg_id = State()
    remove_admin_tg_id = State()


async def _send_fsm_prompt(message: Message, state: FSMContext, text: str, reply_markup=None) -> None:
    """Удаляет ввод пользователя и прошлое меню FSM, отправляет следующий шаг."""
    data = await state.get_data()
    last_id = data.get("last_bot_message_id")
    if last_id:
        try:
            await message.bot.delete_message(message.chat.id, int(last_id))
        except Exception:
            pass
    await safe_delete(message)
    sent = await message.answer(text, reply_markup=reply_markup)
    await state.update_data(last_bot_message_id=sent.message_id)


def _admin_main_kb() -> InlineKeyboardMarkup:
    """Главное меню разделов админ-панели."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👥 Мастера", callback_data="admin:section:masters"),
                InlineKeyboardButton(text="📊 Аналитика", callback_data="admin:section:analytics"),
            ],
            [
                InlineKeyboardButton(text="👤 Клиенты", callback_data="admin:section:clients"),
                InlineKeyboardButton(text="✉️ Рассылка", callback_data="admin:section:mailing"),
            ],
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="admin:section:settings")],
        ]
    )


def _masters_actions_kb() -> InlineKeyboardMarkup:
    """Кнопки действий в разделе мастеров."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить мастера", callback_data="admin:masters:add")],
            [InlineKeyboardButton(text="🏆 Рейтинг мастеров", callback_data="admin:masters:ratings")],
            [InlineKeyboardButton(text="🔁 Перенести записи", callback_data="admin:masters:transfer")],
            [InlineKeyboardButton(text="🔄 Обновить список", callback_data="admin:section:masters")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="admin:menu")],
        ]
    )


def _master_row_kb(master_id: int, is_active: int) -> InlineKeyboardMarkup:
    """Кнопки действий для конкретного мастера."""
    toggle_text = "⛔ Отключить" if int(is_active) == 1 else "✅ Включить"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ Редактировать", callback_data=f"admin:masters:edit:{master_id}"),
                InlineKeyboardButton(text=toggle_text, callback_data=f"admin:masters:toggle:{master_id}"),
            ]
        ]
    )


def _transfer_masters_kb(masters: list, prefix: str, exclude_id: int | None = None) -> InlineKeyboardMarkup:
    """Кнопки выбора мастера для переноса записей."""
    rows = []
    for master in masters:
        if exclude_id is not None and int(master["id"]) == exclude_id:
            continue
        status = "✅" if int(master["is_active"]) == 1 else "⛔"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status} {master['name']}",
                    callback_data=f"{prefix}:{master['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="admin:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_master_status(is_active: int) -> str:
    """Статус мастера для вывода."""
    return "активен ✅" if int(is_active) == 1 else "отключён ⛔"


async def _send_masters_section(target: Message) -> None:
    """Выводит раздел мастеров: список + кнопки управления."""
    now = datetime.now()
    rows = await get_masters_admin_overview(month=now.month, year=now.year)

    if not rows:
        await target.answer("Пока нет мастеров в системе.", reply_markup=_masters_actions_kb())
        return

    await target.answer("👥 Раздел мастеров\nНиже список мастеров с метриками за текущий месяц:")
    for row in rows:
        rating = "—" if row["avg_rating"] is None else f"{float(row['avg_rating']):.2f}"
        text = (
            f"#{row['id']} {row['name']}\n"
            f"Специализация: {row['speciality'] or '—'}\n"
            f"Записей за месяц: {row['bookings_count_month']}\n"
            f"Рейтинг: {rating}\n"
            f"Статус: {_format_master_status(row['is_active'])}"
        )
        await target.answer(text, reply_markup=_master_row_kb(master_id=int(row["id"]), is_active=int(row["is_active"])))

    await target.answer("Действия раздела:", reply_markup=_masters_actions_kb())


async def _send_analytics(target: Message, period: str) -> None:
    """Отправляет сводную аналитику за выбранный период."""
    label, start, end = _period_bounds(period)
    stats = await get_admin_overall_stats(
        start_datetime=start.isoformat(sep=" "),
        end_datetime=end.isoformat(sep=" "),
    )
    top_services = stats["top_services"]
    if top_services:
        top_text = "\n".join(
            [f"{idx}. {item['service_name']} — {item['bookings_count']}" for idx, item in enumerate(top_services, start=1)]
        )
    else:
        top_text = "Нет данных"

    text = (
        f"📊 Общая статистика ({label})\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• Всего записей: {stats['total_bookings']}\n"
        f"• Выполнено: {stats['completed_bookings']}\n"
        f"• Отменено: {stats['cancelled_bookings']}\n"
        f"• Выручка: {_format_two(stats['revenue'])} ₽\n"
        f"• Новых клиентов: {stats['new_clients']}\n"
        f"• Средняя оценка: {_format_two(stats['avg_rating'])}\n"
        f"• Самый загруженный день: {_weekday_label_sqlite(stats['busiest_weekday_index'])}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Топ-3 услуги:\n{top_text}"
    )
    await target.answer(text, reply_markup=_analytics_period_kb(period))


async def _send_clients_page(target: Message, page: int) -> None:
    """Отправляет страницу списка клиентов."""
    rows, total = await get_clients_admin_page(page=page, per_page=10)
    if not rows:
        await target.answer("Клиентов пока нет.", reply_markup=_admin_main_kb())
        return

    lines = ["👤 Клиенты:"]
    for row in rows:
        status = "⛔" if int(row["is_banned"] or 0) == 1 else "✅"
        visits = int(row["visits_count"] or 0)
        last_visit = _format_dt(row["last_visit"])
        lines.append(f"{status} #{row['id']} {row['name']} — визитов: {visits}, последний: {last_visit}")
    lines.append("\nНажмите на клиента в кнопках ниже для карточки.")
    await target.answer("\n".join(lines), reply_markup=_clients_list_kb(rows=rows, page=page, total=total))


def _format_rank_list(items: list, value_key: str, suffix: str = "") -> str:
    """Форматирует топ-лист по метрике."""
    if not items:
        return "Нет данных"
    lines = []
    for idx, item in enumerate(items, start=1):
        value = item[value_key]
        if value is None:
            value = 0
        if isinstance(value, float):
            value_text = f"{value:.2f}"
        else:
            value_text = str(int(value))
        lines.append(f"{idx}. {item['master_name']} — {value_text}{suffix}")
    return "\n".join(lines)


def _analytics_period_kb(period: str) -> InlineKeyboardMarkup:
    """Кнопки переключения периода аналитики и экспорта."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сегодня", callback_data="admin:analytics:today"),
                InlineKeyboardButton(text="Эта неделя", callback_data="admin:analytics:week"),
                InlineKeyboardButton(text="Этот месяц", callback_data="admin:analytics:month"),
            ],
            [InlineKeyboardButton(text="Выгрузить в файл", callback_data=f"admin:analytics:export:{period}")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="admin:menu")],
        ]
    )


def _period_bounds(period: str) -> tuple[str, datetime, datetime]:
    """Возвращает подпись периода и границы [start, end)."""
    now = datetime.now()
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return "сегодня", start, end
    if period == "week":
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=7)
        return "эта неделя", start, end
    # month by default
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return "этот месяц", start, end


def _weekday_label_sqlite(index: int | None) -> str:
    """Преобразует индекс дня недели SQLite (%w) в русское название."""
    mapping = {
        0: "Воскресенье",
        1: "Понедельник",
        2: "Вторник",
        3: "Среда",
        4: "Четверг",
        5: "Пятница",
        6: "Суббота",
    }
    return mapping.get(index, "—")


def _format_two(value: float | None) -> str:
    """Округляет число до 2 знаков."""
    if value is None:
        return "0.00"
    return f"{float(value):.2f}"


def _format_dt(date_value: str | None) -> str:
    """Форматирует дату в ДД.ММ.ГГГГ."""
    if not date_value:
        return "—"
    try:
        return datetime.fromisoformat(date_value).strftime("%d.%m.%Y")
    except ValueError:
        return "—"


def _clients_list_kb(rows: list, page: int, total: int, per_page: int = 10) -> InlineKeyboardMarkup:
    """Кнопки пагинации списка клиентов."""
    max_page = max((total + per_page - 1) // per_page, 1)
    prev_page = max(page - 1, 1)
    next_page = min(page + 1, max_page)
    client_rows = [
        [
            InlineKeyboardButton(
                text=f"👤 {row['name']} (#{row['id']})",
                callback_data=f"admin:client:card:{row['id']}",
            )
        ]
        for row in rows
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            *client_rows,
            [
                InlineKeyboardButton(text="◀️", callback_data=f"admin:clients:page:{prev_page}"),
                InlineKeyboardButton(text=f"{page}/{max_page}", callback_data="admin:noop"),
                InlineKeyboardButton(text="▶️", callback_data=f"admin:clients:page:{next_page}"),
            ],
            [InlineKeyboardButton(text="📊 Выгрузить клиентов (Excel)", callback_data="admin:clients:export_excel")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="admin:menu")],
        ]
    )


def _client_card_kb(client_id: int, is_banned: int) -> InlineKeyboardMarkup:
    """Кнопки блокировки/разблокировки клиента."""
    action_text = "Разблокировать" if int(is_banned) == 1 else "Заблокировать"
    action_value = 0 if int(is_banned) == 1 else 1
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=action_text, callback_data=f"admin:client:ban:{client_id}:{action_value}")],
            [InlineKeyboardButton(text="⬅️ К списку", callback_data="admin:section:clients")],
        ]
    )


def _search_results_kb(rows: list) -> InlineKeyboardMarkup:
    """Кнопки результатов поиска клиентов."""
    inline_keyboard = [
        [InlineKeyboardButton(text=f"{row['name']} (@{row['username'] or '—'})", callback_data=f"admin:client:card:{row['id']}")]
        for row in rows
    ]
    inline_keyboard.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="admin:menu")])
    return InlineKeyboardMarkup(inline_keyboard=inline_keyboard)


def _mailing_segments_kb(masters: list) -> InlineKeyboardMarkup:
    """Кнопки выбора сегмента рассылки."""
    inline_keyboard = [
        [InlineKeyboardButton(text="Все клиенты", callback_data="admin:mailing:segment:all")],
        [InlineKeyboardButton(text="Не приходили 30+ дней", callback_data="admin:mailing:segment:inactive_30")],
        [InlineKeyboardButton(text="Были только 1 раз", callback_data="admin:mailing:segment:once")],
        [InlineKeyboardButton(text="Конкретный мастер", callback_data="admin:mailing:segment:master_pick")],
    ]
    for master in masters:
        inline_keyboard.append(
            [InlineKeyboardButton(text=f"↳ {master['name']}", callback_data=f"admin:mailing:segment:master:{master['id']}")]
        )
    inline_keyboard.append([InlineKeyboardButton(text="Отмена", callback_data="admin:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=inline_keyboard)


def _mailing_after_segment_kb() -> InlineKeyboardMarkup:
    """Кнопки после выбора сегмента."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Написать текст", callback_data="admin:mailing:write")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin:cancel")],
        ]
    )


def _mailing_preview_kb() -> InlineKeyboardMarkup:
    """Кнопки превью рассылки."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отправить", callback_data="admin:mailing:send")],
            [InlineKeyboardButton(text="Изменить", callback_data="admin:mailing:write")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin:cancel")],
        ]
    )


def _settings_main_kb() -> InlineKeyboardMarkup:
    """Кнопки раздела настроек."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Приветствие", callback_data="admin:settings:welcome")],
            [InlineKeyboardButton(text="Техработы", callback_data="admin:settings:tech")],
            [InlineKeyboardButton(text="Уведомления", callback_data="admin:settings:notify")],
            [InlineKeyboardButton(text="Администраторы", callback_data="admin:settings:admins")],
            [InlineKeyboardButton(text="Backup", callback_data="admin:settings:backup")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="admin:menu")],
        ]
    )


def _notify_bool(value: bool) -> str:
    """Текстовый чекбокс."""
    return "✅" if value else "☐"


def _notifications_kb(new_booking: bool, cancel_booking: bool, new_review: bool) -> InlineKeyboardMarkup:
    """Кнопки переключения уведомлений."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{_notify_bool(new_booking)} Уведомлять о новой записи", callback_data="admin:notify:new_booking")],
            [InlineKeyboardButton(text=f"{_notify_bool(cancel_booking)} Уведомлять об отмене", callback_data="admin:notify:cancel_booking")],
            [InlineKeyboardButton(text=f"{_notify_bool(new_review)} Уведомлять о новом отзыве", callback_data="admin:notify:new_review")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:section:settings")],
        ]
    )


def _admins_kb() -> InlineKeyboardMarkup:
    """Кнопки управления админами."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Добавить", callback_data="admin:admins:add")],
            [InlineKeyboardButton(text="Удалить", callback_data="admin:admins:remove")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:section:settings")],
        ]
    )


def _parse_admin_ids_csv(raw: str | None) -> set[int]:
    """Парсит csv-строку ID админов в set[int]."""
    result: set[int] = set()
    if not raw:
        return result
    for item in raw.split(","):
        item = item.strip()
        if item.isdigit():
            result.add(int(item))
    return result


async def _get_effective_admin_ids() -> set[int]:
    """Возвращает актуальный список админов (config + settings)."""
    extra = _parse_admin_ids_csv(await get_setting("admin_ids"))
    return set(load_config().admin_ids) | extra | _ADMIN_IDS


async def _save_admin_ids(ids: set[int]) -> None:
    """Сохраняет список админов в settings и обновляет фильтр в памяти."""
    sorted_ids = sorted(ids)
    await set_setting("admin_ids", ",".join(str(i) for i in sorted_ids))
    _ADMIN_IDS.clear()
    _ADMIN_IDS.update(sorted_ids)


@router.message(CommandStart(magic=F.args == "admin"))
@router.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext) -> None:
    """Открывает главное меню админ-панели."""
    await state.clear()
    await message.answer("⚙️ Админ-панель\nВыберите раздел:", reply_markup=_admin_main_kb())


@router.callback_query(F.data == "admin:menu")
async def admin_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Возврат в главное меню админа."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await edit_or_answer_callback(callback, "⚙️ Админ-панель\nВыберите раздел:", reply_markup=_admin_main_kb())


@router.callback_query(F.data.startswith("admin:section:"))
async def admin_sections(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает нужный раздел из главного меню."""
    if callback.message is None:
        await callback.answer()
        return

    section = callback.data.split(":")[2]
    await state.clear()
    if section == "masters":
        await _send_masters_section(callback.message)
        return
    if section == "analytics":
        await _send_analytics(callback.message, period="today")
        return
    if section == "clients":
        await _send_clients_page(callback.message, page=1)
        return
    if section == "mailing":
        masters = await get_masters(active_only=False)
        await edit_or_answer_callback(
            callback,
            "✉️ Выберите сегмент для рассылки:",
            reply_markup=_mailing_segments_kb(masters),
        )
        return
    if section == "settings":
        await edit_or_answer_callback(callback, "⚙️ Настройки:", reply_markup=_settings_main_kb())
        return

    placeholders = {
    }
    await edit_or_answer_callback(
        callback,
        placeholders.get(section, "Раздел не найден."),
        reply_markup=_admin_main_kb(),
    )


@router.callback_query(F.data == "admin:masters:add")
async def admin_add_master_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт диалога добавления мастера."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await state.set_state(AdminStates.add_master_tg_id)
    await edit_or_answer_callback(callback, "Введите Telegram ID нового мастера (только число):")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.add_master_tg_id)
async def admin_add_master_tg(message: Message, state: FSMContext) -> None:
    """Шаг 1: Telegram ID мастера."""
    value = (message.text or "").strip()
    if not value.isdigit():
        await message.answer("Telegram ID должен быть числом. Попробуйте снова:")
        return
    await state.update_data(new_master_tg_id=int(value))
    await state.set_state(AdminStates.add_master_name)
    await message.answer("Введите имя мастера:")


@router.message(AdminStates.add_master_name)
async def admin_add_master_name(message: Message, state: FSMContext) -> None:
    """Шаг 2: имя мастера."""
    value = (message.text or "").strip()
    if not value:
        await message.answer("Имя не может быть пустым. Введите имя:")
        return
    await state.update_data(new_master_name=value)
    await state.set_state(AdminStates.add_master_speciality)
    await message.answer("Введите специализацию мастера:")


@router.message(AdminStates.add_master_speciality)
async def admin_add_master_speciality(message: Message, state: FSMContext) -> None:
    """Шаг 3: специализация и сохранение мастера."""
    speciality = (message.text or "").strip()
    if not speciality:
        await message.answer("Специализация не может быть пустой. Введите снова:")
        return

    data = await state.get_data()
    tg_id = int(data["new_master_tg_id"])
    name = data["new_master_name"]

    try:
        await create_master(
            telegram_id=tg_id,
            name=name,
            speciality=speciality,
            bio="",
            is_active=1,
        )
    except sqlite3.IntegrityError:
        await message.answer("Мастер с таким Telegram ID уже существует.")
        await state.clear()
        return

    await state.clear()
    await message.answer("✅ Мастер успешно добавлен.", reply_markup=_masters_actions_kb())


@router.callback_query(F.data.startswith("admin:masters:edit:"))
async def admin_edit_master_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт диалога редактирования мастера."""
    if callback.message is None:
        await callback.answer()
        return
    master_id = int(callback.data.split(":")[3])
    master = await get_master(master_id)
    if master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(edit_master_id=master_id)
    await state.set_state(AdminStates.edit_master_name)
    await edit_or_answer_callback(
        callback,
        f"Редактирование мастера #{master_id}.\n"
        f"Текущее имя: {master['name']}\n"
        "Введите новое имя или '-' чтобы оставить без изменений:"
    )
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.edit_master_name)
async def admin_edit_master_name(message: Message, state: FSMContext) -> None:
    """Шаг 1 редактирования: имя."""
    value = (message.text or "").strip()
    await state.update_data(edit_name=None if value == "-" else value)
    await state.set_state(AdminStates.edit_master_speciality)
    await message.answer("Введите новую специализацию или '-' чтобы оставить без изменений:")


@router.message(AdminStates.edit_master_speciality)
async def admin_edit_master_speciality(message: Message, state: FSMContext) -> None:
    """Шаг 2 редактирования: специализация."""
    value = (message.text or "").strip()
    await state.update_data(edit_speciality=None if value == "-" else value)
    await state.set_state(AdminStates.edit_master_bio)
    await message.answer("Введите новую биографию или '-' чтобы оставить без изменений:")


@router.message(AdminStates.edit_master_bio)
async def admin_edit_master_bio(message: Message, state: FSMContext) -> None:
    """Шаг 3 редактирования: биография и сохранение."""
    value = (message.text or "").strip()
    data = await state.get_data()
    await update_master(
        master_id=int(data["edit_master_id"]),
        name=data.get("edit_name"),
        speciality=data.get("edit_speciality"),
        bio=None if value == "-" else value,
    )
    await state.clear()
    await message.answer("✅ Данные мастера обновлены.", reply_markup=_masters_actions_kb())


@router.callback_query(F.data.startswith("admin:masters:toggle:"))
async def admin_toggle_master(callback: CallbackQuery) -> None:
    """Переключает активность мастера."""
    if callback.message is None:
        await callback.answer()
        return
    master_id = int(callback.data.split(":")[3])
    master = await get_master(master_id)
    if master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    new_status = 0 if int(master["is_active"]) == 1 else 1
    await update_master(master_id=master_id, is_active=new_status)
    await edit_or_answer_callback(
        callback,
        f"Статус мастера {master['name']}: {_format_master_status(new_status)}",
        reply_markup=_masters_actions_kb(),
    )


@router.callback_query(F.data == "admin:masters:ratings")
async def admin_master_ratings(callback: CallbackQuery) -> None:
    """Показывает рейтинги мастеров."""
    if callback.message is None:
        await callback.answer()
        return

    rankings = await get_master_rankings(limit=10)
    revenue_text = _format_rank_list(rankings["by_revenue"], value_key="revenue", suffix=" ₽")
    rating_text = _format_rank_list(rankings["by_rating"], value_key="avg_rating")
    clients_text = _format_rank_list(rankings["by_clients"], value_key="clients_count")

    text = (
        "🏆 Рейтинг мастеров\n"
        "━━━━━━━━━━━━━━\n"
        "💰 По выручке:\n"
        f"{revenue_text}\n"
        "━━━━━━━━━━━━━━\n"
        "⭐ По оценкам:\n"
        f"{rating_text}\n"
        "━━━━━━━━━━━━━━\n"
        "👥 По количеству клиентов:\n"
        f"{clients_text}"
    )
    await edit_or_answer_callback(callback, text, reply_markup=_masters_actions_kb())


@router.callback_query(F.data == "admin:masters:transfer")
async def admin_transfer_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт переноса записей между мастерами."""
    if callback.message is None:
        await callback.answer()
        return
    masters = await get_masters(active_only=False)
    if len(masters) < 2:
        await callback.answer("Нужно минимум 2 мастера", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminStates.transfer_choose_source)
    await edit_or_answer_callback(
        callback,
        "Выберите мастера-источника:",
        reply_markup=_transfer_masters_kb(masters, prefix="admin:transfer:source"),
    )


@router.callback_query(F.data.startswith("admin:transfer:source:"))
async def admin_transfer_choose_source(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор мастера-источника для переноса."""
    if callback.message is None:
        await callback.answer()
        return
    source_id = int(callback.data.split(":")[3])
    source_master = await get_master(source_id)
    if source_master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    masters = await get_masters(active_only=False)
    await state.update_data(
        transfer_source_id=source_id,
        transfer_source_name=source_master["name"],
    )
    await state.set_state(AdminStates.transfer_choose_target)
    await edit_or_answer_callback(
        callback,
        f"Источник: {source_master['name']}\nВыберите мастера-получателя:",
        reply_markup=_transfer_masters_kb(masters, prefix="admin:transfer:target", exclude_id=source_id),
    )


@router.callback_query(F.data.startswith("admin:transfer:target:"))
async def admin_transfer_choose_target(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор мастера-получателя и запрос даты."""
    if callback.message is None:
        await callback.answer()
        return
    target_id = int(callback.data.split(":")[3])
    target_master = await get_master(target_id)
    if target_master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    data = await state.get_data()
    source_id = int(data.get("transfer_source_id", 0))
    if source_id == target_id:
        await callback.answer("Выберите другого мастера", show_alert=True)
        return

    await state.update_data(
        transfer_target_id=target_id,
        transfer_target_name=target_master["name"],
    )
    await state.set_state(AdminStates.transfer_enter_date)
    await edit_or_answer_callback(
        callback,
        f"Перенос из {data.get('transfer_source_name')} к {target_master['name']}.\n"
        "Введите дату в формате YYYY-MM-DD:"
    )


@router.message(AdminStates.transfer_enter_date)
async def admin_transfer_apply(message: Message, state: FSMContext) -> None:
    """Переносит записи на выбранную дату и уведомляет клиентов."""
    raw_date = (message.text or "").strip()
    try:
        datetime.strptime(raw_date, "%Y-%m-%d")
    except ValueError:
        await message.answer("Неверный формат даты. Используйте YYYY-MM-DD.")
        return

    data = await state.get_data()
    source_id = int(data["transfer_source_id"])
    target_id = int(data["transfer_target_id"])
    target_name = data["transfer_target_name"]

    moved_rows = await transfer_bookings_to_master_by_date(
        source_master_id=source_id,
        target_master_id=target_id,
        date_value=raw_date,
    )

    notified = 0
    for row in moved_rows:
        client_tg_id = row["client_telegram_id"]
        if not client_tg_id:
            continue
        try:
            await message.bot.send_message(
                chat_id=client_tg_id,
                text=f"Ваша запись перенесена к мастеру {target_name}",
            )
            notified += 1
        except Exception:
            continue

    await state.clear()
    await message.answer(
        f"✅ Перенос завершён.\n"
        f"Дата: {raw_date}\n"
        f"Перенесено записей: {len(moved_rows)}\n"
        f"Уведомлено клиентов: {notified}",
        reply_markup=_masters_actions_kb(),
    )


@router.message(Command("стат"))
async def admin_stats_command(message: Message) -> None:
    """Команда общей статистики."""
    await _send_analytics(message, period="today")


@router.callback_query(F.data == "admin:noop")
async def admin_noop(callback: CallbackQuery) -> None:
    """Пустой callback для декоративных кнопок."""
    await callback.answer()


@router.callback_query(F.data.in_({"admin:analytics:today", "admin:analytics:week", "admin:analytics:month"}))
async def admin_analytics_switch(callback: CallbackQuery) -> None:
    """Переключение периода аналитики."""
    if callback.message is None:
        await callback.answer()
        return
    period = callback.data.split(":")[2]
    await callback.answer()
    await _send_analytics(callback.message, period=period)


@router.callback_query(F.data.startswith("admin:analytics:export:"))
async def admin_analytics_export(callback: CallbackQuery) -> None:
    """Выгружает CSV-файл со всеми записями за период."""
    if callback.message is None:
        await callback.answer()
        return
    period = callback.data.split(":")[3]
    label, start, end = _period_bounds(period)
    rows = await get_bookings_export_rows(
        start_datetime=start.isoformat(sep=" "),
        end_datetime=end.isoformat(sep=" "),
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "id",
            "дата",
            "статус",
            "клиент",
            "username",
            "телефон",
            "мастер",
            "услуга",
            "длительность_мин",
            "цена",
        ]
    )
    for row in rows:
        dt_value = datetime.fromisoformat(row["datetime"]).strftime("%d.%m.%Y")
        writer.writerow(
            [
                row["id"],
                dt_value,
                row["status"],
                row["client_name"],
                row["client_username"] or "",
                row["client_phone"] or "",
                row["master_name"],
                row["service_name"],
                row["service_duration"],
                f"{float(row['service_price']):.2f}",
            ]
        )

    file_bytes = buffer.getvalue().encode("utf-8-sig")
    filename = f"analytics_{period}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    await callback.answer()
    await callback.message.answer_document(
        document=BufferedInputFile(file=file_bytes, filename=filename),
        caption=f"Выгрузка за период: {label}",
    )


@router.callback_query(F.data.startswith("admin:clients:page:"))
async def admin_clients_page(callback: CallbackQuery) -> None:
    """Пагинация списка клиентов."""
    if callback.message is None:
        await callback.answer()
        return
    page = int(callback.data.split(":")[3])
    await callback.answer()
    await _send_clients_page(callback.message, page=page)


async def _build_clients_excel_file() -> tuple[bytes, str, int]:
    """Формирует Excel-файл с базой клиентов."""
    if openpyxl is None:
        raise RuntimeError("openpyxl не установлен")
    clients = await get_all_clients_for_export()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Клиенты"

    headers = [
        "№",
        "ФИО",
        "Телефон",
        "Telegram",
        "Визитов",
        "Потрачено (₽)",
        "Последний визит",
        "Средняя оценка",
        "Дата регистрации",
        "Заблокирован",
    ]

    header_fill = PatternFill("solid", fgColor="1a1a2e")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_alignment = Alignment(horizontal="center", vertical="center")

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment

    ws.row_dimensions[1].height = 30

    for row_idx, client in enumerate(clients, 2):
        fill_color = "F8F9FA" if row_idx % 2 == 0 else "FFFFFF"
        row_fill = PatternFill("solid", fgColor=fill_color)
        last_visit = datetime.fromisoformat(client["last_visit"]) if client["last_visit"] else None
        created_at = datetime.fromisoformat(client["created_at"]) if client["created_at"] else None
        values = [
            row_idx - 1,
            client["full_name"],
            client["phone"] or "—",
            f"@{client['username']}" if client["username"] else "—",
            client["visit_count"] or 0,
            float(client["total_spent"] or 0),
            last_visit.strftime("%d.%m.%Y") if last_visit else "—",
            round(float(client["avg_rating"]), 1) if client["avg_rating"] is not None else "—",
            created_at.strftime("%d.%m.%Y") if created_at else "—",
            "Да" if int(client["is_banned"] or 0) == 1 else "Нет",
        ]
        for col, value in enumerate(values, 1):
            cell = ws.cell(row=row_idx, column=col, value=value)
            cell.fill = row_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            if col in (2, 3, 4):
                cell.alignment = Alignment(horizontal="left", vertical="center")
            if col == 10 and value == "Да":
                cell.font = Font(color="E74C3C", bold=True)

    column_widths = [5, 25, 16, 18, 10, 16, 16, 14, 18, 13]
    for col, width in enumerate(column_widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width

    thin = Side(style="thin", color="E0E0E0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    max_row = len(clients) + 1
    for row in ws.iter_rows(min_row=1, max_row=max_row, min_col=1, max_col=len(headers)):
        for cell in row:
            cell.border = border

    ws.freeze_panes = "A2"

    total_row = len(clients) + 2
    ws.cell(row=total_row, column=1, value="Итого:").font = Font(bold=True)
    ws.cell(row=total_row, column=5, value=sum(int(c["visit_count"] or 0) for c in clients)).font = Font(bold=True)
    ws.cell(row=total_row, column=6, value=sum(float(c["total_spent"] or 0) for c in clients)).font = Font(bold=True)

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    today = datetime.now().strftime("%d-%m-%Y")
    filename = f"lumina_clients_{today}.xlsx"
    return buffer.read(), filename, len(clients)


@router.message(Command("клиенты_excel"))
async def admin_clients_excel_command(message: Message) -> None:
    """Отправляет Excel-выгрузку базы клиентов по команде."""
    if openpyxl is None:
        await message.answer("Для выгрузки Excel нужно установить зависимость: <code>pip install openpyxl</code>", parse_mode="HTML")
        return
    await message.answer("⏳ Формирую таблицу...")
    file_bytes, filename, clients_count = await _build_clients_excel_file()
    today = datetime.now().strftime("%d-%m-%Y")
    await message.answer_document(
        document=BufferedInputFile(file_bytes, filename=filename),
        caption=(
            f"📊 <b>База клиентов Lumina Studio</b>\n\n"
            f"👥 Всего клиентов: <b>{clients_count}</b>\n"
            f"📅 Выгружено: <b>{today}</b>"
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin:clients:export_excel")
async def admin_clients_excel_callback(callback: CallbackQuery) -> None:
    """Отправляет Excel-выгрузку базы клиентов по кнопке."""
    if callback.message is None:
        await callback.answer()
        return
    if openpyxl is None:
        await edit_or_answer_callback(
            callback,
            "Для выгрузки Excel нужно установить зависимость: <code>pip install openpyxl</code>",
            parse_mode="HTML",
        )
        return
    await edit_or_answer_callback(callback, "⏳ Формирую таблицу...")
    file_bytes, filename, clients_count = await _build_clients_excel_file()
    today = datetime.now().strftime("%d-%m-%Y")
    await callback.message.answer_document(
        document=BufferedInputFile(file_bytes, filename=filename),
        caption=(
            f"📊 <b>База клиентов Lumina Studio</b>\n\n"
            f"👥 Всего клиентов: <b>{clients_count}</b>\n"
            f"📅 Выгружено: <b>{today}</b>"
        ),
        parse_mode="HTML",
    )


@router.message(Command("найти"))
async def admin_find_client(message: Message, command: CommandObject) -> None:
    """Поиск клиентов по имени и username."""
    query = (command.args or "").strip()
    if not query:
        await message.answer("Использование: /найти <текст>")
        return
    rows = await find_clients_by_name_or_username(query=query, limit=30)
    if not rows:
        await message.answer("Клиенты не найдены.")
        return
    await message.answer(
        f"Найдено клиентов: {len(rows)}",
        reply_markup=_search_results_kb(rows),
    )


@router.callback_query(F.data.startswith("admin:client:card:"))
async def admin_client_card(callback: CallbackQuery) -> None:
    """Показывает карточку клиента."""
    if callback.message is None:
        await callback.answer()
        return
    client_id = int(callback.data.split(":")[3])
    card = await get_client_admin_card(client_id)
    if card is None:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    avg_rating = "—" if card["avg_given_rating"] is None else f"{float(card['avg_given_rating']):.2f}"
    text = (
        f"👤 Карточка клиента #{card['id']}\n"
        f"Имя: {card['name']}\n"
        f"Username: @{card['username'] or '—'}\n"
        f"Телефон: {card['phone'] or '—'}\n"
        f"Визитов: {int(card['visits_count'] or 0)}\n"
        f"Последний визит: {_format_dt(card['last_visit'])}\n"
        f"Средняя оценка (которую ставит): {avg_rating}\n"
        f"Заметки мастеров: {card['notes'] or '—'}"
    )
    await edit_or_answer_callback(
        callback,
        text,
        reply_markup=_client_card_kb(client_id=client_id, is_banned=int(card["is_banned"] or 0)),
    )


@router.callback_query(F.data.startswith("admin:client:ban:"))
async def admin_client_ban_toggle(callback: CallbackQuery) -> None:
    """Блокирует/разблокирует клиента."""
    if callback.message is None:
        await callback.answer()
        return
    _, _, _, client_id_raw, value_raw = callback.data.split(":")
    client_id = int(client_id_raw)
    value = int(value_raw)
    await update_client(client_id=client_id, is_banned=value)
    card = await get_client_admin_card(client_id)
    if card is not None:
        await edit_or_answer_callback(
            callback,
            f"Статус клиента {card['name']}: {'заблокирован ⛔' if value == 1 else 'активен ✅'}",
            reply_markup=_client_card_kb(client_id=client_id, is_banned=value),
        )


@router.callback_query(F.data.startswith("admin:mailing:segment:"))
async def admin_mailing_segment(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор сегмента рассылки и подсчёт получателей."""
    if callback.message is None:
        await callback.answer()
        return

    segment_data = callback.data.replace("admin:mailing:segment:", "", 1)
    if segment_data == "master_pick":
        await callback.answer("Выберите мастера из списка ниже")
        return

    segment = segment_data
    master_id: int | None = None
    segment_label = "Все клиенты"

    if segment_data.startswith("master:"):
        segment = "master"
        master_id = int(segment_data.split(":")[1])
        master = await get_master(master_id)
        segment_label = f"Клиенты мастера {master['name']}" if master else "Клиенты мастера"
    elif segment_data == "inactive_30":
        segment_label = "Не приходили 30+ дней"
    elif segment_data == "once":
        segment_label = "Были только 1 раз"

    recipients = await get_mailing_recipients(segment=segment, master_id=master_id)
    await state.clear()
    await state.update_data(
        mailing_segment=segment,
        mailing_segment_master_id=master_id,
        mailing_segment_label=segment_label,
        mailing_recipients=[int(row["telegram_id"]) for row in recipients if row["telegram_id"]],
    )
    await edit_or_answer_callback(
        callback,
        f"Сегмент: {segment_label}\nПолучателей: {len(recipients)}",
        reply_markup=_mailing_after_segment_kb(),
    )


@router.callback_query(F.data == "admin:mailing:write")
async def admin_mailing_write(callback: CallbackQuery, state: FSMContext) -> None:
    """Переходит к вводу текста рассылки."""
    if callback.message is None:
        await callback.answer()
        return
    data = await state.get_data()
    recipients = data.get("mailing_recipients", [])
    if not recipients:
        await callback.answer("Нет получателей", show_alert=True)
        return
    await state.set_state(AdminStates.mailing_text_input)
    await edit_or_answer_callback(callback, "Введите текст рассылки:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.mailing_text_input)
async def admin_mailing_preview(message: Message, state: FSMContext) -> None:
    """Показывает превью рассылки перед отправкой."""
    text = (message.text or "").strip()
    if not text:
        await _send_fsm_prompt(message, state, "Текст не может быть пустым. Введите сообщение:")
        return
    await state.update_data(mailing_text=text)
    await _send_fsm_prompt(
        message,
        state,
        f"Превью рассылки:\n\n{text}",
        reply_markup=_mailing_preview_kb(),
    )


@router.callback_query(F.data == "admin:mailing:send")
async def admin_mailing_send(callback: CallbackQuery, state: FSMContext) -> None:
    """Отправляет рассылку по получателям с задержкой."""
    if callback.message is None:
        await callback.answer()
        return
    data = await state.get_data()
    recipients: list[int] = list(dict.fromkeys(data.get("mailing_recipients", [])))
    text: str = data.get("mailing_text", "")
    if not recipients or not text:
        await callback.answer("Нет данных для рассылки", show_alert=True)
        return

    sent = 0
    errors = 0
    await callback.answer()
    for tg_id in recipients:
        try:
            await callback.bot.send_message(chat_id=tg_id, text=text)
            sent += 1
        except Exception:
            errors += 1
        await asyncio.sleep(0.05)

    await state.clear()
    await callback.message.answer(f"Рассылка завершена. Отправлено: {sent}, ошибок: {errors}")


@router.message(Command("приветствие"))
async def admin_welcome_command(message: Message) -> None:
    """Показывает текущее приветствие."""
    text = await get_setting("welcome_text") or "Привет! Это бот записи к мастерам."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Изменить", callback_data="admin:settings:welcome:edit")]]
    )
    await message.answer(f"Текущее приветствие:\n\n{text}", reply_markup=kb)


@router.callback_query(F.data == "admin:settings:welcome")
async def admin_welcome_section(callback: CallbackQuery) -> None:
    """Открывает экран приветствия в настройках."""
    if callback.message is None:
        await callback.answer()
        return
    text = await get_setting("welcome_text") or "Привет! Это бот записи к мастерам."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Изменить", callback_data="admin:settings:welcome:edit")]]
    )
    await edit_or_answer_callback(callback, f"Текущее приветствие:\n\n{text}", reply_markup=kb)


@router.callback_query(F.data == "admin:settings:welcome:edit")
async def admin_welcome_edit(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт редактирования приветствия."""
    if callback.message is None:
        await callback.answer()
        return
    await state.set_state(AdminStates.welcome_text_input)
    await edit_or_answer_callback(callback, "Введите новый текст приветствия:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.welcome_text_input)
async def admin_welcome_save(message: Message, state: FSMContext) -> None:
    """Сохраняет новый текст приветствия."""
    text = (message.text or "").strip()
    if not text:
        await _send_fsm_prompt(message, state, "Текст не может быть пустым.")
        return
    await set_setting("welcome_text", text)
    await state.clear()
    await _send_fsm_prompt(message, state, "Приветствие обновлено.", reply_markup=_settings_main_kb())


@router.message(Command("техработы"))
async def admin_tech_command(message: Message) -> None:
    """Показывает статус техработ."""
    tech_mode = await get_setting("tech_mode") == "1"
    reason = await get_setting("tech_mode_reason") or "—"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=("Выключить" if tech_mode else "Включить"), callback_data="admin:settings:tech:toggle")]
        ]
    )
    await message.answer(f"Техработы: {'включены' if tech_mode else 'выключены'}\nПричина: {reason}", reply_markup=kb)


@router.callback_query(F.data == "admin:settings:tech")
async def admin_tech_section(callback: CallbackQuery) -> None:
    """Открывает раздел техработ в настройках."""
    if callback.message is None:
        await callback.answer()
        return
    tech_mode = await get_setting("tech_mode") == "1"
    reason = await get_setting("tech_mode_reason") or "—"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=("Выключить" if tech_mode else "Включить"), callback_data="admin:settings:tech:toggle")]
        ]
    )
    await edit_or_answer_callback(
        callback,
        f"Техработы: {'включены' if tech_mode else 'выключены'}\nПричина: {reason}",
        reply_markup=kb,
    )


@router.callback_query(F.data == "admin:settings:tech:toggle")
async def admin_tech_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    """Переключает режим техработ."""
    if callback.message is None:
        await callback.answer()
        return
    tech_mode = await get_setting("tech_mode") == "1"
    if tech_mode:
        await set_setting("tech_mode", "0")
        await set_setting("tech_mode_reason", "")
        await edit_or_answer_callback(callback, "Техработы выключены.", reply_markup=_settings_main_kb())
        return

    await state.set_state(AdminStates.tech_reason_input)
    await edit_or_answer_callback(callback, "Введите причину техработ:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.tech_reason_input)
async def admin_tech_reason_save(message: Message, state: FSMContext) -> None:
    """Сохраняет причину и включает техработы."""
    reason = (message.text or "").strip()
    if not reason:
        await _send_fsm_prompt(message, state, "Причина не может быть пустой.")
        return
    await set_setting("tech_mode", "1")
    await set_setting("tech_mode_reason", reason)
    await state.clear()
    await _send_fsm_prompt(message, state, "Техработы включены.", reply_markup=_settings_main_kb())


@router.message(Command("уведомления"))
async def admin_notifications_command(message: Message) -> None:
    """Показывает настройки уведомлений."""
    await _send_notifications_settings(message)


async def _send_notifications_settings(target: Message) -> None:
    """Отправляет текущие чекбоксы уведомлений."""
    new_booking = (await get_setting("notify_new_booking") or "1") == "1"
    cancel_booking = (await get_setting("notify_cancel_booking") or "1") == "1"
    new_review = (await get_setting("notify_new_review") or "1") == "1"
    await target.answer(
        "Уведомления:",
        reply_markup=_notifications_kb(new_booking, cancel_booking, new_review),
    )


@router.callback_query(F.data == "admin:settings:notify")
async def admin_notifications_section(callback: CallbackQuery) -> None:
    """Открывает раздел уведомлений."""
    if callback.message is None:
        await callback.answer()
        return
    await callback.answer()
    await _send_notifications_settings(callback.message)


@router.callback_query(F.data.in_({"admin:notify:new_booking", "admin:notify:cancel_booking", "admin:notify:new_review"}))
async def admin_notifications_toggle(callback: CallbackQuery) -> None:
    """Переключает конкретный чекбокс уведомлений."""
    if callback.message is None:
        await callback.answer()
        return
    key_map = {
        "admin:notify:new_booking": "notify_new_booking",
        "admin:notify:cancel_booking": "notify_cancel_booking",
        "admin:notify:new_review": "notify_new_review",
    }
    key = key_map[callback.data]
    current = (await get_setting(key) or "1") == "1"
    await set_setting(key, "0" if current else "1")
    await callback.answer("Обновлено")
    await _send_notifications_settings(callback.message)


@router.message(Command("admins"))
async def admin_admins_command(message: Message) -> None:
    """Показывает список администраторов."""
    ids = sorted(await _get_effective_admin_ids())
    text = "Текущие администраторы:\n" + "\n".join(f"• {admin_id}" for admin_id in ids)
    await message.answer(text, reply_markup=_admins_kb())


@router.callback_query(F.data == "admin:settings:admins")
async def admin_admins_section(callback: CallbackQuery) -> None:
    """Открывает раздел администраторов."""
    if callback.message is None:
        await callback.answer()
        return
    ids = sorted(await _get_effective_admin_ids())
    text = "Текущие администраторы:\n" + "\n".join(f"• {admin_id}" for admin_id in ids)
    await edit_or_answer_callback(callback, text, reply_markup=_admins_kb())


@router.callback_query(F.data == "admin:admins:add")
async def admin_add_admin_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт добавления администратора."""
    if callback.message is None:
        await callback.answer()
        return
    await state.set_state(AdminStates.add_admin_tg_id)
    await edit_or_answer_callback(callback, "Введите Telegram ID администратора:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.add_admin_tg_id)
async def admin_add_admin_save(message: Message, state: FSMContext) -> None:
    """Сохраняет нового администратора."""
    value = (message.text or "").strip()
    if not value.isdigit():
        await message.answer("ID должен быть числом.")
        return
    ids = await _get_effective_admin_ids()
    ids.add(int(value))
    await _save_admin_ids(ids)
    await state.clear()
    await message.answer("Администратор добавлен.", reply_markup=_admins_kb())


@router.callback_query(F.data == "admin:admins:remove")
async def admin_remove_admin_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт удаления администратора."""
    if callback.message is None:
        await callback.answer()
        return
    await state.set_state(AdminStates.remove_admin_tg_id)
    await edit_or_answer_callback(callback, "Введите Telegram ID администратора для удаления:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(AdminStates.remove_admin_tg_id)
async def admin_remove_admin_save(message: Message, state: FSMContext) -> None:
    """Удаляет администратора из списка."""
    value = (message.text or "").strip()
    if not value.isdigit():
        await message.answer("ID должен быть числом.")
        return
    ids = await _get_effective_admin_ids()
    ids.discard(int(value))
    if not ids:
        ids.add(message.from_user.id)
    await _save_admin_ids(ids)
    await state.clear()
    await message.answer("Администратор удалён.", reply_markup=_admins_kb())


@router.message(Command("backup"))
async def admin_backup_command(message: Message) -> None:
    """Отправляет файл backup базы данных."""
    db_path = load_config().database_path
    try:
        with open(db_path, "rb") as file_obj:
            file_bytes = file_obj.read()
    except OSError:
        await message.answer("Не удалось открыть файл базы данных.")
        return

    filename = f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    await message.answer_document(
        document=BufferedInputFile(file=file_bytes, filename=filename),
        caption="Резервная копия базы данных.",
    )


@router.callback_query(F.data == "admin:settings:backup")
async def admin_backup_callback(callback: CallbackQuery) -> None:
    """Отправляет backup по кнопке настроек."""
    if callback.message is None:
        await callback.answer()
        return
    db_path = load_config().database_path
    try:
        with open(db_path, "rb") as file_obj:
            file_bytes = file_obj.read()
    except OSError:
        await callback.answer("Файл базы не найден", show_alert=True)
        return
    filename = f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    await callback.answer()
    await callback.message.answer_document(
        document=BufferedInputFile(file=file_bytes, filename=filename),
        caption="Резервная копия базы данных.",
    )


def register_admin_handlers(dp) -> None:
    """Регистрирует админ-хендлеры в диспетчере."""
    dp.include_router(router)


@router.callback_query(F.data == "admin:cancel")
async def admin_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Отменяет текущий админ-диалог."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await edit_or_answer_callback(callback, "Действие отменено.", reply_markup=_admin_main_kb())
