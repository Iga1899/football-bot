"""Проверка модели на истории: обучаем только на прошлом, прогнозируем неделю вперёд.

Заодно подбираются настройки лиги (см. tuning.py):
  shots — доля силы команд по ударам в створ (по log loss исходов 1X2);
  level — подстройка среднего уровня голов по свежим матчам (по log loss тоталов);
  w     — вес модели при смешивании с рынком.
Сравнение с рынком делается дважды: с коэффициентами закрытия (самая точная линия)
и с ранними коэффициентами за 1–3 дня до матча (так бот ставит на самом деле).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

import config
from model import adjust_level, combine, fit, fit_shots
from value import blend, market_probs

MIN_TEAM_GAMES = 8  # не ставим, если у команды мало матчей в выборке (новички лиги)
SHOTS_GRID = (0.0, 0.25, 0.5, 0.75)  # доля силы команды по ударам в створ (0 — только голы)
LEVEL_GRID = (0, 60)                  # полураспад для уровня голов, дней (0 — без подстройки)
W_GRID = [i / 10 for i in range(11)]


def _ll(probs: np.ndarray, pos: np.ndarray) -> float:
    return float(-np.log(np.clip(probs[np.arange(len(pos)), pos], 1e-9, None)).mean())


def run(df: pd.DataFrame, edge: float | None = None, max_odds: float | None = None,
        w: float | None = None) -> dict:
    """w — вес модели при смешивании с рынком (по умолчанию config.MODEL_WEIGHT)."""
    w_used = config.MODEL_WEIGHT if w is None else w
    edge = config.VALUE_EDGE if edge is None else edge
    max_odds = config.MAX_ODDS if max_odds is None else max_odds
    df = df.sort_values("date").reset_index(drop=True)
    test_start = df["date"].min() + pd.Timedelta(days=365)
    test = df[df["date"] >= test_start].copy()
    if len(test) < 50:
        raise ValueError("Мало истории для бэктеста (нужно больше одного сезона)")
    test["week"] = test["date"].dt.to_period("W").dt.start_time

    has_shots = "hst" in df and df["hst"].notna().mean() > 0.8
    grid = [(a, lv) for a in (SHOTS_GRID if has_shots else (0.0,)) for lv in LEVEL_GRID]
    records = []
    for week, chunk in test.groupby("week"):
        try:
            goals = fit(df, ref_date=week, half_life_days=config.HALF_LIFE_DAYS)
        except ValueError:
            continue
        shots = fit_shots(df, ref_date=week, half_life_days=config.HALF_LIFE_DAYS) if has_shots else None
        models = {}
        for a, lv in grid:
            m = combine(goals, shots, a) if shots is not None else goals
            models[(a, lv)] = adjust_level(m, df, week, lv) if lv else m
        for r in chunk.itertuples():
            if r.home not in goals.attack or r.away not in goals.attack:
                continue
            if min(goals.games[r.home], goals.games[r.away]) < MIN_TEAM_GAMES:
                continue
            res = "H" if r.hg > r.ag else "D" if r.hg == r.ag else "A"
            row = {"date": r.date, "res": res, "over": (r.hg + r.ag) >= 3,
                   "oH": r.oh, "oD": r.od, "oA": r.oa, "oO": r.oo, "oU": r.ou,
                   "eH": getattr(r, "eh", np.nan), "eD": getattr(r, "ed", np.nan), "eA": getattr(r, "ea", np.nan),
                   "eO": getattr(r, "eo", np.nan), "eU": getattr(r, "eu", np.nan)}
            for key, m in models.items():
                p = m.predict(r.home, r.away)
                row[key] = (p["p_home"], p["p_draw"], p["p_away"], p["p_over25"], p["p_under25"])
            records.append(row)
    if not records:
        raise ValueError("Не удалось построить ни одного прогноза")
    rec = pd.DataFrame(records)
    pos3 = rec["res"].map({"H": 0, "D": 1, "A": 2}).to_numpy()
    pos2 = np.where(rec["over"], 0, 1)

    def probs(key, idx):
        return np.array([[t[i] for i in idx] for t in rec[key]])

    # удары в створ — по исходам 1X2; уровень голов — по тоталам
    shots_ll = {a: _ll(probs((a, 0), (0, 1, 2)), pos3) for a in sorted({a for a, _ in grid})}
    best_a = min(shots_ll, key=shots_ll.get)
    level_ll = {lv: _ll(probs((best_a, lv), (3, 4)), pos2) for lv in LEVEL_GRID}
    best_lv = min(level_ll, key=level_ll.get)
    p3, p2 = probs((best_a, 0), (0, 1, 2)), probs((best_a, best_lv), (3, 4))
    rec[["pH", "pD", "pA"]] = p3
    rec[["pO", "pU"]] = p2

    def evaluate(prefix: str) -> dict | None:
        """Сравнение с рынком на коэффициентах prefix ('o' — закрытие, 'e' — ранние)."""
        k3, k2 = [prefix + c for c in "HDA"], [prefix + c for c in "OU"]
        ok3 = rec[k3].notna().all(axis=1).to_numpy() & (rec[k3] > 1).all(axis=1).to_numpy()
        if ok3.sum() < 50:
            return None
        out = {"n": int(ok3.sum())}
        inv = 1 / rec.loc[ok3, k3].to_numpy()
        m3 = inv / inv.sum(axis=1, keepdims=True)
        out["market_ll"] = _ll(m3, pos3[ok3])
        out["model_ll"] = _ll(p3[ok3], pos3[ok3])
        scores = []
        for ww in W_GRID:
            mixed = np.array([blend(list(pm), list(mk), ww) for pm, mk in zip(p3[ok3], m3)])
            scores.append((_ll(mixed, pos3[ok3]), ww))
        out["best_w"] = min(scores)
        out["blended_ll"] = dict((ww, ll) for ll, ww in scores).get(round(w_used, 1))

        # ставки по 1 ед. на исход с наибольшим перевесом (смешанная вероятность с весом w_used)
        def simulate(keys, model_p, pos):
            profit, n, wins = 0.0, 0, 0
            for i in range(len(rec)):
                odds = [rec.at[i, k] for k in keys]
                mk = market_probs(odds)
                if mk is None:
                    continue
                pb = blend(list(model_p[i]), mk, w_used)
                best = None
                for j, o in enumerate(odds):
                    if o > max_odds or model_p[i][j] * o - 1 > config.MAX_EDGE:
                        continue
                    e = pb[j] * o - 1
                    if e >= edge and (best is None or e > best[0]):
                        best = (e, j, o)
                if best:
                    n += 1
                    if best[1] == pos[i]:
                        wins += 1
                        profit += best[2] - 1
                    else:
                        profit -= 1
            return {"bets": n, "wins": wins, "profit": profit, "roi": profit / n if n else 0.0}
        out["x2"] = simulate(k3, p3, pos3)
        out["ou"] = simulate(k2, p2, pos2)
        return out

    close, early = evaluate("o"), evaluate("e")

    # Калибровка тоталов: средняя вероятность ТБ 2.5 у модели и рынка против реальной доли
    calib = {"model_over": float(rec["pO"].mean()), "real_over": float(rec["over"].mean()),
             "market_over": None, "n_recent": 0}
    ou_ok = rec[["oO", "oU"]].notna().all(axis=1)
    if ou_ok.any():
        inv_o, inv_u = 1 / rec.loc[ou_ok, "oO"], 1 / rec.loc[ou_ok, "oU"]
        calib["market_over"] = float((inv_o / (inv_o + inv_u)).mean())
    recent = rec[rec["date"] >= rec["date"].max() - pd.Timedelta(days=120)]
    if len(recent) >= 30:
        calib.update(n_recent=len(recent), model_over_recent=float(recent["pO"].mean()),
                     real_over_recent=float(recent["over"].mean()))

    empty = {"bets": 0, "wins": 0, "profit": 0.0, "roi": 0.0}
    c = close or {}
    return {
        "calib": calib, "w_used": w_used, "edge": edge,
        "shots": best_a, "shots_ll": shots_ll if has_shots else None,
        "level": best_lv, "level_ll": level_ll,
        "from": rec["date"].min(), "to": rec["date"].max(), "matches": len(rec),
        "accuracy": float((np.argmax(p3, axis=1) == pos3).mean()),
        # закрытие (как раньше)
        "model_ll": c.get("model_ll", _ll(p3, pos3)), "market_ll": c.get("market_ll"),
        "best_w": c.get("best_w"), "blended_ll": c.get("blended_ll"),
        "x2": c.get("x2", empty), "ou": c.get("ou", empty),
        # ранние коэффициенты
        "early": early,
    }
