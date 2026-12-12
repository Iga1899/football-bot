"""The Odds API (the-odds-api.com): расписание и коэффициенты Лиги чемпионов, Лиги Европы (и др.).

Бесплатный тариф — 500 «кредитов» в месяц; запрос коэффициентов (1X2 + тоталы, регион eu) стоит 2.
Поэтому всё кэшируется: коэффициенты на ODDS_TTL_HOURS (12 ч), результаты на 24 ч — около 360 кредитов в месяц на ЛЧ+ЛЕ.
Без ключа (ODDS_API_KEY в .env) модуль выключен.
"""
from __future__ import annotations

import json
import logging
import statistics
import threading
import time

import pandas as pd
import requests

import config

log = logging.getLogger(__name__)
BASE = "https://api.the-odds-api.com/v4/sports"
DIR = config.CACHE_DIR / "odds"
_lock = threading.Lock()


class OddsError(Exception):
    pass


def enabled() -> bool:
    return bool(config.ODDS_API_KEY)


def _call(path: str, params: dict, cache_name: str, ttl_hours: float, priority: bool = True):
    """priority=False — необязательный запрос (линии топ-лиг): не тратим последние кредиты месяца."""
    cache = DIR / cache_name
    with _lock:
        DIR.mkdir(parents=True, exist_ok=True)
        cached = json.loads(cache.read_text()) if cache.exists() else None
        if cached:
            age = time.time() - cached["ts"]
            if "error" in cached and age < 24 * 3600:
                raise OddsError(cached["error"])
            if "data" in cached and age < ttl_hours * 3600:
                return cached["data"]
        if not enabled():
            raise OddsError("не задан ключ ODDS_API_KEY (the-odds-api.com)")
        left_now = remaining_int()
        if not priority and left_now is not None and left_now < config.ODDS_RESERVE:
            if cached and "data" in cached:
                return cached["data"]
            raise OddsError(f"экономим лимит The Odds API (осталось {left_now} кредитов)")
        try:
            r = requests.get(f"{BASE}/{path}", params={**params, "apiKey": config.ODDS_API_KEY}, timeout=25)
        except Exception as exc:  # noqa: BLE001
            if cached and "data" in cached:
                return cached["data"]
            raise OddsError(f"The Odds API недоступен: {exc}") from exc
        left = r.headers.get("x-requests-remaining")
        if r.status_code != 200:
            try:
                msg = r.json().get("message", r.text[:200])
            except Exception:  # noqa: BLE001
                msg = r.text[:200]
            if r.status_code in (401, 403):
                msg = f"The Odds API не принял ключ или закончился лимит: {msg}"
            elif r.status_code in (404, 422):  # турнир не поддерживается — не спрашиваем сутки
                cache.write_text(json.dumps({"ts": time.time(), "error": f"The Odds API: {msg}"}))
            if cached and "data" in cached:
                return cached["data"]
            raise OddsError(msg)
        data = r.json()
        cache.write_text(json.dumps({"ts": time.time(), "data": data}, ensure_ascii=False))
        log.info("The Odds API %s (осталось кредитов: %s)", path, left)
        if left is not None:
            (DIR / "remaining.txt").write_text(str(left))
            used = r.headers.get("x-requests-used")
            if used is not None:
                (DIR / "used.txt").write_text(str(used))
        return data


def remaining() -> str:
    p = DIR / "remaining.txt"
    return p.read_text() if p.exists() else "?"


def remaining_int() -> int | None:
    try:
        return int(float((DIR / "remaining.txt").read_text()))
    except (OSError, ValueError):
        return None


def paid_plan() -> bool:
    """Платный тариф: в месяце больше кредитов, чем 500 бесплатных."""
    try:
        used = int(float((DIR / "used.txt").read_text()))
    except (OSError, ValueError):
        used = 0
    left = remaining_int()
    return left is not None and left + used > 1000


