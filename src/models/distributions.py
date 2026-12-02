"""Count distributions and Monte Carlo for projection v2 (docs/EDGE_V2_PLAN.md §3c, DECISIONS.md D38).

Per stat, given minutes m and per-minute rate r, the count has mean mu = m * r and is
    negative binomial with dispersion n_s (variance mu + mu^2 / n_s), n_s fit by maximum likelihood on training
    seasons with ACTUAL minutes; for pts the family (NB vs a discretized normal with variance phi * mu) is chosen
    by validation log-likelihood.
P(stat >= k) for every k comes from a seeded Monte Carlo that draws minutes ONCE per simulated game (from the
minutes model's out-of-sample residuals) and shares them across pts / reb / ast / fg3m, so combos (pra) move
together. A fixed-minutes version (variant D-fixed) is kept for comparison.
"""
from __future__ import annotations

import hashlib

import numpy as np
from scipy.stats import nbinom, norm

N_GRID = tuple(np.round(np.geomspace(0.5, 200, 60), 4))
PHI_GRID = tuple(np.round(np.linspace(0.5, 6.0, 56), 3))
COMBOS = {'pra': ('pts', 'reb', 'ast'), 'ra': ('reb', 'ast'), 'pr': ('pts', 'reb'), 'pa': ('pts', 'ast')}


def nb_logpmf(y, mu, n) -> np.ndarray:
    mu = np.clip(np.asarray(mu, float), 1e-6, None)
    return nbinom.logpmf(np.asarray(y), n, n / (n + mu))


def dnorm_logpmf(y, mu, phi) -> np.ndarray:
    """Discretized normal on the integers >= 0 (all mass below 0.5 goes to 0), variance phi * mu."""
    y = np.asarray(y, float)
    mu = np.clip(np.asarray(mu, float), 1e-6, None)
    sd = np.sqrt(phi * mu)
    hi = norm.cdf((y + 0.5 - mu) / sd)
    lo = np.where(y <= 0, 0.0, norm.cdf((y - 0.5 - mu) / sd))
    return np.log(np.clip(hi - lo, 1e-12, None))


def fit_nb(y, mu, grid=N_GRID) -> float:
    return float(max(grid, key=lambda n: float(np.mean(nb_logpmf(y, mu, n)))))


def fit_phi(y, mu, grid=PHI_GRID) -> float:
    return float(max(grid, key=lambda p: float(np.mean(dnorm_logpmf(y, mu, p)))))


def seed_for(*parts) -> int:
    return int(hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()[:12], 16)


def simulate(minutes: np.ndarray, rates: dict, families: dict, rng: np.random.Generator) -> dict:
    """{stat: simulated counts} for one player-game. minutes: one draw per simulated game, shared by every stat.
    families: {stat: ('nb', n) | ('dnorm', phi)}."""
    out = {}
    for s, r in rates.items():
        mu = np.clip(minutes * r, 1e-9, None)
        kind, par = families[s]
        if kind == 'nb':
            out[s] = rng.negative_binomial(par, par / (par + mu))
        else:
            out[s] = np.clip(np.rint(rng.normal(mu, np.sqrt(par * mu))), 0, None).astype(int)
    for c, parts in COMBOS.items():
        if all(p in out for p in parts):
            out[c] = sum(out[p] for p in parts)
    return out


def p_over(sims: np.ndarray, line: float) -> float:
    """P(stat > line), smoothed so it is never exactly 0 or 1: (count + 0.5) / (n + 1)."""
    return float((np.sum(sims > line) + 0.5) / (len(sims) + 1))
