"""src/evaluation/scoreboard.py: hand-checked metrics, seeded player-game bootstrap, walk-forward card_cal with
no lookahead, closing prices kept out of every source, empty-book quotes excluded (docs/EDGE_V2_PLAN.md Phase 1)."""
import math
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

from src.evaluation import scoreboard as S  # noqa: E402
from src.models import calibration as C  # noqa: E402
from test_card_calibration import synthetic_replay  # noqa: E402

BOOT = 200


@pytest.fixture(scope='module')
def replay():
    return synthetic_replay(n_per_day=150, seed=3)          # 13 slates, 11-11 .. 11-23


@pytest.fixture(scope='module')
def board(replay):
    return S.build(replay, n_boot=BOOT, artifact=Path('/nonexistent'))


# ── metrics by hand ─────────────────────────────────────────────────────────

def test_log_loss_and_brier_by_hand():
    p, y = [0.8, 0.3], [1, 0]
    assert S.log_loss_rows(p, y).mean() == pytest.approx((-math.log(0.8) - math.log(0.7)) / 2)   # 0.289909
    assert S.brier_rows(p, y).mean() == pytest.approx((0.04 + 0.09) / 2)                          # 0.065


def test_score_differences_vs_market_by_hand():
    g = pd.DataFrame({'date': ['2026-11-20'] * 4, 'cluster': ['a', 'a', 'b', 'c'], 'y': [1, 0, 1, 0],
                      'market': [0.6, 0.4, 0.5, 0.5], 'card_raw': [0.8, 0.2, 0.7, 0.4]})
    for s in ('hist_only', 'card_cal', 'proj', 'proj_mkt'):
        g[s] = np.nan
    sc = S.score(g, n_boot=BOOT)
    ll_m = (-math.log(0.6) - math.log(0.6) - math.log(0.5) - math.log(0.5)) / 4
    ll_c = (-math.log(0.8) - math.log(0.8) - math.log(0.7) - math.log(0.6)) / 4
    br_m = (0.16 + 0.16 + 0.25 + 0.25) / 4
    br_c = (0.04 + 0.04 + 0.09 + 0.16) / 4
    e = sc['sources']['card_raw']
    assert sc['sources']['market']['log_loss'] == pytest.approx(ll_m, abs=1e-5)
    assert e['d_log_loss']['mean'] == pytest.approx(ll_c - ll_m, abs=1e-5)
    assert e['d_brier']['mean'] == pytest.approx(br_c - br_m, abs=1e-5)
    assert sc['player_games'] == 3 and sc['sources']['proj'] == {'n': 0}


# ── bootstrap ───────────────────────────────────────────────────────────────

def test_bootstrap_is_seeded():
    rng = np.random.default_rng(0)
    v, cl = rng.normal(size=300), np.repeat(np.arange(60), 5)
    a, b = S.cluster_bootstrap(v, cl, 500, seed=7), S.cluster_bootstrap(v, cl, 500, seed=7)
    assert a == b
    assert S.cluster_bootstrap(v, cl, 500, seed=8) != a
    assert a['lo'] < a['mean'] < a['hi'] and a['clusters'] == 60


def test_bootstrap_resamples_player_games_not_rows():
    """Copying every row 10 times inside its own player-game adds no information: the interval must not shrink.
    Treating the copies as independent rows (one cluster each) would shrink it about sqrt(10)-fold."""
    rng = np.random.default_rng(1)
    v, cl = rng.normal(size=80), np.arange(80)
    one = S.cluster_bootstrap(v, cl, 1000, seed=3)
    dup = S.cluster_bootstrap(np.repeat(v, 10), np.repeat(cl, 10), 1000, seed=3)
    assert (dup['lo'], dup['hi']) == pytest.approx((one['lo'], one['hi']))
    rows = S.cluster_bootstrap(np.repeat(v, 10), np.arange(800), 1000, seed=3)
    assert (rows['hi'] - rows['lo']) < 0.5 * (one['hi'] - one['lo'])


def test_clusters_are_slate_and_player(replay):
    a = S.region_rows(replay)
    assert a['cluster'].nunique() == a.groupby(['date', 'player_id']).ngroups


# ── no lookahead ────────────────────────────────────────────────────────────

