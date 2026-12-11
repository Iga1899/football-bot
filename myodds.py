"""«✍️ Мой коэффициент»: пользователь пишет коэффициент своего букмекера (Favbet, Parimatch…),
бот говорит, value это или нет, и записывает value-ставку в дневник.

Честная вероятность берётся так (от надёжного к менее надёжному):
1. линия Pinnacle без маржи (если матч есть в The Odds API);
2. средняя линия рынка без маржи, сдвинутая к модели с весом лиги (tuning.py);
3. только модель — если коэффициентов рынка нет.
Если пользователь поставил поправку 🔻 на травмы — Pinnacle не используем (он о поправке не знает).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from html import escape

import config
import data
import service
import tuning
import value

log = logging.getLogger(__name__)

# исход: (рынок, ключ вероятности модели, ключ коэффициента рынка, ключ Pinnacle)
PICKS = {
    "П1": ("1X2", "p_home", "oh", "h"), "Х": ("1X2", "p_draw", "od", "d"), "П2": ("1X2", "p_away", "oa", "a"),
    "ТБ 2.5": ("Тотал 2.5", "p_over25", "oo", "over"), "ТМ 2.5": ("Тотал 2.5", "p_under25", "ou", "under"),
}
ALIASES = {
    "П1": ("п1", "p1", "w1", "1"), "Х": ("х", "x", "н", "ничья", "draw"), "П2": ("п2", "p2", "w2", "2"),
    "ТБ 2.5": ("тб", "tb", "больше", "over", "б"), "ТМ 2.5": ("тм", "tm", "меньше", "under", "м"),
}
_ALIAS = {a: pick for pick, al in ALIASES.items() for a in al}
_RE = re.compile(
    r"(?<![\w.,])(" + "|".join(sorted(map(re.escape, _ALIAS), key=len, reverse=True)) + r")"
    r"\s*(?:\(?\s*2[.,]5\s*\)?)?\s*[@:=\-–]?\s*(\d{1,2}[.,]\d{1,3})(?![\d])")
_STOP = {"на", "у", "в", "по", "кэф", "коэф", "коэффициент", "мой", "кф", "и", "или"}


def _layout(text: str) -> str:
    """Английская раскладка вместо русской, но цифры, точку и запятую не трогаем."""
    text = re.sub(r"(?i)\bn,", "тб", text)  # «ТБ» в английской раскладке
    return "".join(service.fix_layout(ch) if ch.isalpha() or ch in "[];'`" else ch for ch in text)


def parse(text: str) -> tuple[list[tuple[str, float]], str]:
    """«П1 2.55, ТБ 1,9 Favbet» -> ([("П1", 2.55), ("ТБ 2.5", 1.9)], "Favbet")."""
    best: tuple[list[tuple[str, float]], str] = ([], "")
    for variant in (text, _layout(text)):  # как есть и «из английской раскладки» — берём, где понято больше
        low = variant.lower().replace("ё", "е")
        found = list(_RE.finditer(low))
        picks: dict[str, float] = {}
        for m in found:
            odds = float(m.group(2).replace(",", "."))
            if 1.01 <= odds <= 50:
                picks[_ALIAS[m.group(1)]] = odds
        if len(picks) <= len(best[0]):
            continue
        rest = text
        for m in reversed(found):
            rest = rest[:m.start()] + " " + rest[m.end():]
        words = [w for w in re.findall(r"[^\W\d_][\w.\-]*", rest) if w.lower() not in _STOP and len(w) >= 2]
        best = (list(picks.items()), " ".join(words)[:30])
    return best


def _fixture(league: str, home: str, away: str):
    fx = data.load_fixtures(league, days=14)
    if fx.empty:
        return None
    row = fx[(fx["home"] == home) & (fx["away"] == away)]
    return row.iloc[0] if not row.empty else None


def _fair(league: str, home: str, away: str, adj: tuple[int, int]):
    """{исход: (вероятность, откуда)}, дата матча или None."""
    import pinnacle
    model, _ = service.get(league)
    if any(adj):
        model = service.adjust(model, home, away, adj)
    p = model.predict(home, away)
    fx = _fixture(league, home, away)
    kickoff = fx["date"] if fx is not None else None
    w = tuning.weight(league)
    out: dict[str, tuple[float, str]] = {}
    for _, outcomes in value.MARKETS:
        odds = [fx.get(ok) if fx is not None else None for _, _, ok in outcomes]
        mk = value.market_probs([float(o) if o is not None and o == o else None for o in odds]) \
            if all(o is not None and o == o for o in odds) else None
        pb = value.blend([p[pk] for _, pk, _ in outcomes], mk, w)
        if mk is None:
            src = "модель (коэффициентов рынка нет — менее надёжно)"
        elif w <= 0:
            src = "средняя линия рынка без маржи"
        else:
            src = f"рынок без маржи + модель ({w * 100:.0f}%)"
        for (pick, _, _), q in zip(outcomes, pb):
            out[pick] = (q, src)
    pin = None if any(adj) else pinnacle.find(league, home, away)
    if pin:
        for pick, (_, _, _, k) in PICKS.items():
            q = pin.get(f"p_{k}")
            if q and q == q:
                out[pick] = (float(q), f"линия {pin['sharp']} без маржи")
        if kickoff is None:
            kickoff = pin["date"]
    return out, kickoff


def _record(league, kickoff, home, away, pick, odds, p, edge, book) -> str:
    import journal
    if kickoff is None:
        return "в дневник не записал: матча нет в расписании"
    try:
        with closing(journal._db()) as c, c:
            cur = c.execute(
                "INSERT OR IGNORE INTO signals (created, league, kickoff, home, away, market, pick, odds, "
                "p, p_model, p_market, edge, last_odds, source, book) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), league, kickoff.strftime("%Y-%m-%d"), home, away,
                 PICKS[pick][0], pick, odds, p, None, p, edge, odds, "my", book or None))
    except sqlite3.Error as exc:
        log.warning("Мой коэффициент: не записал в дневник: %s", exc)
        return "в дневник записать не удалось"
    return "записал в дневник 📒" if cur.rowcount else "этот исход на матч уже есть в дневнике"


def check(league: str, home: str, away: str, adj: tuple[int, int], text: str) -> str:
    picks, book = parse(text)
    if not picks:
        raise service.UserError("Не понял коэффициент. Напишите, например: <b>П1 2.55</b> или <b>ТБ 1.90</b>")
    fair, kickoff = _fair(league, home, away, adj)
    where = f" у {escape(book)}" if book else ""
    lines = [f"✍️ <b>{escape(home)} — {escape(away)}</b>: ваши коэффициенты{where}", ""]
    srcs = []
    for pick, odds in picks:
        if pick not in fair:
            lines.append(f"❔ {pick} @ {odds:.2f} — нет данных для сравнения")
            continue
        p, src = fair[pick]
        edge_min = config.PIN_EDGE if src.startswith("линия ") else config.VALUE_EDGE
        if src not in srcs:
            srcs.append(src)
        ev = p * odds - 1
        honest, need = 1 / p, (1 + edge_min) / p
        if ev > config.MAX_EDGE:
            lines.append(f"⚠️ {pick} @ {odds:.2f} — честный {honest:.2f}, перевес +{ev * 100:.0f}% — "
                         "слишком много, проверьте матч, исход и коэффициент")
        elif ev >= edge_min:
            note = _record(league, kickoff, home, away, pick, odds, p, ev, book)
            risk = " (высокий коэф. — большой разброс)" if odds > config.MAX_ODDS else ""
            lines.append(f"✅ {pick} @ {odds:.2f} — <b>value!</b> Честный {honest:.2f}, перевес +{ev * 100:.1f}%, "
                         f"ставка ~{value.stake(p, odds) * 100:.1f}% банка{risk}. <i>{note}</i>")
        else:
            lines.append(f"❌ {pick} @ {odds:.2f} — не value: честный {honest:.2f}, "
                         f"value начинается от {need:.2f} ({ev * 100:+.1f}%)")
    if any(adj):
        lines.append("\n<i>С учётом вашей поправки 🔻 (линию Pinnacle при поправке не используем).</i>")
    lines.append("<i>Честный коэффициент: " + "; ".join(srcs) + ".</i>" if srcs else "")
    lines.append("<i>Можно прислать ещё коэффициенты на этот матч или нажать кнопку меню.</i>")
    return "\n".join(x for x in lines if x)
