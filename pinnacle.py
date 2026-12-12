"""Сравнение с Pinnacle: «умная» линия как ориентир честной вероятности.

Pinnacle принимает ставки профессионалов и почти не ошибается, поэтому его коэффициенты
без маржи — хорошая оценка настоящей вероятности. Если другой букмекер даёт коэффициент
выше честного хотя бы на PIN_EDGE (3%), это value: на длинной дистанции такие ставки в плюсе.
Здесь бот не прогнозирует футбол, а ищет ошибки обычных букмекеров.

Данные — The Odds API (регион eu). Бесплатного ключа хватает только на запросы по требованию,
для постоянного поиска по всем лигам нужен платный тариф (тогда включается фоновый поиск).
"""
from __future__ import annotations

import logging
import math
from html import escape

import pandas as pd

import config
import data
import oddsapi

log = logging.getLogger(__name__)

# топ-лиги в The Odds API (еврокубки берут odds_sport из data.LEAGUES)
SPORTS = {
    "epl": "soccer_epl", "champ": "soccer_efl_champ", "laliga": "soccer_spain_la_liga",
    "seriea": "soccer_italy_serie_a", "bundesliga": "soccer_germany_bundesliga",
    "ligue1": "soccer_france_ligue_one", "eredivisie": "soccer_netherlands_eredivisie",
    "portugal": "soccer_portugal_primeira_liga", "belgium": "soccer_belgium_first_div",
    "turkey": "soccer_turkey_super_league", "greece": "soccer_greece_super_league", "scotland": "soccer_spl",
}
SHARP = ("pinnacle", "betfair_ex_eu")  # ориентир: Pinnacle, если его нет — биржа Betfair
EXCHANGES = {"pinnacle", "betfair_ex_eu", "betfair_ex_uk", "matchbook", "smarkets"}
OUTCOMES = [("1X2", "П1", "h"), ("1X2", "Х", "d"), ("1X2", "П2", "a"),
            ("Тотал 2.5", "ТБ 2.5", "over"), ("Тотал 2.5", "ТМ 2.5", "under")]


def sport_of(league: str) -> str | None:
    return SPORTS.get(league) or data.LEAGUES.get(league, {}).get("odds_sport")


def _fair(book: dict) -> dict:
    """Честные вероятности из линии без маржи (отдельно для 1X2 и тотала)."""
    out = {}
    for keys in (("h", "d", "a"), ("over", "under")):
        if all(book.get(k, 0) > 1 for k in keys):
            inv = [1 / book[k] for k in keys]
            s = sum(inv)
            out.update({k: x / s for k, x in zip(keys, inv)})
    if _placeholder(out):  # заглушка вместо линии — по 1X2 не сравниваем
        for k in ("h", "d", "a"):
            out.pop(k, None)
    return out


def _placeholder(p: dict) -> bool:
    """Линия-заглушка: все три исхода ~по 33% (например 3.03 / 2.94 / 3.03). Так Pinnacle держит матчи,
    по которым ещё не открыл настоящую линию. В реальном футболе ничья так же вероятна, как победа, не бывает."""
    if not all(k in p for k in ("h", "d", "a")):
        return False
    vals = [p["h"], p["d"], p["a"]]
    return max(vals) - min(vals) < 0.04 and p["d"] > 0.31


def _p_over_line(lam: float, line: float) -> float:
    """Вероятность «больше» (без возвратов) для тотала line при среднем числе голов lam."""
    frac = round(line - math.floor(line), 2)
    if frac in (0.25, 0.75):  # азиатская четвертная линия: половина на соседние линии
        return (_p_over_line(lam, line - 0.25) + _p_over_line(lam, line + 0.25)) / 2
    # under — P(голов < line), cdf — P(голов <= line); при целой линии разница = возврат
    cdf, under, pk, k = 0.0, 0.0, math.exp(-lam), 0
    while k <= int(math.floor(line)):
        if k < line:
            under += pk
        cdf += pk
        k += 1
        pk *= lam / k
    over = 1 - cdf
    return over / (over + under) if frac == 0 else over


