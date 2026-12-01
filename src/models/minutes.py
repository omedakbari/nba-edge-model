"""Minutes model for projection v2 (docs/EDGE_V2_PLAN.md §3a, DECISIONS.md D38).

Target: minutes played, given the player played (the Kalshi/Sleeper rows we score are void on a DNP, so the
projection is conditional on playing, the same as the prices it is compared with).
Model: sklearn HistGradientBoostingRegressor (absolute-error loss) on features_v2.MINUTES_FEATURES, all as-of.
Baseline: the player's L10 average minutes. Phase 3 only continues if the model's MAE beats the baseline on the
held-out season (2026-27).
Uncertainty: out-of-sample residuals (actual - predicted) from the SELECTION fit (train 2019-20..2024-25, predict
2025-26), stored by predicted-minutes bucket. Monte Carlo draws minutes = prediction + a residual from its bucket.
In-sample residuals would be too narrow; that is what made the old models overconfident (D18).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .features_v2 import MINUTES_FEATURES

BUCKETS = [0, 10, 20, 26, 30, 34, 60]
SEED = 20261201
MIN_PRIOR_GAMES = 3


def eligible(df: pd.DataFrame) -> pd.Series:
    """Rows a projection is made for: regular season, at least MIN_PRIOR_GAMES earlier games, an L10 minutes value."""
    return (df.season_type == 'Regular Season') & (df.n_career >= MIN_PRIOR_GAMES) & df.min_l10.notna()


def fit(train: pd.DataFrame, features=MINUTES_FEATURES, seed: int = SEED):
    from sklearn.ensemble import HistGradientBoostingRegressor
    m = HistGradientBoostingRegressor(loss='absolute_error', max_iter=300, learning_rate=0.05, max_leaf_nodes=31,
                                      min_samples_leaf=50, random_state=seed)
    m.fit(train[features], train['min'])
    return m


def predict(model, df: pd.DataFrame, features=MINUTES_FEATURES) -> np.ndarray:
    return np.clip(model.predict(df[features]), 0, 48)


def residual_table(pred: np.ndarray, actual: np.ndarray) -> dict:
    """{bucket label: sorted residuals} from out-of-sample predictions."""
    b = np.digitize(pred, BUCKETS[1:-1])
    out = {}
    for i in range(len(BUCKETS) - 1):
        r = (actual - pred)[b == i]
        out[f'{BUCKETS[i]}-{BUCKETS[i + 1]}'] = np.sort(r).round(3).tolist()
    return out


def draw_minutes(pred: float, residuals: dict, n: int, rng: np.random.Generator) -> np.ndarray:
    """n minutes draws around one prediction: prediction + residuals sampled from its bucket, clipped to [0, 48]."""
    i = int(np.digitize([pred], BUCKETS[1:-1])[0])
    pool = np.asarray(residuals[f'{BUCKETS[i]}-{BUCKETS[i + 1]}'])
    if pool.size == 0:
        pool = np.concatenate([np.asarray(v) for v in residuals.values() if len(v)])
    return np.clip(pred + rng.choice(pool, size=n, replace=True), 0, 48)


def mae(a, b) -> float:
    return float(np.mean(np.abs(np.asarray(a, float) - np.asarray(b, float))))
