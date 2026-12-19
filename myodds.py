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

import pandas as pd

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


def parse_lines(text: str) -> list[tuple[str, float, str]]:
    """Несколько строк — у каждой может быть своя контора:
    «П2 6.20 Vbet\nП1 1.62, ТБ 1.78 GGBET» -> [("П2", 6.2, "Vbet"), ("П1", 1.62, "GGBET"), ("ТБ 2.5", 1.78, "GGBET")]."""
    parts = [x for x in re.split(r"[\n;]+", text) if x.strip()]
    parsed = [parse(x) for x in parts]
    books = {b for pk, b in parsed if pk and b}
    common = next(iter(books)) if len(books) == 1 else ""
    out: dict[str, tuple[float, str]] = {}
    for pk, b in parsed:
        for pick, odds in pk:
            if pick not in out or odds > out[pick][0]:  # один исход у нескольких контор — берём лучший коэффициент
                out[pick] = (odds, b or common)
    if not out:  # вдруг всё в одной строке без разделителей
        pk, b = parse(text)
        out = {pick: (odds, b) for pick, odds in pk}
    return [(pick, odds, b) for pick, (odds, b) in out.items()]


def _fixture(league: str, home: str, away: str):
    fx = data.load_fixtures(league, days=14)
    if fx.empty:
        return None
    row = fx[(fx["home"] == home) & (fx["away"] == away)]
    return row.iloc[0] if not row.empty else None


WRONG_MATCH = 0.25  # коэффициент на 25% ниже честного — почти наверняка другой матч
WATCH_GAP = 0.10  # следим, если до value не хватает не больше 10%


def _kick_ts(date, time_: str | None, shift_h: int = 0):
    """Дата + время начала (по Киеву). Нет времени — считаем полдень, чтобы не следить за начавшимся матчем."""
    try:
        hh, mm = (int(x) for x in str(time_).split(":")[:2])
    except (TypeError, ValueError):
        return date.normalize() + pd.Timedelta(hours=12)
    return date.normalize() + pd.Timedelta(hours=hh + shift_h, minutes=mm)


def _fair(league: str, home: str, away: str, adj: tuple[int, int], ttl: float | None = None):
    """{исход: (вероятность, откуда)}, начало матча (по Киеву) или None."""
    import pinnacle
    model, _ = service.get(league)
    if any(adj):
        model = service.adjust(model, home, away, adj)
    p = model.predict(home, away)
    fx = _fixture(league, home, away)
    # football-data даёт время по Великобритании — для Киева +2 часа
    kickoff = _kick_ts(fx["date"], fx.get("time"), 2) if fx is not None else None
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
    pin = None if any(adj) else pinnacle.find(league, home, away, ttl=ttl)
    if pin:
        for pick, (_, _, _, k) in PICKS.items():
            q = pin.get(f"p_{k}")
            if q and q == q:
                out[pick] = (float(q), f"линия {pin['sharp']} без маржи")
        kickoff = _kick_ts(pin["date"], pin.get("time"))  # время Pinnacle точнее (уже по Киеву)
    return out, kickoff