def over25_from_line(line: float, p_over: float) -> float:
    """Честная вероятность ТБ 2.5 из честной линии Pinnacle на другом тотале (2.75, 3, 2.25…).
    Подбираем среднее число голов (Пуассон), при котором линия Pinnacle «честная»."""
    if abs(line - 2.5) < 1e-6:
        return p_over
    lo, hi = 0.2, 8.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _p_over_line(mid, line) < p_over:
            lo = mid
        else:
            hi = mid
    lam = (lo + hi) / 2
    return 1 - math.exp(-lam) * (1 + lam + lam * lam / 2)


def _sharp_totals(book: dict) -> tuple[float, float] | None:
    """(линия, честная вероятность «больше») — основная линия тотала у Pinnacle."""
    lines_ = [(pt, v) for pt, v in book.get("tot", {}).items() if v.get("over", 0) > 1 and v.get("under", 0) > 1]
    if not lines_:
        return None
    pt, v = min(lines_, key=lambda x: abs(x[1]["over"] - x[1]["under"]))  # самая «ровная» линия
    io, iu = 1 / v["over"], 1 / v["under"]
    return pt, io / (io + iu)


def _team_pool(league: str) -> list[str]:
    import crossleague
    import service
    if data.LEAGUES[league]["type"] == "cross":
        return crossleague.europe_model()[0].teams
    model, df = service.get(league)
    return service._current_teams(model, df)


def lines(league: str, priority: bool = False, ttl: float | None = None) -> pd.DataFrame:
    """Матчи лиги: честная линия Pinnacle, лучшие коэффициенты остальных букмекеров и перевес."""
    import crossleague
    sport = sport_of(league)
    if not sport or not oddsapi.enabled():
        return pd.DataFrame()
    ttl = ttl or (3 if oddsapi.paid_plan() else 6)
    events = oddsapi.raw_odds(sport, ttl_hours=ttl, priority=priority)
    try:
        pool = _team_pool(league)
    except Exception:  # noqa: BLE001
        pool = []
    rows = []
    for e in events:
        books = oddsapi.by_bookmaker(e)
        sharp_key = next((k for k in SHARP if k in books and _fair(books[k])), None)
        if not sharp_key:
            continue
        fair = _fair(books[sharp_key])
        tot_line = None
        if "over" not in fair:  # нет линии 2.5 — пересчитаем с основной линии тотала Pinnacle
            st = _sharp_totals(books[sharp_key])
            if st:
                tot_line = st[0]
                po = over25_from_line(*st)
                fair.update(over=po, under=1 - po)
        ts = pd.Timestamp(e["commence_time"]).tz_convert(config.TIMEZONE)
        if ts <= pd.Timestamp.now(tz=config.TIMEZONE):
            continue  # матч уже идёт: это лайв-коэффициенты, с линией до матча их сравнивать нельзя
        home = crossleague.map_team(e["home_team"], pool) or e["home_team"]
        away = crossleague.map_team(e["away_team"], pool) or e["away_team"]
        row = {"date": ts.tz_localize(None).normalize(), "time": ts.strftime("%H:%M"), "home": home, "away": away,
               "sharp": books[sharp_key]["title"], "tot_line": tot_line}
        for _, pick, k in OUTCOMES:
            if k not in fair:
                continue
            row[f"p_{k}"] = fair[k]
            best = None
            for bk, b in books.items():
                if bk in EXCHANGES or (config.SOFT_BOOKS and bk not in config.SOFT_BOOKS):
                    continue
                if b.get(k, 0) > 1 and (best is None or b[k] > best[0]):
                    best = (b[k], b["title"])
            if best:
                row[f"best_{k}"], row[f"book_{k}"] = best
                row[f"ev_{k}"] = best[0] * fair[k] - 1
        rows.append(row)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    today = pd.Timestamp.now().normalize()
    df = df[df["date"] >= today].sort_values(["date", "time"]).reset_index(drop=True)
    import alerts
    alerts.record(league, df)  # история линии — для 🔥 «резкого движения»
    return df


