"""Дневник сигналов: бот записывает свои value-сигналы, сам проверяет результаты и считает прибыль.

Ставка в дневнике всегда условная — 1 единица по коэффициенту на момент первого сигнала.

Закрытие линии (CLV): бот запоминает последний коэффициент перед матчем (а для топ-лиг берёт
коэффициент закрытия из football-data.co.uk) и сравнивает с коэффициентом сигнала. Если линия
после сигналов в среднем падает — рынок «соглашается» с ботом: это самый быстрый признак перевеса.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from html import escape

import pandas as pd

import config
import data
import service
import tuning
import value

log = logging.getLogger(__name__)
DB = config.CACHE_DIR / "journal.sqlite3"


def _db() -> sqlite3.Connection:
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY,
        created TEXT NOT NULL,
        league TEXT NOT NULL,
        kickoff TEXT NOT NULL,
        home TEXT NOT NULL,
        away TEXT NOT NULL,
        market TEXT NOT NULL,
        pick TEXT NOT NULL,
        odds REAL NOT NULL,
        p REAL, p_model REAL, p_market REAL, edge REAL,
        status TEXT NOT NULL DEFAULT 'pending',   -- pending / won / lost / void
        score TEXT,
        profit REAL,
        UNIQUE (league, kickoff, home, away, pick)
    );
    CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY, created TEXT);
    CREATE TABLE IF NOT EXISTS bank (chat_id INTEGER PRIMARY KEY, amount REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS prefs (chat_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT,
                                      PRIMARY KEY (chat_id, key));
    CREATE TABLE IF NOT EXISTS reminders (              -- ⏰ напоминание за 2 часа до матча
        id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        league TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL,
        kickoff TEXT NOT NULL,                          -- 'YYYY-MM-DD HH:MM' по Киеву
        status TEXT NOT NULL DEFAULT 'active',          -- active / sent / expired
        UNIQUE (chat_id, league, home, away)
    );
    CREATE TABLE IF NOT EXISTS watches (                -- 👀 слежка за коэффициентом пользователя
        id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        league TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL,
        adj TEXT NOT NULL DEFAULT '0/0',
        pick TEXT NOT NULL, odds REAL NOT NULL, book TEXT,
        kickoff TEXT NOT NULL,                          -- 'YYYY-MM-DD HH:MM' по Киеву
        created TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',          -- active / done / expired
        UNIQUE (chat_id, league, home, away, pick)
    );
    """)
    cols = {r[1] for r in c.execute("PRAGMA table_info(signals)")}
    for col in ("last_odds", "close_odds"):  # добавлены позже — дописываем в старую базу
        if col not in cols:
            c.execute(f"ALTER TABLE signals ADD COLUMN {col} REAL")
    if "source" not in cols:  # 'model' — сигнал модели, 'pinnacle' — коэффициент выше честной линии Pinnacle
        c.execute("ALTER TABLE signals ADD COLUMN source TEXT DEFAULT 'model'")
    if "book" not in cols:
        c.execute("ALTER TABLE signals ADD COLUMN book TEXT")
    if "real_stake" not in cols:  # 💵 реальная ставка пользователя в гривнах (NULL — только учебная запись)
        c.execute("ALTER TABLE signals ADD COLUMN real_stake REAL")
    if "chat_id" not in cols:  # чей это ✍️-сигнал и условная ставка из его банка
        c.execute("ALTER TABLE signals ADD COLUMN chat_id INTEGER")
        c.execute("ALTER TABLE signals ADD COLUMN v_stake REAL")
    bcols = {r[1] for r in c.execute("PRAGMA table_info(bank)")}
    if "start" not in bcols:  # amount — текущий условный банк, start — с чего начинали
        c.execute("ALTER TABLE bank ADD COLUMN start REAL")
        c.execute("ALTER TABLE bank ADD COLUMN started TEXT")
        c.execute("UPDATE bank SET start=amount, started='2000-01-01'")
        # несыгранные ✍️-ставки, записанные до появления условного банка, — в банк единственного пользователя
        banks = c.execute("SELECT chat_id, amount FROM bank").fetchall()
        if len(banks) == 1:
            chat, amount = banks[0][0], banks[0][1]
            for r in c.execute("SELECT id, p, odds FROM signals WHERE source='my' AND status='pending' "
                               "AND chat_id IS NULL").fetchall():
                st = max(1, round(amount * round(value.stake(r[1], r[2]) * 100, 1) / 100)) if r[1] else None
                c.execute("UPDATE signals SET chat_id=?, v_stake=? WHERE id=?", (chat, st, r[0]))
        c.commit()
    return c


