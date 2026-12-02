"""Projection engine v2: minutes x per-minute rates x count distributions (docs/EDGE_V2_PLAN.md Phase 3, D37-D40).

    ./venv/bin/python -m src.models.projection_v2 --fit                  select on 2025-26, refit through 2025-26, save
                                                                         data/processed/models/projection_v2.json (+ .pkl)
    ./venv/bin/python -m src.models.projection_v2 --slate 2026-12-02     display-only projections for a slate's card
                                                                         players -> data/projections/<date>.json

Selection (never touches 2026-27): minutes model, shrinkage strengths, opponent/pace on or off, NB dispersions and
the pts family are all chosen with train = 2019-20..2024-25 and validation = 2025-26. The final models are refit on
2019-20..2025-26. Minutes residuals for the Monte Carlo are the OUT-OF-SAMPLE 2025-26 residuals of the selection fit.
"""
from __future__ import annotations

import argparse
import json
import pickle
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from src.models import distributions as Dist  # noqa: E402
from src.models import features_v2 as F  # noqa: E402
from src.models import minutes as M  # noqa: E402
from src.models import rates as R  # noqa: E402

ARTIFACT = ROOT / 'data/processed/models/projection_v2.json'
MODELS = ROOT / 'data/processed/models/projection_v2.pkl'
OUT_DIR = ROOT / 'data/projections'
TRAIN_LAST, VALID, TEST = '2024-25', '2025-26', '2026-27'
STAT_OF = {'pts': 'pts', 'reb': 'reb', 'ast': 'ast', 'fg3m': 'fg3m', 'pra': 'pra'}


def build_features(logs: pd.DataFrame | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    logs = F.load_logs() if logs is None else logs
    df = F.player_features(logs)
    return logs, df


def select_and_fit(logs: pd.DataFrame, df: pd.DataFrame, with_absence: bool = True) -> tuple[dict, dict]:
    """(artifact dict, fitted objects). Every choice is made on 2025-26; nothing on 2026-27."""
    e = df[M.eligible(df)]
    tr, va = e[e.season <= TRAIN_LAST], e[e.season == VALID]
    full = e[e.season <= VALID]

    # minutes: selection fit -> out-of-sample residuals; final fit on everything through 2025-26
    sel = M.fit(tr)
    pv = M.predict(sel, va)
    resid = M.residual_table(pv, va['min'].to_numpy())
    resid_l10 = M.residual_table(va.min_l10.to_numpy(), va['min'].to_numpy())
    final = M.fit(full)
    minutes_report = {'valid_mae_model': M.mae(pv, va['min']), 'valid_mae_l10': M.mae(va.min_l10, va['min']),
                      'n_train': int(len(tr)), 'n_valid': int(len(va)), 'n_final': int(len(full))}

    # rates: league rate from training seasons, k fit on validation; opponent/pace kept only if it helps validation
    league_sel = R.league_rates(tr)
    k = R.fit_k(va, league_sel)
    opp = R.opponent_factors(logs, league_sel)
    va2 = va.merge(opp, on=['opp_abbr', 'game_id'], how='left')
    ll = {}
    for use_opp in (False, True):
        ll[use_opp] = {s: R.poisson_ll(va2[s], va2['min'] * R.adjusted(va2, s, R.shrunk_rate(va2, s, k[s], league_sel[s]), use_opp))
                       for s in F.STATS}
    use_opp = sum(ll[True].values()) > sum(ll[False].values())

    # distributions: NB dispersion on training seasons (actual minutes); pts family by validation log-likelihood
    tr2 = tr.merge(opp, on=['opp_abbr', 'game_id'], how='left')
    fam, fam_report = {}, {}
    for s in F.STATS:
        mu_tr = tr2['min'] * R.adjusted(tr2, s, R.shrunk_rate(tr2, s, k[s], league_sel[s]), use_opp)
        mu_va = va2['min'] * R.adjusted(va2, s, R.shrunk_rate(va2, s, k[s], league_sel[s]), use_opp)
        n = Dist.fit_nb(tr2[s], mu_tr)
        nb_ll = float(np.mean(Dist.nb_logpmf(va2[s], mu_va, n)))
        fam_report[s] = {'nb_n': n, 'nb_valid_ll': nb_ll}
        fam[s] = ('nb', n)
        if s == 'pts':
            phi = Dist.fit_phi(tr2[s], mu_tr)
            dn_ll = float(np.mean(Dist.dnorm_logpmf(va2[s], mu_va, phi)))
            fam_report[s].update(dnorm_phi=phi, dnorm_valid_ll=dn_ll)
            if dn_ll > nb_ll:
                fam[s] = ('dnorm', phi)
    league = R.league_rates(full)

    art = {'fit_date': datetime.now(timezone.utc).isoformat(timespec='seconds'),
           'seasons': {'train': f'2019-20..{TRAIN_LAST}', 'valid': VALID, 'final_through': VALID, 'test': TEST},
           'minutes': minutes_report, 'residuals': resid, 'residuals_l10': resid_l10,
           'k': {s: list(v) for s, v in k.items()}, 'league_rates': league,
           'opp_pace': {'used': bool(use_opp), 'valid_poisson_ll': {str(u): {s: round(v, 5) for s, v in d.items()}
                                                                    for u, d in ll.items()}},
           'families': {s: list(v) for s, v in fam.items()}, 'family_report': fam_report}
    objs = {'minutes': final, 'minutes_sel': sel}
    if with_absence:
        rot = float(F.cfg()['rotation_min'])
        df_abs = df.assign(absent_rot_min=F.realized_absent_rotation_minutes(df, rot))
        e2 = df_abs[M.eligible(df_abs)]
        feats = F.MINUTES_FEATURES + ['absent_rot_min']
        sel_a = M.fit(e2[e2.season <= TRAIN_LAST], feats)
        va_a = e2[e2.season == VALID]
        pa = M.predict(sel_a, va_a, feats)
        objs['minutes_abs'] = M.fit(e2[e2.season <= VALID], feats)
        art['absence_variant'] = {'valid_mae': M.mae(pa, va_a['min']), 'residuals': M.residual_table(pa, va_a['min'].to_numpy()),
                                  'note': 'trained on REALIZED absences; served only with timestamped OUT reports (D37)'}
    return art, objs


def save(art: dict, objs: dict) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(art, indent=1))
    MODELS.write_bytes(pickle.dumps(objs))


