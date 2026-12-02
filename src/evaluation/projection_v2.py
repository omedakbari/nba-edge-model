"""Projection v2 against the Kalshi price (docs/EDGE_V2_PLAN.md §3d-3e, DECISIONS.md D39-D40).

Run:  ./venv/bin/python -m src.evaluation.projection_v2 [--fetch] [--sims 4000]
      --fetch: read-only Supabase exports (player id map, injury status rows, slate pick times) cached under
      data/calibration/ (gitignored). Needs `python -m src.models.projection_v2 --fit` first.
Out:  data/calibration/projection_v2.csv (p_proj / p_proj_mkt per replay strike; the scoreboard's proj / proj_mkt slots)
      data/scoreboard/projection_v2_<run date>.md and .json (every variant, model-only and anchored).

Rows: the calibration replay (data/calibration/kalshi_replay.csv: Kalshi prices in effect at pick, no lookahead),
tradeable quotes only (D26). A strike is projected when its player-game is found in data/nba_edge.db (Supabase id
-> NBA id through player_xref). P(YES) = P(stat > line) from the Monte Carlo (projection_v2.project).
Anchor (3d), walk-forward: for each slate, logistic regression of the outcome on logit(mid) and
logit(p_proj) - logit(mid), fit on EARLIER slates' strikes only (>= anchor_min_train_slates). The coefficient c on the
projection term says whether the projection adds anything to the price.
Variants (all pre-registered, D39): main | fixed_minutes | l10_minutes | no_opp | nb_pts | absence (A1: teammate
absences learned from realized absences, served ONLY from injury rows fetched before pick time, status Out).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from src.evaluation import scoreboard as S  # noqa: E402
from src.models import calibration as C  # noqa: E402
from src.models import distributions as Dist  # noqa: E402
from src.models import features_v2 as F  # noqa: E402
from src.models import projection_v2 as P  # noqa: E402

CAL = ROOT / 'data/calibration'
XREF, INJ, PICKS = CAL / 'xref_nba.csv', CAL / 'injuries_status.csv', CAL / 'slate_picks.csv'
OUT_CSV = CAL / 'projection_v2.csv'
DNP_REPLAY = CAL / 'kalshi_replay_dnp.csv'          # prop_worker.replay --keep-dnp (D40)
UNCOND_COLS = ['p_uncond', 'p_uncond_mkt', 'p_mktrecal', 'p_mktplay_mkt', 'p_cond_mkt']
VARIANTS = ('main', 'fixed_minutes', 'l10_minutes', 'no_opp', 'nb_pts', 'absence')
EPS = C.EPS


# ── read-only exports ──────────────────────────────────────────────────────

def fetch() -> None:
    sys.path.insert(0, str(ROOT / 'worker'))
    from prop_worker.db import connect
    from prop_worker.slate import read_only
    with connect() as c:
        read_only(c)
        pd.DataFrame(c.execute("""select player_id, external_id::bigint as nba_id from player_xref
                                  where source = 'nba' and player_id is not null""").fetchall(),
                     columns=['player_id', 'nba_id']).to_csv(XREF, index=False)
        pd.DataFrame(c.execute("""select source, player_id, team_abbr, game_date, status, fetched_at from injuries
                                  where sport = 'nba' and player_id is not null""").fetchall(),
                     columns=['source', 'player_id', 'team_abbr', 'game_date', 'status', 'fetched_at']).to_csv(INJ, index=False)
        pd.DataFrame(c.execute("""select game_date, min(start_time) - interval '60 min' from games
                                  where sport = 'nba' and start_time is not null and game_date >= '2026-10-01'
                                  group by 1 order by 1""").fetchall(), columns=['date', 'pick']).to_csv(PICKS, index=False)
        c.rollback()
    print(f'exports -> {XREF.name}, {INJ.name}, {PICKS.name}')


# ── rows to project ────────────────────────────────────────────────────────

def strike_rows(replay: pd.DataFrame, xref: pd.DataFrame, feats: pd.DataFrame) -> pd.DataFrame:
    """Tradeable replay strikes with the matching features_v2 row index (feat_idx; NaN when not found)."""
    r = replay[C.tradeable(replay)].copy()
    r = r.merge(xref.drop_duplicates('player_id'), on='player_id', how='left')
    key = feats[['player_id', 'game_date']].reset_index().rename(columns={'index': 'feat_idx', 'player_id': 'nba_id'})
    key['date'] = key.game_date.dt.strftime('%Y-%m-%d')
    r = r.merge(key[['nba_id', 'date', 'feat_idx']].drop_duplicates(['nba_id', 'date']), on=['nba_id', 'date'], how='left')
    return r


def served_absent_minutes(feats: pd.DataFrame, idx: list[int], inj: pd.DataFrame, xref: pd.DataFrame,
                          picks: dict, rotation_min: float) -> pd.Series:
    """Variant A1 at SCORING time: L10 minutes (as of before D) of rotation teammates whose latest injury status
    fetched at or before pick time is Out (official report for that date, or ESPN). Nothing after pick is read."""
    inj = inj.merge(xref, on='player_id', how='inner')
    inj['fetched_at'] = pd.to_datetime(inj.fetched_at, utc=True)
    post_l10 = feats.groupby('player_id')['min'].transform(lambda s: s.rolling(10, min_periods=1).mean())
    f = feats.assign(post_l10=post_l10)
    out = pd.Series(0.0, index=idx)
    for (team, d), grp in feats.loc[idx].groupby(['team_abbr', 'game_date']):
        pick = pd.Timestamp(picks.get(d.strftime('%Y-%m-%d')))
        if pd.isna(pick):
            continue
        prior = f[(f.team_abbr == team) & (f.game_date < d)]
        last5 = prior.drop_duplicates('game_id').sort_values('game_date').game_id.tail(5)
        rot = prior[prior.game_id.isin(last5)].sort_values('game_date').groupby('player_id').post_l10.last()
        rot = rot[rot >= rotation_min]
        known = inj[(inj.fetched_at <= pick) & inj.nba_id.isin(rot.index)
                    & ((inj.source == 'espn') | (inj.game_date == d.strftime('%Y-%m-%d')))]
        latest = known.sort_values('fetched_at').groupby(['nba_id', 'source']).status.last()
        out_ids = {pid for (pid, _), st in latest.items() if str(st).lower() == 'out'}
        out.loc[grp.index] = float(rot[rot.index.isin(out_ids)].sum())
    return out


def p_yes(rows: pd.DataFrame, sims: dict) -> np.ndarray:
    out = np.full(len(rows), np.nan)
    for i, (fi, stat, line) in enumerate(zip(rows.feat_idx, rows.stat, rows.line)):
        if pd.notna(fi) and int(fi) in sims and stat in sims[int(fi)]:
            out[i] = Dist.p_over(sims[int(fi)][stat], line)
    return out


# ── anchor (walk-forward) ──────────────────────────────────────────────────

def _logit(p):
    p = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    return np.log(p / (1 - p))


def _fit_anchor(x: pd.DataFrame):
    from sklearn.linear_model import LogisticRegression
    X = np.c_[_logit(x.mid), _logit(x.p_proj) - _logit(x.mid)]
    m = LogisticRegression(C=10.0, max_iter=1000).fit(X, (x.actual > x.line).astype(int))
    return float(m.intercept_[0]), float(m.coef_[0][0]), float(m.coef_[0][1])


def anchor_walk_forward(rows: pd.DataFrame, col: str, min_train: int) -> tuple[pd.Series, dict]:
    """P(YES) anchored to the price, each slate from a fit on earlier slates only. Returns (series, last fit)."""
    out = pd.Series(np.nan, index=rows.index)
    have = rows[rows[col].notna()].rename(columns={col: 'p_proj'})
    dates = sorted(have.date.unique())
    last = {}
    for i, d in enumerate(dates):
        if i < min_train:
            continue
        a, b, c = _fit_anchor(have[have.date < d])
        t = have[have.date == d]
        z = a + b * _logit(t.mid) + c * (_logit(t.p_proj) - _logit(t.mid))
        out.loc[t.index] = 1 / (1 + np.exp(-z))
        last = {'a': a, 'b_mid': b, 'c_proj': c, 'fit_through': str(dates[i - 1]), 'n': int((have.date < d).sum())}
    return out, last


def anchor_c_interval(rows: pd.DataFrame, col: str, through: str, n_boot: int = 200, seed: int = S.SEED) -> dict:
    """90% player-game bootstrap interval of c on the last walk-forward training set."""
    x = rows[(rows[col].notna()) & (rows.date <= through)].rename(columns={col: 'p_proj'})
    x = x.assign(cluster=x.date + ':' + x.player_id.astype(str))
    codes, uniq = pd.factorize(x.cluster)
    rng = np.random.default_rng(seed)
    groups = [np.flatnonzero(codes == k) for k in range(len(uniq))]
    cs = []
    for _ in range(n_boot):
        pick = rng.integers(0, len(groups), len(groups))
        cs.append(_fit_anchor(x.iloc[np.concatenate([groups[k] for k in pick])])[2])
    lo, hi = np.percentile(cs, S.CI)
    return {'lo': float(lo), 'hi': float(hi), 'boot': n_boot}


def market_recal_walk_forward(rows: pd.DataFrame, min_train: int) -> pd.Series:
    """Baseline: the anchor WITHOUT the projection term, logit(p) = a + b*logit(mid), walk-forward. If proj_mkt only
    beats the raw mid by as much as this does, the projection adds nothing (the gain is re-calibration)."""
    from sklearn.linear_model import LogisticRegression
    out = pd.Series(np.nan, index=rows.index)
    dates = sorted(rows.date.unique())
    for i, d in enumerate(dates):
        if i < min_train:
            continue
        tr, t = rows[rows.date < d], rows[rows.date == d]
        m = LogisticRegression(C=10.0, max_iter=1000).fit(_logit(tr.mid).reshape(-1, 1), (tr.actual > tr.line).astype(int))
        out.loc[t.index] = m.predict_proba(_logit(t.mid).reshape(-1, 1))[:, 1]
    return out


# ── unconditional (DNP-inclusive) comparison, D40 ──────────────────────────
# D40 assumed a DNP settles NO (from rules_primary "records N+"). WRONG (D41): rules_secondary says an inactive or
# never-entered player's market "settles to a fair price", and all 1,421 markets of the 78 DNP player-games in the
# replay settled that way (result 'scalar', never $0). Kept as written for the record; its results are INVALID.
# Here: P(YES) = P(plays) x P(stat > line | plays), with DNP strikes scored as outcome 0.

STATUS_ORDER = {'out': 4, 'doubtful': 3, 'questionable': 2, 'ok': 1}


def status_class(s: str) -> str:
    s = str(s or '').lower()
    if s.startswith('out'):
        return 'out'
    if s.startswith('doubt'):
        return 'doubtful'
    if s.startswith(('quest', 'game time', 'gtd', 'day-to-day', 'day to day')):
        return 'questionable'
    return 'ok'


def status_at_pick(keys: pd.DataFrame, inj: pd.DataFrame, picks: dict) -> pd.Series:
    """Most severe status class per (player_id, date) from injury rows fetched at/before that slate's pick time
    (official report for that date, or ESPN). 'none' when no row. Supabase player ids."""
    inj = inj.copy()
    inj['fetched_at'] = pd.to_datetime(inj.fetched_at, utc=True)
    out = {}
    for d, grp in keys.groupby('date'):
        pick = pd.Timestamp(picks.get(d))
        if pd.isna(pick):
            continue
        known = inj[(inj.fetched_at <= pick) & inj.player_id.isin(grp.player_id)
                    & ((inj.source == 'espn') | (inj.game_date == d))]
        latest = known.sort_values('fetched_at').groupby(['player_id', 'source']).status.last()
        for (pid, _), st in latest.items():
            c = status_class(st)
            prev = out.get((pid, d))
            if prev is None or STATUS_ORDER[c] > STATUS_ORDER[prev]:        # stricter of the two sources wins
                out[(pid, d)] = c
    return pd.Series([out.get((p, d), 'none') for p, d in zip(keys.player_id, keys.date)], index=keys.index)


def p_play_walk_forward(pg: pd.DataFrame, prior_mean: float, prior_n: float) -> pd.Series:
    """pg: one row per player-game (date, status, dnp). P(plays) per status class from EARLIER slates only."""
    out = pd.Series(np.nan, index=pg.index)
    for d in sorted(pg.date.unique()):
        past = pg[pg.date < d]
        for cls, grp in pg[pg.date == d].groupby('status'):
            h = past[past.status == cls]
            played = float((h.dnp == 0).sum())
            out.loc[grp.index] = (played + prior_mean * prior_n) / (len(h) + prior_n)
    return out


def synthetic_rows(dnp_keys: pd.DataFrame, logs: pd.DataFrame) -> pd.DataFrame:
    """Box-score-shaped rows (no stats) for players who didn't play on D, on their team's game that day, so
    features_v2 can compute their as-of features. Team = the player's most recent team before D."""
    team_games = logs.drop_duplicates(['team_abbr', 'game_date'])[['team_abbr', 'game_date', 'game_id', 'opp_abbr',
                                                                   'is_home', 'season', 'season_type']]
    out = []
    for nba_id, d in dnp_keys[['nba_id', 'date']].drop_duplicates().itertuples(index=False):
        D = pd.Timestamp(d)
        prior = logs[(logs.player_id == nba_id) & (logs.game_date < D)]
        if prior.empty:
            continue
        team = prior.iloc[-1].team_abbr
        g = team_games[(team_games.team_abbr == team) & (team_games.game_date == D)]
        if g.empty:
            continue
        r = g.iloc[0]
        out.append({'player_id': nba_id, 'game_id': r.game_id, 'game_date': D, 'season': r.season,
                    'season_type': r.season_type, 'team_abbr': team, 'opp_abbr': r.opp_abbr, 'is_home': r.is_home,
                    'min': np.nan, **{c: np.nan for c in ('pts', 'reb', 'ast', 'fg3m', 'fga', 'fta', 'oreb', 'tov')},
                    'synthetic': 1})
    return pd.DataFrame(out)


