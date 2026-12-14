"""Сигналы, которые бот присылает сам, без запроса пользователя.

🔥 Резкое движение линии. Каждый раз, когда бот получает линию Pinnacle (по запросу, утренняя шпаргалка,
   слежка, напоминание, дневная проверка), он запоминает честные вероятности. Если честный коэффициент
   на исход упал на MOVE_DROP и больше — на него ставят профессионалы или вышла новость (состав, травма).
   Обычные конторы часто не успевают за Pinnacle — в этот момент у них бывает value.

🆓 Бесплатные сигналы. football-data.co.uk публикует в расписании линию Pinnacle (PSH…) и максимальный
   коэффициент среди контор (MaxH…). Если максимум выше честной цены на FREE_EDGE — где-то есть value.
   Кредиты The Odds API не тратятся. Минус: файл обновляется не каждый час.
"""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime
from html import escape

import pandas as pd

import config
import data

log = logging.getLogger(__name__)

MOVE_DROP = 0.07     # честный коэффициент упал на 7%+ — «резкое движение»
MOVE_WINDOW_H = 48   # сравниваем с линией не старше 48 часов
MOVE_MAX = 0.35      # больше — не верим (ошибка данных), не присылаем
FREE_EDGE = 0.04     # 🆓 максимум среди контор выше честной цены на 4%+
NAMES = {"h": "П1", "d": "Х", "a": "П2", "over": "ТБ 2.5", "under": "ТМ 2.5"}
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _now() -> pd.Timestamp:
    """Сейчас по Киеву (время сервера может быть в другом поясе)."""
    return pd.Timestamp.now(tz=config.TIMEZONE).tz_localize(None)


def _kickoff(date: str, time_: str | None) -> pd.Timestamp:
    try:
        hh, mm = (int(x) for x in str(time_).split(":")[:2])
    except (TypeError, ValueError):
        hh, mm = 12, 0
    return pd.Timestamp(date) + pd.Timedelta(hours=hh, minutes=mm)