def load() -> tuple[dict, dict]:
    return json.loads(ARTIFACT.read_text()), pickle.loads(MODELS.read_bytes())


# ── projecting player-games ────────────────────────────────────────────────

def project(rows: pd.DataFrame, logs: pd.DataFrame, art: dict, objs: dict, *, variant: str = 'main',
            n_sims: int | None = None) -> dict:
    """{row index: {stat: sims}} for feature rows (features_v2 output, one per player-game).
    variant: main | fixed_minutes | l10_minutes | no_opp | with_opp | nb_pts | dnorm_pts | absence."""
    n_sims = n_sims or int(F.cfg()['mc_sims'])
    league = art['league_rates']
    use_opp = art['opp_pace']['used']
    if variant == 'no_opp':
        use_opp = False
    elif variant == 'with_opp':
        use_opp = True
    fam = {s: tuple(v) for s, v in art['families'].items()}
    if variant == 'nb_pts':
        fam['pts'] = ('nb', art['family_report']['pts']['nb_n'])
    elif variant == 'dnorm_pts':
        fam['pts'] = ('dnorm', art['family_report']['pts']['dnorm_phi'])
    x = rows.copy()
    if use_opp:
        x = x.merge(R.opponent_factors(logs, league), on=['opp_abbr', 'game_id'], how='left').set_index(rows.index)
    if variant == 'l10_minutes':
        pred, resid = x.min_l10.to_numpy(), art['residuals_l10']
    elif variant == 'absence':
        feats = F.MINUTES_FEATURES + ['absent_rot_min']
        pred, resid = M.predict(objs['minutes_abs'], x, feats), art['absence_variant']['residuals']
    else:
        pred, resid = M.predict(objs['minutes'], x), art['residuals']
    rate = {s: R.adjusted(x, s, R.shrunk_rate(x, s, tuple(art['k'][s]), league[s]), use_opp) for s in F.STATS}
    out = {}
    for i, (idx, r) in enumerate(x.iterrows()):
        rng = np.random.default_rng(Dist.seed_for(r.player_id, r.game_date.date(), variant))
        mins = np.full(n_sims, pred[i]) if variant == 'fixed_minutes' else M.draw_minutes(pred[i], resid, n_sims, rng)
        out[idx] = Dist.simulate(mins, {s: float(rate[s][i]) for s in F.STATS}, fam, rng)
        out[idx]['_min_pred'] = float(pred[i])
    return out


