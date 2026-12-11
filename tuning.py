"""Настройка модели под каждую лигу по бэктесту.

Для лиги подбираются:
  w     — вес модели при смешивании с рынком (0 — модель ничего не добавляет, сигналов не будет);
  shots — доля силы команд по ударам в створ (0 — только по голам).
Результат хранится в data/tuning.json и пересчитывается раз в неделю.
"""
from __future__ import annotations

import json
import logging
import threading
import time

import config

log = logging.getLogger(__name__)
PATH = config.CACHE_DIR / "tuning.json"
MAX_W = 0.5          # даже если на истории модель хороша, не доверяем ей больше чем наполовину
MIN_MATCHES = 300    # меньше — бэктест слишком шумный, остаёмся на настройках по умолчанию
STALE_DAYS = 7
_lock = threading.Lock()


def _load() -> dict:
    try:
        return json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}


def get(league: str) -> dict:
    return _load().get(league, {})


def weight(league: str) -> float:
    return float(get(league).get("w", config.MODEL_WEIGHT))


def shots(league: str) -> float:
    return float(get(league).get("shots", 0.0))


def tune(league: str, df=None) -> dict:
    """Прогнать бэктест лиги, сохранить подобранные w и shots. Возвращает результат бэктеста."""
    import backtest
    import data
    if df is None:
        df = data.load_results(league)
    r = backtest.run(df, w=weight(league))
    entry = {"updated": time.time(), "matches": r["matches"], "model_ll": r["model_ll"],
             "market_ll": r["market_ll"], "best_ll": r["best_w"][0] if r.get("best_w") else None,
             "roi_1x2": r["x2"]["roi"], "bets_1x2": r["x2"]["bets"],
             "roi_ou": r["ou"]["roi"], "bets_ou": r["ou"]["bets"]}
    if r["matches"] >= MIN_MATCHES:
        if r.get("best_w"):
            entry["w"] = min(MAX_W, r["best_w"][1])
        entry["shots"] = r["shots"]
    with _lock:
        all_ = _load()
        all_[league] = entry
        PATH.parent.mkdir(parents=True, exist_ok=True)
        PATH.write_text(json.dumps(all_, ensure_ascii=False, indent=1))
    log.info("Настройка %s: %s", league, entry)
    import service
    service.forget(league)  # модель лиги переобучится с новыми настройками
    return r


def tune_stale() -> int:
    """Перенастроить лиги, у которых настройки старше недели (или их нет). Возвращает число лиг."""
    import data
    done = 0
    for league, info in data.LEAGUES.items():
        if info["type"] != "main":
            continue
        cur = get(league)
        if time.time() - cur.get("updated", 0) < STALE_DAYS * 86400 and "model_ll" in cur:
            continue
        try:
            tune(league)
            done += 1
        except Exception as exc:  # noqa: BLE001 — одна лига не должна ломать остальные
            log.warning("Настройка %s не удалась: %s", league, exc)
    return done


def summary() -> str:
    """Сводка настроек по всем лигам (для бота)."""
    import data
    from html import escape
    rows = []
    for league, info in data.LEAGUES.items():
        if info["type"] != "main":
            continue
        e = get(league)
        name = info.get("short", info["name"].split(" — ")[-1])
        if "model_ll" not in e:
            rows.append(f"⏳ <b>{escape(name)}</b>: ещё не посчитано")
            continue
        w = e.get("w", config.MODEL_WEIGHT)
        gap, gain = "", 0.0
        if e.get("market_ll") and e.get("best_ll"):
            gain = (e["market_ll"] - e["best_ll"]) * 1000
            gap = f", выигрыш у рынка {gain:.1f}"
        mark = "⚪" if w == 0 else "🟢" if gain >= 2 else "🟡"
        bets = []
        if e.get("bets_1x2"):
            bets.append(f"1X2 {e['bets_1x2']} ст., ROI {e['roi_1x2'] * 100:+.0f}%")
        if e.get("bets_ou"):
            bets.append(f"ТБ/ТМ {e['bets_ou']} ст., ROI {e['roi_ou'] * 100:+.0f}%")
        rows.append(f"{mark} <b>{escape(name)}</b>: вес модели {w:.0%}, удары {e.get('shots', 0):.0%}{gap}"
                    + (f"\n     {'; '.join(bets)}" if bets else ""))
    return "\n".join([
        "<b>⚙️ Настройки по лигам</b> (по бэктесту, пересчёт раз в неделю)",
        "<i>🟢 модель заметно помогает (выигрыш ≥ 2) · 🟡 чуть-чуть · ⚪ не лучше рынка — сигналов не будет.\n"
        "«Выигрыш у рынка» — насколько смесь точнее одних коэффициентов (log loss × 1000; больше — лучше).</i>",
        "", *rows,
        "", "<i>ROI — на исторических коэффициентах закрытия; это проверка, а не обещание прибыли.</i>"])