def _record(league, kickoff, home, away, pick, odds, p, edge, book, chat_id=None) -> tuple[str, int | None]:
    """Записать value-ставку в дневник. Возвращает (пояснение, id записи)."""
    import journal
    if kickoff is None:
        return "в дневник не записал: матча нет в расписании", None
    try:
        bank = journal.get_bank(chat_id)  # 💰 условная ставка — по совету бота из текущего банка
        # как в сообщении бота: «ставка ~1.1% банка ≈ 22 грн» (процент округлён до десятых)
        v_stake = max(1, round(bank * round(value.stake(p, odds) * 100, 1) / 100)) if bank else None
        with closing(journal._db()) as c, c:
            cur = c.execute(
                "INSERT OR IGNORE INTO signals (created, league, kickoff, home, away, market, pick, odds, "
                "p, p_model, p_market, edge, last_odds, source, book, chat_id, v_stake) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), league, kickoff.strftime("%Y-%m-%d"), home, away,
                 PICKS[pick][0], pick, odds, p, None, p, edge, odds, "my", book or None, chat_id, v_stake))
            row = c.execute("SELECT id, source, status, chat_id, odds, book FROM signals "
                            "WHERE league=? AND kickoff=? AND home=? AND away=? AND pick=?",
                            (league, kickoff.strftime("%Y-%m-%d"), home, away, pick)).fetchone()
            fixed = False
            if not cur.rowcount and row and row[1] == "my" and row[2] == "pending" and row[3] in (chat_id, None) \
                    and (abs(row[4] - odds) > 1e-9 or (row[5] or "") != (book or "")):
                # прислали исправленный коэффициент на тот же исход — обновляем запись, а не держим старую
                c.execute("UPDATE signals SET created=?, odds=?, p=?, p_market=?, edge=?, last_odds=?, book=?, "
                          "chat_id=?, v_stake=? WHERE id=?",
                          (datetime.now().isoformat(timespec="seconds"), odds, p, p, edge, odds, book or None,
                           chat_id, v_stake, row[0]))
                fixed = True
    except sqlite3.Error as exc:
        log.warning("Мой коэффициент: не записал в дневник: %s", exc)
        return "в дневник записать не удалось", None
    note = ("записал в дневник 📒" if cur.rowcount else
            "исправил в дневнике 📒" if fixed else "этот исход на матч уже есть в дневнике")
    return note, (row[0] if row else None)


def _pending_my(league, kickoff, home, away, pick, chat_id) -> dict | None:
    import journal
    if kickoff is None or chat_id is None:
        return None
    with closing(journal._db()) as c:
        r = c.execute("SELECT * FROM signals WHERE league=? AND kickoff=? AND home=? AND away=? AND pick=? AND "
                      "source='my' AND status='pending' AND (chat_id=? OR chat_id IS NULL)",
                      (league, kickoff.strftime("%Y-%m-%d"), home, away, pick, chat_id)).fetchone()
    return dict(r) if r else None


def _now():
    return pd.Timestamp.now(tz=config.TIMEZONE).tz_localize(None)


def _add_watch(chat_id, league, home, away, adj, pick, odds, book, kickoff) -> None:
    import journal
    with closing(journal._db()) as c, c:
        c.execute("INSERT OR REPLACE INTO watches (chat_id, league, home, away, adj, pick, odds, book, kickoff, "
                  "created, status) VALUES (?,?,?,?,?,?,?,?,?,?, 'active')",
                  (chat_id, league, home, away, f"{adj[0]}/{adj[1]}", pick, odds, book or None,
                   kickoff.strftime("%Y-%m-%d %H:%M"), datetime.now().isoformat(timespec="seconds")))


def _drop_watch(chat_id, league, home, away, pick) -> None:
    import journal
    with closing(journal._db()) as c, c:
        c.execute("DELETE FROM watches WHERE chat_id=? AND league=? AND home=? AND away=? AND pick=? "
                  "AND status='active'", (chat_id, league, home, away, pick))


def watch_list(chat_id: int) -> str:
    import journal
    with closing(journal._db()) as c:
        rows = c.execute("SELECT * FROM watches WHERE chat_id=? AND status='active' AND kickoff > ? "
                         "ORDER BY kickoff", (chat_id, _now().strftime("%Y-%m-%d %H:%M"))).fetchall()
    if not rows:
        return ("👀 Сейчас ни за чем не слежу.\n\nКак включить: откройте прогноз матча, нажмите «✍️ Мой коэффициент» "
                "и напишите коэффициенты. Если до value не хватает немного, бот сам начнёт следить.")
    lines = [f"👀 <b>Слежу за коэффициентами ({len(rows)})</b>", ""]
    for r in rows:
        lines.append(f"• {r['kickoff'][8:10]}.{r['kickoff'][5:7]} {r['kickoff'][11:]} {escape(r['home'])} — "
                     f"{escape(r['away'])}: {r['pick']} @ {r['odds']:.2f}" + (f" ({escape(r['book'])})" if r["book"] else ""))
    lines += ["", "<i>Как только ваш коэффициент станет value — сразу напишу. После начала матча слежка "
              "прекращается сама.</i>"]
    return "\n".join(lines)