# ── scoring ────────────────────────────────────────────────────────────────

def score_population(rows: pd.DataFrame, cols: list[str], since: str, n_boot: int, region: bool,
                     base: str = 'mid') -> dict:
    """Score YES rows (all strikes) or card-region sides (region=True) held out from `since`, with each column as a
    source next to the base (default the Kalshi mid, reported as 'market'). Player-game and slate bootstraps."""
    r = rows[rows.date >= since].copy()
    if region:
        a = C.card_region(C.sides(r))
        yes = a.side_c == 'YES'
        for c in cols + ([base] if base != 'mid' else []):
            a[c] = np.where(yes, a[c], 1 - a[c])
        a['market'] = a['mid_s'] if base == 'mid' else a[base]
    else:
        a = r.assign(market=r[base], y=(r.actual > r.line).astype(int))
    a['cluster'] = a.date.astype(str) + ':' + a.player_id.astype(str)
    a = a[a[cols].notna().all(axis=1)]
    out = {'rows': int(len(a)), 'player_games': int(a.cluster.nunique()), 'slates': int(a.date.nunique()), 'sources': {}}
    for c in ['market'] + cols:
        ll, br = S.log_loss_rows(a[c], a.y), S.brier_rows(a[c], a.y)
        e = {'n': int(len(a)), 'mean_p': round(float(a[c].mean()), 4), 'log_loss': round(float(ll.mean()), 5),
             'brier': round(float(br.mean()), 5)}
        if c != 'market':
            dll = ll - S.log_loss_rows(a.market, a.y)
            dbr = br - S.brier_rows(a.market, a.y)
            e['d_log_loss'] = S._r(S.cluster_bootstrap(dll, a.cluster, n_boot))
            e['d_log_loss_slate'] = S._r(S.cluster_bootstrap(dll, a.date, n_boot))
            e['d_brier'] = S._r(S.cluster_bootstrap(dbr, a.cluster, n_boot))
            e['beats_market'] = bool(e['d_log_loss']['hi'] < 0 and e['d_brier']['hi'] < 0)
        out['sources'][c] = e
    out['by_stat'] = {}
    for st, g in a.groupby('stat'):
        out['by_stat'][st] = {}
        for c in cols:
            dll = S.log_loss_rows(g[c], g.y) - S.log_loss_rows(g.market, g.y)
            out['by_stat'][st][c] = {'rows': int(len(g)), 'd_log_loss': S._r(S.cluster_bootstrap(dll, g.cluster, n_boot)),
                                     'd_log_loss_slate': S._r(S.cluster_bootstrap(dll, g.date, n_boot))}
    out['calibration'] = {c: S.calibration_table(a.assign(**{c: a[c]}), c) for c in ['market'] + cols}
    return out


