"""Telegram-бот: прогнозы футбольных матчей. Запуск: python bot.py"""
from __future__ import annotations

import asyncio
from html import escape
import logging
import re
import time
STARTED = time.time()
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
import alerts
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
    extra = [InlineKeyboardButton(label, callback_data=d) for label, d in (
        ("✍️ Мой коэффициент", cb("my", league, home, away, f"{hx}/{ax}")),
        ("⏰ Напомнить за 2 ч", cb("rm", league, home, away))) if d]
    if extra:
        rows.append(extra)
    rows.append([InlineKeyboardButton("⚽ Все матчи лиги", callback_data=cb("m", league))])
    return InlineKeyboardMarkup(rows)


def kb_bets(bets: list[tuple[int, str]]) -> InlineKeyboardMarkup | None:
    """💵 Кнопки «Я поставил» под ✅-ставками."""
    btns = [[InlineKeyboardButton(f"💵 Я поставил: {label}", callback_data=f"bet|{sid}"),
             InlineKeyboardButton("🗑 Удалить", callback_data=f"del|{sid}")] for sid, label in bets[:5]]
    return InlineKeyboardMarkup(btns) if btns else None


def _bet_label(r: dict) -> str:
    return f"{r['kickoff'][8:10]}.{r['kickoff'][5:7]} {r['home']} — {r['away']}: {r['pick']} {r['odds']:.2f}"


async def do_mybets(update):
    rows = await asyncio.to_thread(journal.my_pending, update.effective_chat.id)
    if not rows:
        await send(update, "✍️ Несыгравших ставок через «Мой коэффициент» сейчас нет.")
        await do_settled_list(update)
        return
    lines = ["✍️ <b>Ваши ставки, которые ещё не сыграли</b>", ""]
    for r in rows:
        lines.append(f"• {escape(_bet_label(r))}" + (f" у {escape(r['book'])}" if r["book"] else ""))
    lines += ["", "Ошиблись с коэффициентом? Нажмите 🗑 под нужной ставкой — она исчезнет из дневника, "
                  "и банк её не учтёт. Потом можно прислать правильный коэффициент через «✍️ Мой коэффициент»."]
    btns = [[InlineKeyboardButton(f"🗑 {_bet_label(r)}"[:60], callback_data=f"del|{r['id']}")] for r in rows[:20]]
    await send(update, "\n".join(lines), InlineKeyboardMarkup(btns))
    await do_settled_list(update)


async def do_settled_list(update):
    rows = await asyncio.to_thread(journal.my_recent_settled, update.effective_chat.id)
    if not rows:
        return
    lines = ["🏁 <b>Сыгравшие ставки за последние 10 дней</b>", ""]
    for r in rows:
        lines.append(f"{'✅' if r['status'] == 'won' else '❌'} {escape(_bet_label(r))}"
                     + (f" у {escape(r['book'])}" if r["book"] else ""))
    lines += ["", "Если ставка попала в дневник по ошибке (такого коэффициента уже не было) — нажмите ↩️, "
                  "она не будет учитываться, а банк вернётся назад. Не аннулируйте ставки просто потому, "
                  "что они проиграли — иначе дневник будет врать."]
    btns = [[InlineKeyboardButton(f"↩️ {_bet_label(r)}"[:60], callback_data=f"vd|{r['id']}")] for r in rows[:15]]
    await send(update, "\n".join(lines), InlineKeyboardMarkup(btns))


def kb_morning(chosen: list[str]) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(("✅ " if k in chosen else "▫️ ") + info.get("short", info["name"]),
                                 callback_data=f"mo|{k}")
            for k, info in data.LEAGUES.items() if k in pinnacle.SPORTS]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton("🔕 Выключить шпаргалку", callback_data="mo|off")])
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
⏰ Под прогнозом — «Напомнить за 2 ч»: бот пришлёт свежую шпаргалку перед матчем.
☀️ /morning — каждое утро матчи дня и пороги «Value от» по выбранным лигам.
🔔 Бот сам присылает: 🔥 резкое движение линии, 🆓 «обратите внимание», 🏁 итоги ваших ставок (/alerts).
💵 Под ✅-ставкой — «Я поставил»: бот посчитает вашу реальную прибыль в гривнах (в 📒 Дневнике).
🗑 Ошиблись с коэффициентом? /mybets — список ваших ставок, ошибочную можно удалить (↩️ — даже уже сыгравшую). Или просто пришлите правильный коэффициент на тот же исход — бот исправит запись.
👀 Слежка не записывает ставку сама: проверьте коэффициент в конторе и нажмите «✅ … ещё есть — записать».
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


