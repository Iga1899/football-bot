"""Telegram-бот: прогнозы футбольных матчей. Запуск: python bot.py"""
from __future__ import annotations

import asyncio
import logging
import re
from functools import wraps

from telegram import BotCommand, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import config
import data
import service
from service import UserError

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

SPLIT_RE = re.compile(r"\s+(?:-|—|–|vs\.?|v|против)\s+", re.IGNORECASE)

HELP = """<b>Футбольный бот-аналитик</b> ⚽

/league <code>код</code> — выбрать лигу (сейчас: <b>{league}</b>), список: /leagues
/matches — ближайшие матчи с прогнозами и коэффициентами
/value — только матчи, где модель видит перевес над букмекером
/predict <code>Arsenal - Chelsea</code> — прогноз на любую пару
/team <code>Arsenal</code> — статистика и форма команды
/rating — рейтинг силы команд
/teams — список команд (названия на английском)
/backtest — как модель сыграла бы на прошлых сезонах

Можно просто написать «Arsenal - Chelsea».
Лигу можно указать первым словом: <code>/predict laliga Barcelona - Real Madrid</code>

<i>Прогнозы — это вероятности, а не гарантия. Букмекер всегда в плюсе на дистанции,
ставьте только то, что готовы потерять.</i>"""


def restricted(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if config.ALLOWED_USERS and (not user or user.id not in config.ALLOWED_USERS):
            log.info("Отказ пользователю %s", user.id if user else "?")
            await update.effective_message.reply_text(
                f"Доступ закрыт. Ваш ID: {user.id if user else '?'}")
            return
        return await func(update, context)
    return wrapper


def current_league(context: ContextTypes.DEFAULT_TYPE) -> str:
    key = context.chat_data.get("league", config.DEFAULT_LEAGUE)
    return key if key in data.LEAGUES else "epl"


def split_league(args: list[str], context) -> tuple[str, list[str]]:
    if args and service.league_key(args[0]):
        return service.league_key(args[0]), args[1:]
    return current_league(context), args


async def send(update: Update, text: str) -> None:
    """Отправка длинного текста частями (лимит Telegram 4096 символов)."""
    chunks, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > 3800:
            chunks.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        chunks.append(buf)
    # не рвём <pre>: если тег открыт в одной части и закрыт в другой — закрываем/открываем
    fixed = []
    for c in chunks:
        if c.count("<pre>") > c.count("</pre>"):
            c += "</pre>"
        if c.count("</pre>") > c.count("<pre>"):
            c = "<pre>" + c
        fixed.append(c)
    for c in fixed:
        await update.effective_message.reply_text(c, parse_mode=ParseMode.HTML,
                                                  disable_web_page_preview=True)


async def run_job(update: Update, func, *args) -> None:
    await update.effective_chat.send_action(ChatAction.TYPING)
    try:
        text = await asyncio.to_thread(func, *args)
    except UserError as exc:
        text = f"⚠️ {exc}"
    except Exception:  # noqa: BLE001
        log.exception("Ошибка при выполнении %s", func.__name__)
        text = "⚠️ Что-то пошло не так. Подробности в консоли, где запущен бот."
    await send(update, text)


@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, HELP.format(league=data.LEAGUES[current_league(context)]["name"]))


@restricted
async def cmd_leagues(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, service.text_leagues(current_league(context)))


@restricted
async def cmd_league(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = service.league_key(context.args[0]) if context.args else None
    if not key:
        await send(update, service.text_leagues(current_league(context)))
        return
    context.chat_data["league"] = key
    await send(update, f"Лига: <b>{data.LEAGUES[key]['name']}</b>. Загружаю данные…")
    await run_job(update, service.text_rating, key)


@restricted
async def cmd_matches(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await run_job(update, service.text_matches, league, 7, False)


@restricted
async def cmd_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await run_job(update, service.text_matches, league, 7, True)


async def _predict(update: Update, league: str, text: str) -> None:
    parts = SPLIT_RE.split(text.strip(), maxsplit=1)
    if len(parts) != 2 and "-" in text:
        parts = text.split("-", 1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        await send(update, "Напишите так: <code>/predict Arsenal - Chelsea</code>")
        return
    await run_job(update, service.text_predict, league, parts[0].strip(), parts[1].strip())


@restricted
async def cmd_predict(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, rest = split_league(context.args, context)
    await _predict(update, league, " ".join(rest))


@restricted
async def cmd_team(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, rest = split_league(context.args, context)
    if not rest:
        await send(update, "Напишите так: <code>/team Arsenal</code>")
        return
    await run_job(update, service.text_team, league, " ".join(rest))


@restricted
async def cmd_rating(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await run_job(update, service.text_rating, league)


@restricted
async def cmd_teams(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await run_job(update, service.text_teams, league)


@restricted
async def cmd_backtest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await send(update, "Считаю бэктест, это может занять до минуты…")
    await run_job(update, service.text_backtest, league)


@restricted
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text or ""
    words = text.split()
    league = current_league(context)
    if words and service.league_key(words[0]):
        league, text = service.league_key(words[0]), " ".join(words[1:])
    if SPLIT_RE.search(text) or "-" in text:
        await _predict(update, league, text)
    else:
        await send(update, "Напишите матч как «Arsenal - Chelsea» или посмотрите /help")


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("matches", "Ближайшие матчи с прогнозами"),
        BotCommand("value", "Матчи с перевесом над букмекером"),
        BotCommand("predict", "Прогноз: /predict Arsenal - Chelsea"),
        BotCommand("team", "Статистика команды"),
        BotCommand("rating", "Рейтинг силы команд"),
        BotCommand("league", "Выбрать лигу"),
        BotCommand("leagues", "Список лиг"),
        BotCommand("teams", "Список команд лиги"),
        BotCommand("backtest", "Проверка модели на истории"),
        BotCommand("help", "Помощь"),
    ])
    log.info("Бот запущен. Откройте его в Telegram и нажмите /start")


def main() -> None:
    if not config.TELEGRAM_TOKEN:
        raise SystemExit("Не задан TELEGRAM_TOKEN. Скопируйте .env.example в .env и вставьте токен от @BotFather.")
    app = Application.builder().token(config.TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("leagues", cmd_leagues))
    app.add_handler(CommandHandler("league", cmd_league))
    app.add_handler(CommandHandler("matches", cmd_matches))
    app.add_handler(CommandHandler("value", cmd_value))
    app.add_handler(CommandHandler("predict", cmd_predict))
    app.add_handler(CommandHandler("team", cmd_team))
    app.add_handler(CommandHandler("rating", cmd_rating))
    app.add_handler(CommandHandler("teams", cmd_teams))
    app.add_handler(CommandHandler("backtest", cmd_backtest))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