# какой колонке коэффициентов соответствует исход
PICK_COL = {pick: col for _, outcomes in value.MARKETS for pick, _, col in outcomes}


MARK = {"pinnacle": "🎯", "my": "✍️"}  # значок источника сигнала в отчёте


def _valid(o) -> bool:
    try:
        return o is not None and o == o and float(o) > 1.0
    except (TypeError, ValueError):
        return False


# ---------- подписчики на отчёт ----------

def add_chat(chat_id: int) -> None:
    with closing(_db()) as c, c:
        c.execute("INSERT OR IGNORE INTO chats VALUES (?, ?)", (chat_id, datetime.now().isoformat()))


def chats() -> list[int]:
    with closing(_db()) as c:
        return [r[0] for r in c.execute("SELECT chat_id FROM chats")]


# ---------- банк (для ставки в гривнах) ----------

def set_bank(chat_id: int, amount: float) -> None:
    """Начать условный банк заново с суммы amount (0 — выключить)."""
    with closing(_db()) as c, c:
        if amount > 0:
            c.execute("INSERT OR REPLACE INTO bank (chat_id, amount, start, started) VALUES (?, ?, ?, ?)",
                      (chat_id, amount, amount, datetime.now().isoformat(timespec="seconds")))
        else:
            c.execute("DELETE FROM bank WHERE chat_id=?", (chat_id,))


def bank_info(chat_id: int) -> dict | None:
    """Условный банк: amount — сейчас, start — было, in_play — стоит на несыгранных ✍️-ставках, n — сыграно."""
    with closing(_db()) as c:
        b = c.execute("SELECT * FROM bank WHERE chat_id=?", (chat_id,)).fetchone()
        if not b:
            return None
        started = b["started"] or ""
        in_play = c.execute("SELECT COALESCE(SUM(COALESCE(real_stake, v_stake)), 0) FROM signals "
                            "WHERE chat_id=? AND status='pending' AND created >= ?", (chat_id, started)).fetchone()[0]
        n, won = c.execute("SELECT COUNT(*), COALESCE(SUM(status='won'), 0) FROM signals WHERE chat_id=? "
                           "AND status IN ('won','lost') AND COALESCE(real_stake, v_stake) > 0 AND created >= ?",
                           (chat_id, started)).fetchone()
    return {"amount": b["amount"], "start": b["start"] or b["amount"], "started": started,
            "in_play": in_play, "n": n, "won": won}


def bank_text(chat_id: int) -> str:
    b = bank_info(chat_id)
    if not b:
        return ""
    diff = b["amount"] - b["start"]
    sign = "🟢" if diff > 0 else "🔴" if diff < 0 else "⚪"
    lines = [f"💰 <b>Условный банк: {b['amount']:,.0f} грн</b>".replace(",", " "),
             (f"Начинали с {b['start']:,.0f} грн".replace(",", " ") +
              (f" ({b['started'][8:10]}.{b['started'][5:7]})" if b["started"] > "2001" else "") +
              f": {sign} {diff:+,.0f} грн ".replace(",", " ") + f"({diff / b['start'] * 100:+.1f}%)")]
    if b["n"]:
        lines.append(f"Сыграно ставок: {b['n']}, выиграно {b['won']}")
    if b["in_play"]:
        lines.append(f"Сейчас в игре: {b['in_play']:.0f} грн (ещё не сыгравшие ставки)")
    return "\n".join(lines)


def get_bank(chat_id: int | None) -> float | None:
    if chat_id is None:
        return None
    try:
        with closing(_db()) as c:
            r = c.execute("SELECT amount FROM bank WHERE chat_id=?", (chat_id,)).fetchone()
    except sqlite3.Error:
        return None
    return r[0] if r else None


_STAKE_RE = re.compile(r"ставка ~(\d+(?:\.\d+)?)% банка(?! ≈)")


def with_uah(text: str, chat_id: int | None) -> str:
    """«ставка ~1.8% банка» -> «ставка ~1.8% банка ≈ 36 грн», если пользователь указал банк (/bank)."""
    bank = get_bank(chat_id) if "% банка" in text else None
    if not bank:
        return text
    return _STAKE_RE.sub(lambda m: f"{m.group(0)} ≈ <b>{max(1, round(bank * float(m.group(1)) / 100))} грн</b>", text)