def raw_odds(sport: str, ttl_hours: float | None = None, priority: bool = True) -> list:
    """Сырые коэффициенты всех букмекеров (регион eu: Pinnacle, Betfair, Unibet, 1xBet, Marathon и др.)."""
    return _call(f"{sport}/odds", {"regions": "eu", "markets": "h2h,totals", "oddsFormat": "decimal",
                                   "dateFormat": "iso"}, f"{sport}_odds.json",
                 config.ODDS_TTL_HOURS if ttl_hours is None else ttl_hours, priority)


def by_bookmaker(event: dict) -> dict[str, dict]:
    """{ключ букмекера: {title, h, d, a, over, under, tot}} для одного матча.
    over/under — тотал 2.5; tot — все линии тотала {линия: {"over": к, "under": к}}."""
    h, a = event["home_team"], event["away_team"]
    out = {}
    for b in event.get("bookmakers", []):
        o = {"title": b.get("title", b["key"]), "tot": {}}
        for m in b.get("markets", []):
            for oc in m.get("outcomes", []):
                if m["key"] == "h2h":
                    o["h" if oc["name"] == h else "a" if oc["name"] == a else "d"] = float(oc["price"])
                elif m["key"] == "totals" and oc.get("name") in ("Over", "Under"):
                    try:
                        pt, price = float(oc["point"]), float(oc["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    side = "over" if oc["name"] == "Over" else "under"
                    o["tot"].setdefault(pt, {})[side] = price
                    if abs(pt - 2.5) < 1e-6:
                        o[side] = price
        out[b["key"]] = o
    return out


def _avg(values: list[float]) -> float:
    return round(statistics.mean(values), 2) if values else float("nan")


def events(sport: str) -> pd.DataFrame:
    """Ближайшие матчи турнира со средними коэффициентами по букмекерам."""
    data = raw_odds(sport)
    rows = []
    for e in data:
        h, a = e["home_team"], e["away_team"]
        o = {"h": [], "d": [], "a": [], "over": [], "under": []}
        for b in e.get("bookmakers", []):
            for m in b.get("markets", []):
                for oc in m.get("outcomes", []):
                    if m["key"] == "h2h":
                        k = "h" if oc["name"] == h else "a" if oc["name"] == a else "d"
                        o[k].append(oc["price"])
                    elif m["key"] == "totals" and abs(float(oc.get("point", 0)) - 2.5) < 1e-6:
                        o["over" if oc["name"] == "Over" else "under"].append(oc["price"])
        ts = pd.Timestamp(e["commence_time"]).tz_convert(config.TIMEZONE)
        rows.append({"date": ts.tz_localize(None).normalize(), "time": ts.strftime("%H:%M"),
                     "home": h, "away": a, "oh": _avg(o["h"]), "od": _avg(o["d"]), "oa": _avg(o["a"]),
                     "oo": _avg(o["over"]), "ou": _avg(o["under"])})
    return pd.DataFrame(rows)


def scores(sport: str, ttl_hours: float = 24, priority: bool = True, unfinished: bool = False) -> pd.DataFrame:
    """Результаты матчей за последние 3 дня. unfinished=True — ещё и неоконченные матчи
    (колонки done и ko — время начала по Киеву), чтобы понять, не устарел ли кэш."""
    data = _call(f"{sport}/scores", {"daysFrom": 3, "dateFormat": "iso"}, f"{sport}_scores.json", ttl_hours,
                 priority=priority)
    rows = []
    for e in data:
        done = bool(e.get("completed") and e.get("scores"))
        if not done and not unfinished:
            continue
        try:
            sc = {s["name"]: int(s["score"]) for s in e.get("scores") or []}
        except (TypeError, ValueError, KeyError):
            sc, done = {}, False
        ts = pd.Timestamp(e["commence_time"]).tz_convert(config.TIMEZONE).tz_localize(None)
        row = {"date": ts.normalize(), "home": e["home_team"], "away": e["away_team"],
               "hg": sc.get(e["home_team"]) if done else None, "ag": sc.get(e["away_team"]) if done else None}
        if unfinished:
            row.update(done=done, ko=ts)
        rows.append(row)
    return pd.DataFrame(rows)
