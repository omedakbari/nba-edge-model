"""Projection v2 (docs/EDGE_V2_PLAN.md Phase 3, DECISIONS.md D37-D40): no lookahead in features, the minutes model
can't see its own game, the Monte Carlo is monotone / seeded / shares minutes, the anchor and P(plays) are
walk-forward, the card gate refuses an interval that covers 0, and the slate bootstrap resamples whole slates."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.evaluation import projection_v2 as E  # noqa: E402
from src.evaluation import scoreboard as S  # noqa: E402
from src.models import distributions as Dist  # noqa: E402
from src.models import features_v2 as F  # noqa: E402
from src.models import minutes as M  # noqa: E402
from src.models import rates as R  # noqa: E402

CFG = {'team_prior_games': 10, 'prev_season_keep': 0.5, 'rotation_min': 15}


def toy_logs(seed=0, days=40) -> pd.DataFrame:
    """Two teams playing each other every other day over two seasons; 6 players each."""
    rng = np.random.default_rng(seed)
    rows = []
    start = {'2025-26': pd.Timestamp('2025-11-01'), '2026-27': pd.Timestamp('2026-11-01')}
    for season, s0 in start.items():
        for g in range(days):
            d = s0 + pd.Timedelta(days=2 * g)
            gid = f'{season}-{g}'
            for team, opp, home in (('AAA', 'BBB', 1), ('BBB', 'AAA', 0)):
                for k in range(6):
                    pid = (1 if team == 'AAA' else 2) * 100 + k
                    m = float(np.clip(rng.normal(36 - 4 * k, 4), 0, 48))
                    rows.append({'player_id': pid, 'game_id': gid, 'game_date': d, 'season': season,
                                 'season_type': 'Regular Season', 'team_abbr': team, 'opp_abbr': opp, 'is_home': home,
                                 'min': m, 'pts': int(rng.poisson(0.5 * m)), 'reb': int(rng.poisson(0.2 * m)),
                                 'ast': int(rng.poisson(0.1 * m)), 'fg3m': int(rng.poisson(0.05 * m)),
                                 'fga': int(rng.poisson(0.4 * m)), 'fta': int(rng.poisson(0.1 * m)),
                                 'oreb': int(rng.poisson(0.03 * m)), 'tov': int(rng.poisson(0.05 * m))})
    return pd.DataFrame(rows).sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True)


FEATS = F.MINUTES_FEATURES + ['pts_szn', 'min_szn_sum', 'pts_prev', 'min_prev', 'pts_career', 'min_career']


def _row(df, pid, date):
    return df[(df.player_id == pid) & (df.game_date == pd.Timestamp(date))][FEATS].iloc[0]


# ── no lookahead ────────────────────────────────────────────────────────────

def test_features_never_see_the_game_itself_or_anything_later():
    logs = toy_logs()
    D = '2026-11-21'
    base = _row(F.player_features(logs, c=CFG), 101, D)
    poisoned = logs.copy()
    later = poisoned.game_date >= pd.Timestamp(D)                     # the game on D and every later game
    for c in ('min', 'pts', 'reb', 'ast', 'fg3m', 'fga', 'fta', 'oreb', 'tov'):
        poisoned.loc[later, c] = poisoned.loc[later, c] * 7 + 99
    after = _row(F.player_features(poisoned, c=CFG), 101, D)
    pd.testing.assert_series_equal(base, after, check_names=False)


def test_season_sums_count_only_earlier_games():
    logs = toy_logs()
    df = F.player_features(logs, c=CFG)
    r = df[(df.player_id == 100) & (df.season == '2026-27')].iloc[5]
    earlier = logs[(logs.player_id == 100) & (logs.season == '2026-27') & (logs.game_date < r.game_date)]
    assert r.pts_szn == earlier.pts.sum() and r.min_szn_sum == pytest.approx(earlier['min'].sum())
    assert r.min_l3 == pytest.approx(earlier['min'].tail(3).mean())
    prev = logs[(logs.player_id == 100) & (logs.season == '2025-26')]
    assert r.pts_prev == prev.pts.sum() and r.pts_career == prev.pts.sum()   # career before 2026-27 = 2025-26 only


def test_a_stat_less_row_gets_finite_as_of_features():
    """Players who didn't play (D40) and tonight's players (3e) get a row without stats: its features are as-of."""
    logs = toy_logs()
    syn = logs[(logs.player_id == 101)].tail(1).assign(game_date=pd.Timestamp('2027-02-01'), game_id='x',
                                                        min=np.nan, pts=np.nan, synthetic=1)
    df = F.player_features(pd.concat([logs.assign(synthetic=0), syn], ignore_index=True), c=CFG)
    r = df[df.synthetic == 1].iloc[0]
    assert np.isfinite([r.pts_szn, r.min_szn_sum, r.min_l10]).all()
    assert r.pts_szn == logs[(logs.player_id == 101) & (logs.season == '2026-27')].pts.sum()


def test_teams_as_of_margin_uses_earlier_games_only():
    logs = toy_logs()
    t = F.team_games(logs, CFG)
    first = t[(t.team_abbr == 'AAA') & (t.season == '2026-27')].iloc[0]
    assert first.team_game_no == 0                                    # first game of the season: prior only
    prev = t[(t.team_abbr == 'AAA') & (t.season == '2025-26')]
    # no game yet this season: the prior alone = prev_season_keep x last season's average margin
    assert first.margin_asof == pytest.approx(CFG['prev_season_keep'] * _season_margin(logs, 'AAA', '2025-26'))
    assert len(prev) == 40


def _season_margin(logs, team, season):
    g = logs[logs.season == season].groupby(['game_id', 'team_abbr']).pts.sum().unstack()
    other = [c for c in g.columns if c != team][0]
    return float((g[team] - g[other]).mean())


# ── minutes model ───────────────────────────────────────────────────────────

def test_minutes_model_cannot_see_its_own_game():
    df = F.player_features(toy_logs(), c=CFG)
    e = df[M.eligible(df)]
    m = M.fit(e[e.season == '2025-26'])
    x = e[e.season == '2026-27'].head(20)
    p1 = M.predict(m, x)
    p2 = M.predict(m, x.assign(**{'min': 0.0, 'pts': 999}))           # the target game's own numbers
    assert np.allclose(p1, p2)
    assert 'min' not in F.MINUTES_FEATURES


def test_residual_draws_are_seeded_and_bucketed():
    res = M.residual_table(np.array([5.0, 25.0, 25.0, 33.0]), np.array([6.0, 20.0, 30.0, 33.0]))
    assert res['20-26'] == [-5.0, 5.0] and res['0-10'] == [1.0]
    a = M.draw_minutes(25.0, res, 1000, np.random.default_rng(1))
    b = M.draw_minutes(25.0, res, 1000, np.random.default_rng(1))
    assert (a == b).all() and set(np.unique(a)) <= {20.0, 30.0}


# ── rates and distributions ─────────────────────────────────────────────────

def test_shrinkage_moves_from_league_to_player_rate_as_minutes_grow():
    df = pd.DataFrame({'pts_career': [0, 0], 'min_career': [0, 0], 'pts_prev': [0, 0], 'min_prev': [0, 0],
                       'pts_szn': [0, 800], 'min_szn_sum': [0, 1000]})
    r = R.shrunk_rate(df, 'pts', (100, 100, 100), 0.45)
    assert r[0] == pytest.approx(0.45) and r[1] == pytest.approx((800 + 100 * 0.45) / 1100)


@pytest.mark.parametrize('kind,par', [('nb', 8.0), ('dnorm', 2.6)])
def test_count_pmf_sums_to_one(kind, par):
    y = np.arange(0, 120)
    lp = Dist.nb_logpmf(y, 22.0, par) if kind == 'nb' else Dist.dnorm_logpmf(y, 22.0, par)
    assert np.exp(lp).sum() == pytest.approx(1.0, abs=1e-6)


def test_simulation_is_seeded_monotone_and_combos_share_minutes():
    fam = {'pts': ('dnorm', 2.6), 'reb': ('nb', 48.0), 'ast': ('nb', 29.0), 'fg3m': ('nb', 26.0)}
    rates = {'pts': 0.5, 'reb': 0.2, 'ast': 0.12, 'fg3m': 0.06}
    m = np.random.default_rng(3).uniform(10, 38, 4000)
    a = Dist.simulate(m, rates, fam, np.random.default_rng(7))
    b = Dist.simulate(m, rates, fam, np.random.default_rng(7))
    assert all((a[s] == b[s]).all() for s in a)
    assert (a['pra'] == a['pts'] + a['reb'] + a['ast']).all()
    ps = [Dist.p_over(a['pts'], k + 0.5) for k in range(0, 40)]
    assert all(x >= y for x, y in zip(ps, ps[1:])) and 0 < ps[-1] < ps[0] < 1
    # minutes shared: pts and reb correlate through minutes even though they're drawn independently given minutes
    assert np.corrcoef(a['pts'], a['reb'])[0, 1] > 0.3


# ── walk-forward anchor and P(plays) ────────────────────────────────────────

def _strikes(n_days=10, per_day=200, seed=1):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_days):
        date = f'2026-11-{11 + d:02d}'
        mid = rng.uniform(0.1, 0.9, per_day)
        truth = np.clip(mid + rng.normal(0, 0.05, per_day), 0.01, 0.99)
        won = rng.random(per_day) < truth
        for i in range(per_day):
            rows.append({'date': date, 'player_id': i, 'game_id': 1, 'stat': 'pts', 'line': 10.5, 'mid': mid[i],
                         'p_x': truth[i], 'actual': 11.0 if won[i] else 10.0})
    return pd.DataFrame(rows)


def test_anchor_fits_only_on_earlier_slates(monkeypatch):
    rows = _strikes()
    seen = []
    real = E._fit_anchor

    def spy(x):
        seen.append(x.date.max())
        return real(x)

    monkeypatch.setattr(E, '_fit_anchor', spy)
    out, last = E.anchor_walk_forward(rows, 'p_x', min_train=7)
    dates = sorted(rows.date.unique())
    assert len(seen) == 3 and all(s < d for s, d in zip(seen, dates[7:]))
    assert out[rows.date.isin(dates[:7])].isna().all() and out[rows.date.isin(dates[7:])].notna().all()
    assert last['c_proj'] > 0.5                                          # p_x carries real information here


def test_p_play_uses_only_earlier_slates():
    pg = pd.DataFrame({'date': ['2026-11-11'] * 4 + ['2026-11-12'] * 2, 'status': ['questionable'] * 6,
                       'dnp': [1, 1, 0, 0, 1, 0]})
    p = E.p_play_walk_forward(pg, 0.95, 20)
    assert p.iloc[0] == pytest.approx(0.95)                              # nothing earlier: the prior
    assert p.iloc[4] == pytest.approx((2 + 0.95 * 20) / (4 + 20))         # 11-11 only, not its own slate


def test_status_at_pick_ignores_rows_fetched_after_pick():
    keys = pd.DataFrame({'player_id': [7, 8], 'date': ['2026-11-20', '2026-11-20']})
    inj = pd.DataFrame({'source': ['nba_pdf', 'nba_pdf', 'espn'], 'player_id': [7, 8, 8],
                        'game_date': ['2026-11-20', '2026-11-20', None], 'status': ['Out', 'Out', 'Questionable'],
                        'fetched_at': ['2026-11-20T20:00:00Z', '2026-11-21T01:00:00Z', '2026-11-20T18:00:00Z']})
    st = E.status_at_pick(keys, inj, {'2026-11-20': '2026-11-20T23:00:00Z'})
    assert list(st) == ['out', 'questionable']                            # 8's Out came after pick


def test_status_classes():
    assert [E.status_class(s) for s in ('Out', 'Doubtful', 'Questionable', 'Day-To-Day', 'Probable', None)] == \
        ['out', 'doubtful', 'questionable', 'questionable', 'ok', 'ok']


# ── gate and bootstrap ──────────────────────────────────────────────────────

def test_gate_refuses_unless_both_intervals_exclude_zero():
    beats = {'sources': {'proj_mkt': {'beats_market': True}}}
    loses = {'sources': {'proj_mkt': {'beats_market': False}}}
    assert E.card_switch_allowed(loses, {'hi': -0.01})[0] is False
    assert E.card_switch_allowed(beats, {'hi': 0.001})[0] is False       # vs card_cal: interval covers 0
    assert E.card_switch_allowed(beats, None)[0] is False
    assert E.card_switch_allowed(beats, {'hi': -0.0001}) == (True, 'passes')


def test_slate_bootstrap_resamples_whole_slates():
    rng = np.random.default_rng(2)
    v = rng.normal(size=60)
    slates = np.repeat(np.arange(6), 10)
    a = S.cluster_bootstrap(v, slates, 1000, seed=4)
    dup = S.cluster_bootstrap(np.repeat(v, 3), np.repeat(slates, 3), 1000, seed=4)
    assert (a['lo'], a['hi']) == pytest.approx((dup['lo'], dup['hi'])) and a['clusters'] == 6


def test_scoreboard_turns_p_yes_into_the_side():
    a = pd.DataFrame({'date': ['d', 'd'], 'game_id': [1, 1], 'player_id': [5, 5], 'stat': ['pts', 'pts'],
                      'line': [9.5, 9.5], 'side_c': ['YES', 'NO']})
    proj = pd.DataFrame({'date': ['d'], 'game_id': [1], 'player_id': [5], 'stat': ['pts'], 'line': [9.5],
                         'p_proj': [0.7], 'p_proj_mkt': [0.6]})
    out = S.attach_proj(a, proj)
    assert list(out.proj) == pytest.approx([0.7, 0.3]) and list(out.proj_mkt) == pytest.approx([0.6, 0.4])


# ── D43: the daily run writes forward evidence, stamped, and never overwrites pick-time evidence later ─────────

def test_pick_time_is_first_tip_minus_60():
    from src.models import projection_v2 as P
    card = {'kalshi_ladders': [{'tip': '2026-12-02T01:00:00+00:00'}, {'tip': '2026-12-02T00:00:00+00:00'}, {}]}
    assert P.pick_time(card) == '2026-12-01T23:00:00+00:00'
    assert P.pick_time({'kalshi_ladders': []}) is None


def test_projection_made_before_pick_is_kept_after_pick(tmp_path):
    import json
    from src.models import projection_v2 as P
    f = tmp_path / '2026-12-01.json'
    assert not P.keep_existing(f, '2026-12-01T23:30:00+00:00')                      # nothing there yet
    f.write_text(json.dumps({'created_before_pick': True, 'pick_time': '2026-12-01T23:00:00+00:00'}))
    assert not P.keep_existing(f, '2026-12-01T22:00:00+00:00')                      # still before pick: refresh it
    assert P.keep_existing(f, '2026-12-01T23:30:00+00:00')                          # after pick: keep the evidence
    f.write_text(json.dumps({'created_before_pick': False, 'pick_time': '2026-12-01T23:00:00+00:00'}))
    assert not P.keep_existing(f, '2026-12-01T23:30:00+00:00')                      # a late file has nothing to protect


def test_daily_run_projection_step_is_non_fatal(monkeypatch, capsys):
    sys.path.insert(0, str(ROOT / 'scripts'))
    import subprocess
    import run_daily
    calls = []
    monkeypatch.setattr(run_daily.subprocess, 'run',
                        lambda cmd, **k: (calls.append(cmd), subprocess.CompletedProcess(cmd, 1))[1])
    assert run_daily.projections('2026-12-02') == 1
    assert calls[0][-3:] == ['src.models.projection_v2', '--slate', '2026-12-02']
    assert 'card unaffected' in capsys.readouterr().out


def test_today_page_shows_the_projection_stage():
    sys.path[:0] = [str(ROOT / 'dashboard')]
    import today as T
    log = '── card (research-only) ──\nCard: x\n── projection v2 (display-only) ──\n'
    assert T.STAGES[T.stage_of(log)][1] == 'Projecting (display-only)'
