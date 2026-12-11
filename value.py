"""Скрещивание модели с рынком и поиск value-ставок.

Идея: коэффициенты букмекеров — очень сильный прогноз, поэтому берём их за основу
и сдвигаем в сторону модели с весом MODEL_WEIGHT (логарифмическое смешивание):
    итог ∝ рынок^(1-w) · модель^w
При w=0 — чистый рынок (value не бывает), при w=1 — чистая модель.
"""
from __future__ import annotations

import math

import config

# рынок: (название рынка, [(исход, ключ вероятности, ключ коэффициента), ...])
MARKETS = [
    ("1X2", [("П1", "p_home", "oh"), ("Х", "p_draw", "od"), ("П2", "p_away", "oa")]),
    ("Тотал 2.5", [("ТБ 2.5", "p_over25", "oo"), ("ТМ 2.5", "p_under25", "ou")]),
]


def _ok(o) -> bool:
    return o is not None and not (isinstance(o, float) and math.isnan(o)) and o > 1.0


def market_probs(odds: list) -> list[float] | None:
    """Вероятности рынка без маржи букмекера."""
    if not all(_ok(o) for o in odds):
        return None
    inv = [1 / o for o in odds]
    s = sum(inv)
    return [x / s for x in inv]


def blend(p_model: list[float], p_market: list[float] | None, w: float | None = None) -> list[float]:
    w = config.MODEL_WEIGHT if w is None else w
    if p_market is None:
        return p_model
    mix = [max(pm, 1e-9) ** w * max(pk, 1e-9) ** (1 - w) for pm, pk in zip(p_model, p_market)]
    s = sum(mix)
    return [x / s for x in mix]


def stake(p: float, odds: float) -> float:
    """Размер ставки в долях банка: четверть критерия Келли, не больше MAX_STAKE."""
    if odds <= 1:
        return 0.0
    kelly = (p * odds - 1) / (odds - 1)
    return max(0.0, min(config.MAX_STAKE, config.KELLY_FRACTION * kelly))


def signals(p: dict, odds: dict, edge: float | None = None, w: float | None = None) -> list[dict]:
    """Все исходы с перевесом. kind: 'value' — сигнал, 'warn' — подозрительно большое расхождение.
    w — вес модели при смешивании с рынком (свой для каждой лиги, см. tuning.py)."""
    edge = config.VALUE_EDGE if edge is None else edge
    out = []
    for market, outcomes in MARKETS:
        o_list = [odds.get(ok) for _, _, ok in outcomes]
        mk = market_probs(o_list)
        if mk is None:
            continue
        pm = [p[pk] for _, pk, _ in outcomes]
        pb = blend(pm, mk, w)
        for (name, _, _), o, m, k, b in zip(outcomes, o_list, pm, mk, pb):
            e = b * o - 1
            raw = m * o - 1
            base = {"market": market, "pick": name, "odds": float(o), "p_model": m, "p_market": k,
                    "p": b, "edge": e, "stake": stake(b, float(o))}
            if raw > config.MAX_EDGE:
                out.append({**base, "kind": "warn"})
            elif e >= edge and o <= config.MAX_ODDS:
                out.append({**base, "kind": "value"})
    return sorted(out, key=lambda s: (s["kind"] != "value", -s["edge"]))


def describe(s: dict) -> str:
    pct = lambda x: f"{x * 100:.0f}%"  # noqa: E731
    if s["kind"] == "warn":
        return (f"⚠️ {s['pick']} @ {s['odds']:.2f}: модель {pct(s['p_model'])}, рынок {pct(s['p_market'])} — "
                "слишком большое расхождение, вероятнее ошибка модели")
    return (f"✅ {s['pick']} @ {s['odds']:.2f} — модель {pct(s['p_model'])}, рынок {pct(s['p_market'])}, "
            f"итог {pct(s['p'])}, перевес +{s['edge'] * 100:.0f}%, ставка ~{s['stake'] * 100:.1f}% банка")