# ---------- настройки чата ----------

def set_pref(chat_id: int, key: str, value: str | None) -> None:
    with closing(_db()) as c, c:
        if value is None:
            c.execute("DELETE FROM prefs WHERE chat_id=? AND key=?", (chat_id, key))
        else:
            c.execute("INSERT OR REPLACE INTO prefs VALUES (?, ?, ?)", (chat_id, key, value))


def get_pref(chat_id: int, key: str) -> str | None:
    with closing(_db()) as c:
        r = c.execute("SELECT value FROM prefs WHERE chat_id=? AND key=?", (chat_id, key)).fetchone()
    return r[0] if r else None


def chats_with(key: str) -> list[tuple[int, str]]:
    with closing(_db()) as c:
        return [(r[0], r[1]) for r in c.execute("SELECT chat_id, value FROM prefs WHERE key=?", (key,))]


# ---------- 💵 реальные ставки ----------

def get_signal(signal_id: int) -> dict | None:
    with closing(_db()) as c:
        r = c.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
    return dict(r) if r else None


def my_pending(chat_id: int) -> list[dict]:
    """Ещё не сыгравшие ✍️-ставки этого чата."""
    with closing(_db()) as c:
        rows = c.execute("SELECT * FROM signals WHERE source='my' AND status='pending' AND "
                         "(chat_id=? OR chat_id IS NULL) ORDER BY kickoff, id", (chat_id,)).fetchall()
    return [dict(r) for r in rows]


def delete_signal(signal_id: int, chat_id: int) -> dict | None:
    """Удалить ошибочную ✍️-ставку (только свою и ещё не сыгравшую). Банк не трогаем: он меняется лишь после матча."""
    with closing(_db()) as c, c:
        r = c.execute("SELECT * FROM signals WHERE id=? AND source='my' AND status='pending' AND "
                      "(chat_id=? OR chat_id IS NULL)", (signal_id, chat_id)).fetchone()
        if r:
            c.execute("DELETE FROM signals WHERE id=?", (signal_id,))
    return dict(r) if r else None


