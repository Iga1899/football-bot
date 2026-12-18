"""Логика бота: готовит текстовые ответы (HTML для Telegram)."""
from __future__ import annotations

import difflib
import logging
import re
import threading
import time
from datetime import datetime
from html import escape

import pandas as pd

import backtest
import tuning
import value
from aliases import ALIASES, translit

_EN2RU = str.maketrans("qwertyuiop[]asdfghjkl;'zxcvbnm,.`", "йцукенгшщзхъфывапролджэячсмитьбюё")


_UA2RU = str.maketrans({"ё": "е", "і": "и", "ї": "и", "є": "е", "ґ": "г"})


def fix_layout(text: str) -> str:
    """Текст, набранный в английской раскладке вместо русской: vbkfy -> милан."""
    return text.lower().translate(_EN2RU)
import config
import data
from model import Model, fit

log = logging.getLogger(__name__)
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

_lock = threading.RLock()  # реентерабельный: модель еврокубков строится из моделей лиг
_models: dict[str, tuple[float, Model, pd.DataFrame]] = {}
_backtests: dict[str, tuple[float, str]] = {}


class UserError(Exception):
    """Ошибка, которую можно показать пользователю как есть."""


# ---------- общие помощники ----------

def league_key(text: str | None) -> str | None:
    if not text:
        return None
    t = text.strip().lower()
    return t if t in data.LEAGUES else None


def get(league: str) -> tuple[Model, pd.DataFrame]:
    """Модель и результаты лиги (кэш в памяти, переобучение раз в CACHE_HOURS)."""
    with _lock:
        cached = _models.get(league)
        if cached and time.time() - cached[0] < config.CACHE_HOURS * 3600:
            return cached[1], cached[2]
        if data.LEAGUES[league]["type"] == "cross":
            import crossleague
            try:
                model = crossleague.europe_model()[0]
            except crossleague.CrossError as exc:
                raise UserError(f"{data.LEAGUES[league]['name']}: {exc}") from exc
            df = data.empty_results()
            _models[league] = (time.time(), model, df)
            return model, df
        if data.LEAGUES[league]["type"] == "elo":
            import clubelo
            country = data.LEAGUES[league].get("country")
            try:
                model = clubelo.country_model(country) if country else clubelo.europe_model()
            except clubelo.EloError as exc:
                raise UserError(f"{data.LEAGUES[league]['name']}: {exc}") from exc
            df = data.empty_results()
            _models[league] = (time.time(), model, df)
            return model, df
        try:
            df = data.load_results(league)
        except data.DataError as exc:
            raise UserError(str(exc)) from exc
        model = fit(df, ref_date=pd.Timestamp.now().normalize() + pd.Timedelta(days=1),
                    half_life_days=config.HALF_LIFE_DAYS, shots_weight=tuning.shots(league),
                    level_half_life=tuning.level(league) or None)
        _models[league] = (time.time(), model, df)
        return model, df


def forget(league: str) -> None:
    """Сбросить кэш модели лиги (после новой настройки) и зависящей от неё модели еврокубков."""
    import crossleague
    with _lock:
        for lg in (league, "ucl", "uel", "euro"):
            _models.pop(lg, None)
            _backtests.pop(lg, None)
        crossleague.reset()


def _current_teams(model: Model, df: pd.DataFrame) -> list[str]:
    """Команды, игравшие в последние ~120 дней (т.е. текущий состав лиги)."""
    if df.empty:
        return model.teams
    recent = df[df["date"] >= df["date"].max() - pd.Timedelta(days=120)]
    cur = set(recent["home"]) | set(recent["away"])
    return [t for t in model.teams if t in cur] or model.teams


def _sound(name: str) -> str:
    """Грубый «звуковой» ключ английского названия, чтобы русская запись на слух находила команду."""
    s = name.lower()
    for x, y in (("kh", "h"), ("uo", "w"), ("ua", "wa"), ("ph", "f"), ("th", "t"), ("ck", "k"), ("wh", "w"),
                 ("v", "w"), ("c", "k"), ("q", "k"), ("x", "ks"), ("y", "i"), ("j", "dj"), ("'", ""),
                 ("d", "t"), ("b", "p"), ("g", "k"), ("z", "s")):
        s = s.replace(x, y)
    s = re.sub(r"[aeiou]+", lambda m: "a" if m.group(0)[0] in "ao" else "i", s)
    return re.sub(r"(.)\1+", r"\1", re.sub(r"[^a-z ]", "", s)).strip()


