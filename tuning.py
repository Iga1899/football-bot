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
    entry = {"updated": time.time(), "matches": r["matches"]}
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
        if time.time() - get(league).get("updated", 0) < STALE_DAYS * 86400:
            continue
        try:
            tune(league)
            done += 1
        except Exception as exc:  # noqa: BLE001 — одна лига не должна ломать остальные
            log.warning("Настройка %s не удалась: %s", league, exc)
    return done
