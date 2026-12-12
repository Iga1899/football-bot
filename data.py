"""Загрузка данных с football-data.co.uk (результаты, статистика, коэффициенты)."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import requests

import config

log = logging.getLogger(__name__)

BASE_URL = "https://www.football-data.co.uk"

# type "main": файлы по сезонам mmz4281/<сезон>/<код>.csv
# type "new":  один файл new/<код>.csv со всеми сезонами
LEAGUES: dict[str, dict] = {
    "epl":        {"name": "Англия — Премьер-лига", "short": "АПЛ", "code": "E0",  "type": "main"},
    "champ":      {"name": "Англия — Чемпионшип",   "code": "E1",  "type": "main"},
    "laliga":     {"name": "Испания — Ла Лига",     "code": "SP1", "type": "main"},
    "seriea":     {"name": "Италия — Серия A",      "code": "I1",  "type": "main"},
    "bundesliga": {"name": "Германия — Бундеслига", "code": "D1",  "type": "main"},
    "ligue1":     {"name": "Франция — Лига 1",      "code": "F1",  "type": "main"},
    "eredivisie": {"name": "Нидерланды — Эредивизи", "code": "N1", "type": "main"},
    "portugal":   {"name": "Португалия — Примейра", "code": "P1",  "type": "main"},
    "belgium":    {"name": "Бельгия — Про-лига",    "short": "Бельгия",   "code": "B1",  "type": "main"},
    "turkey":     {"name": "Турция — Суперлига",    "short": "Турция",    "code": "T1",  "type": "main"},
    "greece":     {"name": "Греция — Суперлига",    "short": "Греция",    "code": "G1",  "type": "main"},
    "scotland":   {"name": "Шотландия — Премьершип", "short": "Шотландия", "code": "SC0", "type": "main"},
    # по рейтингу ClubElo (свежая сила команд, без коэффициентов — только прогнозы)
    "upl":        {"name": "Украина — Премьер-лига", "short": "УПЛ 🇺🇦", "type": "elo", "country": "UKR",
                   "odds_sport": "soccer_ukraine_premier_league"},
    # type "cross": общая модель клубов всех лиг выше (crossleague.py);
    # расписание и коэффициенты еврокубков — The Odds API (нужен ODDS_API_KEY)
    "ucl":        {"name": "Лига чемпионов", "short": "Лига чемпионов ⭐", "type": "cross",
                   "odds_sport": "soccer_uefa_champs_league", "list_only": True},
    "uel":        {"name": "Лига Европы", "short": "Лига Европы 🟠", "type": "cross",
                   "odds_sport": "soccer_uefa_europa_league", "list_only": True},
    "euro":       {"name": "Еврокубки (клубы 12 лиг)", "short": "Любые клубы 🇪🇺", "type": "cross"},
    # запасной поиск пары по всем клубам ClubElo (Шахтар, Црвена Звезда и т. п.), в меню не показывается
    "euro_elo":   {"name": "Еврокубки (рейтинг ClubElo)", "type": "elo", "country": None, "hidden": True},
}

# Кандидаты колонок с коэффициентами: сначала средние по рынку, потом конкретные букмекеры.
ODDS_CLOSE = {
    "oh": ["AvgCH", "PSCH", "B365CH", "AvgH", "BbAvH", "B365H", "PSH"],
    "od": ["AvgCD", "PSCD", "B365CD", "AvgD", "BbAvD", "B365D", "PSD"],
    "oa": ["AvgCA", "PSCA", "B365CA", "AvgA", "BbAvA", "B365A", "PSA"],
    "oo": ["AvgC>2.5", "B365C>2.5", "Avg>2.5", "BbAv>2.5", "B365>2.5", "P>2.5"],
    "ou": ["AvgC<2.5", "B365C<2.5", "Avg<2.5", "BbAv<2.5", "B365<2.5", "P<2.5"],
}
ODDS_PRE = {
    "oh": ["AvgH", "BbAvH", "B365H", "PSH", "AvgCH", "PSCH"],
    "od": ["AvgD", "BbAvD", "B365D", "PSD", "AvgCD", "PSCD"],
    "oa": ["AvgA", "BbAvA", "B365A", "PSA", "AvgCA", "PSCA"],
    "oo": ["Avg>2.5", "BbAv>2.5", "B365>2.5", "P>2.5", "AvgC>2.5"],
    "ou": ["Avg<2.5", "BbAv<2.5", "B365<2.5", "P<2.5", "AvgC<2.5"],
}


# Ранние коэффициенты (за 1–3 дня до матча, без закрытия) — для бэктеста «как бот ставит на самом деле»
ODDS_EARLY = {
    "eh": ["AvgH", "BbAvH", "B365H", "PSH"],
    "ed": ["AvgD", "BbAvD", "B365D", "PSD"],
    "ea": ["AvgA", "BbAvA", "B365A", "PSA"],
    "eo": ["Avg>2.5", "BbAv>2.5", "B365>2.5", "P>2.5"],
    "eu": ["Avg<2.5", "BbAv<2.5", "B365<2.5", "P<2.5"],
}


class DataError(Exception):
    pass


def season_codes(n: int, today: date | None = None) -> list[str]:
    """Коды сезонов вида '2526', от старого к новому. Сезон начинается в июле."""
    today = today or date.today()
    start = today.year if today.month >= 7 else today.year - 1
    return [f"{(start - k) % 100:02d}{(start - k + 1) % 100:02d}" for k in reversed(range(n))]


def _fetch(url: str, path: Path, max_age_h: float | None, required: bool = True) -> Path | None:
    """Скачать файл в кэш. max_age_h=None — файл не устаревает (прошлые сезоны)."""
    if path.exists():
        age_h = (time.time() - path.stat().st_mtime) / 3600
        if max_age_h is None or age_h < max_age_h:
            return path
    try:
        resp = requests.get(url, timeout=30, headers={"User-Agent": "football-stats-bot/1.0"})
        resp.raise_for_status()
        if len(resp.content) < 50:
            raise DataError("пустой файл")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(resp.content)
        log.info("Скачано %s", url)
        return path
    except Exception as exc:  # noqa: BLE001
        if path.exists():
            log.warning("Не удалось обновить %s (%s), беру кэш", url, exc)
            return path
        if required:
            raise DataError(f"Не удалось скачать {url}: {exc}") from exc
        log.info("Нет файла %s (%s)", url, exc)
        return None


def _read_csv(path: Path) -> pd.DataFrame:
    for enc in ("utf-8-sig", "latin-1"):
        try:
            df = pd.read_csv(path, encoding=enc, on_bad_lines="skip", low_memory=False)
            df.columns = [str(c).strip() for c in df.columns]
            return df.loc[:, ~df.columns.str.startswith("Unnamed")]
        except UnicodeDecodeError:
            continue
    raise DataError(f"Не удалось прочитать {path}")


def _pick(df: pd.DataFrame, candidates: list[str]) -> pd.Series:
    """Первая непустая колонка из списка (построчно, с подстановкой из следующих)."""
    out = pd.Series(np.nan, index=df.index, dtype=float)
    for col in candidates:
        if col in df.columns:
            out = out.fillna(pd.to_numeric(df[col], errors="coerce"))
    return out.where(out > 1.0)


def _parse_dates(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s.astype(str).str.strip(), dayfirst=True, errors="coerce", format="mixed")


def _normalize(df: pd.DataFrame, odds_map: dict[str, list[str]], with_goals: bool) -> pd.DataFrame:
    home_col = "HomeTeam" if "HomeTeam" in df.columns else "Home"
    away_col = "AwayTeam" if "AwayTeam" in df.columns else "Away"
    out = pd.DataFrame({
        "date": _parse_dates(df["Date"]),
        "time": df["Time"].astype(str).str.strip() if "Time" in df.columns else "",
        "home": df[home_col].astype(str).str.strip(),
        "away": df[away_col].astype(str).str.strip(),
    })
    if with_goals:
        out["hg"] = pd.to_numeric(df.get("FTHG", df.get("HG")), errors="coerce")
        out["ag"] = pd.to_numeric(df.get("FTAG", df.get("AG")), errors="coerce")
        # удары в створ, если есть (только для основных лиг)
        out["hst"] = pd.to_numeric(df["HST"], errors="coerce") if "HST" in df.columns else np.nan
        out["ast"] = pd.to_numeric(df["AST"], errors="coerce") if "AST" in df.columns else np.nan
    for key, cands in odds_map.items():
        out[key] = _pick(df, cands)
    if with_goals:
        for key, cands in ODDS_EARLY.items():
            out[key] = _pick(df, cands)
    else:
        for key, cands in ODDS_FREE.items():
            out[key] = _pick(df, cands)
    out = out.dropna(subset=["date"])
    out = out[(out["home"] != "nan") & (out["away"] != "nan") & (out["home"] != "")]
    if with_goals:
        out = out.dropna(subset=["hg", "ag"])
        out["hg"] = out["hg"].astype(int)
        out["ag"] = out["ag"].astype(int)
    return out


_ODDS_COLS = ["oh", "od", "oa", "oo", "ou"]

# 🆓 для бесплатных сигналов: линия Pinnacle (p*) и максимальный коэффициент среди контор (m*)
ODDS_FREE = {
    "ph": ["PSH"], "pd": ["PSD"], "pa": ["PSA"], "po": ["P>2.5"], "pu": ["P<2.5"],
    "mh": ["MaxH"], "md": ["MaxD"], "ma": ["MaxA"], "mo": ["Max>2.5"], "mu": ["Max<2.5"],
}


def _from_api(df: pd.DataFrame, with_goals: bool) -> pd.DataFrame:
    cols = ["date", "time", "home", "away"] + (["hg", "ag"] if with_goals else [])
    out = df[cols].copy()
    for c in _ODDS_COLS + (["hst", "ast"] if with_goals else []):
        out[c] = np.nan
    return out.sort_values("date").reset_index(drop=True)


def _elo_fixtures(info: dict, days: int) -> pd.DataFrame:
    """Матчи для лиг на рейтинге ClubElo: из The Odds API (с коэффициентами), иначе из ClubElo."""
    import clubelo
    import oddsapi
    today = pd.Timestamp(datetime.now().date())
    if info.get("odds_sport") and oddsapi.enabled():
        try:
            ev = oddsapi.events(info["odds_sport"])
            if not ev.empty:
                ev = ev[(ev["date"] >= today) & (ev["date"] <= today + pd.Timedelta(days=days))].copy()
                ev["home"] = [clubelo.find_club(t, info.get("country"), 0.7) for t in ev["home"]]
                ev["away"] = [clubelo.find_club(t, info.get("country"), 0.7) for t in ev["away"]]
                miss = ev[ev["home"].isna() | ev["away"].isna()]
                if not miss.empty:
                    log.warning("%s: не сопоставлены с ClubElo %d матч(ей)", info["name"], len(miss))
                ev = ev.dropna(subset=["home", "away"])
                return ev.sort_values(["date", "time"]).reset_index(drop=True)
        except (oddsapi.OddsError, clubelo.EloError) as exc:
            log.warning("%s: %s", info["name"], exc)
    if not info.get("country"):
        return pd.DataFrame()
    try:
        df = clubelo.country_fixtures(info["country"], days)
    except clubelo.EloError as exc:
        log.warning("%s: %s", info["name"], exc)
        return pd.DataFrame()
    return _from_api(df, with_goals=False) if not df.empty else pd.DataFrame()


def _cross_fixtures(info: dict, days: int) -> pd.DataFrame:
    """Матчи еврокубков из The Odds API; названия приводятся к нашей модели.
    Клубы, которых нет в наших лигах, остаются с исходным названием (в модели их нет)."""
    import crossleague
    import oddsapi
    if not info.get("odds_sport") or not oddsapi.enabled():
        return pd.DataFrame()
    try:
        ev = oddsapi.events(info["odds_sport"])
    except oddsapi.OddsError as exc:
        log.warning("%s: %s", info["name"], exc)
        return pd.DataFrame()
    if ev.empty:
        return ev
    today = pd.Timestamp(datetime.now().date())
    ev = ev[(ev["date"] >= today) & (ev["date"] <= today + pd.Timedelta(days=days))].copy()
    return _map_cross(ev).sort_values(["date", "time"]).reset_index(drop=True)


def _map_cross(df: pd.DataFrame) -> pd.DataFrame:
    import crossleague
    try:
        pool = crossleague.europe_model()[0].teams
    except crossleague.CrossError:
        return df
    for col in ("home", "away"):
        df[col] = [crossleague.map_team(t, pool) or t for t in df[col]]
    return df


def elo_results(league: str) -> pd.DataFrame:
    """Свежие результаты для лиг без истории матчей (из The Odds API, для дневника)."""
    import clubelo
    import oddsapi
    info = LEAGUES[league]
    if not info.get("odds_sport") or not oddsapi.enabled():
        return empty_results()
    df = oddsapi.scores(info["odds_sport"])
    if df.empty:
        return empty_results()
    if info["type"] == "cross":
        df = _map_cross(df)
    else:
        df["home"] = [clubelo.find_club(t, info.get("country"), 0.7) for t in df["home"]]
        df["away"] = [clubelo.find_club(t, info.get("country"), 0.7) for t in df["away"]]
    return df.dropna(subset=["home", "away", "hg", "ag"])


def empty_results() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype="datetime64[ns]" if c == "date" else "float")
                         for c in ["date", "time", "home", "away", "hg", "ag", "hst", "ast"] + _ODDS_COLS})


def load_results(league: str, n_seasons: int | None = None) -> pd.DataFrame:
    """Сыгранные матчи лиги за последние n сезонов, отсортированные по дате."""
    info = LEAGUES[league]
    n_seasons = n_seasons or config.SEASONS
    if info["type"] in ("elo", "cross"):
        return empty_results()  # у ClubElo и общей модели еврокубков нет своей истории матчей
    if info["type"] == "api":
        import apifootball
        if not apifootball.enabled():
            raise DataError(f"{info['name']}: нужен ключ API-Football (API_FOOTBALL_KEY в .env)")
        try:
            return _from_api(apifootball.league_results(league, n_seasons), with_goals=True)
        except apifootball.ApiError as exc:
            raise DataError(f"{info['name']}: {exc}") from exc
    cache = config.CACHE_DIR
    frames = []
    if info["type"] == "main":
        codes = season_codes(n_seasons)
        for i, code in enumerate(codes):
            is_current = i == len(codes) - 1
            path = _fetch(
                f"{BASE_URL}/mmz4281/{code}/{info['code']}.csv",
                cache / f"{info['code']}_{code}.csv",
                max_age_h=config.CACHE_HOURS if is_current else None,
                required=False,
            )
            if path:
                frames.append(_normalize(_read_csv(path), ODDS_CLOSE, with_goals=True))
    else:
        path = _fetch(f"{BASE_URL}/new/{info['code']}.csv", cache / f"{info['code']}.csv",
                      max_age_h=config.CACHE_HOURS)
        df = _normalize(_read_csv(path), ODDS_CLOSE, with_goals=True)
        cutoff = pd.Timestamp(date.today()) - pd.Timedelta(days=365 * n_seasons + 60)
        frames.append(df[df["date"] >= cutoff])
    if not frames:
        raise DataError(f"Нет данных по лиге {info['name']}")
    df = pd.concat(frames, ignore_index=True)
    df = df.drop_duplicates(subset=["date", "home", "away"]).sort_values("date").reset_index(drop=True)
    if df.empty:
        raise DataError(f"Нет сыгранных матчей по лиге {info['name']}")
    return df


def load_fixtures(league: str, days: int = 7) -> pd.DataFrame:
    """Ближайшие матчи лиги (с коэффициентами, если букмекеры уже дали линию)."""
    info = LEAGUES[league]
    cache = config.CACHE_DIR
    if info["type"] == "elo":
        return _elo_fixtures(info, days)
    if info["type"] == "cross":
        return _cross_fixtures(info, days)
    if info["type"] == "api":
        import apifootball
        try:
            df = apifootball.league_upcoming(league, days) if apifootball.enabled() else pd.DataFrame()
        except apifootball.ApiError as exc:
            log.warning("%s: %s", info["name"], exc)
            df = pd.DataFrame()
        return _from_api(df, with_goals=False) if not df.empty else pd.DataFrame()
    if info["type"] == "main":
        path = _fetch(f"{BASE_URL}/fixtures.csv", cache / "fixtures.csv", max_age_h=3, required=False)
        if not path:
            return pd.DataFrame()
        raw = _read_csv(path)
        if "Div" not in raw.columns:
            return pd.DataFrame()
        raw = raw[raw["Div"].astype(str).str.strip() == info["code"]]
    else:
        path = _fetch(f"{BASE_URL}/new_league_fixtures.csv", cache / "new_league_fixtures.csv",
                      max_age_h=3, required=False)
        if not path:
            return pd.DataFrame()
        raw = _read_csv(path)
        if "Country" not in raw.columns:
            return pd.DataFrame()
        raw = raw[raw["Country"].astype(str).str.strip() == info["country"]]
    if raw.empty:
        return pd.DataFrame()
    df = _normalize(raw, ODDS_PRE, with_goals=False)
    today = pd.Timestamp(datetime.now().date())
    df = df[(df["date"] >= today) & (df["date"] <= today + pd.Timedelta(days=days))]
    return df.sort_values(["date", "time"]).reset_index(drop=True)