# ── 3e: display-only projections for a slate's players ─────────────────────

ANCHOR = ROOT / 'data/processed/models/projection_v2_anchor.json'   # written by src.evaluation.projection_v2
CARDS = ROOT / 'data/cards'
XREF = ROOT / 'data/calibration/xref_nba.csv'
LABEL_STAT = {'PTS': 'pts', 'REB': 'reb', 'AST': 'ast', '3PM': 'fg3m', 'PRA': 'pra'}


def season_of(d: pd.Timestamp) -> str:
    y = d.year if d.month >= 8 else d.year - 1
    return f'{y}-{str(y + 1)[-2:]}'


def future_rows(players: pd.DataFrame, day: str) -> pd.DataFrame:
    """Stat-less rows for tonight's games (so features_v2 computes as-of-D features), one per player plus one
    placeholder per team so both sides of every game exist in the team table. players: nba_id, team, opp, home."""
    D = pd.Timestamp(day)
    rows = []
    for i, (team, opp, home) in enumerate(players[['team', 'opp', 'home']].drop_duplicates('team').itertuples(index=False)):
        for t, o, h in ((team, opp, home), (opp, team, not home)):
            rows.append({'player_id': -(1000 + len(rows)), 'team_abbr': t, 'opp_abbr': o, 'is_home': int(h)})
    rows += [{'player_id': int(r.nba_id), 'team_abbr': r.team, 'opp_abbr': r.opp, 'is_home': int(r.home)}
             for r in players.itertuples(index=False)]
    out = pd.DataFrame(rows).drop_duplicates(['player_id', 'team_abbr'])
    out['game_id'] = ['slate-' + day + '-' + '-'.join(sorted([t, o])) for t, o in zip(out.team_abbr, out.opp_abbr)]
    out['game_date'], out['season'], out['season_type'] = D, season_of(D), 'Regular Season'
    out['min'] = np.nan
    for c in ('pts', 'reb', 'ast', 'fg3m', 'fga', 'fta', 'oreb', 'tov'):
        out[c] = np.nan
    out['synthetic'] = 1
    return out