def watch_clear(chat_id: int) -> int:
    import journal
    with closing(journal._db()) as c, c:
        return c.execute("DELETE FROM watches WHERE chat_id=? AND status='active'", (chat_id,)).rowcount


def check_watches() -> list[tuple[int, str, list[tuple[int, str]]]]:
    """Проверить все слежки. Возвращает [(chat_id, текст уведомления, [(id ставки, подпись)])]."""
    import journal
    now = _now()
    with closing(journal._db()) as c, c:
        c.execute("UPDATE watches SET status='expired' WHERE status='active' AND kickoff <= ?",
                  (now.strftime("%Y-%m-%d %H:%M"),))
        rows = c.execute("SELECT * FROM watches WHERE status='active' ORDER BY kickoff").fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((r["league"], r["home"], r["away"], r["adj"]), []).append(r)
    found: dict[int, list[str]] = {}
    bets: dict[int, list[tuple[int, str]]] = {}
    for (league, home, away, adj_s), ws in groups.items():
        try:
            adj = tuple(int(x) for x in adj_s.split("/"))
            soon = pd.Timestamp(ws[0]["kickoff"]) - now < pd.Timedelta(hours=6)
            fair, kickoff = _fair(league, home, away, adj, ttl=2 if soon else None)  # ближе к матчу — свежее
        except Exception as exc:  # noqa: BLE001 — одна лига не должна ломать остальные
            log.warning("Слежка %s — %s: %s", home, away, exc)
            continue
        for w in ws:
            if w["pick"] not in fair:
                continue
            p, src = fair[w["pick"]]
            edge_min = config.PIN_EDGE if src.startswith("линия ") else config.VALUE_EDGE
            ev = p * w["odds"] - 1
            if not edge_min <= ev <= config.MAX_EDGE:
                continue
            with closing(journal._db()) as c, c:
                c.execute("UPDATE watches SET status='done' WHERE id=?", (w["id"],))
            # в дневник НЕ пишем: коэффициент мог давно смениться — сначала пусть человек проверит в конторе
            bets.setdefault(w["chat_id"], []).append((w["id"], f"{w['pick']} {w['odds']:.2f}"))
            book = escape(w["book"]) if w["book"] else "вашего букмекера"
            found.setdefault(w["chat_id"], []).append(
                f"✅ <b>{escape(home)} — {escape(away)}</b> ({w['kickoff'][8:10]}.{w['kickoff'][5:7]} "
                f"{w['kickoff'][11:]})\n{w['pick']} @ {w['odds']:.2f} — <b>теперь value!</b> Честный {1 / p:.2f}, "
                f"перевес +{ev * 100:.1f}%, ставка ~{value.stake(p, w['odds']) * 100:.1f}% банка.\n"
                f"Это ваш коэффициент от {w['created'][8:10]}.{w['created'][5:7]} — проверьте, что у {book} "
                f"всё ещё {w['odds']:.2f} или больше.\n"
                "Если да — нажмите кнопку «✅ … ещё есть — записать». Если нет — ничего не делайте, "
                "в дневник ничего не попало.")
    return [(chat, "👀 <b>Слежка за коэффициентом</b>\n\n" + "\n\n".join(msgs)
             + "\n\n<i>Коэффициенты меняются быстро — смотрите в конторе перед ставкой.</i>", bets.get(chat, []))
            for chat, msgs in found.items()]