def test_walk_forward_never_fits_on_the_scored_slate_or_later(replay, monkeypatch):
    a = S.region_rows(replay)
    seen = []
    real = C.fit_kalshi

    def spy(train, *args, **kw):
        seen.append(train['date'].max())
        return real(train, *args, **kw)

    monkeypatch.setattr(C, 'fit_kalshi', spy)
    cal = S.walk_forward_cal(a)
    dates = sorted(a['date'].unique())
    assert len(seen) == len(dates) - S.MIN_TRAIN_SLATES
    for d, latest_train in zip(dates[S.MIN_TRAIN_SLATES:], seen):
        assert latest_train < d
    first = a['date'].isin(dates[:S.MIN_TRAIN_SLATES])
    assert cal[first].isna().all() and cal[~first].notna().all()


def test_closing_prices_cannot_reach_any_source(replay):
    """A poisoned close (every closing price 1c / 99c) changes CLV and nothing else."""
    close = replay[['game_id', 'player_id', 'stat', 'line']].drop_duplicates().assign(
        close_yes_ask=0.99, close_no_ask=0.01, closed_at='2026-11-30T00:00:00+00:00', close_src='intraday')
    clean = S.build(replay, n_boot=BOOT, artifact=Path('/nonexistent'))
    poisoned = S.build(replay, close=close, n_boot=BOOT, artifact=Path('/nonexistent'))
    for key in ('overall', 'split', 'calibration', 'sample'):
        assert poisoned[key] == clean[key]
    legs = poisoned['legs']['raw_rules']
    assert clean['legs']['raw_rules']['clv'] == {'n': 0}
    assert legs['clv']['n'] == legs['n'] and legs['hit_rate'] == clean['legs']['raw_rules']['hit_rate']


def test_empty_book_quotes_are_excluded_and_counted(replay):
    r = replay.copy()
    r.loc[:9, ['yes_ask', 'no_ask', 'mid']] = [0.0, 1.0, 0.0]       # nothing for sale
    b = S.build(r, n_boot=BOOT, artifact=Path('/nonexistent'))
    assert b['sample']['empty_book_excluded'] == 10
    assert b['sample']['strikes'] == len(replay) - 10


# ── the board ───────────────────────────────────────────────────────────────

def test_board_on_synthetic_market_truth(board):
    """In the synthetic replay the market mid IS the truth and history is noise: nothing may beat the market."""
    src = board['overall']['sources']
    assert board['window']['held_out_from'] == '2026-11-18'
    assert not src['hist_only']['beats_market'] and not src['card_raw']['beats_market']
    assert src['hist_only']['d_log_loss']['lo'] > 0                  # history alone is clearly worse
    assert set(board['split']) == {'stat', 'week', 'edge_bucket', 'quote_kind'}
    assert set(board['split']['stat']) == {'pts', 'reb', 'ast', 'fg3m', 'pra'}
    assert sum(r['n'] for r in board['calibration']['market']) == board['sample']['held_out_rows']
    assert board['legs']['raw_rules']['n'] > 0 and 'roi' in board['legs']['raw_rules']


def test_ledger_section_scores_only_legs_with_a_mid():
    led = pd.DataFrame({'date': ['2026-11-20'] * 6, 'player_id': [1, 1, 2, 3, 4, 5], 'platform': ['sleeper'] * 6,
                        'stat': ['pts'] * 6, 'p_cal': [0.6] * 6, 'p_raw': [0.7] * 6, 'y': [1, 0, 1, 1, 0, 1],
                        'mid': [0.55, 0.55, 0.6, None, None, None]})
    (e,) = S.ledger_section(led, n_boot=BOOT)
    assert e['graded'] == 6 and e['with_mid'] == 3
    assert e['score']['rows'] == 3 and e['score']['player_games'] == 2


def test_markdown_save_latest_and_headline(board, tmp_path):
    md, js = S.save(board, tmp_path, date(2026, 12, 1))
    text = md.read_text()
    assert 'Effective sample' in text and 'card_cal' in text and '90%' in text
    got = S.latest(tmp_path)
    assert got['headline']['source'] == 'card_cal' and got['headline']['d_log_loss'] is not None
    assert S.latest(tmp_path / 'none') is None