def resolve_team(model: Model, df: pd.DataFrame, query: str, strict: bool = False) -> str:
    """Найти команду по запросу. strict=True — только точные совпадения (для поиска лиги)."""
    q = " ".join(query.strip().lower().translate(_UA2RU).split())
    teams = model.teams
    low = {t.lower(): t for t in teams}
    # варианты запроса: как есть и «не в той раскладке» (vbkfy -> милан)
    variants = [q]
    if re.search(r"[a-z]", q):
        variants.append(fix_layout(q))
    alias_miss = None
    for v in variants:
        if v in low:
            return low[v]
        if v in ALIASES:
            for cand in ALIASES[v]:
                if cand.lower() in low:
                    return low[cand.lower()]
            alias_miss = alias_miss or v
        if any("а" <= ch <= "я" for ch in v):
            t = translit(v)
            if t in low:
                return low[t]
    if alias_miss:
        raise UserError(f"«{escape(query)}» ({escape(ALIASES[alias_miss][0])}) нет в этой лиге.")
    if any("а" <= ch <= "я" for ch in q):
        q = translit(q)
    current = _current_teams(model, df)
    if strict:
        starts = [t for t in current if t.lower().startswith(q)] if len(q) >= 3 else []
        if len(starts) == 1:
            return starts[0]
        raise UserError("нет точного совпадения")
    starts = [t for t in current if t.lower().startswith(q)] or [t for t in teams if t.lower().startswith(q)]
    if len(starts) == 1:
        return starts[0]
    contains = [t for t in current if q in t.lower()]
    if len(contains) == 1:
        return contains[0]
    close = difflib.get_close_matches(q, list(low), n=1, cutoff=0.8)
    if close:
        return low[close[0]]
    # «по звучанию»: вотворд / уотфорд / votford → Watford
    keys = {}
    for t in current:
        keys.setdefault(_sound(t), t)
    close = difflib.get_close_matches(_sound(q), list(keys), n=1, cutoff=0.8) if len(q) >= 4 else []
    if close:
        return keys[close[0]]
    hint = ", ".join((starts or contains)[:5])
    raise UserError(f"Не нашёл команду «{escape(query)}»." + (f" Может: {escape(hint)}?" if hint else
                    " Список команд: /teams"))


def find_league(queries: list[str], preferred: str, strict_only: bool = False) -> tuple[str, list[str]]:
    """Найти лигу, где есть все команды из запроса. Сначала текущая лига, потом остальные;
    сначала точные совпадения, потом нечёткие. Возвращает (лига, найденные названия)."""
    # ЛЧ/ЛЕ — только списки матчей; свободный поиск пары идёт через «euro» (все клубы ClubElo)
    searchable = [k for k in data.LEAGUES if not data.LEAGUES[k].get("list_only")]
    if data.LEAGUES.get(preferred, {}).get("list_only"):
        preferred = "euro"
    order = [preferred] + [k for k in searchable if k != preferred]
    for strict in ((True,) if strict_only else (True, False)):
        for lg in order:
            try:
                model, df = get(lg)
                return lg, [resolve_team(model, df, q, strict=strict) for q in queries]
            except UserError:
                continue
    if strict_only:
        raise UserError("нет точного совпадения")
    # не нашли лигу со всеми командами: проверим, не из разных ли они лиг
    if len(queries) > 1:
        found = {}
        for q in queries:
            for lg in order:
                try:
                    model, df = get(lg)
                    found[q] = (lg, resolve_team(model, df, q, strict=True))
                    break
                except UserError:
                    continue
        if len(found) == len(queries) and len({lg for lg, _ in found.values()}) > 1:
            names = ", ".join(f"{escape(n)} ({data.LEAGUES[lg]['name']})" for lg, n in found.values())
            raise UserError(f"Команды из разных лиг: {names}. Такие матчи (еврокубки) модель пока не считает.")
    model, df = get(preferred)
    for q in queries:  # покажем понятную ошибку по первой ненайденной команде
        try:
            resolve_team(model, df, q)
        except UserError as exc:
            if "нет в этой лиге" in str(exc):
                raise UserError(str(exc).replace("нет в этой лиге", "нет ни в одной из наших лиг") +
                                "\nУкраинские и другие клубы вне 12 лиг считаются по рейтингу ClubElo, "
                                "а он сейчас недоступен с сервера.") from exc
            raise
    raise UserError("Не нашёл эти команды ни в одной лиге. Список команд: /teams")


def guess_pair(text: str, league: str) -> tuple[str, str] | None:
    """«милан наполи» без дефиса: пробуем разрезать по каждому пробелу."""
    words = text.split()
    # сначала ищем разрез, где обе команды найдены точно («West Brom | Sheffield united»),
    # и только потом — приблизительно («West | Brom Sheffield united» дало бы West Ham)
    for strict_only in (True, False):
        for i in range(1, len(words)):
            a, b = " ".join(words[:i]), " ".join(words[i:])
            try:
                _, (h, w) = find_league([a, b], league, strict_only=strict_only)
            except UserError:
                continue
            if h != w:
                return a, b
    return None


