"""Модель Пуассона (Диксон–Коулз) с затуханием веса старых матчей.

Ожидаемые голы:
    хозяева: exp(c + home + attack[хозяева] + defence[гости])
    гости:   exp(c + attack[гости] + defence[хозяева])
defence > 0 — команда пропускает больше среднего, < 0 — меньше.
Параметры подбираются взвешенной пуассоновской регрессией (IRLS) с лёгкой
регуляризацией, чтобы у команд с малым числом матчей рейтинг не «улетал».
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

MAX_GOALS = 10


@dataclass
class Model:
    teams: list[str]
    attack: dict[str, float]
    defence: dict[str, float]
    intercept: float
    home_adv: float
    games: dict[str, int] = field(default_factory=dict)  # сколько матчей у команды в выборке
    rho: float = -0.05

    def expected_goals(self, home: str, away: str) -> tuple[float, float]:
        lh = math.exp(self.intercept + self.home_adv + self.attack[home] + self.defence[away])
        la = math.exp(self.intercept + self.attack[away] + self.defence[home])
        return lh, la

    def score_matrix(self, home: str, away: str) -> np.ndarray:
        lh, la = self.expected_goals(home, away)
        g = np.arange(MAX_GOALS + 1)
        ph = np.exp(-lh) * lh ** g / np.array([math.factorial(int(k)) for k in g])
        pa = np.exp(-la) * la ** g / np.array([math.factorial(int(k)) for k in g])
        m = np.outer(ph, pa)
        # поправка Диксона–Коулза для низких счетов (0:0, 1:0, 0:1, 1:1)
        r = self.rho
        m[0, 0] *= 1 - lh * la * r
        m[0, 1] *= 1 + lh * r
        m[1, 0] *= 1 + la * r
        m[1, 1] *= 1 - r
        return m / m.sum()

    def predict(self, home: str, away: str) -> dict:
        m = self.score_matrix(home, away)
        lh, la = self.expected_goals(home, away)
        i, j = np.indices(m.shape)
        flat = sorted(((m[a, b], a, b) for a in range(5) for b in range(5)), reverse=True)
        return {
            "home": home, "away": away, "xg_home": lh, "xg_away": la,
            "p_home": float(m[i > j].sum()),
            "p_draw": float(np.trace(m)),
            "p_away": float(m[i < j].sum()),
            "p_over25": float(m[(i + j) >= 3].sum()),
            "p_under25": float(m[(i + j) <= 2].sum()),
            "p_btts": float(m[(i >= 1) & (j >= 1)].sum()),
            "top_scores": [(f"{a}:{b}", float(p)) for p, a, b in flat[:5]],
        }

    def rating(self) -> pd.DataFrame:
        """Сила команд: голы за матч против средней команды на нейтральном поле."""
        rows = []
        for t in self.teams:
            gf = math.exp(self.intercept + self.home_adv / 2 + self.attack[t])
            ga = math.exp(self.intercept + self.home_adv / 2 + self.defence[t])
            rows.append({"team": t, "gf": gf, "ga": ga, "diff": gf - ga, "games": self.games.get(t, 0)})
        return pd.DataFrame(rows).sort_values("diff", ascending=False).reset_index(drop=True)


NEWCOMER_GAMES = 30      # команда с меньшим числом матчей в выборке считается новичком лиги
NEWCOMER_PRIOR = (-0.25, 0.20)  # априори новичок забивает ~22% меньше и пропускает ~22% больше среднего
NEWCOMER_RIDGE = 15.0    # сила априорного мнения (≈ 10-12 матчей)


def fit(matches: pd.DataFrame, ref_date: pd.Timestamp | None = None,
        half_life_days: float = 240, ridge: float = 2.0, max_age_days: float = 3 * 365,
        shots_weight: float = 0.0, level_half_life: float | None = None) -> Model:
    """Модель по голам; при shots_weight > 0 сила команд частично берётся из ударов в створ
    (они меньше зависят от везения, чем голы). level_half_life — подстройка среднего уровня
    голов в лиге по свежим матчам (полураспад в днях; None — выключено)."""
    model = _fit(matches, ref_date, half_life_days, ridge, max_age_days)
    if shots_weight > 0:
        shots = fit_shots(matches, ref_date, half_life_days, ridge, max_age_days)
        if shots is not None:
            model = combine(model, shots, shots_weight)
    if level_half_life:
        model = adjust_level(model, matches, ref_date, level_half_life)
    return model


LEVEL_PRIOR_GAMES = 60  # сила «недоверия» к свежему уровню голов (в эффективных матчах)


def adjust_level(model: Model, matches: pd.DataFrame, ref_date: pd.Timestamp | None,
                 half_life: float) -> Model:
    """Сдвинуть средний уровень голов так, чтобы модель совпадала со свежими матчами.
    Сила команд не меняется — только общий уровень (влияет в основном на тоталы)."""
    if ref_date is None:
        ref_date = matches["date"].max() + pd.Timedelta(days=1)
    df = matches[(matches["date"] < ref_date) & (matches["date"] >= ref_date - pd.Timedelta(days=365))]
    df = df[df["home"].isin(model.attack) & df["away"].isin(model.attack)]
    if len(df) < 30:
        return model
    age = (ref_date - df["date"]).dt.days.to_numpy(float)
    w = np.power(0.5, age / half_life)
    pred = np.array([sum(model.expected_goals(h, a)) for h, a in zip(df["home"], df["away"])])
    actual = (df["hg"] + df["ag"]).to_numpy(float)
    ratio = (w * actual).sum() / max((w * pred).sum(), 1e-9)
    n_eff = w.sum()
    shift = math.log(max(ratio, 1e-3)) * n_eff / (n_eff + LEVEL_PRIOR_GAMES)
    return Model(teams=model.teams, attack=model.attack, defence=model.defence,
                 intercept=model.intercept + shift, home_adv=model.home_adv,
                 games=model.games, rho=model.rho)


def fit_shots(matches: pd.DataFrame, ref_date: pd.Timestamp | None = None,
              half_life_days: float = 240, ridge: float = 2.0, max_age_days: float = 3 * 365) -> Model | None:
    """Та же модель, но по ударам в створ (колонки hst, ast). None — если данных нет."""
    if "hst" not in matches or "ast" not in matches:
        return None
    df = matches.dropna(subset=["hst", "ast"])
    if ref_date is None:
        ref_date = matches["date"].max() + pd.Timedelta(days=1)
    df = df.assign(hg=df["hst"], ag=df["ast"])
    try:
        return _fit(df, ref_date, half_life_days, ridge, max_age_days)
    except ValueError:
        return None


def combine(goals: Model, shots: Model, a: float) -> Model:
    """Сила команд: (1-a)·по голам + a·по ударам в створ. Средний уровень голов — из модели по голам."""
    if a <= 0:
        return goals
    att = {t: (1 - a) * v + a * shots.attack[t] if t in shots.attack else v for t, v in goals.attack.items()}
    dfn = {t: (1 - a) * v + a * shots.defence[t] if t in shots.defence else v for t, v in goals.defence.items()}
    return Model(teams=goals.teams, attack=att, defence=dfn, intercept=goals.intercept,
                 home_adv=goals.home_adv, games=goals.games, rho=goals.rho)


def _fit(matches: pd.DataFrame, ref_date: pd.Timestamp | None = None,
         half_life_days: float = 240, ridge: float = 2.0, max_age_days: float = 3 * 365) -> Model:
    """Обучить модель на матчах (колонки date, home, away, hg, ag).

    Регуляризация тянет рейтинги к среднему (0), а для новичков лиги (мало матчей) —
    к уровню типичной поднявшейся команды, чтобы 10-15 удачных игр не делали её фаворитом."""
    if ref_date is None:
        ref_date = matches["date"].max() + pd.Timedelta(days=1)
    df = matches[(matches["date"] < ref_date) &
                 (matches["date"] >= ref_date - pd.Timedelta(days=max_age_days))]
    if len(df) < 30:
        raise ValueError("Слишком мало матчей для обучения модели")

    teams = sorted(set(df["home"]) | set(df["away"]))
    idx = {t: k for k, t in enumerate(teams)}
    n, m = len(teams), len(df)
    h = df["home"].map(idx).to_numpy()
    a = df["away"].map(idx).to_numpy()
    rows = np.arange(m)

    # Матрица признаков: [константа, дом, атака(n), оборона(n)]
    X = np.zeros((2 * m, 2 + 2 * n))
    X[:, 0] = 1
    X[:m, 1] = 1
    X[rows, 2 + h] = 1
    X[rows, 2 + n + a] = 1
    X[m + rows, 2 + a] = 1
    X[m + rows, 2 + n + h] = 1
    y = np.concatenate([df["hg"].to_numpy(float), df["ag"].to_numpy(float)])

    age = (ref_date - df["date"]).dt.days.to_numpy(float)
    w = np.power(0.5, age / half_life_days)
    w = np.concatenate([w, w])

    games = pd.concat([df["home"], df["away"]]).value_counts().to_dict()
    penalty = np.full(2 + 2 * n, ridge)
    penalty[:2] = 0.0
    prior = np.zeros(2 + 2 * n)
    for t, k in idx.items():
        if games.get(t, 0) < NEWCOMER_GAMES:
            penalty[2 + k] = penalty[2 + n + k] = NEWCOMER_RIDGE
            prior[2 + k], prior[2 + n + k] = NEWCOMER_PRIOR
    beta = np.zeros(2 + 2 * n)
    beta[0] = math.log(max(y.mean(), 0.1))
    for _ in range(100):
        eta = np.clip(X @ beta, -5, 5)
        mu = np.exp(eta)
        z = eta + (y - mu) / mu
        wm = w * mu
        A = X.T @ (wm[:, None] * X) + np.diag(penalty)
        b = X.T @ (wm * z) + penalty * prior
        new = np.linalg.solve(A, b)
        if np.max(np.abs(new - beta)) < 1e-7:
            beta = new
            break
        beta = new

    # центрируем атаку и оборону (сдвиг переносим в константу)
    att, dfn = beta[2:2 + n], beta[2 + n:]
    c = beta[0] + att.mean() + dfn.mean()
    att, dfn = att - att.mean(), dfn - dfn.mean()

    return Model(
        teams=teams,
        attack=dict(zip(teams, att)),
        defence=dict(zip(teams, dfn)),
        intercept=float(c),
        home_adv=float(beta[1]),
        games={t: int(games.get(t, 0)) for t in teams},
    )
