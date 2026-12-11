"""Сила клубов из разных лиг на одной шкале — для Лиги чемпионов и Лиги Европы.

Берём модели национальных лиг (football-data.co.uk), каждая из которых меряет команды
относительно «средней команды своей лиги», и сдвигаем их на разницу в уровне лиг.
Уровень лиги — средний рейтинг Эло её клубов: из ClubElo, если сайт доступен,
иначе — приблизительные значения ниже (их можно подправлять).
"""
from __future__ import annotations

import difflib
import logging
import threading
import time

import config
from model import Model

log = logging.getLogger(__name__)

# средний Эло клубов лиги (приблизительно, по ClubElo 2025–2026)
LEAGUE_ELO = {
    "epl": 1790, "laliga": 1720, "seriea": 1720, "bundesliga": 1700, "ligue1": 1650,
    "champ": 1600, "portugal": 1580, "eredivisie": 1580, "belgium": 1550, "turkey": 1540,
    "greece": 1510, "scotland": 1460,
}
# страна и уровень в ClubElo — чтобы уточнить таблицу выше, когда ClubElo доступен
ELO_COUNTRY = {
    "epl": ("ENG", 1), "champ": ("ENG", 2), "laliga": ("ESP", 1), "seriea": ("ITA", 1),
    "bundesliga": ("GER", 1), "ligue1": ("FRA", 1), "portugal": ("POR", 1), "eredivisie": ("NED", 1),
    "belgium": ("BEL", 1), "turkey": ("TUR", 1), "greece": ("GRE", 1), "scotland": ("SCO", 1),
}

# названия из The Odds API (и другие частые варианты) → названия football-data.co.uk
NAMES = {
    "inter milan": "Inter", "internazionale": "Inter", "ac milan": "Milan", "as roma": "Roma",
    "atalanta bc": "Atalanta", "ss lazio": "Lazio", "ssc napoli": "Napoli", "juventus fc": "Juventus",
    "atletico madrid": "Ath Madrid", "atlético madrid": "Ath Madrid", "athletic bilbao": "Ath Bilbao",
    "athletic club": "Ath Bilbao", "real betis": "Betis", "real sociedad": "Sociedad", "celta vigo": "Celta",
    "manchester city": "Man City", "manchester united": "Man United", "tottenham hotspur": "Tottenham",
    "newcastle united": "Newcastle", "nottingham forest": "Nott'm Forest", "wolverhampton wanderers": "Wolves",
    "west ham united": "West Ham", "brighton and hove albion": "Brighton", "leicester city": "Leicester",
    "paris saint germain": "Paris SG", "paris saint-germain": "Paris SG", "psg": "Paris SG",
    "as monaco": "Monaco", "olympique marseille": "Marseille", "olympique lyonnais": "Lyon", "rc lens": "Lens",
    "stade brestois": "Brest", "ogc nice": "Nice", "losc lille": "Lille", "stade rennais": "Rennes",
    "bayern munich": "Bayern Munich", "fc bayern munich": "Bayern Munich", "borussia dortmund": "Dortmund",
    "bayer leverkusen": "Leverkusen", "eintracht frankfurt": "Ein Frankfurt",
    "borussia monchengladbach": "M'gladbach", "vfb stuttgart": "Stuttgart", "sc freiburg": "Freiburg",
    "tsg hoffenheim": "Hoffenheim", "1899 hoffenheim": "Hoffenheim", "1. fc union berlin": "Union Berlin",
    "vfl wolfsburg": "Wolfsburg", "1. fsv mainz 05": "Mainz", "fsv mainz 05": "Mainz", "werder bremen": "Werder Bremen",
    "sporting lisbon": "Sp Lisbon", "sporting cp": "Sp Lisbon", "sc braga": "Sp Braga", "sporting braga": "Sp Braga",
    "fc porto": "Porto", "sl benfica": "Benfica", "vitoria guimaraes": "Guimaraes",
    "psv eindhoven": "PSV Eindhoven", "psv": "PSV Eindhoven", "az alkmaar": "AZ Alkmaar", "fc twente": "Twente",
    "fc utrecht": "Utrecht", "ajax amsterdam": "Ajax", "afc ajax": "Ajax",
    "club brugge": "Club Brugge", "club brugge kv": "Club Brugge", "union saint-gilloise": "St. Gilloise",
    "union saint gilloise": "St. Gilloise", "royal antwerp": "Antwerp", "krc genk": "Genk", "kaa gent": "Gent",
    "rsc anderlecht": "Anderlecht", "standard liege": "Standard",
    "galatasaray sk": "Galatasaray", "fenerbahce sk": "Fenerbahce", "besiktas jk": "Besiktas",
    "trabzonspor": "Trabzonspor", "istanbul basaksehir": "Buyuksehyr", "basaksehir": "Buyuksehyr",
    "celtic fc": "Celtic", "rangers fc": "Rangers", "glasgow rangers": "Rangers", "heart of midlothian": "Hearts",
    "aberdeen fc": "Aberdeen", "hibernian fc": "Hibernian",
    "olympiacos": "Olympiakos", "olympiacos piraeus": "Olympiakos", "paok thessaloniki": "PAOK", "paok fc": "PAOK",
    "aek athens": "AEK", "panathinaikos fc": "Panathinaikos",
}