def _db():
    import journal
    c = journal._db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS snaps (
        league TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL, date TEXT NOT NULL, time TEXT,
        k TEXT NOT NULL, p REAL NOT NULL, ts TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS snaps_match ON snaps (league, home, away, k);
    CREATE TABLE IF NOT EXISTS alerts_sent (key TEXT PRIMARY KEY, ts TEXT NOT NULL);
    """)
    return c


def _once(c, key: str) -> bool:
    """True, если об этом ещё не сообщали (и запоминает, что сообщили)."""
    return c.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?, ?)",
                     (key, datetime.now().isoformat(timespec="seconds"))).rowcount == 1


# ---------- 🔥 движение линии ----------

def record(league: str, df: pd.DataFrame) -> None:
    """Запомнить линию Pinnacle (только если она изменилась с прошлого раза)."""
    if df is None or df.empty:
        return
    now = _now().isoformat(timespec="seconds")
    try:
        with closing(_db()) as c, c:
            for r in df.to_dict("records"):
                for k in NAMES:
                    p = r.get(f"p_{k}")
                    if not p or p != p:
                        continue
                    last = c.execute("SELECT p FROM snaps WHERE league=? AND home=? AND away=? AND k=? "
                                     "ORDER BY ts DESC LIMIT 1", (league, r["home"], r["away"], k)).fetchone()
                    if last and abs(last[0] - p) < 0.002:
                        continue
                    c.execute("INSERT INTO snaps VALUES (?,?,?,?,?,?,?,?)",
                              (league, r["home"], r["away"], r["date"].strftime("%Y-%m-%d"), r.get("time"),
                               k, float(p), now))
            # старое не храним
            c.execute("DELETE FROM snaps WHERE date < ?", ((datetime.now() - pd.Timedelta(days=3)).strftime("%Y-%m-%d"),))
    except Exception as exc:  # noqa: BLE001 — запись истории не должна ломать основную работу
        log.warning("Не записал историю линии %s: %s", league, exc)


def moves() -> str | None:
    """Сообщение о резких движениях линии (каждое движение — один раз)."""
    now = _now()
    since = (now - pd.Timedelta(hours=MOVE_WINDOW_H)).isoformat(timespec="seconds")
    today = now.strftime("%Y-%m-%d")
    out = []
    with closing(_db()) as c, c:
        by_match: dict[str, list[str]] = {}
        groups = c.execute("SELECT league, home, away, k, date, time FROM snaps WHERE date >= ? AND ts >= ? "
                           "GROUP BY league, home, away, k HAVING COUNT(*) >= 2", (today, since)).fetchall()
        for g in groups:
            ko = _kickoff(g["date"], g["time"])
            if ko <= now:
                continue  # матч уже начался — движение больше не важно (и это могли быть лайв-коэффициенты)
            rows = c.execute("SELECT p, ts FROM snaps WHERE league=? AND home=? AND away=? AND k=? AND ts >= ? "
                             "AND ts < ? ORDER BY ts", (g["league"], g["home"], g["away"], g["k"], since,
                                                       ko.isoformat(timespec="seconds"))).fetchall()
            if len(rows) < 2:
                continue
            first, last = rows[0]["p"], rows[-1]["p"]
            old, new = 1 / first, 1 / last
            drop = new / old - 1
            if drop > -MOVE_DROP or new > config.MAX_ODDS:
                continue
            if drop < -MOVE_MAX:  # −35% и больше до матча почти не бывает: это ошибка данных (перепутаны команды, «заглушка»)
                log.info("Пропускаю подозрительное движение %s — %s %s: %.2f → %.2f",
                         g["home"], g["away"], g["k"], old, new)
                continue
            # одно сообщение на каждые новые −7%: 2.10 → 1.95 сообщим, а потом ещё раз, если упадёт до 1.80
            step = int(-drop / MOVE_DROP)
            if not _once(c, f"move|{g['league']}|{g['home']}|{g['away']}|{g['k']}|{g['date']}|{step}"):
                continue
            d = pd.Timestamp(g["date"])
            need = (1 + config.PIN_EDGE) * new
            info = data.LEAGUES.get(g["league"], {})
            head = (f"<b>{escape(g['home'])} — {escape(g['away'])}</b> "
                    f"({info.get('short', info.get('name', ''))}, {WD[d.weekday()]} {d:%d.%m} {g['time'] or ''})")
            by_match.setdefault(head, []).extend([
                f"{NAMES[g['k']]}: честный был {old:.2f} → стал <b>{new:.2f}</b> ({drop * 100:.0f}%)",
                f"Если у вашей конторы на {NAMES[g['k']]} ещё <b>{need:.2f}</b> или больше — это value."])
    for head, rows_ in by_match.items():  # несколько исходов одного матча — одним блоком
        out += ["", head] + rows_
    if not out:
        return None
    return ("🔥 <b>Резкое движение линии</b>\n"
            "<i>На этот исход ставят профессионалы или вышла новость (состав, травма). "
            "Обычные конторы часто не успевают за Pinnacle.</i>\n" + "\n".join(out) +
            "\n\n<i>Проверьте через «✍️ Мой коэффициент» в прогнозе матча.</i>")


def refresh(leagues: list[str]) -> int:
    """Дневное обновление линии Pinnacle для лиг, где сегодня/завтра есть матчи (для 🔥). Тратит кредиты."""
    import oddsapi
    import pinnacle
    left = oddsapi.remaining_int()
    if not oddsapi.enabled() or (left is not None and left < config.ODDS_RESERVE + 50):
        return 0
    n = 0
    today = pd.Timestamp.now().normalize()
    for league in leagues:
        if not pinnacle.sport_of(league):
            continue
        try:
            fx = data.load_fixtures(league, days=2)
            if fx.empty or not (fx["date"] <= today + pd.Timedelta(days=1)).any():
                continue
            pinnacle.lines(league, ttl=3)  # история запишется внутри lines()
            n += 1
        except Exception as exc:  # noqa: BLE001
            log.info("Обновление линии %s: %s", league, exc)
    return n


# ---------- 🆓 бесплатные сигналы ----------

_FREE = [("h", "ph", "mh"), ("d", "pd", "md"), ("a", "pa", "ma"), ("over", "po", "mo"), ("under", "pu", "mu")]


def _fair(r, keys) -> dict:
    vals = [r.get(k) for k in keys]
    if not all(v is not None and v == v and v > 1 for v in vals):
        return {}
    inv = [1 / v for v in vals]
    s = sum(inv)
    return {k: x / s for k, x in zip(keys, inv)}


def free_scan(days: int = 3) -> str | None:
    """🆓 Value по бесплатным данным football-data (линия Pinnacle против лучшего коэффициента контор)."""
    import pinnacle
    out, found = [], 0
    today = pd.Timestamp.now().normalize()
    with closing(_db()) as c, c:
        for league, info in data.LEAGUES.items():
            if info.get("hidden") or info["type"] not in ("main", "new"):
                continue
            try:
                fx = data.load_fixtures(league, days=days)
            except Exception as exc:  # noqa: BLE001
                log.info("🆓 %s: %s", league, exc)
                continue
            if fx.empty or "ph" not in fx.columns:
                continue
            block = []
            for r in fx.to_dict("records"):
                if r["date"] < today:
                    continue
                fair = {**_fair(r, ["ph", "pd", "pa"]), **_fair(r, ["po", "pu"])}
                if "ph" in fair and pinnacle._placeholder({"h": fair["ph"], "d": fair["pd"], "a": fair["pa"]}):
                    continue  # заглушка вместо линии
                for k, pk, mk in _FREE:
                    p, best = fair.get(pk), r.get(mk)
                    if not p or best is None or best != best or best > config.MAX_ODDS:
                        continue
                    ev = p * best - 1
                    if not FREE_EDGE <= ev <= config.MAX_EDGE:
                        continue
                    if not _once(c, f"free|{league}|{r['home']}|{r['away']}|{k}|{r['date']:%Y-%m-%d}"):
                        continue
                    found += 1
                    block += [f"<b>{escape(r['home'])} — {escape(r['away'])}</b> ({WD[r['date'].weekday()]} "
                              f"{r['date']:%d.%m}): {NAMES[k]} — где-то дают {best:.2f}, честный {1 / p:.2f} "
                              f"(+{ev * 100:.0f}%). Value у вашей конторы от <b>{(1 + config.PIN_EDGE) / p:.2f}</b>"]
            if block:
                out += ["", f"🏆 {info['name']}"] + block
    if not found:
        return None
    return ("🆓 <b>Обратите внимание</b> (бесплатные данные football-data)\n"
            "<i>Максимальный коэффициент среди всех контор мира выше честной линии Pinnacle. Часто это редкая "
            "контора, но иногда и ваша — сверьте с сайтом-сравнением.</i>\n" + "\n".join(out) +
            "\n\n<i>Данные обновляются примерно 2 раза в неделю — коэффициенты могли уже измениться. "
            "Проверьте через «✍️ Мой коэффициент».</i>")