def find(league: str, home: str, away: str, ttl: float | None = None) -> dict | None:
    """Линия Pinnacle на конкретный матч (или None). ttl — насколько свежая нужна линия, часов."""
    try:
        df = lines(league, ttl=ttl)
    except oddsapi.OddsError as exc:
        log.info("Pinnacle %s: %s", league, exc)
        return None
    if df.empty:
        return None
    m = df[(df["home"] == home) & (df["away"] == away)]
    return m.iloc[0].to_dict() if not m.empty else None


def value_bets(row: dict, edge: float | None = None) -> list[dict]:
    """Исходы, где лучший коэффициент выше честного на edge и больше."""
    edge = config.PIN_EDGE if edge is None else edge
    out = []
    for market, pick, k in OUTCOMES:
        ev, odds = row.get(f"ev_{k}"), row.get(f"best_{k}")
        if ev is None or ev != ev or odds is None or odds > config.MAX_ODDS:
            continue
        if ev > config.MAX_EDGE:  # перевес +30% и больше — почти всегда ошибка в данных, а не value
            log.info("Pinnacle: пропускаю подозрительный перевес %s %s @ %s (+%.0f%%)",
                     row.get("home"), pick, odds, ev * 100)
            continue
        if ev >= edge:
            p = row[f"p_{k}"]
            out.append({"market": market, "pick": pick, "odds": float(odds), "book": row[f"book_{k}"],
                        "fair": 1 / p, "p": p, "edge": ev})
    return sorted(out, key=lambda x: -x["edge"])


def describe(v: dict) -> str:
    import value
    return (f"🎯 {v['pick']} @ {v['odds']:.2f} у {escape(v['book'])} — честный {v['fair']:.2f}, "
            f"перевес +{v['edge'] * 100:.1f}%, ставка ~{value.stake(v['p'], v['odds']) * 100:.1f}% банка")


def block(row: dict) -> str:
    """Блок для прогноза матча."""
    fair = lambda k: f"{1 / row[f'p_{k}']:.2f}" if row.get(f"p_{k}") else "—"  # noqa: E731
    lines_ = ["", f"<b>📌 Честная линия {escape(row['sharp'])}</b> (без маржи): "
              f"П1 {fair('h')} · Х {fair('d')} · П2 {fair('a')}"
              + (f" · ТБ2.5 {fair('over')} · ТМ2.5 {fair('under')}"
                 + (f" (пересчёт с линии {row.get('tot_line'):g})" if row.get("tot_line") == row.get("tot_line") and row.get("tot_line") else "")
                 if row.get("p_over") == row.get("p_over") and row.get("p_over") else ""),
              f"Value у вашего букмекера от: П1 {need(row, 'h')} · Х {need(row, 'd')} · П2 {need(row, 'a')}"
              + _need_tot(row, " · ТБ2.5 {} · ТМ2.5 {}")]
    vals = value_bets(row)
    lines_ += [describe(v) for v in vals] if vals else ["Букмекеров с коэффициентом выше честного на "
                                                        f"{config.PIN_EDGE * 100:.0f}%+ сейчас нет."]
    return "\n".join(lines_)


def need(row: dict, k: str) -> str:
    """Минимальный коэффициент, с которого ставка — value (честный × (1 + PIN_EDGE))."""
    p = row.get(f"p_{k}")
    return f"{(1 + config.PIN_EDGE) / p:.2f}" if p and p == p else "—"


def _need_tot(row: dict, fmt: str) -> str:
    p = row.get("p_over")
    return fmt.format(need(row, "over"), need(row, "under")) if p and p == p else ""


def _totals(row: dict, fair) -> str:
    p = row.get("p_over")
    if not (p and p == p):
        return ""
    src = row.get("tot_line")
    note = f" (пересчёт с линии {src:g})" if src and src == src else ""
    return f"  ТБ2.5 {fair('over')} ТМ2.5 {fair('under')}{note}"