def stale_note(df: pd.DataFrame) -> str:
    """Предупреждение, если последний сыгранный матч в базе слишком старый."""
    if df.empty:
        return ""
    last = df["date"].max()
    today = pd.Timestamp.now().normalize()
    # летом (июнь-июль) межсезонье — старые данные нормальны
    if today - last > pd.Timedelta(days=45) and today.month not in (6, 7):
        return (f"⚠️ Последний матч в базе: {last:%d.%m.%Y} — данные устарели, прогноз неточен. "
                "Для лиг из API-Football: возможно, бесплатный тариф не даёт текущий сезон.\n")
    return ""


def pct(p: float) -> str:
    return f"{p * 100:.0f}%"


def fair(p: float) -> str:
    return f"{1 / p:.2f}" if p > 0.001 else "—"


def _odds(o) -> str:
    return f"{o:.2f}" if o == o and o is not None else "—"  # o == o — проверка на NaN


def _value_lines(p: dict, odds: dict, league: str) -> list[str]:
    return [value.describe(x) for x in value.signals(p, odds, w=tuning.weight(league))]


def _form(df: pd.DataFrame, team: str, n: int = 5) -> list[str]:
    games = df[(df["home"] == team) | (df["away"] == team)].tail(n)
    out = []
    for r in games.itertuples():
        home = r.home == team
        gf, ga = (r.hg, r.ag) if home else (r.ag, r.hg)
        mark = "🟢" if gf > ga else "🟡" if gf == ga else "🔴"
        opp = r.away if home else r.home
        out.append(f"{mark} {r.date:%d.%m} {'д' if home else 'г'} {escape(opp)} {gf}:{ga}")
    return out


def _form_short(df: pd.DataFrame, team: str, n: int = 5) -> str:
    return "".join(s[0] for s in _form(df, team, n))


def format_prediction(p: dict, df: pd.DataFrame, model: Model, odds: dict | None = None,
                      league: str = "") -> str:
    h, a = escape(p["home"]), escape(p["away"])
    lines = [
        f"<b>{h} — {a}</b>",
        f"Ожидаемые голы: {p['xg_home']:.2f} — {p['xg_away']:.2f}",
        "",
        f"П1 <b>{pct(p['p_home'])}</b> (честный коэф. {fair(p['p_home'])})",
        f"Х  <b>{pct(p['p_draw'])}</b> ({fair(p['p_draw'])})",
        f"П2 <b>{pct(p['p_away'])}</b> ({fair(p['p_away'])})",
        f"ТБ 2.5 {pct(p['p_over25'])} ({fair(p['p_over25'])}) · ТМ 2.5 {pct(p['p_under25'])} ({fair(p['p_under25'])})",
        f"Обе забьют: да {pct(p['p_btts'])} ({fair(p['p_btts'])}) · нет {pct(1 - p['p_btts'])}",
        "Вероятные счета: " + ", ".join(f"{s} ({pct(q)})" for s, q in p["top_scores"][:4]),
    ]
    if odds and any(v == v and v is not None for v in odds.values()):
        lines += ["", "Коэф. рынка: П1 {} · Х {} · П2 {} · ТБ {} · ТМ {}".format(
            *(_odds(odds.get(k)) for k in ("oh", "od", "oa", "oo", "ou")))]
        vals = _value_lines(p, odds, league)
        lines += (vals if vals else ["Value-ставок нет."])
    if not df.empty:
        lines += ["", f"Форма {h}: {_form_short(df, p['home'])}   {a}: {_form_short(df, p['away'])}"]
    few = [t for t in (p["home"], p["away"]) if model.games.get(t, 0) < 8]
    if few:
        lines.append("⚠️ Мало матчей в базе у: " + ", ".join(escape(t) for t in few) +
                     " — прогноз менее надёжен.")
    return "\n".join(lines)


# ---------- команды ----------

def text_leagues(current: str) -> str:
    lines = ["<b>Лиги</b> (выбрать: /league код)"]
    for k, v in data.LEAGUES.items():
        if v.get("hidden"):
            continue
        mark = " ← текущая" if k == current else ""
        lines.append(f"<code>{k}</code> — {v['name']}{mark}")
    return "\n".join(lines)


def text_predict(league: str, home_q: str, away_q: str) -> str:
    return predict(league, home_q, away_q)[0]


def adjust(model: Model, home: str, away: str, adj: tuple[int, int]) -> Model:
    """Ручная поправка на составы/травмы: команда ослаблена на x% (по соотношению голов).
    Половина — меньше забивает, половина — больше пропускает."""
    import dataclasses
    import math
    att, dfn = dict(model.attack), dict(model.defence)
    for team, x in ((home, adj[0]), (away, adj[1])):
        if x:
            shift = -math.log(1 - min(x, 90) / 100)
            att[team] -= shift / 2
            dfn[team] += shift / 2
    return dataclasses.replace(model, attack=att, defence=dfn)