async def do_bank(update, arg: str = "", confirmed: bool = False):
    chat_id = update.effective_chat.id
    digits = re.sub(r"[^\d]", "", arg.split(".")[0].split(",")[0])
    info = await asyncio.to_thread(journal.bank_info, chat_id)
    if not digits:
        now = await asyncio.to_thread(journal.bank_text, chat_id) if info else "Банк пока не указан."
        await send(update, f"{now}\n\n{BANK_HELP}")
        return
    amount = float(digits)
    # банк уже «живёт» (были ставки) — не сбрасываем случайно, спросим
    if info and (info["n"] or info["in_play"]) and not confirmed:
        now = await asyncio.to_thread(journal.bank_text, chat_id)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            f"🔄 Начать заново с {amount:,.0f} грн".replace(",", " "), callback_data=f"bk|{int(amount)}")]])
        await send(update, f"{now}\n\nНачать условный банк заново с <b>{amount:,.0f} грн</b>? ".replace(",", " ")
                   .replace(now.replace(",", " "), now) +
                   "Текущий результат обнулится (дневник ставок останется).", markup)
        return
    await asyncio.to_thread(journal.set_bank, chat_id, amount)
    if amount <= 0:
        await send(update, "💰 Банк выключен: ставка снова будет только в % банка.")
        return
    ex = max(1, round(amount * 0.02))
    await send(update, f"💰 Банк: <b>{amount:,.0f} грн</b> ✅\n".replace(",", " ") +
               f"Теперь рядом со ставкой будет сумма в гривнах. Например, ставка 2% банка — это <b>{ex} грн</b>.\n"
               "Это <b>условный банк</b>: каждая ✅-ставка через «✍️ Мой коэффициент» ставится из него "
               "по совету бота, а после матча банк растёт или уменьшается. Посмотреть — /bank\n"
               "<i>Больше этой суммы на одну ставку не ставьте, даже если очень хочется.</i>")


async def do_real_stake(update, signal_id: int, amount: float):
    r = await asyncio.to_thread(journal.set_real_stake, signal_id, amount if amount > 0 else None)
    if not r:
        await send(update, "⚠️ Не нашёл эту ставку в дневнике.")
    elif amount <= 0:
        await send(update, f"💵 Убрал реальную ставку: {r['pick']} @ {r['odds']:.2f} снова только учебная.")
    else:
        await send(update, f"💵 Записал реальную ставку: <b>{escape(r['home'])} — {escape(r['away'])}</b>, "
                           f"{r['pick']} @ {r['odds']:.2f} — <b>{amount:.0f} грн</b>.\n"
                           f"Если сыграет: +{amount * (r['odds'] - 1):.0f} грн, если нет: −{amount:.0f} грн.\n"
                           "<i>Итог по реальным ставкам — в 📒 Дневнике, раздел «💵 Ваши реальные ставки».</i>")


async def ask_real_stake(update, context, signal_id: int):
    rows = await asyncio.to_thread(journal.get_signal, signal_id)
    if not rows:
        await send(update, "⚠️ Не нашёл эту ставку в дневнике.")
        return
    context.chat_data["bet"] = {"id": signal_id, "ts": time.time()}
    bank = await asyncio.to_thread(journal.get_bank, update.effective_chat.id)
    import value
    hint = (f"\nБот советует около <b>{max(1, round(bank * value.stake(rows['p'], rows['odds'])))} грн</b> "
            "(по вашему банку)." if bank and rows.get("p") else "\nСовет: не больше 2–3% вашего банка (/bank).")
    await send(update, f"💵 {rows['pick']} @ {rows['odds']:.2f} — сколько гривен поставили? Напишите число, "
                       f"например <b>40</b>.{hint}")


