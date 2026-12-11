"""Настройки бота. Значения берутся из файла .env рядом с этим файлом."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
DEFAULT_LEAGUE = os.getenv("DEFAULT_LEAGUE", "epl").strip().lower()
# ID пользователей Telegram через запятую. Пусто = бот отвечает всем.
ALLOWED_USERS = {
    int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x.isdigit()
}

CACHE_DIR = BASE_DIR / "data"
CACHE_HOURS = _float("CACHE_HOURS", 6)          # как часто перекачивать текущий сезон
SEASONS = int(_float("SEASONS", 4))              # сколько сезонов истории грузить
HALF_LIFE_DAYS = _float("HALF_LIFE_DAYS", 240)   # вес матча падает вдвое за столько дней
VALUE_EDGE = _float("VALUE_EDGE", 0.05)          # минимальный перевес для value-ставки (5%)
MAX_ODDS = _float("MAX_ODDS", 6.0)               # не предлагать ставки с коэф. выше
MAX_EDGE = _float("MAX_EDGE", 0.30)            # перевес больше этого — скорее ошибка модели