def predict(league: str, home_q: str, away_q: str,
            adj: tuple[int, int] = (0, 0)) -> tuple[str, str, str, str, tuple[int, int]]:
    """Прогноз: (текст, лига, хозяева, гости, поправка). adj — ослабление хозяев/гостей в %."""
    league, (home, away) = find_league([home_q, away_q], league)
    model, df = get(league)
    if home == away:
        raise UserError("Это одна и та же команда.")
    odds, kickoff, ko_time = None, None, None
    # пара из «Еврокубков» может оказаться матчем ЛЧ или ЛЕ — тогда покажем турнир и коэффициенты
    candidates = [league] + (["ucl", "uel"] if league == "euro" else [])
    for lg in candidates:
        fx = data.load_fixtures(lg, days=14)
        if fx.empty:
            continue
        row = fx[(fx["home"] == home) & (fx["away"] == away)]
        if not row.empty:
            odds = row.iloc[0][["oh", "od", "oa", "oo", "ou"]].to_dict()
            kickoff = row.iloc[0]["date"]
            ko_time = row.iloc[0].get("time")
            league = lg
            model, df = get(lg)
            break
    adj_note = ""
    if any(adj):
        model = adjust(model, home, away, adj)
        parts = [f"{escape(t)} ослаблены на {x}%" for t, x in ((home, adj[0]), (away, adj[1])) if x]
        adj_note = "🔧 <b>Ваша поправка:</b> " + ", ".join(parts) + "\n"
    text = (f"🏆 {data.LEAGUES[league]['name']}\n" + adj_note + stale_note(df) +
            format_prediction(model.predict(home, away), df, model, odds, league))
    if data.LEAGUES[league]["type"] == "elo":
        text = text.replace("\n", "\n<i>Прогноз по рейтингу ClubElo (текущая сила команд).</i>\n", 1)
    elif data.LEAGUES[league]["type"] == "cross":
        import crossleague
        lh, la = crossleague.league_of(home), crossleague.league_of(away)
        where = (f"{escape(home)} — {data.LEAGUES[lh]['name']}, {escape(away)} — {data.LEAGUES[la]['name']}"
                 if lh and la else "")
        text = text.replace("\n", "\n<i>Прогноз по силе клубов в своих лигах с поправкой на уровень лиги "
                            f"(приблизительно). {where}</i>\n", 1)
    else:
        text += _elo_line(league, home, away)
    if kickoff is not None:
        text += _api_block(league, kickoff, home, away)
    import pinnacle
    pin = pinnacle.find(league, home, away)
    if pin:
        text += "\n" + pinnacle.block(pin)
    import myodds
    import weather
    ko = (myodds._kick_ts(pin["date"], pin.get("time")) if pin else
          myodds._kick_ts(kickoff, ko_time, 2) if kickoff is not None else None)  # football-data: время UK, +2 ч
    w = weather.line(home, ko)
    if w:
        text += "\n\n" + w
    return text, league, home, away, adj


def _elo_line(league: str, home: str, away: str) -> str:
    import clubelo
    try:
        e = clubelo.second_opinion(league, home, away)
    except Exception as exc:  # noqa: BLE001 — второе мнение необязательно
        log.debug("ClubElo: %s", exc)
        return ""
    if not e:
        return ""
    return (f"\n\n📈 <b>ClubElo</b> (Эло {e['elo_home']:.0f} / {e['elo_away']:.0f}): "
            f"П1 {pct(e['p_home'])} · Х {pct(e['p_draw'])} · П2 {pct(e['p_away'])}")


_INJ_TYPE = {"Missing Fixture": "не сыграет", "Questionable": "под вопросом"}
_INJ_REASON = {"Suspended": "дисквалификация", "Red Card": "красная карточка", "Yellow Cards": "перебор жёлтых",
               "Knee Injury": "колено", "Hamstring Injury": "задняя поверхность бедра", "Ankle Injury": "голеностоп",
               "Muscle Injury": "мышцы", "Injury": "травма", "Illness": "болезнь", "Groin Injury": "пах",
               "Calf Injury": "икра", "Foot Injury": "стопа", "Back Injury": "спина", "Thigh Injury": "бедро"}