def check(league: str, home: str, away: str, adj: tuple[int, int], text: str,
          chat_id: int | None = None) -> tuple[str, list[tuple[int, str]]]:
    """Текст ответа и [(id ставки в дневнике, подпись)] — для кнопок «💵 Я поставил»."""
    picks = parse_lines(text)
    if not picks:
        raise service.UserError("Не понял коэффициент. Напишите, например: <b>П1 2.55</b> или <b>ТБ 1.90</b>")
    fair, kickoff = _fair(league, home, away, adj)
    books = {b for _, _, b in picks}
    one = len(books) == 1
    where = f" у {escape(next(iter(books)))}" if one and next(iter(books)) else ""
    lines = [f"✍️ <b>{escape(home)} — {escape(away)}</b>: ваши коэффициенты{where}", ""]
    srcs = []
    watched = []
    bets: list[tuple[int, str]] = []
    future = kickoff is not None and kickoff > _now()
    # Защита от коэффициентов другого матча: у настоящей конторы на нужный матч коэффициент не бывает
    # на 25% ниже честного (маржа 5–10%). Если так — скорее всего, прислали линию другого матча.
    odd = [(pick, odds) for pick, odds, _ in picks if pick in fair and odds <= 10
           and fair[pick][0] * odds - 1 <= -WRONG_MATCH]
    if odd and not any(adj):
        shown = ", ".join(f"{pick} {odds:.2f} (честный {1 / fair[pick][0]:.2f})" for pick, odds in odd)
        return (f"⚠️ <b>{escape(home)} — {escape(away)}</b>: эти коэффициенты не похожи на этот матч.\n"
                f"{shown} — слишком далеко от честной цены.\n\n"
                "Возможно, это коэффициенты <b>другого матча</b>. Я ничего не записал.\n"
                "Откройте прогноз нужного матча, нажмите «✍️ Мой коэффициент» и пришлите коэффициенты ещё раз."), []
    for pick, odds, book in picks:
        at = f" у {escape(book)}" if book and not one else ""
        if pick not in fair:
            lines.append(f"❔ {pick} @ {odds:.2f}{at} — нет данных для сравнения")
            continue
        p, src = fair[pick]
        edge_min = config.PIN_EDGE if src.startswith("линия ") else config.VALUE_EDGE
        if src not in srcs:
            srcs.append(src)
        ev = p * odds - 1
        honest, need = 1 / p, (1 + edge_min) / p
        if ev > config.MAX_EDGE:
            lines.append(f"⚠️ {pick} @ {odds:.2f}{at} — честный {honest:.2f}, перевес +{ev * 100:.0f}% — "
                         "слишком много, проверьте матч, исход и коэффициент")
        elif ev >= edge_min:
            if chat_id is not None:
                _drop_watch(chat_id, league, home, away, pick)
            note, sid = _record(league, kickoff, home, away, pick, odds, p, ev, book, chat_id)
            if sid:
                bets.append((sid, f"{pick} {odds:.2f}"))
            risk = " (высокий коэф. — большой разброс)" if odds > config.MAX_ODDS else ""
            lines.append(f"✅ {pick} @ {odds:.2f}{at} — <b>value!</b> Честный {honest:.2f}, перевес +{ev * 100:.1f}%, "
                         f"ставка ~{value.stake(p, odds) * 100:.1f}% банка{risk}. <i>{note}</i>")
        else:
            lines.append(f"❌ {pick} @ {odds:.2f}{at} — не value: честный {honest:.2f}, "
                         f"value начинается от {need:.2f} ({ev * 100:+.1f}%)")
            old = _pending_my(league, kickoff, home, away, pick, chat_id)
            if old and abs(old["odds"] - odds) > 1e-9:
                lines.append(f"   ↳ в дневнике осталась ваша прежняя ставка {pick} @ {old['odds']:.2f}. "
                             "Если это была ошибка — удалите её: /mybets")
            if chat_id is not None and future and ev >= -WATCH_GAP and odds <= config.MAX_ODDS:
                _add_watch(chat_id, league, home, away, adj, pick, odds, book, kickoff)
                watched.append(f"{pick} {odds:.2f}")
    if any(adj):
        lines.append("\n<i>С учётом вашей поправки 🔻 (линию Pinnacle при поправке не используем).</i>")
    lines.append("<i>Честный коэффициент: " + "; ".join(srcs) + ".</i>" if srcs else "")
    if watched:
        lines.append(f"\n👀 <b>Слежу:</b> {', '.join(watched)}. Если до начала матча это станет value — "
                     "сразу напишу. Список и отмена — /watch")
    if bets:
        lines.append("\n💵 Если поставите по-настоящему — нажмите кнопку ниже, бот будет считать вашу прибыль в гривнах.")
    lines.append("<i>Можно прислать ещё коэффициенты на этот матч или нажать кнопку меню.</i>")
    return "\n".join(x for x in lines if x), bets