# ── Sleeper gaps (Phase 2) ──────────────────────────────────────────────────

def _gaps():
    rows = []
    def r(date, game, player, gap, outcome, be=0.52, nv=0.5, reject='', stat='reb', side='over', kind='opening'):
        fair = None if reject else round(be + gap, 4)
        rows.append({'date': date, 'game_id': game, 'player_id': player, 'stat': stat, 'line': 6.5, 'side': side,
                     'slp_kind': kind, 'slp_price': -110, 'breakeven': be, 'k_kind': 'opening', 'yes_ask': 0.6,
                     'no_ask': 0.42, 'spread': 0.02, 'fair': fair, 'reject': reject,
                     'gap': None if reject else gap, 'nv_slp': nv, 'outcome': outcome, 'actual': 7})
    r('2026-11-20', 1, 10, 0.05, 1)
    r('2026-11-20', 1, 10, 0.08, 0, stat='ast')          # same player: only the best gap counts
    r('2026-11-20', 1, 11, 0.04, 1)
    r('2026-11-20', 1, 12, 0.03, 1)                      # third leg in game 1: dropped
    r('2026-11-20', 2, 13, 0.019, 1)                     # under min gap
    r('2026-11-21', 3, 10, 0.03, 0, kind='intraday')
    r('2026-11-21', 3, 14, -0.05, 0)
    r('2026-11-21', 3, 15, 0, 0, reject='no Kalshi strike 7+ for this player')
    r('2026-11-21', 3, 16, 0, 0, reject='wide Kalshi spread 9c (> 6c)')
    return pd.DataFrame(rows)


def test_gap_card_rule_is_one_per_player_two_per_game_min_gap():
    g = _gaps()
    u = g[g['fair'].notna()]
    sel = S.gap_card_select(u, 0.02)
    assert sorted(zip(sel['date'], sel['player_id'], sel['stat'])) == [
        ('2026-11-20', 10, 'ast'), ('2026-11-20', 11, 'reb'), ('2026-11-21', 10, 'reb')]


def test_gap_section_reports_reasons_kinds_and_hit_minus_breakeven():
    gs = S.gap_section(_gaps(), 0.02, n_boot=BOOT)
    assert gs['sides'] == 9 and gs['usable'] == 7
    assert gs['not_usable'] == {'no Kalshi strike at the Sleeper line': 1, 'wide Kalshi spread': 1}
    c = gs['card_rule']
    assert c['n'] == 3 and c['hit_rate'] == pytest.approx(1 / 3, abs=1e-4) and c['mean_breakeven'] == pytest.approx(0.52)
    assert c['hit_minus_breakeven']['mean'] == pytest.approx(1 / 3 - 0.52, abs=1e-4)
    assert c['single_pick_roi']['mean'] == pytest.approx(np.mean([0 / 0.52 - 1, 1 / 0.52 - 1, 0 / 0.52 - 1]), abs=1e-4)
    assert set(gs['card_rule_by_kind']) == {'opening', 'intraday'}
    assert gs['kalshi_vs_sleeper']['rows'] == 7
    text = '\n'.join(S.render_gaps(gs))
    assert 'Sleeper gaps' in text and 'card rule' in text and 'opening' in text


def test_board_includes_gaps_only_when_given(replay):
    assert S.build(replay, n_boot=BOOT, artifact=Path('/nonexistent'))['sleeper_gaps'] is None
    b = S.build(replay, n_boot=BOOT, artifact=Path('/nonexistent'), gaps=_gaps(), min_gap=0.02)
    assert b['sleeper_gaps']['card_rule']['n'] == 3 and 'Sleeper gaps' in S.render_md(b)


def test_gap_legs_never_enter_the_sleeper_calibration_fit():
    class Conn:
        read_only = False

        def execute(self, *a):
            class R:
                def fetchall(self_inner):
                    return [('sleeper', 'REB', 0.66, 'win', 'p_raw=0.7000, mid=0.6000'),
                            ('sleeper', 'REB', 0.61, 'loss', 'sleeper gap, gap=0.0645, breakeven=0.5455, mid=0.6100')]
            return R()
    led = C.load_ledger(Conn())
    assert len(led) == 1 and led['p'].iloc[0] == pytest.approx(0.70)