def _api_block(league: str, kickoff, home: str, away: str) -> str:
    """Травмы/дисквалификации и личные встречи из API-Football (если есть ключ)."""
    import apifootball
    if not apifootball.enabled() or league not in apifootball.LEAGUE_IDS:
        return ""
    try:
        f = apifootball.find_fixture(league, kickoff.date(), home, away)
        if not f:
            return "\n\nℹ️ API-Football: матч не найден"
        lines = ["", "<b>🚑 Не сыграют / под вопросом:</b>"]
        inj = apifootball.injuries(f["id"])
        for tid, name in ((f["home_id"], home), (f["away_id"], away)):
            items = [i for i in inj if i["team_id"] == tid]
            if items:
                desc = ", ".join(f"{escape(i['player'])} ({_INJ_REASON.get(i['reason'], i['reason'] or '?')}"
                                 + (", под вопросом" if i["type"] == "Questionable" else "") + ")" for i in items[:10])
            else:
                desc = "все в строю (по данным API)"
            lines.append(f"{escape(name)}: {desc}")
        h2h = apifootball.head_to_head(f["home_id"], f["away_id"])
        if h2h:
            lines += ["", "<b>⚔️ Личные встречи:</b>"]
            for m in h2h[:5]:
                lines.append(f"{m['date']:%d.%m.%Y} {escape(m['home'])} {m['hg']}:{m['ag']} {escape(m['away'])}")
        return "\n".join(lines)
    except apifootball.ApiError as exc:
        if str(exc).startswith(apifootball.PLAN_MSG):  # бесплатный тариф: не повторяем это под каждым прогнозом
            return ""
        return f"\n\nℹ️ {escape(str(exc))}"


def text_matches(league: str, days: int = 7, only_value: bool = False) -> str:
    return matches(league, days, only_value)[0]


def matches(league: str, days: int = 7, only_value: bool = False) -> tuple[str, list[tuple[str, str]]]:
    """Ближайшие матчи: (текст, список пар (хозяева, гости) для кнопок)."""
    try:
        model, df = get(league)
    except UserError:
        if data.LEAGUES[league].get("odds_sport") and not only_value:
            fallback = _market_only(league, days)
            if fallback:
                return fallback, []
        raise
    fx = data.load_fixtures(league, days=days)
    name = data.LEAGUES[league]["name"]
    if fx.empty and not only_value:
        pin = _pinnacle_matches(league, days)
        if pin:
            return pin
    if fx.empty:
        return (f"{name}: ближайших матчей с линией на {days} дн. не найдено.\n"
                "Можно спросить прогноз вручную: напишите «Команда1 - Команда2»"), []
    out = [f"<b>{name}</b> — {'value-ставки' if only_value else 'ближайшие матчи'}"]
    if stale_note(df):
        out.append(stale_note(df))
    shown = 0
    pairs: list[tuple[str, str]] = []
    from value import market_probs
    for r in fx.itertuples():
        if r.home not in model.attack or r.away not in model.attack:
            # еврокубки: клуба нет в наших лигах — покажем хотя бы линию букмекеров
            if data.LEAGUES[league]["type"] == "cross" and not only_value:
                t = f" {r.time}" if r.time and r.time != "nan" else ""
                p1, p2 = market_probs([r.oh, r.od, r.oa]), market_probs([r.oo, r.ou])
                out.append(f"\n📅 {WEEKDAYS[r.date.weekday()]} {r.date:%d.%m}{t}  "
                           f"<b>{escape(r.home)} — {escape(r.away)}</b>")
                if p1:
                    out.append(f"По линии букмекеров: П1 {pct(p1[0])} · Х {pct(p1[1])} · П2 {pct(p1[2])}"
                               + (f" | ТБ2.5 {pct(p2[0])}" if p2 else ""))
                out.append(f"Коэф.: {_odds(r.oh)} / {_odds(r.od)} / {_odds(r.oa)}  ТБ {_odds(r.oo)} ТМ {_odds(r.ou)}")
                out.append("<i>(клуба нет в нашей модели — только линия)</i>")
            continue
        p = model.predict(r.home, r.away)
        odds = {"oh": r.oh, "od": r.od, "oa": r.oa, "oo": r.oo, "ou": r.ou}
        vals = _value_lines(p, odds, league)
        if only_value and not any(v.startswith("✅") for v in vals):
            continue
        shown += 1
        pairs.append((r.home, r.away))
        t = f" {r.time}" if r.time and r.time != "nan" else ""
        block = [
            f"\n📅 {WEEKDAYS[r.date.weekday()]} {r.date:%d.%m}{t}  <b>{escape(r.home)} — {escape(r.away)}</b>",
            f"П1 {pct(p['p_home'])} · Х {pct(p['p_draw'])} · П2 {pct(p['p_away'])} | "
            f"ТБ2.5 {pct(p['p_over25'])} | ОЗ {pct(p['p_btts'])}",
        ]
        if any(o == o for o in (r.oh, r.oo)):  # есть хоть какие-то коэффициенты
            block.append(f"Коэф.: {_odds(r.oh)} / {_odds(r.od)} / {_odds(r.oa)}  ТБ {_odds(r.oo)} ТМ {_odds(r.ou)}")
        block += vals
        out += block
    if only_value and not shown:
        out.append(f"\nНа ближайшие {days} дн. перевеса ≥{config.VALUE_EDGE * 100:.0f}% не найдено.")
    return "\n".join(out), pairs


