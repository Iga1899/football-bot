"""Telegram-бот: прогнозы футбольных матчей. Запуск: python bot.py"""
from __future__ import annotations

import asyncio
from html import escape
import logging
import re
import time
from functools import wraps

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, Update)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import datetime as dt
from zoneinfo import ZoneInfo

import config
import data
import journal
import myodds
import pinnacle
import service
import tuning
from service import UserError

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

SPLIT_RE = re.compile(r"\s+(?:-|—|–|vs\.?|v|против)\s+", re.IGNORECASE)

# ---------- кнопки ----------

BTN_MATCHES = "⚽ Матчи"
BTN_VALUE = "💰 Value"
BTN_RATING = "📊 Рейтинг"
BTN_LEAGUE = "🏆 Лига"
BTN_BACKTEST = "📈 Бэктест"
BTN_HELP = "❓ Помощь"
BTN_JOURNAL = "📒 Дневник"

MENU = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_MATCHES), KeyboardButton(BTN_VALUE)],
     [KeyboardButton(BTN_RATING), KeyboardButton(BTN_LEAGUE)],
     [KeyboardButton(BTN_JOURNAL), KeyboardButton(BTN_BACKTEST)],
     [KeyboardButton(BTN_HELP)]],
    resize_keyboard=True, is_persistent=True,
    input_field_placeholder="Например: Арсенал - Челси",
)

SEP = "|"  # разделитель в callback_data (лимит Telegram — 64 байта)


def cb(*parts: str) -> str | None:
    data_ = SEP.join(parts)
    return data_ if len(data_.encode()) <= 64 else None


