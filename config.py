"""Загрузка настроек приложения из .env."""

from dataclasses import dataclass
import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
_ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
ADMIN_IDS = list(map(int, _ADMIN_IDS_RAW.split(","))) if _ADMIN_IDS_RAW else []


@dataclass(slots=True)
class Config:
    """Основные настройки бота."""

    bot_token: str
    admin_ids: list[int]
    database_path: str
    timezone: str
    reminder_interval_minutes: int
    appointment_address: str


def _parse_admin_ids(raw_value: str) -> list[int]:
    """Преобразует строку вида '1,2,3' в список int."""
    if not raw_value.strip():
        return []

    result: list[int] = []
    for item in raw_value.split(","):
        value = item.strip()
        if value:
            result.append(int(value))
    return result


def load_config() -> Config:
    """Читает переменные окружения и возвращает объект конфигурации."""
    bot_token = (BOT_TOKEN or "").strip()
    if not bot_token:
        raise ValueError("Переменная BOT_TOKEN не задана в .env")

    admin_ids = ADMIN_IDS if ADMIN_IDS else _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    database_path = (os.getenv("DATABASE_PATH", "") or "").strip()
    if not database_path:
        volume_mount_path = (os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "") or "").strip().rstrip("/\\")
        database_path = f"{volume_mount_path}/bot.db" if volume_mount_path else "bot.db"
    timezone = os.getenv("TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow"
    reminder_interval_minutes = int(os.getenv("REMINDER_INTERVAL_MINUTES", "30"))
    appointment_address = (
        os.getenv("APPOINTMENT_ADDRESS", "Адрес уточняйте у администратора").strip()
        or "Адрес уточняйте у администратора"
    )

    return Config(
        bot_token=bot_token,
        admin_ids=admin_ids,
        database_path=database_path,
        timezone=timezone,
        reminder_interval_minutes=reminder_interval_minutes,
        appointment_address=appointment_address,
    )
