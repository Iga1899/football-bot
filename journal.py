"""Дневник сигналов: бот записывает свои value-сигналы, сам проверяет результаты и считает прибыль.

Ставка в дневнике всегда условная — 1 единица по коэффициенту на момент первого сигнала.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from html import escape

import pandas as pd

import config
import data
import service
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
    """)
    return c


# ---------- подписчики на отчёт ----------

def add_chat(chat_id: int) -> None:
    with closing(_db()) as c, c:
        c.execute("INSERT OR IGNORE INTO chats VALUES (?, ?)", (chat_id, datetime.now().isoformat()))


def chats() -> list[int]:
    with closing(_db()) as c:
        return [r[0] for r in c.execute("SELECT chat_id FROM chats")]


# ---------- запись сигналов ----------

def scan(days: int = 3) -> int:
    """Пройтись по ближайшим матчам всех лиг и записать новые value-сигналы. Возвращает число новых."""
    new = 0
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
                if r.home not in model.attack or r.away not in model.attack:
                    continue
                p = model.predict(r.home, r.away)
                odds = {"oh": r.oh, "od": r.od, "oa": r.oa, "oo": r.oo, "ou": r.ou}
                for s in value.signals(p, odds):
                    if s["kind"] != "value":
                        continue
                    cur = c.execute(
                        "INSERT OR IGNORE INTO signals (created, league, kickoff, home, away, market, pick, "
                        "odds, p, p_model, p_market, edge) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (now, league, r.date.strftime("%Y-%m-%d"), r.home, r.away, s["market"], s["pick"],
                         s["odds"], s["p"], s["p_model"], s["p_market"], s["edge"]))
                    new += cur.rowcount
    if new:
        log.info("Дневник: записано новых сигналов: %d", new)
    return new


# ---------- проверка результатов ----------

def _won(pick: str, hg: int, ag: int) -> bool:
    return {"П1": hg > ag, "Х": hg == ag, "П2": hg < ag,
            "ТБ 2.5": hg + ag >= 3, "ТМ 2.5": hg + ag <= 2}[pick]


def settle() -> int:
    """Проверить результаты сыгранных матчей. Возвращает число закрытых сигналов."""
    today = datetime.now().strftime("%Y-%m-%d")
    done = 0
    with closing(_db()) as c, c:
        pending = c.execute("SELECT * FROM signals WHERE status='pending' AND kickoff < ?", (today,)).fetchall()
        by_league: dict[str, pd.DataFrame] = {}
        for s in pending:
            if s["league"] not in by_league:
                try:
                    if data.LEAGUES.get(s["league"], {}).get("type") in ("elo", "cross"):
                        by_league[s["league"]] = data.elo_results(s["league"])
                    else:
                        by_league[s["league"]] = data.load_results(s["league"], n_seasons=1)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Дневник: нет результатов %s: %s", s["league"], exc)
                    by_league[s["league"]] = pd.DataFrame()
            df = by_league[s["league"]]
            ko = pd.Timestamp(s["kickoff"])
            m = df[(df.get("home") == s["home"]) & (df.get("away") == s["away"]) &
                   (abs(df.get("date") - ko) <= pd.Timedelta(days=2))] if not df.empty else df
            if not m.empty:
                hg, ag = int(m.iloc[0]["hg"]), int(m.iloc[0]["ag"])
                won = _won(s["pick"], hg, ag)
                c.execute("UPDATE signals SET status=?, score=?, profit=? WHERE id=?",
                          ("won" if won else "lost", f"{hg}:{ag}", s["odds"] - 1 if won else -1.0, s["id"]))
                done += 1
            elif ko < pd.Timestamp(today) - pd.Timedelta(days=7):  # матч перенесли / нет данных
                c.execute("UPDATE signals SET status='void', profit=0 WHERE id=?", (s["id"],))
                done += 1
    if done:
        log.info("Дневник: закрыто сигналов: %d", done)
    return done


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


def report(days: int = 7) -> str:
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
    if week:
        lines += ["", "<b>Результаты за неделю:</b>"]
        for r in sorted(week, key=lambda r: r["kickoff"])[-25:]:
            mark = "✅" if r["status"] == "won" else "❌"
            lines.append(f"{mark} {r['kickoff'][8:10]}.{r['kickoff'][5:7]} {escape(r['home'])} — "
                         f"{escape(r['away'])} {r['score']}: {r['pick']} @ {r['odds']:.2f} "
                         f"({r['profit']:+.2f})")
    if pending:
        lines += ["", f"<b>Ждут результата ({len(pending)}):</b>"]
        for r in pending[:15]:
            lines.append(f"⏳ {r['kickoff'][8:10]}.{r['kickoff'][5:7]} {escape(r['home'])} — "
                         f"{escape(r['away'])}: {r['pick']} @ {r['odds']:.2f}")
    lines += ["", "<i>Чтобы выводы были надёжными, нужно хотя бы 100–200 закрытых сигналов.</i>"]
    return "\n".join(lines)