def kb_leagues(current: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for key, info in data.LEAGUES.items():
        if info.get("hidden"):
            continue
        mark = "✅ " if key == current else ""
        row.append(InlineKeyboardButton(mark + info.get("short", info["name"].split(" — ")[-1]),
                                        callback_data=cb("lg", key)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def kb_matches(league: str, pairs: list[tuple[str, str]], only_value: bool) -> InlineKeyboardMarkup | None:
    rows = []
    for home, away in pairs[:20]:
        d = cb("p", league, home, away)
        if d:
            rows.append([InlineKeyboardButton(f"🔍 {home} — {away}", callback_data=d)])
    other = ("⚽ Все матчи", cb("m", league)) if only_value else ("💰 Только value", cb("v", league))
    rows.append([InlineKeyboardButton(other[0], callback_data=other[1]),
                 InlineKeyboardButton("🏆 Другая лига", callback_data=cb("lgmenu"))])
    if pinnacle.sport_of(league):
        rows.append([InlineKeyboardButton("🎯 Сравнить с Pinnacle", callback_data=cb("pn", league))])
    return InlineKeyboardMarkup(rows)


def kb_teams(league: str, teams: list[str]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for i, t in enumerate(teams, 1):
        d = cb("t", league, t)
        if not d:
            continue
        row.append(InlineKeyboardButton(f"{i}. {t}", callback_data=d))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


ADJ_STEP, ADJ_MAX = 10, 50
MY_TTL = 30 * 60  # сколько ждать коэффициенты после нажатия «✍️ Мой коэффициент», сек
MY_PROMPT = ("✍️ <b>{home} — {away}</b>\n"
             "Напишите коэффициент вашего букмекера, например:\n"
             "<b>П1 2.55</b>\n<b>ТБ 1.90</b>\n<b>П1 2.55, Х 3.40, ТМ 2.05 Favbet</b>\n\n"
             "Исходы: П1, Х, П2, ТБ (больше 2.5), ТМ (меньше 2.5). Название конторы — по желанию, "
             "оно попадёт в дневник.")


def kb_prediction(league: str, home: str, away: str, adj: tuple[int, int] = (0, 0)) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"📋 {t}", callback_data=d)
            for t in (home, away) if (d := cb("t", league, t))]
    rows = [btns]
    # поправка на составы/травмы: каждое нажатие ослабляет команду ещё на 10%
    hx, ax = adj
    fix = [InlineKeyboardButton(label, callback_data=d) for label, new in (
        (f"🔻 Хозяева −{hx + ADJ_STEP}%", (hx + ADJ_STEP, ax)),
        (f"🔻 Гости −{ax + ADJ_STEP}%", (hx, ax + ADJ_STEP)),
    ) if max(new) <= ADJ_MAX and (d := cb("a", league, home, away, f"{new[0]}/{new[1]}"))]
    if fix:
        rows.append(fix)
    if any(adj) and (d := cb("a", league, home, away, "0/0")):
        rows.append([InlineKeyboardButton("↩️ Без поправки", callback_data=d)])
    if d := cb("my", league, home, away, f"{hx}/{ax}"):
        rows.append([InlineKeyboardButton("✍️ Мой коэффициент", callback_data=d)])
    rows.append([InlineKeyboardButton("⚽ Все матчи лиги", callback_data=cb("m", league))])
    return InlineKeyboardMarkup(rows)


# ---------- общее ----------

HELP = """<b>Футбольный бот-аналитик</b> ⚽

Пользуйтесь кнопками внизу экрана:
{matches} — ближайшие матчи; под списком — кнопки с подробным прогнозом на каждый матч
{value} — только матчи, где модель видит перевес над букмекером
{rating} — рейтинг силы команд; нажмите на команду — её статистика
{league} — выбрать лигу (сейчас: <b>{cur}</b>)
{journal} — дневник: бот сам записывает свои ✅-сигналы и проверяет, сыграли ли они.
Каждый понедельник в {hour}:00 присылает отчёт за неделю
{backtest} — как модель сыграла бы на прошлых сезонах

Прогноз на любую пару — просто напишите: <b>Арсенал - Челси</b> или <b>Inter - Milan</b>.
Лигу бот определит сам.
🎯 Под списком матчей — сравнение с Pinnacle: «честный» коэффициент и букмекеры, которые дают больше (/pinnacle).
✍️ Под прогнозом — «Мой коэффициент»: напишите коэффициент вашего букмекера (Favbet, Parimatch…), например <b>П1 2.55</b>, и бот скажет, value это или нет.
👀 Если до value не хватает немного, бот следит за вашим коэффициентом и напишет, когда он станет выгодным (/watch).
💰 /bank 2000 — укажите банк в гривнах, и бот будет писать ставку в грн.
Под прогнозом есть кнопки 🔻 — ослабить хозяев или гостей на 10% за нажатие, если у команды травмы или нет основных игроков (составы смотрите на любом сайте).

<i>Прогнозы — это вероятности, а не гарантия. Букмекер всегда в плюсе на дистанции,
ставьте только то, что готовы потерять.</i>"""


def restricted(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if config.ALLOWED_USERS and (not user or user.id not in config.ALLOWED_USERS):
            log.info("Отказ пользователю %s", user.id if user else "?")
            if update.callback_query:
                await update.callback_query.answer("Доступ закрыт")
            else:
                await update.effective_message.reply_text(f"Доступ закрыт. Ваш ID: {user.id if user else '?'}")
            return
        if update.effective_chat and not context.chat_data.get("subscribed"):
            await asyncio.to_thread(journal.add_chat, update.effective_chat.id)
            context.chat_data["subscribed"] = True
        return await func(update, context)
    return wrapper


def current_league(context: ContextTypes.DEFAULT_TYPE) -> str:
    key = context.chat_data.get("league", config.DEFAULT_LEAGUE)
    return key if key in data.LEAGUES else "epl"


def split_league(args: list[str], context) -> tuple[str, list[str]]:
    if args and service.league_key(args[0]):
        return service.league_key(args[0]), args[1:]
    return current_league(context), args


async def send(update: Update, text: str, markup=None) -> None:
    """Отправка длинного текста частями (лимит Telegram 4096 символов). Кнопки — к последней части."""
    chunks, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > 3800:
            chunks.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        chunks.append(buf)
    fixed = []
    for c in chunks:  # не рвём <pre> между частями
        if c.count("<pre>") > c.count("</pre>"):
            c += "</pre>"
        if c.count("</pre>") > c.count("<pre>"):
            c = "<pre>" + c
        fixed.append(c)
    chat = update.effective_chat
    bank_chat = chat.id if chat else None
    fixed = [await asyncio.to_thread(journal.with_uah, c, bank_chat) for c in fixed]
    for i, c in enumerate(fixed):
        await chat.send_message(c, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                reply_markup=markup if i == len(fixed) - 1 else None)


async def run_job(update: Update, func, *args, keyboard=None) -> None:
    """Выполнить func(*args) в отдельном потоке. func возвращает текст или кортеж (текст, ...);
    keyboard(результат) строит кнопки."""
    await update.effective_chat.send_action(ChatAction.TYPING)
    markup = None
    try:
        result = await asyncio.to_thread(func, *args)
        text = result[0] if isinstance(result, tuple) else result
        if keyboard:
            markup = keyboard(result)
    except UserError as exc:
        text = f"⚠️ {exc}"
    except Exception:  # noqa: BLE001
        log.exception("Ошибка при выполнении %s", getattr(func, "__name__", func))
        text = "⚠️ Что-то пошло не так. Подробности — в журнале бота на сервере."
    await send(update, text, markup)


# ---------- действия (общие для команд, кнопок меню и кнопок под сообщениями) ----------

async def do_help(update, context):
    await send(update, HELP.format(matches=BTN_MATCHES, value=BTN_VALUE, rating=BTN_RATING,
                                   league=BTN_LEAGUE, backtest=BTN_BACKTEST, journal=BTN_JOURNAL,
                                   hour=config.REPORT_HOUR,
                                   cur=data.LEAGUES[current_league(context)]["name"]), MENU)


async def do_league_menu(update, context):
    await send(update, "Выберите лигу:", kb_leagues(current_league(context)))


async def do_matches(update, league, only_value):
    await run_job(update, service.matches, league, 7, only_value,
                  keyboard=lambda r: kb_matches(league, r[1], only_value))


async def do_rating(update, league):
    def build():
        return service.text_rating(league), service.rating_teams(league)
    await run_job(update, build, keyboard=lambda r: kb_teams(league, r[1]))


async def do_predict(update, league, home, away, adj=(0, 0)):
    await run_job(update, service.predict, league, home, away, adj,
                  keyboard=lambda r: kb_prediction(r[1], r[2], r[3], r[4]))


async def do_team(update, league, query):
    await run_job(update, service.text_team, league, query)


async def do_backtest(update, league):
    await send(update, f"Считаю бэктест ({data.LEAGUES[league]['name']}), это может занять до минуты…")
    await run_job(update, service.text_backtest, league,
                  keyboard=lambda r: InlineKeyboardMarkup([[InlineKeyboardButton(
                      "⚙️ Сводка по всем лигам", callback_data=cb("tu"))]]))


async def do_tuning(update):
    await run_job(update, tuning.summary)


BANK_HELP = ("💰 <b>Банк</b> — деньги, которые вы отложили только на ставки и готовы потерять.\n"
             "Укажите сумму в гривнах, и бот будет писать ставку не только в %, но и в грн.\n\n"
             "Например: <b>/bank 2000</b> или просто <b>банк 2000</b>\n"
             "Выключить: <b>/bank 0</b>")


async def do_bank(update, arg: str = ""):
    chat_id = update.effective_chat.id
    digits = re.sub(r"[^\d]", "", arg.split(".")[0].split(",")[0])
    if not digits:
        cur = await asyncio.to_thread(journal.get_bank, chat_id)
        now = f"Сейчас банк: <b>{cur:,.0f} грн</b>".replace(",", " ") if cur else "Банк пока не указан."
        await send(update, f"{now}\n\n{BANK_HELP}")
        return
    amount = float(digits)
    await asyncio.to_thread(journal.set_bank, chat_id, amount)
    if amount <= 0:
        await send(update, "💰 Банк выключен: ставка снова будет только в % банка.")
        return
    ex = max(1, round(amount * 0.02))
    await send(update, f"💰 Банк: <b>{amount:,.0f} грн</b> ✅\n".replace(",", " ") +
               f"Теперь рядом со ставкой будет сумма в гривнах. Например, ставка 2% банка — это <b>{ex} грн</b>.\n"
               "<i>Больше этой суммы на одну ставку не ставьте, даже если очень хочется.</i>")


async def do_watch(update):
    rows = await asyncio.to_thread(myodds.watch_list, update.effective_chat.id)
    markup = None if rows.startswith("👀 Сейчас ни") else InlineKeyboardMarkup(
        [[InlineKeyboardButton("🚫 Отменить всю слежку", callback_data="uw")]])
    await send(update, rows, markup)


async def predict_from_text(update, league: str, text: str) -> bool:
    parts = SPLIT_RE.split(text.strip(), maxsplit=1)
    if len(parts) != 2 and "-" in text:
        parts = text.split("-", 1)
    if len(parts) != 2 and len(text.split()) >= 2:  # «милан наполи» без дефиса
        pair = await asyncio.to_thread(service.guess_pair, text, league)
        if pair:
            parts = list(pair)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        return False
    await do_predict(update, league, parts[0].strip(), parts[1].strip())
    return True


# ---------- обработчики ----------

@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_help(update, context)


@restricted
async def cmd_leagues(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_league_menu(update, context)


@restricted
async def cmd_league(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = service.league_key(context.args[0]) if context.args else None
    if not key:
        await do_league_menu(update, context)
        return
    context.chat_data["league"] = key
    await send(update, f"Лига: <b>{data.LEAGUES[key]['name']}</b>")
    await do_matches(update, key, False)


@restricted
async def cmd_matches(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await do_matches(update, league, False)


@restricted
async def cmd_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await do_matches(update, league, True)


@restricted
async def cmd_predict(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, rest = split_league(context.args, context)
    if not await predict_from_text(update, league, " ".join(rest)):
        await send(update, "Напишите так: <b>Арсенал - Челси</b>")


@restricted
async def cmd_team(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, rest = split_league(context.args, context)
    if not rest:
        await do_rating(update, league)
        return
    await do_team(update, league, " ".join(rest))


@restricted
async def cmd_rating(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await do_rating(update, league)


@restricted
async def cmd_teams(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await do_rating(update, league)


@restricted
async def cmd_backtest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    league, _ = split_league(context.args, context)
    await do_backtest(update, league)


@restricted
async def cmd_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_bank(update, " ".join(context.args))


@restricted
async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_watch(update)


@restricted
async def cmd_journal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await run_job(update, journal.report)


# ---------- фоновые задачи дневника ----------

async def job_scan(context: ContextTypes.DEFAULT_TYPE):
    try:
        new = await asyncio.to_thread(journal.scan)
    except Exception:  # noqa: BLE001
        log.exception("Дневник: ошибка при поиске сигналов")
        return
    if new:
        await broadcast(context, journal.format_new(new))


async def job_pin_scan(context: ContextTypes.DEFAULT_TYPE):
    try:
        new = await asyncio.to_thread(journal.pin_scan)
    except Exception:  # noqa: BLE001
        log.exception("Pinnacle: ошибка при поиске")
        return
    if new:
        await broadcast(context, journal.format_pin(new))


async def broadcast(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    for chat_id in await asyncio.to_thread(journal.chats):
        try:
            await context.bot.send_message(chat_id, await asyncio.to_thread(journal.with_uah, text, chat_id),
                                           parse_mode=ParseMode.HTML)
        except Exception as exc:  # noqa: BLE001 — пользователь мог заблокировать бота
            log.warning("Не отправил сообщение в %s: %s", chat_id, exc)


async def job_watch(context: ContextTypes.DEFAULT_TYPE):
    """👀 Раз в час: не стал ли value коэффициент, который пользователь вводил через «✍️ Мой коэффициент»."""
    try:
        found = await asyncio.to_thread(myodds.check_watches)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка слежки за коэффициентами")
        return
    for chat_id, text in found:
        try:
            await context.bot.send_message(chat_id, await asyncio.to_thread(journal.with_uah, text, chat_id),
                                           parse_mode=ParseMode.HTML)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не отправил слежку в %s: %s", chat_id, exc)


async def job_tune(context: ContextTypes.DEFAULT_TYPE):
    """Раз в неделю подстроить вес модели и долю ударов в створ под каждую лигу (по бэктесту)."""
    try:
        n = await asyncio.to_thread(tuning.tune_stale)
        if n:
            log.info("Перенастроено лиг: %d", n)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка настройки лиг")


async def job_settle(context: ContextTypes.DEFAULT_TYPE):
    try:
        await asyncio.to_thread(journal.settle)
    except Exception:  # noqa: BLE001
        log.exception("Дневник: ошибка при проверке результатов")


async def job_report(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(journal.settle)
    text = await asyncio.to_thread(journal.report)
    await broadcast(context, text)


@restricted
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # убираем невидимые символы, которые бывают при копировании («/tuning» из чужого сообщения)
    text = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", update.effective_message.text or "").strip()
    league = current_league(context)
    if text.startswith("/"):  # команда, которую Telegram не распознал как команду
        cmd = text[1:].split()[0].split("@")[0].lower() if len(text) > 1 else ""
        arg = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
        slash = {"bank": lambda: do_bank(update, arg), "watch": lambda: do_watch(update),
                 "tuning": lambda: do_tuning(update), "pinnacle": lambda: run_job(update, pinnacle.text_league, league), "journal": lambda: run_job(update, journal.report),
                 "matches": lambda: do_matches(update, league, False), "value": lambda: do_matches(update, league, True),
                 "rating": lambda: do_rating(update, league), "backtest": lambda: do_backtest(update, league),
                 "start": lambda: do_help(update, context), "help": lambda: do_help(update, context),
                 "menu": lambda: do_help(update, context), "league": lambda: do_league_menu(update, context)}
        if cmd in slash:
            await slash[cmd]()
        else:
            await send(update, "Не знаю такой команды. Пользуйтесь кнопками внизу или /help")
        return
    menu = {
        BTN_MATCHES: lambda: do_matches(update, league, False),
        BTN_VALUE: lambda: do_matches(update, league, True),
        BTN_RATING: lambda: do_rating(update, league),
        BTN_LEAGUE: lambda: do_league_menu(update, context),
        BTN_BACKTEST: lambda: do_backtest(update, league),
        BTN_HELP: lambda: do_help(update, context),
        BTN_JOURNAL: lambda: run_job(update, journal.report),
    }
    if text in menu:
        context.chat_data.pop("my", None)
        await menu[text]()
        return
    m = re.match(r"(?i)^(?:банк|bank)\s*(\d[\d\s.,]*)?\s*(?:грн|uah)?$", text)
    if m:
        await do_bank(update, m.group(1) or "")
        return
    my = context.chat_data.get("my")
    if my and time.time() - my["ts"] < MY_TTL:
        if myodds.parse(text)[0]:
            await run_job(update, myodds.check, my["league"], my["home"], my["away"], my["adj"], text,
                          update.effective_chat.id)
            return
        context.chat_data.pop("my", None)  # написали что-то другое — дальше как обычно
    elif myodds.parse(text)[0] and not SPLIT_RE.search(text):
        await send(update, "✍️ Чтобы проверить коэффициент вашего букмекера, откройте прогноз матча "
                           "(например, напишите <b>Арсенал - Челси</b>) и нажмите кнопку «✍️ Мой коэффициент».")
        return
    words = text.split()
    if words and service.league_key(words[0]):
        league, text = service.league_key(words[0]), " ".join(words[1:])
    if await predict_from_text(update, league, text):
        return
    if text:  # одно название — статистика команды
        await do_team(update, league, text)


@restricted
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    parts = (q.data or "").split(SEP)
    kind = parts[0]
    if kind == "lg" and len(parts) == 2 and parts[1] in data.LEAGUES:
        key = parts[1]
        context.chat_data["league"] = key
        try:
            await q.edit_message_text(f"Лига: <b>{data.LEAGUES[key]['name']}</b> ✅", parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001 — сообщение могло не измениться
            pass
        await do_matches(update, key, False)
    elif kind == "pn" and len(parts) == 2:
        await run_job(update, pinnacle.text_league, parts[1])
    elif kind == "uw":
        n = await asyncio.to_thread(myodds.watch_clear, update.effective_chat.id)
        await send(update, f"🚫 Слежка отменена ({n}).")
    elif kind == "tu":
        await do_tuning(update)
    elif kind == "lgmenu":
        await do_league_menu(update, context)
    elif kind in ("m", "v") and len(parts) == 2:
        await do_matches(update, parts[1], kind == "v")
    elif kind == "p" and len(parts) == 4:
        await do_predict(update, parts[1], parts[2], parts[3])
    elif kind == "a" and len(parts) == 5:  # ручная поправка на составы/травмы
        try:
            hx, ax = (max(0, min(int(x), 90)) for x in parts[4].split("/"))
        except ValueError:
            return
        await do_predict(update, parts[1], parts[2], parts[3], (hx, ax))
    elif kind == "my" and len(parts) == 5:  # ✍️ мой коэффициент — ждём сообщение с коэффициентами
        try:
            hx, ax = (max(0, min(int(x), 90)) for x in parts[4].split("/"))
        except ValueError:
            return
        context.chat_data["my"] = {"league": parts[1], "home": parts[2], "away": parts[3],
                                   "adj": (hx, ax), "ts": time.time()}
        await send(update, MY_PROMPT.format(home=escape(parts[2]), away=escape(parts[3])))
    elif kind == "t" and len(parts) == 3:
        await do_team(update, parts[1], parts[2])


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "Меню и помощь"),
        BotCommand("matches", "Ближайшие матчи с прогнозами"),
        BotCommand("value", "Матчи с перевесом над букмекером"),
        BotCommand("rating", "Рейтинг силы команд"),
        BotCommand("league", "Выбрать лигу"),
        BotCommand("journal", "Дневник сигналов"),
        BotCommand("bank", "Банк в гривнах — ставка в грн"),
        BotCommand("watch", "Слежка за моими коэффициентами"),
        BotCommand("tuning", "Настройки модели по всем лигам"),
        BotCommand("pinnacle", "Сравнить линию текущей лиги с Pinnacle"),
        BotCommand("backtest", "Проверка модели на истории"),
    ])
    log.info("Бот запущен. Откройте его в Telegram и нажмите /start")


def main() -> None:
    if not config.TELEGRAM_TOKEN:
        raise SystemExit("Не задан TELEGRAM_TOKEN. Скопируйте .env.example в .env и вставьте токен от @BotFather.")
    app = Application.builder().token(config.TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help", "menu"], cmd_start))
    app.add_handler(CommandHandler("leagues", cmd_leagues))
    app.add_handler(CommandHandler("league", cmd_league))
    app.add_handler(CommandHandler("matches", cmd_matches))
    app.add_handler(CommandHandler("value", cmd_value))
    app.add_handler(CommandHandler("predict", cmd_predict))
    app.add_handler(CommandHandler("team", cmd_team))
    app.add_handler(CommandHandler("rating", cmd_rating))
    app.add_handler(CommandHandler("teams", cmd_teams))
    app.add_handler(CommandHandler("backtest", cmd_backtest))
    app.add_handler(CommandHandler("journal", cmd_journal))
    app.add_handler(CommandHandler("bank", cmd_bank))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("tuning", restricted(lambda u, c: do_tuning(u))))
    app.add_handler(CommandHandler("pinnacle", restricted(
        lambda u, c: run_job(u, pinnacle.text_league, current_league(c)))))
    app.add_handler(CallbackQueryHandler(on_button))

    jq = app.job_queue
    jq.run_repeating(job_scan, interval=3 * 3600, first=90, name="scan")
    jq.run_repeating(job_settle, interval=6 * 3600, first=300, name="settle")
    jq.run_repeating(job_watch, interval=3600, first=240, name="watch")
    # value против Pinnacle: каждые 3 часа (работает только на платном тарифе The Odds API)
    jq.run_repeating(job_pin_scan, interval=3 * 3600, first=420, name="pin-scan")
    # настройка лиг: через 10 мин после запуска (только устаревшие) и каждую ночь в 05:00
    jq.run_once(job_tune, when=600, name="tune-start")
    jq.run_daily(job_tune, time=dt.time(5, 0, tzinfo=ZoneInfo(config.TIMEZONE)), name="tune")
    jq.run_daily(job_report, time=dt.time(config.REPORT_HOUR, 0, tzinfo=ZoneInfo(config.TIMEZONE)),
                 days=(config.REPORT_WEEKDAY,), name="report")
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