def text_league(league: str, days: int = 7) -> str:
    """Список матчей лиги со сравнением с Pinnacle."""
    name = data.LEAGUES[league]["name"]
    if not sport_of(league):
        return f"{name}: для этой лиги нет линии Pinnacle."
    if not oddsapi.enabled():
        return "Для сравнения с Pinnacle нужен ключ The Odds API (ODDS_API_KEY)."
    try:
        df = lines(league, priority=False)
    except oddsapi.OddsError as exc:
        return f"⚠️ {name}: {exc}"
    if not df.empty:
        df = df[df["date"] <= pd.Timestamp.now().normalize() + pd.Timedelta(days=days)]
    if df.empty:
        return f"{name}: у Pinnacle нет линии на ближайшие {days} дн."
    wd = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    out = [f"<b>🎯 {name} — сравнение с Pinnacle</b>",
           f"<i>Честный коэффициент — линия Pinnacle без маржи. Value — у кого-то выше на {config.PIN_EDGE * 100:.0f}%+.</i>"]
    found = 0
    for r in df.to_dict("records"):
        fair = lambda k: f"{1 / r[f'p_{k}']:.2f}" if r.get(f"p_{k}") == r.get(f"p_{k}") and r.get(f"p_{k}") else "—"  # noqa: E731
        out += ["", f"📅 {wd[r['date'].weekday()]} {r['date']:%d.%m} {r['time']}  <b>{escape(r['home'])} — {escape(r['away'])}</b>",
                f"Честные: {fair('h')} / {fair('d')} / {fair('a')}" + _totals(r, fair),
                f"<i>Value у вашего букмекера от: {need(r, 'h')} / {need(r, 'd')} / {need(r, 'a')}"
                + _need_tot(r, "  ТБ2.5 {} ТМ2.5 {}") + "</i>"]
        vals = value_bets(r)
        found += len(vals)
        out += [describe(v) for v in vals]
    if not found:
        out += ["", "Value по сравнению с Pinnacle сейчас нет — букмекеры не ошибаются."]
    out += ["", f"<i>Осталось кредитов The Odds API: {oddsapi.remaining()}</i>"]
    return "\n".join(out)


def text_today(leagues: list[str], max_leagues: int = 3) -> str | None:
    """☀️ Утренняя шпаргалка: матчи сегодня и пороги «Value у вашего букмекера от».
    Чтобы экономить кредиты The Odds API, Pinnacle запрашиваем только для лиг, где сегодня есть матчи
    (расписание берём из бесплатного football-data), и не больше max_leagues лиг."""
    if not oddsapi.enabled():
        return None
    today = pd.Timestamp.now(tz=config.TIMEZONE).tz_localize(None).normalize()
    out, used, found = [], 0, 0
    for league in leagues:
        if league not in data.LEAGUES or not sport_of(league) or used >= max_leagues:
            continue
        try:
            fx = data.load_fixtures(league, days=1)
            if fx.empty or not (fx["date"].dt.normalize() == today).any():
                continue
            used += 1
            df = lines(league, priority=False)
        except Exception as exc:  # noqa: BLE001
            log.info("Шпаргалка %s: %s", league, exc)
            continue
        df = df[df["date"] == today] if not df.empty else df
        if df.empty:
            continue
        info = data.LEAGUES[league]
        out += ["", f"🏆 <b>{info['name']}</b>"]
        for r in df.to_dict("records"):
            out += [f"<b>{r['time']}</b> {escape(r['home'])} — {escape(r['away'])}",
                    f"   от: П1 {need(r, 'h')} · Х {need(r, 'd')} · П2 {need(r, 'a')}"
                    + _need_tot(r, " · ТБ {} · ТМ {}")]
            vals = value_bets(r)
            found += len(vals)
            out += ["   " + describe(v) for v in vals]
    if not out:
        return None
    head = ["☀️ <b>Шпаргалка на сегодня</b>",
            "<i>Value у вашего букмекера — если коэффициент не ниже этих чисел. "
            "Сверьте с сайтом-сравнением, нашли — проверьте через «✍️ Мой коэффициент».</i>"]
    tail = ["", f"<i>Осталось кредитов The Odds API: {oddsapi.remaining()}. Настроить лиги или выключить — /morning</i>"]
    return "\n".join(head + out + tail)