def my_recent_settled(chat_id: int, days: int = 10) -> list[dict]:
    """Сыгравшие ✍️-ставки за последние дни (их можно аннулировать, если записаны по ошибке)."""
    since = (_now() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    with closing(_db()) as c:
        rows = c.execute("SELECT * FROM signals WHERE source='my' AND status IN ('won','lost') AND kickoff >= ? "
                         "AND (chat_id=? OR chat_id IS NULL) ORDER BY kickoff DESC, id DESC", (since, chat_id)).fetchall()
    return [dict(r) for r in rows]


def void_signal(signal_id: int, chat_id: int) -> dict | None:
    """Аннулировать сыгравшую ✍️-ставку: в статистике её не будет, банк откатывается назад."""
    with closing(_db()) as c, c:
        s = c.execute("SELECT * FROM signals WHERE id=? AND source='my' AND status IN ('won','lost') AND "
                      "(chat_id=? OR chat_id IS NULL)", (signal_id, chat_id)).fetchone()
        if not s:
            return None
        row = dict(s)
        stake = s["real_stake"] or s["v_stake"]
        b = c.execute("SELECT amount, started FROM bank WHERE chat_id=?", (chat_id,)).fetchone() if stake else None
        if b and s["created"] >= (b["started"] or ""):
            delta = stake * (s["odds"] - 1) if s["status"] == "won" else -stake
            c.execute("UPDATE bank SET amount=? WHERE chat_id=?", (b["amount"] - delta, chat_id))
            row.update(bank_before=b["amount"], bank_after=b["amount"] - delta)
        c.execute("UPDATE signals SET status='void', profit=0 WHERE id=?", (signal_id,))
    return row


def set_real_stake(signal_id: int, amount: float | None) -> dict | None:
    with closing(_db()) as c, c:
        c.execute("UPDATE signals SET real_stake=? WHERE id=?", (amount, signal_id))
        r = c.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
    return dict(r) if r else None


def _real_lines(closed, pending) -> list[str]:
    real = [r for r in closed if r["real_stake"]]
    wait = [r for r in pending if r["real_stake"]]
    if not real and not wait:
        return []
    lines = ["", "<b>💵 Ваши реальные ставки</b>"]
    if real:
        staked = sum(r["real_stake"] for r in real)
        won = sum(r["status"] == "won" for r in real)
        profit = sum(r["real_stake"] * (r["odds"] - 1) if r["status"] == "won" else -r["real_stake"] for r in real)
        sign = "🟢" if profit > 0 else "🔴" if profit < 0 else "⚪"
        lines.append(f"Сыграно {len(real)}, выиграно {won}. Поставлено {staked:.0f} грн, "
                     f"итог {sign} <b>{profit:+.0f} грн</b> ({profit / staked * 100:+.1f}%)")
    if wait:
        lines.append(f"Ждут результата: {len(wait)} на {sum(r['real_stake'] for r in wait):.0f} грн")
    return lines


# ---------- запись сигналов ----------

def scan(days: int = 3) -> list[dict]:
    """Пройтись по ближайшим матчам всех лиг и записать новые value-сигналы. Возвращает новые сигналы."""
    new: list[dict] = []
    now = datetime.now().isoformat(timespec="seconds")
    with closing(_db()) as c, c:
        for league in data.LEAGUES:
            if data.LEAGUES[league].get("hidden"):
                continue
            try:
                model, _ = service.get(league)
                fx = data.load_fixtures(league, days=days)
            except Exception as exc:  # noqa: BLE001 — одна лига не должна ломать остальные
                log.warning("Дневник: пропускаю %s: %s", league, exc)
                continue
            for r in fx.itertuples():
                odds = {"oh": r.oh, "od": r.od, "oa": r.oa, "oo": r.oo, "ou": r.ou}
                # обновим «последний коэффициент» у уже записанных сигналов на этот матч
                for pick, col in PICK_COL.items():
                    if _valid(odds[col]):
                        c.execute("UPDATE signals SET last_odds=? WHERE status='pending' AND source IN ('model', 'my') AND "
                                  "league=? AND kickoff=? AND home=? AND away=? AND pick=?",
                                  (float(odds[col]), league, r.date.strftime("%Y-%m-%d"), r.home, r.away, pick))
                if r.home not in model.attack or r.away not in model.attack:
                    continue
                p = model.predict(r.home, r.away)
                for s in value.signals(p, odds, w=tuning.weight(league)):
                    if s["kind"] != "value":
                        continue
                    cur = c.execute(
                        "INSERT OR IGNORE INTO signals (created, league, kickoff, home, away, market, pick, "
                        "odds, p, p_model, p_market, edge, last_odds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now, league, r.date.strftime("%Y-%m-%d"), r.home, r.away, s["market"], s["pick"],
                         s["odds"], s["p"], s["p_model"], s["p_market"], s["edge"], s["odds"]))
                    if cur.rowcount:
                        new.append({**s, "league": league, "home": r.home, "away": r.away, "date": r.date,
                                    "time": getattr(r, "time", "")})
    if new:
        log.info("Дневник: записано новых сигналов: %d", len(new))
    return new


def format_new(signals: list[dict]) -> str:
    """Сообщение о новых сигналах для рассылки."""
    wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    lines = [f"🔔 <b>Новые сигналы ({len(signals)})</b>"]
    ordered = sorted(signals, key=lambda s: (s["date"], s["league"]))
    for s in ordered[:15]:  # не больше 15, чтобы сообщение влезло в лимит Telegram
        info = data.LEAGUES[s["league"]]
        t = s.get("time") or ""
        t = f" {t}" if t and t != "nan" else ""
        lines += ["", f"✅ <b>{escape(s['home'])} — {escape(s['away'])}</b>",
                  f"{info.get('short', info['name'])}, {wd[s['date'].weekday()]} {s['date']:%d.%m}{t}",
                  f"{s['pick']} @ {s['odds']:.2f} — перевес +{s['edge'] * 100:.0f}%, "
                  f"ставка ~{s['stake'] * 100:.1f}% банка"]
    if len(ordered) > 15:
        lines += ["", f"…и ещё {len(ordered) - 15} — смотрите кнопку 💰 Value в нужной лиге."]
    lines += ["", "<i>Ставка — подсказка в % от вашего игрового банка (¼ Келли, не больше "
              f"{config.MAX_STAKE * 100:.0f}%). Ставьте только то, что готовы потерять.</i>"]
    return "\n".join(lines)