async def do_morning(update, context):
    chat_id = update.effective_chat.id
    cur = await asyncio.to_thread(journal.get_pref, chat_id, "morning")
    chosen = cur.split(",") if cur else []
    state = (f"Сейчас включена: {', '.join(data.LEAGUES[k].get('short', data.LEAGUES[k]['name']) for k in chosen if k in data.LEAGUES)}"
             if chosen else "Сейчас выключена.")
    await send(update, f"☀️ <b>Утренняя шпаргалка</b> — каждый день в {config.MORNING_HOUR}:00: матчи дня и пороги "
                       f"«Value у вашего букмекера от».\n{state}\n\nНажмите на лиги, которые хотите получать. "
                       f"<i>На бесплатном ключе The Odds API — не больше {config.MORNING_MAX_LEAGUES} лиг в день "
                       "(только те, где сегодня есть матчи).</i>", kb_morning(chosen))


async def do_alerts(update, arg: str = ""):
    chat_id = update.effective_chat.id
    a = arg.strip().lower()
    if a in ("off", "выкл", "нет", "0"):
        await asyncio.to_thread(journal.set_pref, chat_id, "alerts", "off")
    elif a in ("on", "вкл", "да", "1"):
        await asyncio.to_thread(journal.set_pref, chat_id, "alerts", None)
    on = await asyncio.to_thread(journal.get_pref, chat_id, "alerts") != "off"
    await send(update, "🔔 <b>Автосигналы</b> — бот сам присылает, без вашего запроса:\n"
                       "🔥 резкое движение линии Pinnacle (профи ставят или вышла новость);\n"
                       "🆓 «обратите внимание»: где-то дают коэффициент выше честного (бесплатные данные);\n"
                       "🏁 итоги матчей по вашим ставкам сразу после игры.\n\n"
                       f"Сейчас: <b>{'включены ✅' if on else 'выключены 🔕'}</b>\n"
                       f"{'Выключить: /alerts off' if on else 'Включить: /alerts on'}")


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
async def cmd_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_alerts(update, " ".join(context.args))


@restricted
async def cmd_morning(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_morning(update, context)


@restricted
async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_watch(update)


def code_version() -> str:
    """Версия кода на сервере: короткий номер коммита и его время (без вызова git — читаем .git напрямую)."""
    import datetime as _dt
    import pathlib
    root = pathlib.Path(__file__).resolve().parent / ".git"
    try:
        head = (root / "HEAD").read_text().strip()
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1]
            f = root / ref
            if f.exists():
                sha = f.read_text().strip()
            else:  # ссылка упакована в packed-refs
                sha = next(line.split()[0] for line in (root / "packed-refs").read_text().splitlines()
                           if line.endswith(" " + ref))
        else:
            sha = head
        when = _dt.datetime.fromtimestamp((root / "FETCH_HEAD").stat().st_mtime, ZoneInfo(config.TIMEZONE)) \
            if (root / "FETCH_HEAD").exists() else None
        return sha[:7] + (f" (проверял GitHub: {when:%d.%m %H:%M})" if when else "")
    except Exception:  # noqa: BLE001
        return "неизвестна"


@restricted
async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, f"🔧 Версия бота: <code>{escape(code_version())}</code>\n"
                       f"Запущен: {dt.datetime.fromtimestamp(STARTED, ZoneInfo(config.TIMEZONE)):%d.%m %H:%M} (по Киеву)")


@restricted
async def cmd_mybets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_mybets(update)


@restricted
async def cmd_journal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await run_job(update, journal.report, 7, update.effective_chat.id)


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


