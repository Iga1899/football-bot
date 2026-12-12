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
MODEL_WEIGHT = _float("MODEL_WEIGHT", 0.3)     # вес модели при смешивании с рынком (0 = только рынок)
REPORT_WEEKDAY = int(_float("REPORT_WEEKDAY", 1))  # день еженедельного отчёта: 0=вс, 1=пн, ... 6=сб
REPORT_HOUR = int(_float("REPORT_HOUR", 10))       # час отчёта (по Киеву)
TIMEZONE = os.getenv("TIMEZONE", "Europe/Kyiv")
MORNING_HOUR = int(_float("MORNING_HOUR", 9))      # ☀️ утренняя шпаргалка (по Киеву)
MORNING_MAX_LEAGUES = int(_float("MORNING_MAX_LEAGUES", 3))  # лиг в шпаргалке за день (экономия кредитов)
MOVES_HOUR = int(_float("MOVES_HOUR", 15))         # 🔥 дневное обновление линии для «резкого движения» (по Киеву)
API_FOOTBALL_KEY = os.getenv("API_FOOTBALL_KEY", "").strip()  # ключ api-football.com (необязательно)
API_DAILY_LIMIT = int(_float("API_DAILY_LIMIT", 95))            # бесплатный тариф: 100 запросов в сутки
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()       # ключ the-odds-api.com (ЛЧ, ЛЕ)
ODDS_TTL_HOURS = _float("ODDS_TTL_HOURS", 12)                # как часто обновлять коэффициенты ЛЧ/ЛЕ

# Размер ставки: доля критерия Келли и потолок (в долях банка)
KELLY_FRACTION = _float("KELLY_FRACTION", 0.25)
MAX_STAKE = _float("MAX_STAKE", 0.03)

# Сравнение с Pinnacle: перевес над честной (без маржи) линией Pinnacle, с которого показываем value
PIN_EDGE = _float("PIN_EDGE", 0.03)
# сколько кредитов The Odds API не трогать ради линий топ-лиг (нужны для ЛЧ/ЛЕ)
ODDS_RESERVE = int(os.getenv("ODDS_RESERVE", "150"))
# букмекеры для поиска value (ключи The Odds API через запятую); пусто — все, кроме Pinnacle и бирж
SOFT_BOOKS = [b.strip() for b in os.getenv("SOFT_BOOKS", "").split(",") if b.strip()]

