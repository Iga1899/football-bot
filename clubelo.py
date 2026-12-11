"""ClubElo (clubelo.com): рейтинг Эло всех европейских клубов на текущий день. Бесплатно, без ключа.

Используется для:
  * Украинской Премьер-лиги (свежий рейтинг вместо истории матчей);
  * еврокубков: все клубы в одной шкале, можно сравнивать команды из разных стран;
  * «второго мнения» к прогнозу нашей модели.

Рейтинг Эло переводится в модель Пуассона: разница в 400 очков = шансы 10 к 1,
коэффициент перевода подобран так, чтобы ожидаемый результат совпадал с формулой Эло.
"""
from __future__ import annotations

import io
import logging
import math
import time
from datetime import date

import numpy as np
import pandas as pd
import requests

import config
from model import Model

log = logging.getLogger(__name__)

URLS = ["https://api.clubelo.com", "http://api.clubelo.com"]
HFA = 65.0            # преимущество своего поля в очках Эло (в среднем по Европе)
BASE_GOALS = 1.35     # средние голы команды за матч

# страна ClubElo для наших лиг
COUNTRY = {"epl": "ENG", "champ": "ENG", "laliga": "ESP", "seriea": "ITA", "bundesliga": "GER",
           "ligue1": "FRA", "eredivisie": "NED", "portugal": "POR", "upl": "UKR"}


class EloError(Exception):
    pass


_DOWN_UNTIL = 0.0     # после неудачи не дёргаем ClubElo 15 минут, чтобы бот не зависал
_DOWN_MSG = ""


def _get_csv(path: str, cache_name: str, ttl_hours: float) -> pd.DataFrame:
    cache = config.CACHE_DIR / "clubelo" / cache_name
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists() and time.time() - cache.stat().st_mtime < ttl_hours * 3600:
        return pd.read_csv(cache)
    global _DOWN_UNTIL, _DOWN_MSG
    if time.time() < _DOWN_UNTIL:
        if cache.exists():
            return pd.read_csv(cache)
        raise EloError(_DOWN_MSG)
    last_exc = None
    for base in URLS:
        try:
            r = requests.get(f"{base}/{path}", timeout=(8, 30), headers={"User-Agent": "football-stats-bot/1.0"})
            r.raise_for_status()
            if len(r.content) < 50:
                raise EloError("пустой ответ")
            df = pd.read_csv(io.StringIO(r.text))
            df.to_csv(cache, index=False)
            return df
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
                log.warning("ClubElo %s: %s", base, exc)
    _DOWN_UNTIL = time.time() + 15 * 60
    _DOWN_MSG = "сайт рейтингов ClubElo сейчас не отвечает, попробуйте позже"
    log.warning("ClubElo недоступен: %s", last_exc)
    if cache.exists():
        log.warning("ClubElo недоступен (%s), беру кэш", last_exc)
        return pd.read_csv(cache)
    raise EloError(_DOWN_MSG)


def ratings() -> pd.DataFrame:
    """Текущий рейтинг: колонки Club, Country, Level, Elo."""
    df = _get_csv(date.today().isoformat(), "ratings.csv", ttl_hours=12)
    df = df.dropna(subset=["Club", "Elo"])
    df["Elo"] = pd.to_numeric(df["Elo"], errors="coerce")
    df["Level"] = pd.to_numeric(df.get("Level"), errors="coerce")
    return df.dropna(subset=["Elo"])


def fixtures() -> pd.DataFrame:
    """Ближайшие матчи, которые знает ClubElo: Date, Country, Home, Away."""
    df = _get_csv("Fixtures", "fixtures.csv", ttl_hours=6)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    return df.dropna(subset=["Date"])


# ---------- перевод Эло в модель Пуассона ----------

