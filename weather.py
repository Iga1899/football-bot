"""🌦 Погода на матч — бесплатный сервис Open-Meteo (без ключа).

Влияние погоды на футбол небольшое: сильный дождь, снег и ветер чуть снижают число голов. Модель бот
по погоде не меняет — это подсказка «для интереса».
"""
from __future__ import annotations

import json
import logging
import re
import time

import pandas as pd
import requests

import config

log = logging.getLogger(__name__)
DIR = config.CACHE_DIR / "weather"
URL = "https://api.open-meteo.com/v1/forecast"

# город -> (широта, долгота)
CITIES = {
    # Англия
    "London": (51.51, -0.13), "Birmingham": (52.48, -1.89), "Liverpool": (53.41, -2.98),
    "Manchester": (53.48, -2.24), "Newcastle": (54.98, -1.62), "Sunderland": (54.91, -1.38),
    "Leeds": (53.80, -1.55), "Nottingham": (52.95, -1.15), "Wolverhampton": (52.59, -2.13),
    "Bournemouth": (50.72, -1.88), "Brighton": (50.86, -0.08), "Burnley": (53.79, -2.23),
    "Leicester": (52.62, -1.14), "Southampton": (50.91, -1.39), "Ipswich": (52.05, 1.15),
    "Luton": (51.88, -0.42), "Sheffield": (53.38, -1.47), "Blackburn": (53.75, -2.48),
    "Bristol": (51.45, -2.59), "Coventry": (52.41, -1.51), "Derby": (52.92, -1.48), "Hull": (53.75, -0.34),
    "Middlesbrough": (54.58, -1.22), "Norwich": (52.63, 1.30), "Oxford": (51.72, -1.21),
    "Portsmouth": (50.80, -1.09), "Preston": (53.77, -2.70), "Stoke": (53.00, -2.18),
    "Swansea": (51.62, -3.94), "Watford": (51.66, -0.40), "West Bromwich": (52.51, -1.96),
    "Wrexham": (53.05, -3.00), "Cardiff": (51.47, -3.20), "Plymouth": (50.39, -4.14),
    "Huddersfield": (53.65, -1.78), "Rotherham": (53.43, -1.36), "Reading": (51.42, -0.98),
    # Шотландия
    "Glasgow": (55.86, -4.25), "Edinburgh": (55.95, -3.19), "Aberdeen": (57.15, -2.09),
    "Dundee": (56.46, -2.97), "Motherwell": (55.79, -3.99), "Kilmarnock": (55.61, -4.50),
    "Paisley": (55.85, -4.42), "Livingston": (55.90, -3.52), "Falkirk": (56.00, -3.78),
    "Perth": (56.40, -3.43), "Dingwall": (57.60, -4.43),
    # Испания
    "Madrid": (40.42, -3.70), "Barcelona": (41.39, 2.17), "Bilbao": (43.26, -2.93), "Sevilla": (37.39, -5.98),
    "Valencia": (39.47, -0.38), "Vigo": (42.24, -8.72), "Vitoria": (42.85, -2.67), "Elche": (38.27, -0.70),
    "Getafe": (40.31, -3.73), "Girona": (41.98, 2.82), "Palma": (39.57, 2.65), "Pamplona": (42.81, -1.64),
    "Oviedo": (43.36, -5.85), "San Sebastian": (43.32, -1.98), "Villarreal": (39.94, -0.10),
    "Las Palmas": (28.12, -15.43), "Leganes": (40.33, -3.76), "Valladolid": (41.65, -4.72),
    "Cadiz": (36.53, -6.29), "Granada": (37.18, -3.60), "Almeria": (36.84, -2.46),
    # Италия
    "Bergamo": (45.70, 9.68), "Bologna": (44.49, 11.34), "Cagliari": (39.22, 9.12), "Como": (45.81, 9.09),
    "Cremona": (45.13, 10.02), "Florence": (43.77, 11.26), "Genoa": (44.41, 8.93), "Verona": (45.44, 10.99),
    "Milan": (45.46, 9.19), "Turin": (45.07, 7.69), "Rome": (41.90, 12.50), "Lecce": (40.35, 18.17),
    "Naples": (40.85, 14.27), "Parma": (44.80, 10.33), "Pisa": (43.72, 10.40), "Reggio Emilia": (44.70, 10.63),
    "Udine": (46.06, 13.24), "Empoli": (43.72, 10.95), "Monza": (45.58, 9.27), "Venice": (45.44, 12.33),
    "Frosinone": (41.64, 13.35), "Salerno": (40.68, 14.77),
    # Германия
    "Augsburg": (48.37, 10.90), "Munich": (48.14, 11.58), "Dortmund": (51.51, 7.47), "Frankfurt": (50.11, 8.68),
    "Freiburg": (47.99, 7.85), "Hamburg": (53.55, 9.99), "Heidenheim": (48.68, 10.15), "Sinsheim": (49.25, 8.88),
    "Cologne": (50.94, 6.96), "Leverkusen": (51.03, 6.98), "Mainz": (50.00, 8.27), "Monchengladbach": (51.18, 6.44),
    "Leipzig": (51.34, 12.37), "Stuttgart": (48.78, 9.18), "Berlin": (52.52, 13.40), "Bremen": (53.08, 8.80),
    "Wolfsburg": (52.42, 10.79), "Bochum": (51.48, 7.22), "Kiel": (54.32, 10.14), "Darmstadt": (49.87, 8.65),
    # Франция
    "Angers": (47.47, -0.55), "Auxerre": (47.80, 3.57), "Brest": (48.39, -4.49), "Le Havre": (49.49, 0.11),
    "Lens": (50.43, 2.83), "Lille": (50.63, 3.06), "Lorient": (47.75, -3.37), "Lyon": (45.76, 4.84),
    "Marseille": (43.30, 5.37), "Metz": (49.12, 6.18), "Monaco": (43.73, 7.42), "Nantes": (47.22, -1.55),
    "Nice": (43.70, 7.27), "Paris": (48.86, 2.35), "Rennes": (48.11, -1.68), "Strasbourg": (48.57, 7.75),
    "Toulouse": (43.60, 1.44), "Reims": (49.26, 4.03), "Montpellier": (43.61, 3.88), "Saint-Etienne": (45.44, 4.39),
    # Нидерланды
    "Amsterdam": (52.37, 4.90), "Alkmaar": (52.63, 4.75), "Rotterdam": (51.92, 4.48), "Eindhoven": (51.44, 5.47),
    "Enschede": (52.22, 6.89), "Utrecht": (52.09, 5.12), "Heerenveen": (52.96, 5.92), "Groningen": (53.22, 6.57),
    "Nijmegen": (51.84, 5.85), "Deventer": (52.25, 6.16), "Sittard": (51.00, 5.87), "Almelo": (52.36, 6.66),
    "Zwolle": (52.52, 6.08), "Breda": (51.59, 4.78), "Velsen": (52.46, 4.63), "Volendam": (52.50, 5.07),
    "Tilburg": (51.56, 5.09), "Waalwijk": (51.69, 5.07), "Almere": (52.37, 5.21),
    # Португалия
    "Lisbon": (38.72, -9.14), "Porto": (41.15, -8.61), "Braga": (41.55, -8.42), "Guimaraes": (41.44, -8.29),
    "Famalicao": (41.41, -8.52), "Barcelos": (41.53, -8.62), "Vila do Conde": (41.35, -8.74),
    "Estoril": (38.71, -9.40), "Arouca": (40.93, -8.25), "Funchal": (32.65, -16.91),
    "Ponta Delgada": (37.74, -25.67), "Amadora": (38.75, -9.23), "Vila das Aves": (41.37, -8.41),
    "Alverca": (38.90, -9.04), "Tondela": (40.52, -8.08), "Faro": (37.02, -7.93),
    # Бельгия
    "Bruges": (51.21, 3.22), "Brussels": (50.85, 4.35), "Genk": (50.97, 5.50), "Antwerp": (51.22, 4.40),
    "Ghent": (51.05, 3.72), "Sint-Truiden": (50.82, 5.19), "Liege": (50.63, 5.57), "Charleroi": (50.41, 4.44),
    "Mechelen": (51.03, 4.48), "Westerlo": (51.09, 4.92), "Leuven": (50.88, 4.70), "Denderleeuw": (50.88, 4.07),
    "La Louviere": (50.48, 4.19), "Waregem": (50.89, 3.43), "Kortrijk": (50.83, 3.26),
    # Турция
    "Istanbul": (41.01, 28.98), "Trabzon": (41.00, 39.72), "Izmir": (38.42, 27.14), "Samsun": (41.29, 36.33),
    "Konya": (37.87, 32.48), "Kayseri": (38.73, 35.48), "Antalya": (36.90, 30.70), "Alanya": (36.54, 31.99),
    "Gaziantep": (37.07, 37.38), "Rize": (41.02, 40.52), "Izmit": (40.77, 29.92), "Ankara": (39.93, 32.86),
    "Sivas": (39.75, 37.02), "Hatay": (36.20, 36.16), "Bodrum": (37.03, 27.43), "Adana": (37.00, 35.32),
    # Греция
    "Piraeus": (37.94, 23.65), "Athens": (37.98, 23.73), "Thessaloniki": (40.64, 22.94), "Heraklion": (35.34, 25.13),
    "Tripoli": (37.51, 22.37), "Volos": (39.36, 22.94), "Agrinio": (38.62, 21.41), "Livadeia": (38.44, 22.88),
    "Larisa": (39.64, 22.42), "Serres": (41.09, 23.55), "Lamia": (38.90, 22.43),
}