def pin_scan(days: int = 3) -> list[dict]:
    """Поиск value против линии Pinnacle по всем лигам (только на платном тарифе The Odds API)."""
    import oddsapi
    import pinnacle
    if not oddsapi.enabled() or not oddsapi.paid_plan():
        return []
    new: list[dict] = []
    now = datetime.now().isoformat(timespec="seconds")
    limit = pd.Timestamp.now().normalize() + pd.Timedelta(days=days)
    leagues = list(pinnacle.SPORTS) + [k for k, v in data.LEAGUES.items() if v.get("odds_sport") and v.get("list_only")]
    with closing(_db()) as c, c:
        for league in leagues:
            try:
                df = pinnacle.lines(league, priority=False)
            except Exception as exc:  # noqa: BLE001
                log.warning("Pinnacle: пропускаю %s: %s", league, exc)
                continue
            for r in df.to_dict("records") if not df.empty else []:
                if r["date"] > limit:
                    continue
                ko = r["date"].strftime("%Y-%m-%d")
                for _, pick, k in pinnacle.OUTCOMES:  # свежая честная линия — для закрытия линии
                    p = r.get(f"p_{k}")
                    if p and p == p:
                        c.execute("UPDATE signals SET last_odds=? WHERE status='pending' AND source='pinnacle' AND "
                                  "league=? AND kickoff=? AND home=? AND away=? AND pick=?",
                                  (1 / p, league, ko, r["home"], r["away"], pick))
                for v in pinnacle.value_bets(r):
                    cur = c.execute(
                        "INSERT OR IGNORE INTO signals (created, league, kickoff, home, away, market, pick, odds, "
                        "p, p_model, p_market, edge, last_odds, source, book) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now, league, ko, r["home"], r["away"], v["market"], v["pick"], v["odds"], v["p"], None,
                         v["p"], v["edge"], v["fair"], "pinnacle", v["book"]))
                    if cur.rowcount:
                        import value as value_mod
                        new.append({**v, "league": league, "home": r["home"], "away": r["away"],
                                    "date": r["date"], "time": r["time"], "stake": value_mod.stake(v["p"], v["odds"])})
    if new:
        log.info("Pinnacle: новых сигналов: %d", len(new))
    return new


def format_pin(signals: list[dict]) -> str:
    wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    lines = [f"🎯 <b>Value против Pinnacle ({len(signals)})</b>"]
    for s in sorted(signals, key=lambda s: (s["date"], s["league"]))[:15]:
        info = data.LEAGUES[s["league"]]
        lines += ["", f"<b>{escape(s['home'])} — {escape(s['away'])}</b>",
                  f"{info.get('short', info['name'])}, {wd[s['date'].weekday()]} {s['date']:%d.%m} {s['time']}",
                  f"{s['pick']} @ {s['odds']:.2f} у {escape(s['book'])} — честный {s['fair']:.2f}, "
                  f"перевес +{s['edge'] * 100:.1f}%, ставка ~{s['stake'] * 100:.1f}% банка"]
    lines += ["", "<i>Коэффициенты меняются быстро — проверьте у букмекера перед ставкой. "
              "Если у вашего букмекера коэффициент тоже выше честного на 3%+, это value.</i>"]
    return "\n".join(lines)


# ---------- проверка результатов ----------

def _won(pick: str, hg: int, ag: int) -> bool:
    return {"П1": hg > ag, "Х": hg == ag, "П2": hg < ag,
            "ТБ 2.5": hg + ag >= 3, "ТМ 2.5": hg + ag <= 2}[pick]


GAME_LEN = pd.Timedelta(minutes=115)  # матч с перерывом и добавленным временем


def _fast_scores(league: str, wanted: list[tuple[str, str, str]] | None = None) -> pd.DataFrame:
    """Свежие результаты из The Odds API (football-data обновляется раз в 1–3 дня). 2 кредита.
    Обычно кэш 3 ч, но если наш матч уже должен был закончиться, а в кэше он ещё не окончен
    (запомнили счёт по ходу игры) — спрашиваем заново, не чаще раза в 15 минут."""
    import oddsapi
    import pinnacle
    sport = pinnacle.sport_of(league)
    if not sport or not oddsapi.enabled():
        return pd.DataFrame()
    import crossleague
    try:
        pool = pinnacle._team_pool(league)
    except Exception:  # noqa: BLE001
        pool = []

    def get(ttl, priority=False):
        df = oddsapi.scores(sport, ttl_hours=ttl, priority=priority, unfinished=True)
        if not df.empty:
            df["home"] = [crossleague.map_team(t, pool) or t for t in df["home"]]
            df["away"] = [crossleague.map_team(t, pool) or t for t in df["away"]]
        return df

    try:
        df = get(3)
        now = _now()
        ttl = None
        for home, away, day in wanted or []:
            m = df[(df["home"] == home) & (df["away"] == away)] if not df.empty else df
            if m.empty:
                if day >= (now - pd.Timedelta(days=1)).strftime("%Y-%m-%d"):
                    ttl = ttl or 1.0  # матча нет в ответе (кэш с утра?) — обновим, но не чаще раза в час
            elif not m["done"].any() and ((m["ko"] + GAME_LEN <= now) & (now <= m["ko"] + pd.Timedelta(hours=6))).any():
                ttl = 0.25  # по времени уже закончился, а в кэше ещё идёт — спросим заново (раз в 15 мин)
        if ttl:
            df = get(ttl, priority=True)
    except Exception as exc:  # noqa: BLE001
        log.info("Быстрые результаты %s: %s", league, exc)
        return pd.DataFrame()
    if df.empty:
        return df
    df = df[df["done"]].drop(columns=["done", "ko"])
    return df.dropna(subset=["hg", "ag"])