async def broadcast(context: ContextTypes.DEFAULT_TYPE, text: str, auto: bool = False) -> None:
    """Разослать всем подписчикам. auto=True — автосигналы (🔥🆓🏁), их можно выключить командой /alerts."""
    off = {c for c, v in await asyncio.to_thread(journal.chats_with, "alerts") if v == "off"} if auto else set()
    for chat_id in await asyncio.to_thread(journal.chats):
        if chat_id in off:
            continue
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
    for chat_id, text, bets in found:
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {label} ещё есть — записать",
                                                             callback_data=f"wrec|{wid}")] for wid, label in bets[:5]]) \
                if bets else None
            await context.bot.send_message(chat_id, await asyncio.to_thread(journal.with_uah, text, chat_id),
                                           parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не отправил слежку в %s: %s", chat_id, exc)


async def job_remind(context: ContextTypes.DEFAULT_TYPE):
    """⏰ За 2 часа до матча — свежий прогноз и шпаргалка тем, кто нажал «Напомнить»."""
    try:
        due = await asyncio.to_thread(myodds.due_reminders)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка напоминаний")
        return
    for r in due:
        def build(r=r):
            try:
                pinnacle.lines(r["league"], ttl=1)  # свежая линия Pinnacle перед матчем
            except Exception as exc:  # noqa: BLE001
                log.info("Напоминание: Pinnacle %s: %s", r["league"], exc)
            return service.predict(r["league"], r["home"], r["away"])
        try:
            text, league, home, away, adj = await asyncio.to_thread(build)
            text = (f"⏰ <b>Скоро матч!</b> Начало в {r['kickoff'][11:]}.\n"
                    "Сверьте коэффициенты вашей конторы со строкой «Value у вашего букмекера от».\n\n" + text)
            await context.bot.send_message(r["chat_id"], await asyncio.to_thread(journal.with_uah, text, r["chat_id"]),
                                           parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                           reply_markup=kb_prediction(league, home, away, adj))
        except Exception:  # noqa: BLE001
            log.exception("Не отправил напоминание %s", r)


async def job_morning(context: ContextTypes.DEFAULT_TYPE):
    """☀️ Утренняя шпаргалка по выбранным лигам."""
    cache: dict[str, str | None] = {}
    for chat_id, leagues in await asyncio.to_thread(journal.chats_with, "morning"):
        if not leagues:
            continue
        try:
            if leagues not in cache:
                cache[leagues] = await asyncio.to_thread(pinnacle.text_today, leagues.split(","),
                                                         config.MORNING_MAX_LEAGUES)
            text = cache[leagues]
            if text:
                await context.bot.send_message(chat_id, await asyncio.to_thread(journal.with_uah, text, chat_id),
                                               parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001
            log.exception("Не отправил шпаргалку в %s", chat_id)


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
        rows = await asyncio.to_thread(journal.settle)
    except Exception:  # noqa: BLE001
        log.exception("Дневник: ошибка при проверке результатов")
        return
    if not rows:
        return
    # 🏁 итоги сыгранных ставок — каждому со своим банком (для суммы в гривнах)
    off = {c for c, v in await asyncio.to_thread(journal.chats_with, "alerts") if v == "off"}
    for chat_id in await asyncio.to_thread(journal.chats):
        if chat_id in off:
            continue
        bank = await asyncio.to_thread(journal.get_bank, chat_id)
        try:
            await context.bot.send_message(chat_id, journal.format_settled(rows, bank, chat_id), parse_mode=ParseMode.HTML)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не отправил итоги в %s: %s", chat_id, exc)


async def job_moves(context: ContextTypes.DEFAULT_TYPE):
    """🔥 Раз в час: не было ли резкого движения линии Pinnacle (кредиты не тратит)."""
    try:
        text = await asyncio.to_thread(alerts.moves)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка поиска движения линии")
        return
    if text:
        await broadcast(context, text, auto=True)


async def job_refresh(context: ContextTypes.DEFAULT_TYPE):
    """🔥 Днём ещё раз взять линию Pinnacle по лигам из утренней шпаргалки — чтобы увидеть движение за день."""
    leagues = sorted({k for _, v in await asyncio.to_thread(journal.chats_with, "morning") for k in v.split(",") if k})
    try:
        await asyncio.to_thread(alerts.refresh, leagues[:config.MORNING_MAX_LEAGUES])
    except Exception:  # noqa: BLE001
        log.exception("Ошибка дневного обновления линии")
    await job_moves(context)


async def job_free(context: ContextTypes.DEFAULT_TYPE):
    """🆓 Value по бесплатным данным football-data (без кредитов The Odds API)."""
    try:
        text = await asyncio.to_thread(alerts.free_scan)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка бесплатных сигналов")
        return
    if text:
        await broadcast(context, text, auto=True)


async def job_report(context: ContextTypes.DEFAULT_TYPE):
    await job_settle(context)
    for chat_id in await asyncio.to_thread(journal.chats):
        try:
            text = await asyncio.to_thread(journal.report, 7, chat_id)
            await context.bot.send_message(chat_id, await asyncio.to_thread(journal.with_uah, text, chat_id),
                                           parse_mode=ParseMode.HTML)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не отправил отчёт в %s: %s", chat_id, exc)


@restricted
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # убираем невидимые символы, которые бывают при копировании («/tuning» из чужого сообщения)
    text = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", update.effective_message.text or "").strip()
    league = current_league(context)
    if text.startswith("/"):  # команда, которую Telegram не распознал как команду
        cmd = text[1:].split()[0].split("@")[0].lower() if len(text) > 1 else ""
        arg = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
        slash = {"bank": lambda: do_bank(update, arg), "watch": lambda: do_watch(update),
                 "alerts": lambda: do_alerts(update, arg),
                 "morning": lambda: do_morning(update, context),
                 "tuning": lambda: do_tuning(update), "pinnacle": lambda: run_job(update, pinnacle.text_league, league), "journal": lambda: run_job(update, journal.report, 7, update.effective_chat.id),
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
        BTN_JOURNAL: lambda: run_job(update, journal.report, 7, update.effective_chat.id),
    }
    if text in menu:
        context.chat_data.pop("my", None)
        context.chat_data.pop("bet", None)
        await menu[text]()
        return
    bet = context.chat_data.get("bet")
    if bet and time.time() - bet["ts"] < MY_TTL:
        m = re.match(r"^(\d+(?:[.,]\d+)?)\s*(?:грн|uah|₴)?$", text.lower())
        if m:
            context.chat_data.pop("bet", None)
            await do_real_stake(update, bet["id"], float(m.group(1).replace(",", ".")))
            return
        context.chat_data.pop("bet", None)
    m = re.match(r"(?i)^(?:банк|bank)\s*(\d[\d\s.,]*)?\s*(?:грн|uah)?$", text)
    if m:
        await do_bank(update, m.group(1) or "")
        return
    my = context.chat_data.get("my")
    if my and time.time() - my["ts"] < MY_TTL:
        if myodds.parse(text)[0]:
            await run_job(update, myodds.check, my["league"], my["home"], my["away"], my["adj"], text,
                          update.effective_chat.id, keyboard=lambda r: kb_bets(r[1]))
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
    elif kind == "del" and len(parts) == 2 and parts[1].isdigit():
        r = await asyncio.to_thread(journal.get_signal, int(parts[1]))
        if not r or r["source"] != "my" or r["status"] != "pending":
            await send(update, "Эту ставку уже нельзя удалить: её нет или матч уже сыгран.")
        else:
            await send(update, f"🗑 Удалить ставку <b>{escape(_bet_label(r))}</b> из дневника?",
                       InlineKeyboardMarkup([[InlineKeyboardButton("Да, удалить", callback_data=f"delx|{r['id']}"),
                                              InlineKeyboardButton("Нет", callback_data="delno")]]))
    elif kind == "delx" and len(parts) == 2 and parts[1].isdigit():
        r = await asyncio.to_thread(journal.delete_signal, int(parts[1]), update.effective_chat.id)
        text = (f"🗑 Удалил: <b>{escape(_bet_label(r))}</b>. В банке и дневнике её больше нет.\n"
                "Правильный коэффициент можно прислать через «✍️ Мой коэффициент» в прогнозе матча."
                if r else "Эту ставку уже нельзя удалить: её нет или матч уже сыгран.")
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001
            await send(update, text)
    elif kind == "vd" and len(parts) == 2 and parts[1].isdigit():
        r = await asyncio.to_thread(journal.get_signal, int(parts[1]))
        if not r or r["source"] != "my" or r["status"] not in ("won", "lost"):
            await send(update, "Эту ставку нельзя аннулировать.")
        else:
            await send(update, f"↩️ Аннулировать ставку <b>{escape(_bet_label(r))}</b> "
                               f"({'выиграла' if r['status'] == 'won' else 'проиграла'})?\n"
                               "Она пропадёт из статистики, банк вернётся к сумме до неё.",
                       InlineKeyboardMarkup([[InlineKeyboardButton("Да, аннулировать", callback_data=f"vdx|{r['id']}"),
                                              InlineKeyboardButton("Нет", callback_data="delno")]]))
    elif kind == "vdx" and len(parts) == 2 and parts[1].isdigit():
        r = await asyncio.to_thread(journal.void_signal, int(parts[1]), update.effective_chat.id)
        if r:
            text = f"↩️ Аннулировал: <b>{escape(_bet_label(r))}</b>."
            if "bank_after" in r:
                text += f"\n💰 Банк: {r['bank_before']:,.0f} → {r['bank_after']:,.0f} грн".replace(",", " ")
        else:
            text = "Эту ставку нельзя аннулировать: её нет или она уже аннулирована."
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001
            await send(update, text)
    elif kind == "wrec" and len(parts) == 2 and parts[1].isdigit():
        await run_job(update, myodds.confirm_watch, int(parts[1]), update.effective_chat.id,
                      keyboard=lambda r: kb_bets(r[1]))
    elif kind == "delno":
        try:
            await q.edit_message_text("Хорошо, ставку оставил.")
        except Exception:  # noqa: BLE001
            pass
    elif kind == "bet" and len(parts) == 2 and parts[1].isdigit():
        await ask_real_stake(update, context, int(parts[1]))
    elif kind == "rm" and len(parts) == 4:
        await run_job(update, myodds.add_reminder, update.effective_chat.id, parts[1], parts[2], parts[3])
    elif kind == "mo" and len(parts) == 2:
        chat_id = update.effective_chat.id
        cur = await asyncio.to_thread(journal.get_pref, chat_id, "morning")
        chosen = cur.split(",") if cur else []
        if parts[1] == "off":
            chosen = []
        elif parts[1] in chosen:
            chosen.remove(parts[1])
        elif parts[1] in data.LEAGUES:
            chosen.append(parts[1])
        await asyncio.to_thread(journal.set_pref, chat_id, "morning", ",".join(chosen) or None)
        if parts[1] == "off" or not chosen:
            await send(update, "🔕 Утренняя шпаргалка выключена. Включить — /morning")
        else:
            try:
                await q.edit_message_reply_markup(kb_morning(chosen))
            except Exception:  # noqa: BLE001
                pass
    elif kind == "bk" and len(parts) == 2 and parts[1].isdigit():
        await do_bank(update, parts[1], confirmed=True)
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
        BotCommand("mybets", "Мои ✍️-ставки: посмотреть и удалить ошибочную"),
        BotCommand("morning", "Утренняя шпаргалка на матчи дня"),
        BotCommand("alerts", "Автосигналы: 🔥 движение линии, 🆓, итоги"),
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
    app.add_handler(CommandHandler(["mybets", "undo"], cmd_mybets))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("morning", cmd_morning))
    app.add_handler(CommandHandler("alerts", cmd_alerts))
    app.add_handler(CommandHandler("tuning", restricted(lambda u, c: do_tuning(u))))
    app.add_handler(CommandHandler("pinnacle", restricted(
        lambda u, c: run_job(u, pinnacle.text_league, current_league(c)))))
    app.add_handler(CallbackQueryHandler(on_button))

    jq = app.job_queue
    jq.run_repeating(job_scan, interval=3 * 3600, first=90, name="scan")
    jq.run_repeating(job_settle, interval=30 * 60, first=300, name="settle")
    jq.run_repeating(job_moves, interval=3600, first=500, name="moves")
    jq.run_repeating(job_free, interval=6 * 3600, first=900, name="free")
    jq.run_daily(job_refresh, time=dt.time(config.MOVES_HOUR, 0, tzinfo=ZoneInfo(config.TIMEZONE)), name="refresh")
    jq.run_repeating(job_watch, interval=3600, first=240, name="watch")
    jq.run_repeating(job_remind, interval=600, first=60, name="remind")
    jq.run_daily(job_morning, time=dt.time(config.MORNING_HOUR, 0, tzinfo=ZoneInfo(config.TIMEZONE)), name="morning")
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