def confirm_watch(watch_id: int, chat_id: int) -> tuple[str, list[tuple[int, str]]]:
    """Человек проверил в конторе: коэффициент из слежки ещё есть — записываем, если всё ещё value."""
    import journal
    with closing(journal._db()) as c:
        w = c.execute("SELECT * FROM watches WHERE id=? AND chat_id=?", (watch_id, chat_id)).fetchone()
    if not w:
        return "Эта слежка уже не найдена.", []
    adj = tuple(int(x) for x in w["adj"].split("/"))
    fair, kickoff = _fair(w["league"], w["home"], w["away"], adj, ttl=2)
    head = f"<b>{escape(w['home'])} — {escape(w['away'])}</b>: {w['pick']} @ {w['odds']:.2f}"
    if kickoff is None or kickoff <= _now():
        return f"{head} — матч уже начался, записывать поздно.", []
    if w["pick"] not in fair:
        return f"{head} — сейчас нет линии для сравнения, не записал.", []
    p, src = fair[w["pick"]]
    edge_min = config.PIN_EDGE if src.startswith("линия ") else config.VALUE_EDGE
    ev = p * w["odds"] - 1
    if ev < edge_min:
        return (f"{head} — уже не value: честный сейчас {1 / p:.2f} ({ev * 100:+.1f}%). Не записал.", [])
    if ev > config.MAX_EDGE:
        return f"{head} — перевес +{ev * 100:.0f}% слишком большой, похоже на ошибку. Не записал.", []
    note, sid = _record(w["league"], kickoff, w["home"], w["away"], w["pick"], w["odds"], p, ev, w["book"], chat_id)
    text = (f"✅ {head} — честный {1 / p:.2f}, перевес +{ev * 100:.1f}%, "
            f"ставка ~{value.stake(p, w['odds']) * 100:.1f}% банка. <i>{note}</i>")
    return text, ([(sid, f"{w['pick']} {w['odds']:.2f}")] if sid else [])


# ---------- ⏰ напоминание перед матчем ----------

REMIND_BEFORE = pd.Timedelta(hours=2)


def add_reminder(chat_id: int, league: str, home: str, away: str) -> str:
    import journal
    _, kickoff = _fair(league, home, away, (0, 0))
    if kickoff is None:
        raise service.UserError("Не знаю, когда начинается этот матч — его нет в расписании.")
    if kickoff - _now() <= pd.Timedelta(minutes=10):
        raise service.UserError("Матч уже начался или вот-вот начнётся.")
    with closing(journal._db()) as c, c:
        c.execute("INSERT OR REPLACE INTO reminders (chat_id, league, home, away, kickoff, status) "
                  "VALUES (?,?,?,?,?, 'active')", (chat_id, league, home, away, kickoff.strftime("%Y-%m-%d %H:%M")))
    at = max(kickoff - REMIND_BEFORE, _now())
    return (f"⏰ Напомню про <b>{escape(home)} — {escape(away)}</b> "
            f"{at:%d.%m} в {at:%H:%M} (матч в {kickoff:%H:%M}) и пришлю свежую шпаргалку «Value от».")


def due_reminders() -> list[dict]:
    """Напоминания, которым пора: за 2 часа до матча и позже (пока матч не начался)."""
    import journal
    now = _now()
    with closing(journal._db()) as c, c:
        c.execute("UPDATE reminders SET status='expired' WHERE status='active' AND kickoff <= ?",
                  (now.strftime("%Y-%m-%d %H:%M"),))
        rows = [dict(r) for r in c.execute("SELECT * FROM reminders WHERE status='active' AND kickoff <= ?",
                                           ((now + REMIND_BEFORE).strftime("%Y-%m-%d %H:%M"),))]
        for r in rows:
            c.execute("UPDATE reminders SET status='sent' WHERE id=?", (r["id"],))
    return rows