def _we_poisson(sup: float) -> float:
    """Ожидаемый результат (победа=1, ничья=0.5) при разнице сил sup (в логарифме голов)."""
    lh, la = BASE_GOALS * math.exp(sup / 2), BASE_GOALS * math.exp(-sup / 2)
    g = np.arange(11)
    fact = np.array([math.factorial(int(k)) for k in g])
    ph, pa = np.exp(-lh) * lh ** g / fact, np.exp(-la) * la ** g / fact
    m = np.outer(ph, pa)
    m /= m.sum()
    i, j = np.indices(m.shape)
    return float(m[i > j].sum() + 0.5 * np.trace(m))


def _calibrate(dr: float = 200.0) -> float:
    """Коэффициент b: sup = b * разница Эло, чтобы ожидаемый результат совпадал с формулой Эло."""
    target = 1 / (1 + 10 ** (-dr / 400))
    lo, hi = 0.0, 0.01  # sup до 2 (≈ 3.7 гола против 0.5) — с запасом
    for _ in range(60):
        mid = (lo + hi) / 2
        if _we_poisson(mid * dr) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


B = _calibrate()


def model_for(clubs: pd.DataFrame) -> Model:
    """Модель из рейтинга Эло (clubs: колонки Club, Elo)."""
    mean = clubs["Elo"].mean()
    teams = sorted(clubs["Club"])
    elo = dict(zip(clubs["Club"], clubs["Elo"]))
    return Model(
        teams=teams,
        attack={t: B * (elo[t] - mean) / 2 for t in teams},
        defence={t: -B * (elo[t] - mean) / 2 for t in teams},
        intercept=math.log(BASE_GOALS),
        home_adv=B * HFA,
        games={t: 99 for t in teams},  # у Эло нет «малой выборки»
    )


def country_model(country: str) -> Model:
    r = ratings()
    clubs = r[(r["Country"] == country) & (r["Level"].fillna(1) == 1)]
    if clubs.empty:
        raise EloError(f"в ClubElo нет клубов страны {country}")
    return model_for(clubs)


def europe_model() -> Model:
    r = ratings()
    clubs = r[r["Level"].fillna(1) == 1]
    if clubs.empty:
        raise EloError("пустой рейтинг ClubElo")
    return model_for(clubs)


def country_fixtures(country: str, days: int) -> pd.DataFrame:
    f = fixtures()
    today = pd.Timestamp.now().normalize()
    f = f[(f["Country"] == country) & (f["Date"] >= today) & (f["Date"] <= today + pd.Timedelta(days=days))]
    return pd.DataFrame({"date": f["Date"].dt.normalize(), "time": "", "home": f["Home"], "away": f["Away"]})


# ---------- второе мнение для наших лиг ----------

def find_club(name: str, country: str | None, threshold: float = 0.75) -> str | None:
    """Название клуба в ClubElo по названию из другого источника (country=None — вся Европа)."""
    import difflib
    from apifootball import similarity
    r = ratings()
    pool = (r[r["Country"] == country] if country else r[r["Level"].fillna(1) == 1])["Club"].tolist()
    if name in pool:
        return name
    def score(c):
        return (similarity(name, c), difflib.SequenceMatcher(None, name.lower(), c.lower()).ratio())
    best = max(pool, key=score, default=None)
    return best if best and score(best)[0] >= threshold else None


def second_opinion(league: str, home: str, away: str) -> dict | None:
    """Вероятности по рейтингу ClubElo для пары из нашей лиги (или None)."""
    country = COUNTRY.get(league)
    if not country:
        return None
    h, a = find_club(home, country), find_club(away, country)
    if not h or not a or h == a:
        return None
    r = ratings().set_index("Club")
    m = model_for(pd.DataFrame({"Club": [h, a], "Elo": [r.at[h, "Elo"], r.at[a, "Elo"]]}))
    p = m.predict(h, a)
    p["elo_home"], p["elo_away"] = float(r.at[h, "Elo"]), float(r.at[a, "Elo"])
    return p
