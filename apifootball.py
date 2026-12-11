"""API-Football (api-football.com): травмы и дисквалификации, личные встречи, Украинская Премьер-лига.

Бесплатный тариф — 100 запросов в сутки, поэтому:
  * всё кэшируется на диске (data/api/), запросы делаются только по требованию;
  * ведётся счётчик запросов за сутки, после API_DAILY_LIMIT бот берёт только кэш.
Без ключа (API_FOOTBALL_KEY в .env) модуль просто выключен.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta

import pandas as pd
import requests

import config

log = logging.getLogger(__name__)

BASE = "https://v3.football.api-sports.io"
API_DIR = config.CACHE_DIR / "api"
_lock = threading.Lock()

# ID лиг в API-Football
LEAGUE_IDS = {"epl": 39, "champ": 40, "laliga": 140, "seriea": 135, "bundesliga": 78,
              "ligue1": 61, "eredivisie": 88, "portugal": 94, "upl": 333}

FINISHED = {"FT", "AET", "PEN"}
UPCOMING = {"NS", "TBD"}


class ApiError(Exception):
    pass


PLAN_MSG = "травмы и личные встречи текущего сезона доступны только на платном тарифе API-Football"


def enabled() -> bool:
    return bool(config.API_FOOTBALL_KEY)


def season_year(d: date | None = None) -> int:
    d = d or date.today()
    return d.year if d.month >= 7 else d.year - 1


# ---------- запросы с кэшем и счётчиком ----------

def _usage_path():
    return API_DIR / "usage.json"


def usage_today() -> int:
    try:
        u = json.loads(_usage_path().read_text())
        return int(u.get(date.today().isoformat(), 0))
    except Exception:  # noqa: BLE001
        return 0


def _count_request() -> None:
    today = date.today().isoformat()
    try:
        u = json.loads(_usage_path().read_text())
    except Exception:  # noqa: BLE001
        u = {}
    u = {today: int(u.get(today, 0)) + 1}
    _usage_path().write_text(json.dumps(u))


def _explain(errors) -> str:
    text = json.dumps(errors, ensure_ascii=False) if not isinstance(errors, str) else errors
    low = text.lower()
    if "plan" in low or "season" in low:
        years = re.findall(r"20\d\d", text)
        span = f" (доступны только сезоны {years[0]}–{years[-1]})" if len(years) >= 2 else ""
        return f"{PLAN_MSG}{span}"
    if "token" in low or "key" in low:
        return "API-Football не принял ключ — проверьте API_FOOTBALL_KEY в .env"
    if "limit" in low or "request" in low:
        return "исчерпан дневной лимит запросов API-Football"
    return f"API-Football ответил ошибкой: {text[:200]}"


def call(endpoint: str, params: dict, ttl_hours: float) -> list:
    """GET-запрос к API с дисковым кэшем. Возвращает поле response."""
    key = hashlib.sha1(f"{endpoint}?{sorted(params.items())}".encode()).hexdigest()[:16]
    path = API_DIR / f"{endpoint.strip('/').replace('/', '_')}_{key}.json"
    with _lock:
        API_DIR.mkdir(parents=True, exist_ok=True)
        cached = None
        if path.exists():
            cached = json.loads(path.read_text())
            if "error" in cached:
                if time.time() - cached["ts"] < 24 * 3600:
                    raise ApiError(cached["error"])
                cached = None
            elif time.time() - cached["ts"] < ttl_hours * 3600:
                return cached["response"]
        if not enabled():
            raise ApiError("не задан ключ API_FOOTBALL_KEY")
        if usage_today() >= config.API_DAILY_LIMIT:
            if cached:
                return cached["response"]
            raise ApiError(f"исчерпан дневной лимит запросов API-Football ({config.API_DAILY_LIMIT})")
        try:
            r = requests.get(BASE + endpoint, params=params, timeout=25,
                             headers={"x-apisports-key": config.API_FOOTBALL_KEY})
            _count_request()
            r.raise_for_status()
            j = r.json()
        except Exception as exc:  # noqa: BLE001
            if cached:
                log.warning("API-Football недоступен (%s), беру кэш", exc)
                return cached["response"]
            raise ApiError(f"API-Football недоступен: {exc}") from exc
        errors = j.get("errors")
        if errors:
            msg = _explain(errors)
            if msg.startswith(PLAN_MSG):  # запоминаем отказ тарифа на сутки, чтобы не тратить лимит
                path.write_text(json.dumps({"ts": time.time(), "error": msg}, ensure_ascii=False))
            raise ApiError(msg)
        resp = j.get("response", [])
        path.write_text(json.dumps({"ts": time.time(), "response": resp}, ensure_ascii=False))
        log.info("API-Football %s %s (запросов сегодня: %d)", endpoint, params, usage_today())
        return resp


# ---------- сопоставление названий команд ----------

_SYNONYMS = {
    "man city": "manchester city", "man united": "manchester united", "nott'm forest": "nottingham forest",
    "wolves": "wolverhampton", "ath madrid": "atletico madrid", "ath bilbao": "athletic club",
    "sociedad": "real sociedad", "betis": "real betis", "celta": "celta vigo", "paris sg": "paris saint germain",
    "ein frankfurt": "eintracht frankfurt", "m'gladbach": "borussia monchengladbach",
    "dortmund": "borussia dortmund", "leverkusen": "bayer leverkusen", "bayern munich": "bayern munchen",
    "sp lisbon": "sporting cp", "sp braga": "sc braga", "milan": "ac milan", "verona": "hellas verona",
    "spurs": "tottenham", "red star belgrade": "crvena zvezda", "fk crvena zvezda": "crvena zvezda",
    "fc copenhagen": "kobenhavn", "copenhagen": "kobenhavn", "union saint gilloise": "st gillis",
    "olympiacos": "olympiakos", "fc porto": "porto", "sporting lisbon": "sporting", "sporting cp": "sporting",
    "rb salzburg": "salzburg", "red bull salzburg": "salzburg", "bayer 04 leverkusen": "leverkusen", "sheffield united": "sheffield utd", "qpr": "queens park rangers",
}
_DROP = {"fc", "cf", "ac", "sc", "afc", "ssc", "as", "us", "cd", "ud", "rc", "sv", "fk", "vfb", "vfl", "1"}


def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower().strip()
    s = _SYNONYMS.get(s, s)
    tokens = [t for t in re.split(r"[^a-z0-9']+", s) if t and t not in _DROP]
    return " ".join(tokens)


def similarity(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    overlap = len(ta & tb) / min(len(ta), len(tb))
    if na in nb or nb in na:
        overlap = max(overlap, 0.9)
    return max(ratio, overlap)


# ---------- матчи, травмы, личные встречи ----------

def _fixture_row(f: dict) -> dict:
    fx, teams, goals = f["fixture"], f["teams"], f.get("goals") or {}
    return {"id": fx["id"], "date": pd.Timestamp(fx["date"][:10]), "time": fx["date"][11:16],
            "status": fx["status"]["short"],
            "home": teams["home"]["name"], "away": teams["away"]["name"],
            "home_id": teams["home"]["id"], "away_id": teams["away"]["id"],
            "hg": goals.get("home"), "ag": goals.get("away")}


def fixtures_between(league: str, start: date, end: date) -> list[dict]:
    resp = call("/fixtures", {"league": LEAGUE_IDS[league], "season": season_year(start),
                              "from": start.isoformat(), "to": end.isoformat()}, ttl_hours=6)
    return [_fixture_row(f) for f in resp]


def find_fixture(league: str, when: date, home: str, away: str) -> dict | None:
    """Найти матч в API по дате и (неточным) названиям команд."""
    cands = fixtures_between(league, when - timedelta(days=1), when + timedelta(days=1))
    best, best_score = None, 0.0
    for c in cands:
        score = similarity(home, c["home"]) + similarity(away, c["away"])
        if score > best_score:
            best, best_score = c, score
    return best if best_score >= 1.3 else None


def injuries(fixture_id: int) -> list[dict]:
    resp = call("/injuries", {"fixture": fixture_id}, ttl_hours=6)
    return [{"team": i["team"]["name"], "team_id": i["team"]["id"], "player": i["player"]["name"],
             "type": i["player"].get("type") or "", "reason": i["player"].get("reason") or ""} for i in resp]


def head_to_head(home_id: int, away_id: int, last: int = 6) -> list[dict]:
    resp = call("/fixtures/headtohead", {"h2h": f"{home_id}-{away_id}", "last": last}, ttl_hours=24)
    rows = [_fixture_row(f) for f in resp]
    return sorted([r for r in rows if r["status"] in FINISHED], key=lambda r: r["date"], reverse=True)


# ---------- целая лига из API (для Украинской Премьер-лиги) ----------

def season_fixtures(league: str, season: int) -> pd.DataFrame:
    current = season == season_year()
    resp = call("/fixtures", {"league": LEAGUE_IDS[league], "season": season},
                ttl_hours=6 if current else 24 * 365)
    return pd.DataFrame([_fixture_row(f) for f in resp])


def league_results(league: str, n_seasons: int) -> pd.DataFrame:
    frames, errors = [], []
    for s in range(season_year() - n_seasons + 1, season_year() + 1):
        try:
            df = season_fixtures(league, s)
        except ApiError as exc:
            errors.append(str(exc))
            continue
        if not df.empty:
            frames.append(df[df["status"].isin(FINISHED)])
    if not frames:
        raise ApiError(errors[-1] if errors else "нет данных")
    df = pd.concat(frames, ignore_index=True)
    df["hg"], df["ag"] = df["hg"].astype(int), df["ag"].astype(int)
    return df


def league_upcoming(league: str, days: int) -> pd.DataFrame:
    df = season_fixtures(league, season_year())
    if df.empty:
        return df
    today = pd.Timestamp(datetime.now().date())
    return df[df["status"].isin(UPCOMING) & (df["date"] >= today) &
              (df["date"] <= today + pd.Timedelta(days=days))]