def card_switch_allowed(region_score: dict, versus_card_cal: dict | None) -> tuple[bool, str]:
    """3e gate: the card may switch to proj_mkt only if it beats the market AND card_cal on held-out log loss with the
    90% interval excluding zero. Anything else: display-only."""
    pm = region_score['sources'].get('proj_mkt') or {}
    if not pm.get('beats_market'):
        return False, 'proj_mkt does not beat the market (interval covers 0 or worse)'
    if not versus_card_cal or versus_card_cal.get('hi', 0) >= 0:
        return False, 'proj_mkt does not beat card_cal (interval covers 0 or worse)'
    return True, 'passes'


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--fetch', action='store_true')
    ap.add_argument('--sims', type=int, default=None)
    ap.add_argument('--boot', type=int, default=S.N_BOOT)
    ap.add_argument('--variants', default=','.join(VARIANTS))
    a = ap.parse_args(argv)
    if a.fetch:
        fetch()
    art, objs = P.load()
    logs, feats = P.build_features()
    replay = pd.read_csv(C.REPLAY)
    xref, picks = pd.read_csv(XREF), dict(pd.read_csv(PICKS).values)
    rows = strike_rows(replay, xref, feats)
    idx = sorted({int(i) for i in rows.feat_idx.dropna()})
    sub = feats.loc[idx]
    cfgv = F.cfg()
    if 'absence' in a.variants:
        sub = sub.assign(absent_rot_min=served_absent_minutes(feats, idx, pd.read_csv(INJ), xref, picks, float(cfgv['rotation_min'])))
    min_train = int(cfgv['anchor_min_train_slates'])
    report = {'generated': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'artifact_fit': art['fit_date'],
              'coverage': {'strikes': int(len(rows)), 'projected': int(rows.feat_idx.notna().sum()),
                           'player_games': len(idx), 'unmatched_strikes': int(rows.feat_idx.isna().sum())},
              'variants': {}, 'anchors': {}}
    for v in [x for x in a.variants.split(',') if x]:
        sims = P.project(sub, logs, art, objs, variant=v, n_sims=a.sims)
        rows[f'p_{v}'] = p_yes(rows, sims)
        rows[f'p_{v}_mkt'], last = anchor_walk_forward(rows, f'p_{v}', min_train)
        if last:
            last['c_interval'] = anchor_c_interval(rows, f'p_{v}', last['fit_through'])
        report['anchors'][v] = last
        print(f'{v}: projected {int(rows[f"p_{v}"].notna().sum()):,} strikes; anchor {last}', file=sys.stderr)
    held = str(sorted(rows.date.unique())[min_train])
    cols = [f'p_{v}' for v in a.variants.split(',') if v] + [f'p_{v}_mkt' for v in a.variants.split(',') if v]
    report['held_out_from'] = held
    report['all_strikes'] = score_population(rows, cols, held, a.boot, region=False)
    report['card_region'] = score_population(rows, cols, held, a.boot, region=True)
    report['all_strikes_all_slates_model_only'] = score_population(
        rows, [f'p_{v}' for v in a.variants.split(',') if v], str(rows.date.min()), a.boot, region=False)
    if report['anchors'].get('main'):
        P.ANCHOR.write_text(json.dumps(report['anchors']['main'], indent=1))    # the slate projections' anchor
    rows['p_mktrecal'] = market_recal_walk_forward(rows, min_train)
    report['vs_market_recal'] = {
        'all_strikes': score_population(rows, ['p_main_mkt'], held, a.boot, region=False, base='p_mktrecal'),
        'card_region': score_population(rows, ['p_main_mkt'], held, a.boot, region=True, base='p_mktrecal'),
        'recal_vs_market_all': score_population(rows, ['p_mktrecal'], held, a.boot, region=False)}
    if DNP_REPLAY.exists():
        report['unconditional'] = unconditional(a, art, objs, logs, feats, xref, picks, held, min_train, cfgv)
    rows[['date', 'game_id', 'player_id', 'stat', 'line'] + cols].rename(
        columns={'p_main': 'p_proj', 'p_main_mkt': 'p_proj_mkt'}).to_csv(OUT_CSV, index=False)
    S.OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = date.today().isoformat()
    (S.OUT_DIR / f'projection_v2_{stem}.json').write_text(json.dumps(report, indent=1, default=str))
    (S.OUT_DIR / f'projection_v2_{stem}.md').write_text(render(report))
    print(render(report))
    return 0