def _now() -> pd.Timestamp:
    """Сейчас по Киеву (сервер может жить в другом часовом поясе)."""
    return pd.Timestamp.now(tz=config.TIMEZONE).tz_localize(None)


def settle() -> list[dict]:
    """Проверить результаты сыгранных матчей. Возвращает закрытые сигналы (для уведомлений)."""
    today = _now().strftime("%Y-%m-%d")
    done: list[dict] = []
    now_h = _now().hour
    with closing(_db()) as c, c:
        # сегодняшние матчи — тоже: вечером результат может уже быть
        pending = c.execute("SELECT * FROM signals WHERE status='pending' AND kickoff <= ?", (today,)).fetchall()
        by_league: dict[str, pd.DataFrame] = {}
        for s in pending:
            if s["league"] not in by_league:
                try:
                    if data.LEAGUES.get(s["league"], {}).get("type") in ("elo", "cross"):
                        base = data.elo_results(s["league"])
                    else:
                        base = data.load_results(s["league"], n_seasons=1)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Дневник: нет результатов %s: %s", s["league"], exc)
                    base = pd.DataFrame()
                # для ставок «✍️» и «🎯» не ждём football-data: берём свежий счёт (только если матч уже мог закончиться)
                fresh = pd.DataFrame()
                mine = [p for p in pending if p["league"] == s["league"] and p["source"] in ("my", "pinnacle")
                        and (p["kickoff"] < today or now_h >= 15)]
                if mine:
                    fresh = _fast_scores(s["league"], sorted({(p["home"], p["away"], p["kickoff"]) for p in mine}))
                frames = [f[["date", "home", "away", "hg", "ag"] + [k for k in PICK_COL.values() if k in f.columns]]
                          for f in (base, fresh) if not f.empty]
                by_league[s["league"]] = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
            df = by_league[s["league"]]
            ko = pd.Timestamp(s["kickoff"])
            m = df[(df.get("home") == s["home"]) & (df.get("away") == s["away"]) &
                   (abs(df.get("date") - ko) <= pd.Timedelta(days=2))] if not df.empty else df
            if not m.empty:
                hg, ag = int(m.iloc[0]["hg"]), int(m.iloc[0]["ag"])
                won = _won(s["pick"], hg, ag)
                close = m.iloc[0].get(PICK_COL[s["pick"]])  # коэффициент закрытия (есть у топ-лиг)
                close = float(close) if _valid(close) else s["last_odds"]
                if s["source"] == "pinnacle":  # для сигналов Pinnacle закрытие — его честная линия перед матчем
                    close = s["last_odds"]
                c.execute("UPDATE signals SET status=?, score=?, profit=?, close_odds=? WHERE id=?",
                          ("won" if won else "lost", f"{hg}:{ag}", s["odds"] - 1 if won else -1.0, close, s["id"]))
                row = {**dict(s), "status": "won" if won else "lost", "score": f"{hg}:{ag}"}
                # 💰 условный банк: ставка из банка (реальная сумма, если пользователь её указал)
                stake = s["real_stake"] or s["v_stake"]
                b = c.execute("SELECT amount, started FROM bank WHERE chat_id=?", (s["chat_id"],)).fetchone() \
                    if s["chat_id"] and stake else None
                if b and s["created"] >= (b["started"] or ""):
                    after = b["amount"] + (stake * (s["odds"] - 1) if won else -stake)
                    c.execute("UPDATE bank SET amount=? WHERE chat_id=?", (after, s["chat_id"]))
                    row.update(bank_before=b["amount"], bank_after=after)
                done.append(row)
            elif ko < pd.Timestamp(today) - pd.Timedelta(days=7):  # матч перенесли / нет данных
                c.execute("UPDATE signals SET status='void', profit=0 WHERE id=?", (s["id"],))
    if done:
        log.info("Дневник: закрыто сигналов: %d", len(done))
    return done