def _pinnacle_matches(league: str, days: int) -> tuple[str, list[tuple[str, str]]] | None:
    """football-data ещё не выложил расписание (обновляется 1–2 раза в неделю) — берём матчи из линии Pinnacle."""
    import pinnacle
    if not pinnacle.sport_of(league):
        return None
    try:
        df = pinnacle.lines(league, priority=False)
    except Exception as exc:  # noqa: BLE001
        log.info("Матчи из линии Pinnacle %s: %s", league, exc)
        return None
    if df.empty:
        return None
    df = df[df["date"] <= pd.Timestamp.now().normalize() + pd.Timedelta(days=days)]
    if df.empty:
        return None
    pairs = list(dict.fromkeys(zip(df["home"], df["away"])))
    text = pinnacle.text_league(league, days)
    text += ("\n\n<i>Расписание football-data на эти дни ещё не вышло, поэтому список — по линии Pinnacle. "
             "Прогноз и «✍️ Мой коэффициент» — кнопками ниже.</i>")
    return text, pairs[:20]


def _market_only(league: str, days: int) -> str | None:
    """Запасной режим, когда рейтинг ClubElo недоступен: вероятности по линии букмекеров."""
    import oddsapi
    from value import market_probs
    name = data.LEAGUES[league]["name"]
    head = f"⚠️ {name}: модель сейчас недоступна."
    if not oddsapi.enabled():
        return head + "\nЗапасной режим (линия букмекеров) не работает: не вписан ключ The Odds API (ODDS_API_KEY)."
    try:
        ev = oddsapi.events(data.LEAGUES[league]["odds_sport"])
    except oddsapi.OddsError as exc:
        return head + f"\nThe Odds API тоже не ответил: {escape(str(exc))}"
    today = pd.Timestamp(datetime.now().date())
    if not ev.empty:
        ev = ev[(ev["date"] >= today) & (ev["date"] <= today + pd.Timedelta(days=days))]
    if ev.empty:
        return (head + f"\nКлюч The Odds API работает ✅, но букмекеры не дают линию на матчи "
                f"в ближайшие {days} дн. — похоже, у турнира перерыв.")
    out = [f"<b>{data.LEAGUES[league]['name']}</b> — ближайшие матчи",
           "⚠️ Модель сейчас недоступна, поэтому вероятности — только по линии букмекеров "
           "(без модели и без value-сигналов)."]
    for r in ev.itertuples():
        t = f" {r.time}" if r.time and r.time != "nan" else ""
        out.append(f"\n📅 {WEEKDAYS[r.date.weekday()]} {r.date:%d.%m}{t}  <b>{escape(r.home)} — {escape(r.away)}</b>")
        p1 = market_probs([r.oh, r.od, r.oa])
        p2 = market_probs([r.oo, r.ou])
        line = []
        if p1:
            line.append(f"П1 {pct(p1[0])} · Х {pct(p1[1])} · П2 {pct(p1[2])}")
        if p2:
            line.append(f"ТБ2.5 {pct(p2[0])}")
        if line:
            out.append(" | ".join(line))
        out.append(f"Коэф.: {_odds(r.oh)} / {_odds(r.od)} / {_odds(r.oa)}  ТБ {_odds(r.oo)} ТМ {_odds(r.ou)}")
    return "\n".join(out)


def text_team(league: str, query: str) -> str:
    league, (team,) = find_league([query], league)
    if data.LEAGUES[league]["type"] == "cross":  # статистика — из национальной лиги клуба
        import crossleague
        home_league = crossleague.league_of(team)
        if home_league:
            return text_team(home_league, team)
    model, df = get(league)
    rating = model.rating()
    cur = set(_current_teams(model, df))
    rating = rating[rating["team"].isin(cur)].reset_index(drop=True)
    pos = rating.index[rating["team"] == team]
    row = model.rating().set_index("team").loc[team]
    if df.empty:  # лига из ClubElo: истории матчей нет
        return "\n".join([f"<b>{escape(team)}</b> — {data.LEAGUES[league]['name']}",
                           f"Место в рейтинге: {pos[0] + 1 if len(pos) else '—'} из {len(rating)}",
                           f"Модель по Эло: забивает {row.gf:.2f}, пропускает {row.ga:.2f} за матч "
                           "(против средней команды)"])

    last = df["date"].max()
    season_start = pd.Timestamp(last.year if last.month >= 7 else last.year - 1, 7, 1)
    season = df[df["date"] >= season_start]
    hm = season[season["home"] == team]
    aw = season[season["away"] == team]

    def rec(g, gf, ga):
        w = int((g[gf] > g[ga]).sum()); d = int((g[gf] == g[ga]).sum()); l = len(g) - w - d
        return f"{len(g)} игр: {w}-{d}-{l}, голы {int(g[gf].sum())}:{int(g[ga].sum())}"

    lines = [
        f"<b>{escape(team)}</b> — {data.LEAGUES[league]['name']}",
        f"Место в рейтинге силы: {pos[0] + 1 if len(pos) else '—'} из {len(rating)}",
        f"Модель: забивает {row.gf:.2f}, пропускает {row.ga:.2f} за матч (против средней команды)",
        f"Дома (сезон): {rec(hm, 'hg', 'ag')}",
        f"В гостях (сезон): {rec(aw, 'ag', 'hg')}",
    ]
    if hm["hst"].notna().any() or aw["ast"].notna().any():
        sot_for = pd.concat([hm["hst"], aw["ast"]]).mean()
        sot_ag = pd.concat([hm["ast"], aw["hst"]]).mean()
        lines.append(f"Удары в створ за матч: {sot_for:.1f} / пропускает {sot_ag:.1f}")
    lines += ["", "Последние матчи:"] + _form(df, team, 6)
    return "\n".join(lines)