def unconditional(a, art, objs, logs, feats, xref, picks, held, min_train, cfgv) -> dict:
    """The D40 check: DNP strikes included as outcome 0, P(YES) = P(plays) x P(stat > line | plays).
    INVALID (D41): Kalshi settles a DNP at a fair price, not NO."""
    rep = pd.read_csv(DNP_REPLAY)
    rows = strike_rows(rep, xref, feats)
    dnp = rows[(rows.dnp == 1) & rows.nba_id.notna()]
    syn = synthetic_rows(dnp.assign(nba_id=dnp.nba_id.astype(int)), logs)
    aug = F.player_features(pd.concat([logs.assign(synthetic=0), syn], ignore_index=True)
                            .sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True))
    s_feat = aug[aug.synthetic == 1].copy()
    s_feat.index = s_feat.index + 10_000_000                      # keep apart from the real feature rows
    key = s_feat[['player_id', 'game_date']].reset_index().rename(columns={'index': 'syn_idx', 'player_id': 'nba_id'})
    key['date'] = key.game_date.dt.strftime('%Y-%m-%d')
    rows = rows.merge(key[['nba_id', 'date', 'syn_idx']], on=['nba_id', 'date'], how='left')
    rows['feat_idx'] = rows.feat_idx.fillna(rows.syn_idx)
    real_idx = sorted({int(i) for i in rows.feat_idx.dropna() if i < 10_000_000})
    syn_idx = sorted({int(i) for i in rows.feat_idx.dropna() if i >= 10_000_000})
    sims = P.project(feats.loc[real_idx], logs, art, objs, variant='main', n_sims=a.sims)
    sims.update(P.project(s_feat.loc[syn_idx], logs, art, objs, variant='main', n_sims=a.sims))
    rows['p_cond'] = p_yes(rows, sims)
    pg = rows.drop_duplicates(['date', 'player_id'])[['date', 'player_id', 'dnp']].copy()
    pg['status'] = status_at_pick(pg, pd.read_csv(INJ), picks)
    pg['p_play'] = p_play_walk_forward(pg, float(cfgv['p_play_prior_mean']), float(cfgv['p_play_prior_strength']))
    rows = rows.merge(pg[['date', 'player_id', 'status', 'p_play']], on=['date', 'player_id'], how='left')
    rows['p_uncond'] = rows.p_play * rows.p_cond
    rows['p_uncond_mkt'], last = anchor_walk_forward(rows, 'p_uncond', min_train)
    if last:
        last['c_interval'] = anchor_c_interval(rows, 'p_uncond', last['fit_through'])
    rows['p_mktrecal'] = market_recal_walk_forward(rows, min_train)
    # attribution: availability alone (market x P(plays)) vs the stat projection alone (assumes the player plays)
    rows['p_mktplay'] = rows.p_play * rows.mid
    rows['p_mktplay_mkt'], last_play = anchor_walk_forward(rows, 'p_mktplay', min_train)
    rows['p_cond_mkt'], last_cond = anchor_walk_forward(rows, 'p_cond', min_train)
    dn = rows[rows.date >= held]
    status_tab = (pg[pg.date >= held].groupby('status').agg(player_games=('dnp', 'size'), dnp=('dnp', 'sum'),
                                                             mean_p_play=('p_play', 'mean')).round(3).reset_index().to_dict('records'))
    return {'strikes': int(len(rows)), 'dnp_strikes': int(rows.dnp.sum()), 'unprojected': int(rows.p_cond.isna().sum()),
            'held_dnp_strikes': int(dn.dnp.sum()), 'status_table': status_tab, 'anchor': last,
            'anchor_availability_only': last_play, 'anchor_projection_assumes_play': last_cond,
            'all_strikes': score_population(rows, UNCOND_COLS, held, a.boot, region=False),
            'card_region': score_population(rows, UNCOND_COLS, held, a.boot, region=True),
            'vs_market_recal_all': score_population(rows, ['p_uncond_mkt'], held, a.boot, region=False, base='p_mktrecal'),
            'projection_beyond_availability_all': score_population(rows, ['p_uncond_mkt'], held, a.boot, region=False,
                                                                   base='p_mktplay_mkt'),
            'projection_beyond_availability_region': score_population(rows, ['p_uncond_mkt'], held, a.boot, region=True,
                                                                      base='p_mktplay_mkt')}