class CrossError(Exception):
    pass


_lock = threading.Lock()
_cache: tuple[float, Model, dict[str, str]] | None = None


def _league_levels() -> dict[str, float]:
    """Средний Эло лиг: из ClubElo, если доступен, иначе таблица LEAGUE_ELO."""
    levels = dict(LEAGUE_ELO)
    try:
        import clubelo
        r = clubelo.ratings()
        for lg, (country, level) in ELO_COUNTRY.items():
            clubs = r[(r["Country"] == country) & (r["Level"].fillna(1) == level)]
            if len(clubs) >= 8:
                levels[lg] = float(clubs["Elo"].mean())
    except Exception as exc:  # noqa: BLE001
        log.info("Уровни лиг — по встроенной таблице (ClubElo: %s)", exc)
    return levels


def europe_model() -> tuple[Model, dict[str, str]]:
    """Общая модель клубов всех лиг: (модель, {команда: лига})."""
    global _cache
    with _lock:
        if _cache and time.time() - _cache[0] < config.CACHE_HOURS * 3600:
            return _cache[1], _cache[2]
    import clubelo
    import service  # импорт здесь, чтобы не было циклического импорта
    levels = _league_levels()
    ref = sum(levels.values()) / len(levels)
    parts = []
    for lg in LEAGUE_ELO:
        try:
            m, df = service.get(lg)
        except Exception as exc:  # noqa: BLE001
            log.warning("Общая модель: пропускаю %s: %s", lg, exc)
            continue
        parts.append((lg, m, set(service._current_teams(m, df))))
    if not parts:
        raise CrossError("нет данных ни по одной лиге")
    c = sum(m.intercept for _, m, _ in parts) / len(parts)
    home = sum(m.home_adv for _, m, _ in parts) / len(parts)
    attack, defence, games, league_of = {}, {}, {}, {}
    # сначала высшие лиги: команда, которая есть и в АПЛ, и в Чемпионшипе, берётся из текущей
    for lg, m, cur in parts:
        shift = (m.intercept - c) / 2
        off = clubelo.B * (levels[lg] - ref) / 2
        for t in cur:
            if t in league_of:
                continue
            attack[t] = m.attack[t] + shift + off
            defence[t] = m.defence[t] + shift - off
            games[t] = m.games.get(t, 0)
            league_of[t] = lg
    model = Model(teams=sorted(attack), attack=attack, defence=defence, intercept=c,
                  home_adv=home, games=games)
    with _lock:
        _cache = (time.time(), model, league_of)
    return model, league_of


def league_of(team: str) -> str | None:
    try:
        return europe_model()[1].get(team)
    except CrossError:
        return None


def map_team(name: str, pool: list[str]) -> str | None:
    """Название из The Odds API → название в нашей модели (или None)."""
    from apifootball import similarity
    if name in pool:
        return name
    key = name.lower().strip()
    if key in NAMES and NAMES[key] in pool:
        return NAMES[key]
    def score(t):
        return (similarity(name, t), difflib.SequenceMatcher(None, name.lower(), t.lower()).ratio())
    ranked = sorted(pool, key=score, reverse=True)
    if not ranked or score(ranked[0])[0] < 0.8:
        return None
    if len(ranked) > 1 and score(ranked[1]) == score(ranked[0]):
        return None  # неоднозначно (например, «Inter Milan»: Inter или Milan?) — лучше пропустить
    return ranked[0]


def reset() -> None:
    """Сбросить кэш (после перенастройки лиг)."""
    global _cache
    with _lock:
        _cache = None