def slate_projections(day: str, art: dict, objs: dict, logs: pd.DataFrame, card: dict, xref: pd.DataFrame,
                      anchor: dict | None, n_sims: int | None = None) -> dict:
    """UNANCHORED P(YES) for every Kalshi strike of every card ladder player, plus ANCHORED p where a mid exists and an
    anchor fit (walk-forward, earlier slates only) is available. Display-only: the card never reads this (D40)."""
    lad = pd.DataFrame(card.get('kalshi_ladders') or [])
    if lad.empty:
        return {'slate': day, 'players': [], 'note': 'no Kalshi ladders on the card'}
    lad['home'] = [str(g).split('@')[-1] == t if '@' in str(g) else False for g, t in zip(lad.game, lad.team)]
    lad = lad.merge(xref.drop_duplicates('player_id'), on='player_id', how='left')
    known = lad[lad.nba_id.notna()]
    fut = future_rows(known.drop_duplicates('player_id')[['nba_id', 'team', 'opp', 'home']], day)
    aug = F.player_features(pd.concat([logs.assign(synthetic=0), fut], ignore_index=True)
                            .sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True))
    feats = aug[(aug.synthetic == 1) & (aug.player_id > 0)]
    sims = project(feats, logs, art, objs, variant='main', n_sims=n_sims)
    by_nba = {int(feats.loc[i, 'player_id']): sims[i] for i in feats.index}
    out = []
    for r in known.itertuples(index=False):
        stat = LABEL_STAT.get(r.stat)
        sim = by_nba.get(int(r.nba_id))
        if stat is None or sim is None or stat not in sim:
            continue
        strikes = []
        for k in r.strikes:
            p = Dist.p_over(sim[stat], k['strike'] - 0.5)
            pm = None
            if anchor and k.get('mid') not in (None, 0, 1):
                lg = lambda q: np.log(np.clip(q, 1e-4, 1 - 1e-4) / (1 - np.clip(q, 1e-4, 1 - 1e-4)))  # noqa: E731
                z = anchor['a'] + anchor['b_mid'] * lg(k['mid']) + anchor['c_proj'] * (lg(p) - lg(k['mid']))
                pm = round(float(1 / (1 + np.exp(-z))), 4)
            strikes.append({'strike': k['strike'], 'mid': k.get('mid'), 'p_proj': round(p, 4), 'p_proj_mkt': pm})
        out.append({'player': r.player, 'player_id': int(r.player_id), 'nba_id': int(r.nba_id), 'team': r.team,
                    'stat': r.stat, 'mean': round(float(np.mean(sim[stat])), 2), 'median': float(np.median(sim[stat])),
                    'min_pred': round(sim['_min_pred'], 1), 'strikes': strikes})
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    pick = pick_time(card)
    return {'slate': day, 'generated': now, 'created_at': now, 'pick_time': pick,
            'created_before_pick': bool(pick and now <= pick),       # forward evidence is scoreable only if True (D43)
            'artifact_fit': art['fit_date'], 'anchor': anchor, 'display_only': True,
            # these p assume the player plays; Kalshi settles a DNP at a fair price, not NO (D41, corrects D40)
            'conditional_on_playing': True,
            'unmatched_players': sorted(set(lad[lad.nba_id.isna()].player)), 'players': out}


def pick_time(card: dict) -> str | None:
    """First tip on the card's Kalshi ladders minus 60 min (the one pick time used everywhere), ISO UTC."""
    tips = pd.to_datetime([r.get('tip') for r in card.get('kalshi_ladders') or [] if r.get('tip')], utc=True)
    return None if len(tips) == 0 else (tips.min() - pd.Timedelta(minutes=60)).isoformat(timespec='seconds')


def keep_existing(path: Path, now: str) -> bool:
    """True when `path` already holds a projection made before pick time and `now` is after it: a later run must
    not overwrite the pick-time evidence (D43). ISO UTC strings compare in time order."""
    if not path.exists():
        return False
    try:
        old = json.loads(path.read_text())
    except ValueError:
        return False
    return bool(old.get('created_before_pick')) and bool(old.get('pick_time')) and now > old['pick_time']


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--fit', action='store_true')
    ap.add_argument('--no-absence', action='store_true', help='skip the teammate-absence variant (A1)')
    ap.add_argument('--slate', help='YYYY-MM-DD: display-only projections for that day\'s card players')
    a = ap.parse_args(argv)
    if a.slate:
        art, objs = load()
        card_path = CARDS / f'{a.slate}.json'
        if not card_path.exists() or not XREF.exists():
            print(f'need {card_path} (run the card) and {XREF} (src.evaluation.projection_v2 --fetch)')
            return 1
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f'{a.slate}.json'
        if keep_existing(out, datetime.now(timezone.utc).isoformat(timespec='seconds')):
            print(f'{out} was made before pick time; past pick now, so it is kept as the forward evidence (D43)')
            return 0
        anchor = json.loads(ANCHOR.read_text()) if ANCHOR.exists() else None
        res = slate_projections(a.slate, art, objs, F.load_logs(), json.loads(card_path.read_text()), pd.read_csv(XREF), anchor)
        out.write_text(json.dumps(res, indent=1, default=str))
        print(f"{len(res['players'])} player-stats projected ({len(res.get('unmatched_players', []))} players unmatched) -> {out}")
        return 0
    if a.fit:
        logs, df = build_features()
        art, objs = select_and_fit(logs, df, with_absence=not a.no_absence)
        save(art, objs)
        print(json.dumps({k: v for k, v in art.items() if not k.startswith('residuals')}, indent=1, default=str)[:4000])
        print(f'saved {ARTIFACT} and {MODELS}')
        return 0
    ap.print_help()
    return 1


if __name__ == '__main__':
    sys.exit(main())