def render(rep: dict) -> str:
    L = [f"# Projection v2 vs Kalshi ({rep['generated']})", '',
         f"Coverage: {rep['coverage']['projected']:,} of {rep['coverage']['strikes']:,} tradeable strikes projected "
         f"({rep['coverage']['player_games']:,} player-games; {rep['coverage']['unmatched_strikes']:,} strikes with no "
         f"nba_edge.db match). Held out (anchored scoring) from {rep['held_out_from']}.", '',
         'Δ = source − market (negative = better than the Kalshi price). [pg] = player-game bootstrap 90%, '
         '[slate] = slate bootstrap 90%. Rule: beats market only if Δ log loss and Δ Brier [pg] intervals are below 0.']
    for name, title in (('card_region', 'Card region (same rows as the scoreboard)'), ('all_strikes', 'All strikes (YES rows)'),
                        ('all_strikes_all_slates_model_only', 'All strikes, every slate, model only')):
        sc = rep[name]
        L += ['', f"## {title}: {sc['rows']:,} rows, {sc['player_games']:,} player-games, {sc['slates']} slates", '',
              '| source | log loss | Brier | Δ log loss [pg] | Δ log loss [slate] | Δ Brier [pg] | beats market |',
              '|---|---|---|---|---|---|---|']
        for c, e in sc['sources'].items():
            if c == 'market':
                L.append(f"| market | {e['log_loss']:.4f} | {e['brier']:.4f} | | | | |")
                continue
            L.append(f"| {c} | {e['log_loss']:.4f} | {e['brier']:.4f} | {S._ci(e['d_log_loss'])} | "
                     f"{S._ci(e['d_log_loss_slate'])} | {S._ci(e['d_brier'])} | {'**yes**' if e['beats_market'] else 'no'} |")
        L += ['', '| stat | rows | ' + ' | '.join(f'{c} Δ LL [pg]' for c in ('p_main', 'p_main_mkt') if c in sc['sources']) + ' |',
              '|---|---|' + '---|' * len([c for c in ('p_main', 'p_main_mkt') if c in sc['sources']])]
        for st, d in sc['by_stat'].items():
            cells = [S._ci(d[c]['d_log_loss']) for c in ('p_main', 'p_main_mkt') if c in d]
            rows_n = next(iter(d.values()))['rows']
            L.append(f'| {st} | {rows_n:,} | ' + ' | '.join(cells) + ' |')
    L += ['', '## Market anchor (walk-forward): logit(p) = a + b·logit(mid) + c·(logit(p_proj) − logit(mid))', '',
          '| variant | a | b (mid) | c (projection) | c 90% [pg] | fit through | n |', '|---|---|---|---|---|---|---|']
    for v, e in rep['anchors'].items():
        if e:
            ci = e.get('c_interval', {})
            L.append(f"| {v} | {e['a']:+.3f} | {e['b_mid']:.3f} | {e['c_proj']:+.3f} | [{ci.get('lo', float('nan')):+.3f}, "
                     f"{ci.get('hi', float('nan')):+.3f}] | {e['fit_through']} | {e['n']:,} |")
    vr = rep.get('vs_market_recal')
    if vr:
        L += ['', '## Does the projection add anything beyond re-calibrating the price?', '',
              'p_mktrecal = the anchor WITHOUT the projection term (a + b·logit(mid), walk-forward). Δ below = '
              'p_main_mkt − p_mktrecal (negative = the projection term helps).', '',
              '| population | rows | Δ log loss [pg] | Δ log loss [slate] | Δ Brier [pg] |', '|---|---|---|---|---|']
        for k in ('all_strikes', 'card_region'):
            e = vr[k]['sources']['p_main_mkt']
            L.append(f"| {k} | {vr[k]['rows']:,} | {S._ci(e['d_log_loss'])} | {S._ci(e['d_log_loss_slate'])} | {S._ci(e['d_brier'])} |")
        e = vr['recal_vs_market_all']['sources']['p_mktrecal']
        L.append(f"| (re-calibration alone vs market, all strikes) | {vr['recal_vs_market_all']['rows']:,} | "
                 f"{S._ci(e['d_log_loss'])} | {S._ci(e['d_log_loss_slate'])} | {S._ci(e['d_brier'])} |")
    un = rep.get('unconditional')
    if un:
        L += ['', '## Unconditional check (DNP strikes scored as NO). INVALID (D41): Kalshi settles a DNP at a fair price', '',
              f"{un['strikes']:,} tradeable strikes incl. {un['dnp_strikes']:,} DNP ({un['held_dnp_strikes']:,} in the held-out "
              f"slates); {un['unprojected']:,} could not be projected. P(YES) = P(plays) × P(stat > line | plays); P(plays) "
              "is the walk-forward play rate of the injury status known at pick time.", '',
              '| status at pick | player-games | DNP | mean P(plays) |', '|---|---|---|---|']
        for t in un['status_table']:
            L.append(f"| {t['status']} | {t['player_games']} | {t['dnp']} | {t['mean_p_play']:.3f} |")
        for k in ('all_strikes', 'card_region'):
            sc = un[k]
            L += ['', f"**{k}**: {sc['rows']:,} rows, {sc['player_games']:,} player-games", '',
                  '| source | log loss | Δ log loss vs market [pg] | [slate] | Δ Brier [pg] | beats market |', '|---|---|---|---|---|---|']
            for c, e in sc['sources'].items():
                if c == 'market':
                    L.append(f"| market | {e['log_loss']:.4f} | | | | |")
                    continue
                L.append(f"| {c} | {e['log_loss']:.4f} | {S._ci(e['d_log_loss'])} | {S._ci(e['d_log_loss_slate'])} | "
                         f"{S._ci(e['d_brier'])} | {'**yes**' if e['beats_market'] else 'no'} |")
        L += ['', 'Attribution (Δ = p_uncond_mkt − base; negative = the stat projection adds beyond availability): ']
        for k in ('projection_beyond_availability_all', 'projection_beyond_availability_region'):
            e = un[k]['sources']['p_uncond_mkt']
            L.append(f"- {k}: {un[k]['rows']:,} rows, Δ log loss {S._ci(e['d_log_loss'])} [pg], "
                     f"{S._ci(e['d_log_loss_slate'])} [slate], Δ Brier {S._ci(e['d_brier'])}")
        e = un['vs_market_recal_all']['sources']['p_uncond_mkt']
        an = un.get('anchor') or {}
        ci = an.get('c_interval', {})
        L += ['', f"Anchored unconditional vs re-calibrated market (all strikes): Δ log loss {S._ci(e['d_log_loss'])} [pg], "
              f"{S._ci(e['d_log_loss_slate'])} [slate]. Anchor c = {an.get('c_proj', float('nan')):+.3f} "
              f"[{ci.get('lo', float('nan')):+.3f}, {ci.get('hi', float('nan')):+.3f}]."]
    cal = rep['card_region']['calibration']
    L += ['', '## Calibration, card region (predicted vs actual by bucket)', '',
          '| bin | ' + ' | '.join(f'{c} n / pred / hit' for c in cal if c in ('market', 'p_main', 'p_main_mkt')) + ' |',
          '|---|' + '---|' * len([c for c in cal if c in ('market', 'p_main', 'p_main_mkt')])]
    bins = sorted({r['bin'] for c in cal for r in cal[c]})
    for bn in bins:
        cells = []
        for c in ('market', 'p_main', 'p_main_mkt'):
            if c in cal:
                r = next((x for x in cal[c] if x['bin'] == bn), None)
                cells.append(f"{r['n']:,} / {r['pred']:.3f} / {r['hit']:.3f}" if r else '-')
        L.append(f'| {bn} | ' + ' | '.join(cells) + ' |')
    return '\n'.join(L) + '\n'


if __name__ == '__main__':
    sys.exit(main())