def _rating_pool(league: str, model: Model, df: pd.DataFrame) -> tuple[list[str], str]:
    """Какие команды показывать в рейтинге и подпись к нему."""
    order = list(model.rating()["team"])
    if data.LEAGUES[league].get("list_only"):  # ЛЧ/ЛЕ: участники ближайших матчей
        fx = data.load_fixtures(league, days=60)
        teams = set(fx["home"]) | set(fx["away"]) if not fx.empty else set()
        if teams:
            return [t for t in order if t in teams], "участники ближайших матчей"
        return order[:30], "топ-30 клубов наших 12 лиг (расписание недоступно)"
    if league == "euro":
        return order[:30], "топ-30 клубов наших 12 лиг"
    cur = set(_current_teams(model, df))
    return [t for t in order if t in cur], ""


def rating_teams(league: str) -> list[str]:
    """Команды в порядке рейтинга (для кнопок)."""
    model, df = get(league)
    return _rating_pool(league, model, df)[0][:40]


def text_rating(league: str) -> str:
    model, df = get(league)
    pool, note = _rating_pool(league, model, df)
    r = model.rating().set_index("team").loc[pool].reset_index()
    table = _table_places(df)
    lines = [stale_note(df) + f"<b>Рейтинг силы — {data.LEAGUES[league]['name']}</b>" +
             (f"\n<i>{note}</i>" if note else ""),
             "<i>Это НЕ турнирная таблица. Это насколько сильно команда играет на самом деле, "
             "по голам (с учётом соперников, свежие матчи важнее). Место в таблице зависит ещё и от удачи "
             "и календаря — поэтому команда может быть 8-й по силе, а в таблице ниже или выше.</i>",
             "<pre>", " #  Команда         Заб  Проп Сила" + (" Табл" if table else "")]
    for i, x in r.iterrows():
        place = table.get(x.team)
        lines.append(f"{i + 1:>2}. {x.team[:15]:<15} {x.gf:4.2f} {x.ga:4.2f} {x['diff']:+.2f}" +
                     (f" {place:>3}" if table and place else (" " * 4 if table else "")))
    lines.append("</pre>")
    lines.append("<i>Заб/Проп — сколько забила бы и пропустила за матч против средней команды лиги. "
                 "Сила = Заб − Проп. Табл — место в текущей турнирной таблице "
                 "(по матчам в базе бота, может отставать на 1–2 тура).</i>")
    return "\n".join(lines)


def _table_places(df: pd.DataFrame) -> dict[str, int]:
    """Места в турнирной таблице текущего сезона по сыгранным матчам из базы."""
    if df is None or df.empty or "hg" not in df.columns:
        return {}
    last = df["date"].max()
    start = pd.Timestamp(last.year if last.month >= 7 else last.year - 1, 7, 1)
    s = df[(df["date"] >= start)].dropna(subset=["hg", "ag"])
    if len(s) < 10:
        return {}
    pts, gd, gf = {}, {}, {}
    for h, a, hg, ag in zip(s["home"], s["away"], s["hg"], s["ag"]):
        for t, f, g in ((h, hg, ag), (a, ag, hg)):
            pts[t] = pts.get(t, 0) + (3 if f > g else 1 if f == g else 0)
            gd[t] = gd.get(t, 0) + f - g
            gf[t] = gf.get(t, 0) + f
    order = sorted(pts, key=lambda t: (-pts[t], -gd[t], -gf[t]))
    return {t: i + 1 for i, t in enumerate(order)}