# команда (как в football-data, в нижнем регистре без знаков) -> город
TEAMS = {
    # Англия
    "arsenal": "London", "chelsea": "London", "tottenham": "London", "westham": "London", "fulham": "London",
    "crystalpalace": "London", "brentford": "London", "qpr": "London", "millwall": "London", "charlton": "London",
    "astonvilla": "Birmingham", "birmingham": "Birmingham", "liverpool": "Liverpool", "everton": "Liverpool",
    "mancity": "Manchester", "manunited": "Manchester", "newcastle": "Newcastle", "sunderland": "Sunderland",
    "leeds": "Leeds", "nottmforest": "Nottingham", "forest": "Nottingham", "wolves": "Wolverhampton",
    "bournemouth": "Bournemouth", "brighton": "Brighton", "burnley": "Burnley", "leicester": "Leicester",
    "southampton": "Southampton", "ipswich": "Ipswich", "luton": "Luton", "sheffieldunited": "Sheffield",
    "sheffieldweds": "Sheffield", "blackburn": "Blackburn", "bristolcity": "Bristol", "coventry": "Coventry",
    "derby": "Derby", "hull": "Hull", "middlesbrough": "Middlesbrough", "norwich": "Norwich", "oxford": "Oxford",
    "portsmouth": "Portsmouth", "preston": "Preston", "stoke": "Stoke", "swansea": "Swansea", "watford": "Watford",
    "westbrom": "West Bromwich", "wrexham": "Wrexham", "cardiff": "Cardiff", "plymouth": "Plymouth",
    "huddersfield": "Huddersfield", "rotherham": "Rotherham", "reading": "Reading",
    # Шотландия
    "celtic": "Glasgow", "rangers": "Glasgow", "hearts": "Edinburgh", "hibernian": "Edinburgh",
    "aberdeen": "Aberdeen", "dundee": "Dundee", "dundeeunited": "Dundee", "motherwell": "Motherwell",
    "kilmarnock": "Kilmarnock", "stmirren": "Paisley", "livingston": "Livingston", "falkirk": "Falkirk",
    "stjohnstone": "Perth", "rosscounty": "Dingwall",
    # Испания
    "realmadrid": "Madrid", "athmadrid": "Madrid", "vallecano": "Madrid", "getafe": "Getafe", "leganes": "Leganes",
    "barcelona": "Barcelona", "espanol": "Barcelona", "athbilbao": "Bilbao", "betis": "Sevilla", "sevilla": "Sevilla",
    "valencia": "Valencia", "levante": "Valencia", "celta": "Vigo", "alaves": "Vitoria", "elche": "Elche",
    "girona": "Girona", "mallorca": "Palma", "osasuna": "Pamplona", "oviedo": "Oviedo", "sociedad": "San Sebastian",
    "realsociedad": "San Sebastian", "villarreal": "Villarreal", "laspalmas": "Las Palmas",
    "valladolid": "Valladolid", "cadiz": "Cadiz", "granada": "Granada", "almeria": "Almeria",
    # Италия
    "atalanta": "Bergamo", "bologna": "Bologna", "cagliari": "Cagliari", "como": "Como", "cremonese": "Cremona",
    "fiorentina": "Florence", "genoa": "Genoa", "verona": "Verona", "inter": "Milan", "milan": "Milan",
    "juventus": "Turin", "torino": "Turin", "lazio": "Rome", "roma": "Rome", "lecce": "Lecce", "napoli": "Naples",
    "parma": "Parma", "pisa": "Pisa", "sassuolo": "Reggio Emilia", "udinese": "Udine", "empoli": "Empoli",
    "monza": "Monza", "venezia": "Venice", "frosinone": "Frosinone", "salernitana": "Salerno",
    # Германия
    "augsburg": "Augsburg", "bayernmunich": "Munich", "dortmund": "Dortmund", "einfrankfurt": "Frankfurt",
    "freiburg": "Freiburg", "hamburg": "Hamburg", "stpauli": "Hamburg", "heidenheim": "Heidenheim",
    "hoffenheim": "Sinsheim", "fckoln": "Cologne", "leverkusen": "Leverkusen", "mainz": "Mainz",
    "mgladbach": "Monchengladbach", "rbleipzig": "Leipzig", "stuttgart": "Stuttgart", "unionberlin": "Berlin",
    "herthaberlin": "Berlin", "werderbremen": "Bremen", "wolfsburg": "Wolfsburg", "bochum": "Bochum",
    "holsteinkiel": "Kiel", "darmstadt": "Darmstadt",
    # Франция
    "angers": "Angers", "auxerre": "Auxerre", "brest": "Brest", "lehavre": "Le Havre", "lens": "Lens",
    "lille": "Lille", "lorient": "Lorient", "lyon": "Lyon", "marseille": "Marseille", "metz": "Metz",
    "monaco": "Monaco", "nantes": "Nantes", "nice": "Nice", "parisfc": "Paris", "parissg": "Paris",
    "rennes": "Rennes", "strasbourg": "Strasbourg", "toulouse": "Toulouse", "reims": "Reims",
    "montpellier": "Montpellier", "stetienne": "Saint-Etienne",
    # Нидерланды
    "ajax": "Amsterdam", "azalkmaar": "Alkmaar", "feyenoord": "Rotterdam", "spartarotterdam": "Rotterdam",
    "excelsior": "Rotterdam", "psveindhoven": "Eindhoven", "twente": "Enschede", "utrecht": "Utrecht",
    "heerenveen": "Heerenveen", "groningen": "Groningen", "nijmegen": "Nijmegen", "necnijmegen": "Nijmegen",
    "goaheadeagles": "Deventer", "forsittard": "Sittard", "fortunasittard": "Sittard", "heracles": "Almelo",
    "zwolle": "Zwolle", "peczwolle": "Zwolle", "nacbreda": "Breda", "telstar": "Velsen", "volendam": "Volendam",
    "willemii": "Tilburg", "waalwijk": "Waalwijk", "almerecity": "Almere",
    # Португалия
    "benfica": "Lisbon", "splisbon": "Lisbon", "sportinglisbon": "Lisbon", "casapia": "Lisbon", "porto": "Porto",
    "boavista": "Porto", "spbraga": "Braga", "braga": "Braga", "guimaraes": "Guimaraes", "moreirense": "Guimaraes",
    "famalicao": "Famalicao", "gilvicente": "Barcelos", "rioave": "Vila do Conde", "estoril": "Estoril",
    "arouca": "Arouca", "nacional": "Funchal", "santaclara": "Ponta Delgada", "estrela": "Amadora",
    "avs": "Vila das Aves", "alverca": "Alverca", "tondela": "Tondela", "farense": "Faro",
    # Бельгия
    "clubbrugge": "Bruges", "cerclebrugge": "Bruges", "anderlecht": "Brussels", "stgilloise": "Brussels",
    "genk": "Genk", "antwerp": "Antwerp", "beerschotva": "Antwerp", "gent": "Ghent", "sttruiden": "Sint-Truiden",
    "standard": "Liege", "charleroi": "Charleroi", "mechelen": "Mechelen", "westerlo": "Westerlo",
    "ohleuven": "Leuven", "oudheverleeleuven": "Leuven", "dender": "Denderleeuw", "lalouviere": "La Louviere",
    "waregem": "Waregem", "zultewaregem": "Waregem", "kortrijk": "Kortrijk",
    # Турция
    "galatasaray": "Istanbul", "fenerbahce": "Istanbul", "besiktas": "Istanbul", "buyuksehyr": "Istanbul",
    "basaksehir": "Istanbul", "kasimpasa": "Istanbul", "eyupspor": "Istanbul", "karagumruk": "Istanbul",
    "trabzonspor": "Trabzon", "goztep": "Izmir", "goztepe": "Izmir", "samsunspor": "Samsun", "konyaspor": "Konya",
    "kayserispor": "Kayseri", "antalyaspor": "Antalya", "alanyaspor": "Alanya", "gaziantep": "Gaziantep",
    "rizespor": "Rize", "kocaelispor": "Izmit", "genclerbirligi": "Ankara", "ankaragucu": "Ankara",
    "sivasspor": "Sivas", "hatayspor": "Hatay", "bodrumspor": "Bodrum", "addemirspor": "Adana",
    # Греция
    "olympiakos": "Piraeus", "olympiacos": "Piraeus", "panathinaikos": "Athens", "aek": "Athens",
    "atromitos": "Athens", "kifisia": "Athens", "paok": "Thessaloniki", "aris": "Thessaloniki",
    "oficrete": "Heraklion", "asteras": "Tripoli", "asterastripolis": "Tripoli", "volos": "Volos",
    "volosnfc": "Volos", "panetolikos": "Agrinio", "levadeiakos": "Livadeia", "larisa": "Larisa",
    "panserraikos": "Serres", "lamia": "Lamia",
    # короткие названия
    "az": "Alkmaar", "alkmaar": "Alkmaar", "atletico": "Madrid", "bayern": "Munich", "bilbao": "Bilbao",
    "brugge": "Bruges", "frankfurt": "Frankfurt", "gladbach": "Monchengladbach", "leipzig": "Leipzig",
    "psv": "Eindhoven", "sporting": "Lisbon", "werder": "Bremen", "manchesterunited": "Manchester",
    "manchestercity": "Manchester", "nottinghamforest": "Nottingham", "westhamunited": "London",
}
# Украина (УПЛ) не включена: из-за войны клубы часто играют не в своих городах.