def format_settled(rows: list[dict], bank: float | None = None, chat_id: int | None = None) -> str:
    """🏁 Итоги сыгранных ставок: сыграла / не сыграла, прибыль или убыток в гривнах."""
    who = {"my": "Ваша ставка", "pinnacle": "Сигнал 🎯", "model": "Сигнал бота 🤖"}
    blocks, real_total, units_total = [], 0.0, 0.0
    for r in sorted(rows, key=lambda r: r["kickoff"])[:20]:
        won = r["status"] == "won"
        odds = r["odds"]
        units = odds - 1 if won else -1.0
        units_total += units
        name = who.get(r.get("source"), "Ставка")
        head = f"✅ <b>{name} сыграла!</b>" if won else f"❌ <b>{name} не сыграла</b>"
        book = f" у {escape(r['book'])}" if r.get("book") else ""
        lines = [head, f"{escape(r['home'])} <b>{r['score']}</b> {escape(r['away'])}",
                 f"{r['pick']} @ {odds:.2f}{book}"]
        if r.get("real_stake"):
            st = r["real_stake"]
            res = st * (odds - 1) if won else -st
            real_total += res
            lines.append(f"💵 Поставили {st:.0f} грн → " +
                         (f"<b>прибыль +{res:.0f} грн</b> (вернётся {st * odds:.0f} грн)" if won
                          else f"<b>убыток −{st:.0f} грн</b>"))
        else:
            if r.get("v_stake"):
                st = r["v_stake"]
                hint = f"по совету бота это было бы {st:.0f} грн"
            elif bank and r.get("p"):
                st = max(1, round(bank * value.stake(r["p"], odds)))
                hint = f"по совету бота это было бы {st} грн"
            else:
                st, hint = 100, "если бы поставили 100 грн"
            res = st * (odds - 1) if won else -st
            lines.append(f"Учебная ставка (денег не ставили): {hint} → " +
                         (f"прибыль +{res:.0f} грн" if won else f"убыток −{st:.0f} грн"))
        if r.get("bank_after") is not None:
            lines.append(f"💰 Банк: {r['bank_before']:,.0f} → <b>{r['bank_after']:,.0f} грн</b>".replace(",", " "))
        blocks.append("\n".join(lines))
    out = [f"🏁 <b>Итоги матчей</b>", ""] + ["\n\n".join(blocks)]
    if len(rows) > 1 or real_total:
        out += ["", f"<b>Итого:</b> {units_total:+.2f} ед. (если ставить по 1 ед. на каждую)"
                + (f", реальные <b>{real_total:+.0f} грн</b>" if real_total else "")]
    if chat_id is not None and any(r.get("bank_after") is not None for r in rows):
        bt = bank_text(chat_id)
        if bt:
            out += ["", bt]
    out += ["", "<i>Одна ставка ничего не значит — смотрим итог на дистанции в 📒 Дневнике.</i>"]
    return "\n".join(out)


# ---------- отчёт ----------

def _summary(rows) -> str:
    n = len(rows)
    if not n:
        return "сигналов нет"
    wins = sum(r["status"] == "won" for r in rows)
    profit = sum(r["profit"] or 0 for r in rows)
    sign = "🟢" if profit > 0 else "🔴" if profit < 0 else "⚪"
    return (f"{n} сигн., угадано {wins} ({wins / n * 100:.0f}%), "
            f"{sign} {profit:+.2f} ед., ROI {profit / n * 100:+.1f}%")