def text_teams(league: str) -> str:
    model, df = get(league)
    teams = sorted(_current_teams(model, df))
    return (f"<b>Команды — {data.LEAGUES[league]['name']}</b>\n" +
            ", ".join(f"<code>{escape(t)}</code>" for t in teams) +
            "\n\nНазвания как в источнике (по-английски). Можно писать начало: «Man C», «Arse».")


def text_backtest(league: str) -> str:
    cached = _backtests.get(league)
    if cached and time.time() - cached[0] < 24 * 3600:
        return cached[1]
    _, df = get(league)
    if df.empty:
        raise UserError("Для еврокубков и лиг по рейтингу ClubElo бэктест недоступен: нет истории матчей с коэффициентами.")
    try:
        r = tuning.tune(league, df)
    except ValueError as exc:
        raise UserError(str(exc)) from exc

    def line(name, b):
        if not b["bets"]:
            return f"{name}: ставок не было"
        return (f"{name}: {b['bets']} ставок, угадано {b['wins']} ({b['wins'] / b['bets'] * 100:.0f}%), "
                f"прибыль {b['profit']:+.1f} ед., ROI <b>{b['roi'] * 100:+.1f}%</b>")

    def market_block(title, m):
        if not m:
            return [f"<b>{title}:</b> нет данных"]
        out = [f"<b>{title}</b> ({m.get('n', r['matches'])} матчей):"]
        better = "лучше" if m["model_ll"] < m["market_ll"] else "хуже"
        out.append(f"  log loss: модель {m['model_ll']:.4f}, букмекеры {m['market_ll']:.4f} → модель {better}")
        if m.get("best_w"):
            ll, w = m["best_w"]
            gain = (m["market_ll"] - ll) * 1000
            out.append(f"  лучший вес модели {w:.0%}" + (f", выигрыш у рынка {gain:.1f}" if w else
                                                       " — модель ничего не добавляет"))
        out += ["  " + line("1X2", m["x2"]), "  " + line("Тотал 2.5", m["ou"])]
        return out

    close = {"model_ll": r["model_ll"], "market_ll": r["market_ll"], "best_w": r["best_w"],
             "x2": r["x2"], "ou": r["ou"]} if r["market_ll"] is not None else None
    lines = [
        f"<b>Бэктест — {data.LEAGUES[league]['name']}</b>",
        f"Период: {r['from']:%d.%m.%Y} — {r['to']:%d.%m.%Y}, матчей: {r['matches']}",
        f"Исход угадан (самый вероятный): {r['accuracy'] * 100:.1f}%",
    ]
    if r.get("shots_ll"):
        ll0 = r["shots_ll"][0.0]
        if r["shots"] > 0:
            lines.append(f"Удары в створ улучшают модель: доля {r['shots']:.0%}, log loss "
                         f"{ll0:.4f} → {r['shots_ll'][r['shots']]:.4f}")
        else:
            lines.append("Удары в створ модель не улучшают — считаем только по голам")
    lv = r["level_ll"]
    if r["level"]:
        lines.append(f"Подстройка уровня голов по свежим матчам помогает тоталам: log loss "
                     f"{lv[0]:.4f} → {lv[r['level']]:.4f}")
    else:
        lines.append("Подстройка уровня голов по свежим матчам тоталам не помогает")
    c = r["calib"]
    lines.append(f"Тотал больше 2.5: модель {c['model_over'] * 100:.0f}%, "
                 + (f"рынок {c['market_over'] * 100:.0f}%, " if c["market_over"] is not None else "")
                 + f"на самом деле {c['real_over'] * 100:.0f}%")
    if c["n_recent"]:
        lines.append(f"  за последние 4 мес. ({c['n_recent']} матчей): модель {c['model_over_recent'] * 100:.0f}%, "
                     f"на самом деле {c['real_over_recent'] * 100:.0f}%")
    lines += [
        "",
        f"<i>Ставки по 1 ед. при перевесе ≥{r['edge'] * 100:.0f}%, вес модели {r['w_used']:.0%}:</i>",
        *market_block("Против ранних коэффициентов (за 1–3 дня до матча — так ставит бот)", r["early"]),
        *market_block("Против коэффициентов закрытия (самая точная линия)", close),
        "",
        f"<b>Бот теперь использует в этой лиге:</b> вес модели {tuning.weight(league):.0%}, "
        f"удары в створ {tuning.shots(league):.0%}"
        + (", подстройка уровня голов" if tuning.level(league) else "")
        + (" — модель не лучше рынка, value-сигналов в этой лиге не будет." if tuning.weight(league) == 0 else "."),
        "",
        "<i>Модель обучалась только на матчах до каждой недели — как было бы в реальности. "
        "Небольшой плюс на истории ещё не гарантия плюса в будущем.</i>",
    ]
    text = "\n".join(lines)
    _backtests[league] = (time.time(), text)
    return text