# коды погоды WMO -> текст
_CODES = [((0,), "☀️ ясно"), ((1, 2), "🌤 малооблачно"), ((3,), "☁️ пасмурно"), ((45, 48), "🌫 туман"),
          ((51, 53, 55, 56, 57), "🌦 морось"), ((61, 63, 80, 81), "🌧 дождь"), ((65, 82), "🌧 сильный дождь"),
          ((66, 67), "🌧 ледяной дождь"), ((71, 73, 75, 77, 85, 86), "❄️ снег"), ((95, 96, 99), "⛈ гроза")]


def _key(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def coords(team: str) -> tuple[float, float] | None:
    city = TEAMS.get(_key(team))
    return CITIES.get(city) if city else None


def _forecast(lat: float, lon: float) -> dict | None:
    DIR.mkdir(parents=True, exist_ok=True)
    path = DIR / f"{lat:.2f}_{lon:.2f}.json"
    if path.exists() and time.time() - path.stat().st_mtime < 3 * 3600:
        try:
            return json.loads(path.read_text())
        except ValueError:
            pass
    try:
        r = requests.get(URL, params={"latitude": lat, "longitude": lon, "timezone": config.TIMEZONE,
                                      "hourly": "temperature_2m,precipitation,wind_speed_10m,weather_code",
                                      "forecast_days": 16}, timeout=(5, 10))
        r.raise_for_status()
        js = r.json()
    except Exception as exc:  # noqa: BLE001 — погода не должна ломать прогноз
        log.info("Погода недоступна: %s", exc)
        return None
    path.write_text(json.dumps(js))
    return js


def line(home: str, kickoff) -> str:
    """Строка о погоде на время матча (по Киеву) или пустая строка."""
    c = coords(home)
    if c is None or kickoff is None:
        return ""
    ko = pd.Timestamp(kickoff)
    if ko.hour == 0 and ko.minute == 0:  # время неизвестно — берём вечер
        ko += pd.Timedelta(hours=19)
    js = _forecast(*c)
    try:
        h = js["hourly"]
        times = pd.to_datetime(h["time"])
        i = int(abs(times - ko.floor("h")).argmin())
        if abs(times[i] - ko) > pd.Timedelta(hours=2):
            return ""  # прогноза на такую дату ещё нет (больше 16 дней)
        temp, rain, wind, code = (h["temperature_2m"][i], h["precipitation"][i], h["wind_speed_10m"][i],
                                  h["weather_code"][i])
    except Exception:  # noqa: BLE001
        return ""
    sky = next((t for codes, t in _CODES if code in codes), "")
    parts = [f"{temp:+.0f}°", sky]
    if rain and rain >= 0.1:
        parts.append(f"осадки {rain:.1f} мм/ч")
    parts.append(f"ветер {wind:.0f} км/ч")
    note = ""
    if (rain or 0) >= 2 or (wind or 0) >= 35 or code in (65, 71, 73, 75, 82, 86):
        note = " — <i>тяжёлые условия: голов в среднем чуть меньше</i>"
    elif (temp or 0) >= 30:
        note = " — <i>жара: темп ниже</i>"
    return "🌦 Погода на матч: " + ", ".join(p for p in parts if p) + note
