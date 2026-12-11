"""Проверка модели на истории: обучаем только на прошлом, прогнозируем неделю вперёд."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

import config
from model import combine, fit, fit_shots
from value import blend, market_probs

MIN_TEAM_GAMES = 8  # не ставим, если у команды мало матчей в выборке (новички лиги)
SHOTS_GRID = (0.0, 0.25, 0.5, 0.75)  # доля силы команды по ударам в створ (0 — только голы)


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
    grid = SHOTS_GRID if has_shots else (0.0,)
    records = []
    for week, chunk in test.groupby("week"):
        try:
            goals = fit(df, ref_date=week, half_life_days=config.HALF_LIFE_DAYS)
        except ValueError:
            continue
        shots = fit_shots(df, ref_date=week, half_life_days=config.HALF_LIFE_DAYS) if has_shots else None
        models = {a: combine(goals, shots, a) if shots is not None else goals for a in grid}
        for r in chunk.itertuples():
            if r.home not in goals.attack or r.away not in goals.attack:
                continue
            if min(goals.games[r.home], goals.games[r.away]) < MIN_TEAM_GAMES:
                continue
            res = "H" if r.hg > r.ag else "D" if r.hg == r.ag else "A"
            row = {"date": r.date, "res": res, "over": (r.hg + r.ag) >= 3,
                   "oH": r.oh, "oD": r.od, "oA": r.oa, "oO": r.oo, "oU": r.ou}
            for a, m in models.items():
                p = m.predict(r.home, r.away)
                row.update({f"pH{a}": p["p_home"], f"pD{a}": p["p_draw"], f"pA{a}": p["p_away"],
                            f"pO{a}": p["p_over25"], f"pU{a}": p["p_under25"]})
            records.append(row)
    if not records:
        raise ValueError("Не удалось построить ни одного прогноза")
    rec = pd.DataFrame(records)

    # Удары в створ: какая доля даёт лучший log loss по 1X2 (сама модель, без рынка)
    def ll_for(a):
        pt = rec.apply(lambda x: x[f"p{x['res']}{a}"], axis=1).clip(1e-9)
        return float(-np.log(pt).mean())
    shots_ll = {a: ll_for(a) for a in grid}
    best_a = min(shots_ll, key=shots_ll.get)
    for k in "HDAOU":
        rec["p" + k] = rec[f"p{k}{best_a}"]

    # Качество вероятностей: log loss модели и рынка (чем меньше, тем лучше)
    p_true = rec.apply(lambda x: x["p" + x["res"]], axis=1).clip(1e-9)
    model_ll = float(-np.log(p_true).mean())
    has_odds = rec[["oH", "oD", "oA"]].notna().all(axis=1)
    market_ll = None
    if has_odds.any():
        r = rec[has_odds]
        inv = 1 / r[["oH", "oD", "oA"]].to_numpy()
        implied = inv / inv.sum(axis=1, keepdims=True)
        pos = r["res"].map({"H": 0, "D": 1, "A": 2}).to_numpy()
        market_ll = float(-np.log(implied[np.arange(len(r)), pos]).mean())
        model_ll_same = float(-np.log(p_true[has_odds]).mean())
    else:
        model_ll_same = model_ll

    # Смешивание с рынком (как в боте) и подбор лучшего веса модели по log loss
    def mixed(row, pkeys, okeys, w=None):
        mk = market_probs([getattr(row, k) for k in okeys])
        return blend([getattr(row, k) for k in pkeys], mk, w_used if w is None else w)
    for x_keys, o_keys, b_keys in [(("pH", "pD", "pA"), ("oH", "oD", "oA"), ("bH", "bD", "bA")),
                                   (("pO", "pU"), ("oO", "oU"), ("bO", "bU"))]:
        vals = [mixed(r, x_keys, o_keys) for r in rec.itertuples()]
        for i, k in enumerate(b_keys):
            rec[k] = [v[i] for v in vals]
    best_w = None
    if has_odds.any():
        sub = rec[has_odds]
        pos = sub["res"].map({"H": 0, "D": 1, "A": 2}).to_numpy()
        scores = []
        for w in [i / 10 for i in range(11)]:
            pr = np.array([mixed(r, ("pH", "pD", "pA"), ("oH", "oD", "oA"), w) for r in sub.itertuples()])
            scores.append((float(-np.log(pr[np.arange(len(sub)), pos]).mean()), w))
        best_w = min(scores)
        blended_ll = dict((w, ll) for ll, w in scores).get(round(w_used, 1))
    else:
        blended_ll = None

    # Ставки: ровно 1 единица на исход с наибольшим перевесом в каждом рынке (по смешанной вероятности)
    def simulate(outcomes: list[tuple[str, str]], winner) -> dict:
        profit, n, wins = 0.0, 0, 0
        for x in rec.itertuples():
            best = None
            for pk, ok in outcomes:
                o = getattr(x, ok)
                if o is None or (isinstance(o, float) and math.isnan(o)) or o > max_odds:
                    continue
                e = getattr(x, pk) * o - 1
                if getattr(x, "p" + pk[1:]) * o - 1 > config.MAX_EDGE:
                    continue
                if e >= edge and (best is None or e > best[0]):
                    best = (e, pk, o)
            if best:
                n += 1
                if winner(x, best[1]):
                    wins += 1
                    profit += best[2] - 1
                else:
                    profit -= 1
        return {"bets": n, "wins": wins, "profit": profit, "roi": profit / n if n else 0.0}

    bets_1x2 = simulate([("bH", "oH"), ("bD", "oD"), ("bA", "oA")], lambda x, k: x.res == k[1])
    bets_ou = simulate([("bO", "oO"), ("bU", "oU")], lambda x, k: x.over == (k == "bO"))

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

    return {
        "calib": calib, "best_w": best_w, "blended_ll": blended_ll, "w_used": w_used,
        "shots": best_a, "shots_ll": shots_ll if has_shots else None,
        "from": rec["date"].min(), "to": rec["date"].max(), "matches": len(rec),
        "model_ll": model_ll_same, "market_ll": market_ll,
        "accuracy": float((rec[["pH", "pD", "pA"]].idxmax(axis=1).str[1] == rec["res"]).mean()),
        "x2": bets_1x2, "ou": bets_ou, "edge": edge,
    }
