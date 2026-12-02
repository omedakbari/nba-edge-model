"""Per-minute rates for projection v2 (docs/EDGE_V2_PLAN.md §3b, DECISIONS.md D38).

Empirical-Bayes, three levels, every level shrunk toward the one above with a FITTED strength (pseudo-minutes):
    r_career = (career_S + k_career * L) / (career_M + k_career)              L = league rate (training seasons)
    r_prev   = (prev_S   + k_prev   * r_career) / (prev_M + k_prev)           previous season
    r_cur    = (szn_S    + k_szn    * r_prev)   / (szn_M  + k_szn)            this season, games before D
k's are chosen per stat on the validation season by Poisson log-likelihood of the stat given ACTUAL minutes (so the
rate is judged alone, not mixed with minutes error). All sums come from features_v2 (games before D only).

Opponent / pace (variant R1): rate x opponent-allowed factor x pace factor, both as-of and shrunk. Kept in the main
spec only if it improves validation log-likelihood; otherwise reported and left out.
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
from scipy.special import gammaln

from .features_v2 import STATS

K_GRID = (25, 50, 100, 200, 400, 800, 1600)
OPP_PRIOR_GAMES = 10                # pseudo-games of league-average defence (same scale as team_prior_games)


def league_rates(train: pd.DataFrame) -> dict:
    return {s: float(train[s].sum() / train['min'].sum()) for s in STATS}


def shrunk_rate(df: pd.DataFrame, s: str, k: tuple[float, float, float], league: float) -> np.ndarray:
    kc, kp, ks = k
    r_career = (df[f'{s}_career'] + kc * league) / (df['min_career'] + kc)
    r_prev = (df[f'{s}_prev'] + kp * r_career) / (df['min_prev'] + kp)
    return ((df[f'{s}_szn'] + ks * r_prev) / (df['min_szn_sum'] + ks)).to_numpy()


def poisson_ll(y, mu) -> float:
    mu = np.clip(np.asarray(mu, float), 1e-6, None)
    y = np.asarray(y, float)
    return float(np.mean(y * np.log(mu) - mu - gammaln(y + 1)))


def fit_k(valid: pd.DataFrame, league: dict, grid=K_GRID) -> dict:
    """{stat: (k_career, k_prev, k_szn)} maximizing validation Poisson log-likelihood with actual minutes."""
    out = {}
    for s in STATS:
        best = max(itertools.product(grid, grid, grid),
                   key=lambda k: poisson_ll(valid[s], valid['min'] * shrunk_rate(valid, s, k, league[s])))
        out[s] = tuple(float(x) for x in best)
    return out


# ── opponent / pace (variant R1) ───────────────────────────────────────────

def opponent_factors(logs: pd.DataFrame, league: dict, prior_games: int = OPP_PRIOR_GAMES) -> pd.DataFrame:
    """Per (defending team, game): as-of season-to-date stat allowed per opponent-minute relative to the league,
    shrunk toward 1 with prior_games pseudo-games. Games before this one only."""
    a = logs.groupby(['opp_abbr', 'game_id', 'game_date', 'season'], as_index=False)[list(STATS) + ['min']].sum()
    a = a.sort_values(['opp_abbr', 'game_date', 'game_id']).reset_index(drop=True)
    g = a.groupby(['opp_abbr', 'season'])
    n = g.cumcount()
    out = a[['opp_abbr', 'game_id']].copy()
    for s in STATS:
        cs, cm = g[s].cumsum() - a[s], g['min'].cumsum() - a['min']
        raw = (cs / cm.replace(0, np.nan)) / league[s]
        out[f'opp_{s}'] = ((raw.fillna(1.0) * n) + prior_games) / (n + prior_games)
    return out


def pace_factor(df: pd.DataFrame) -> np.ndarray:
    """Expected game pace (mean of both teams' as-of pace) over the player's own team's as-of pace."""
    return ((df.pace_asof + df.opp_pace_asof) / 2 / df.pace_asof).fillna(1.0).to_numpy()


def adjusted(df: pd.DataFrame, s: str, base: np.ndarray, use_opp: bool) -> np.ndarray:
    if not use_opp:
        return base
    return base * df[f'opp_{s}'].fillna(1.0).to_numpy() * pace_factor(df)