def _clv_lines(rows) -> list[str]:
    """Сравнение коэффициента сигнала с закрытием линии."""
    pairs = [(r["odds"], r["close_odds"]) for r in rows if _valid(r["close_odds"])]
    if not pairs:
        return []
    n = len(pairs)
    clv = [o / cl - 1 for o, cl in pairs]
    avg = sum(clv) / n
    beat = sum(x > 0.001 for x in clv)
    lines = ["", "<b>📉 Закрытие линии</b> (коэффициент сигнала против коэффициента перед матчем):",
             f"{n} сигн., в среднем {avg * 100:+.1f}%, лучше закрытия — {beat} из {n} ({beat / n * 100:.0f}%)"]
    if n < 30:
        lines.append(f"<i>Пока мало данных: вывод можно делать после ~30 сигналов (сейчас {n}).</i>")
    elif avg > 0.01:
        lines.append("🟢 Линия после сигналов в среднем падает — рынок движется в сторону бота. "
                     "Это главный признак настоящего перевеса.")
    elif avg < -0.01:
        lines.append("🔴 Линия после сигналов в среднем растёт — рынок не согласен с ботом. "
                     "Скорее всего, перевеса нет, даже если пока везёт.")
    else:
        lines.append("⚪ Около нуля: бот берёт примерно ту же цену, что и рынок к матчу — перевеса не видно.")
    return lines


def report(days: int = 7, chat_id: int | None = None) -> str:
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    with closing(_db()) as c:
        closed = c.execute("SELECT * FROM signals WHERE status IN ('won','lost')").fetchall()
        week = [r for r in closed if r["kickoff"] >= since]
        pending = c.execute("SELECT * FROM signals WHERE status='pending' ORDER BY kickoff").fetchall()
        first = c.execute("SELECT MIN(created) FROM signals").fetchone()[0]

    lines = ["<b>📒 Дневник сигналов</b>",
             "<i>Условная ставка 1 ед. на каждый ✅-сигнал по коэффициенту на момент сигнала.</i>", ""]
    if not first:
        lines.append("Сигналов пока не было. Бот проверяет ближайшие матчи каждые 3 часа "
                     "и записывает сюда каждый ✅.")
        return "\n".join(lines)
    lines += [f"<b>За {days} дней:</b> {_summary(week)}",
              f"<b>Всё время</b> (с {first[:10]}): {_summary(closed)}"]
    for market in ("1X2", "Тотал 2.5"):
        sub = [r for r in closed if r["market"] == market]
        if sub:
            lines.append(f"  • {market}: {_summary(sub)}")
    pin = [r for r in closed if r["source"] == "pinnacle"]
    mine = [r for r in closed if r["source"] == "my"]
    if pin or mine:
        if pin:
            lines.append(f"  • 🎯 против Pinnacle: {_summary(pin)}")
        if mine:
            lines.append(f"  • ✍️ ваши коэффициенты: {_summary(mine)}")
        lines.append("  • 🤖 сигналы модели: "
                     f"{_summary([r for r in closed if r['source'] not in ('pinnacle', 'my')])}")
    lines += _real_lines(closed, pending)
    if chat_id is not None and (bt := bank_text(chat_id)):
        lines += ["", bt]
    lines += _clv_lines(closed)
    if week:
        lines += ["", "<b>Результаты за неделю:</b>"]
        for r in sorted(week, key=lambda r: r["kickoff"])[-25:]:
            mark = "✅" if r["status"] == "won" else "❌"
            lines.append(f"{mark}{MARK.get(r['source'], '')} {r['kickoff'][8:10]}.{r['kickoff'][5:7]} {escape(r['home'])} — "
                         f"{escape(r['away'])} {r['score']}: {r['pick']} @ {r['odds']:.2f}"
                         + (f" → {r['close_odds']:.2f}" if _valid(r["close_odds"]) else "")
                         + f" ({r['profit']:+.2f})"
                         + (f" 💵 {r['real_stake'] * (r['odds'] - 1) if r['status'] == 'won' else -r['real_stake']:+.0f} грн"
                            if r["real_stake"] else ""))
    if pending:
        lines += ["", f"<b>Ждут результата ({len(pending)}):</b>"]
        for r in pending[:15]:
            lines.append(f"⏳{MARK.get(r['source'], '')} {r['kickoff'][8:10]}.{r['kickoff'][5:7]} {escape(r['home'])} — "
                         f"{escape(r['away'])}: {r['pick']} @ {r['odds']:.2f}"
                         + (f" → сейчас {r['last_odds']:.2f}"
                            if _valid(r["last_odds"]) and abs(r["last_odds"] - r["odds"]) > 0.005 else "")
                         + (f" 💵 {r['real_stake']:.0f} грн" if r["real_stake"] else ""))
    lines += ["", "<i>По прибыли надёжный вывод — после 100–200 сигналов; по закрытию линии — после ~30. "
              "Стрелка «2.10 → 1.95» значит: коэффициент к матчу упал, бот взял цену лучше рынка.</i>"]
    return "\n".join(lines)
