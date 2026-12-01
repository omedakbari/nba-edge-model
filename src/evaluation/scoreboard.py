"""Scoreboard: does any probability source beat the Kalshi price? (docs/EDGE_V2_PLAN.md Phase 1, DECISIONS.md D25-D28)

Run:    ./venv/bin/python -m src.evaluation.scoreboard [--fetch] [--since 2026-11-11] [--until D] [--boot 2000]
        --fetch first reads Supabase (read-only): pre-tip closing prices (CLV) and the graded card ledger, cached
        under data/calibration/ (gitignored). Without it the cached files are used if present.
Input:  data/calibration/kalshi_replay.csv (no-lookahead replay, rebuilt by `python -m src.models.calibration --refit`).
Output: data/scoreboard/<run date>.md and .json (gitignored; the dashboard reads the newest .json).

The one rule: a source earns a place on the card only if, on HELD-OUT rows, it beats the market price on log loss
(and Brier) with a 90% bootstrap interval that excludes zero. The bootstrap resamples whole player-games
(slate date, player), never rows: one player-game gives many correlated strikes.

Rows ("card region"): every (strike, side) where the card's raw p is above the side's ask, i.e. every side the
card could ever pick (src/models/calibration.py sides()/card_region()). Sources, all knowable at pick time:
  market      Kalshi mid for the side
  card_raw    the card's raw p: hist_weight x L10 rate + the rest x mid (config/model.yaml card.hist_weight; card.py p_kalshi)
  hist_only   the smoothed L10 hit rate alone, (h10 + 0.5) / (n10 + 1): what history says without the price
  card_cal    the calibrated p, WALK-FORWARD: each slate is scored by a logit2 map fit only on earlier slates
              (MIN_TRAIN_SLATES of them at least). The shipped map was fit on every slate, so scoring it on
              those slates is in-sample; it is shown separately, labelled IN-SAMPLE, never used for a verdict.
  proj, proj_mkt   Phase 3 slots, empty until they exist.
Closing prices are joined only for CLV on the selected legs. They never reach a source's p (a test poisons them).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from src.models import calibration as C  # noqa: E402

REPLAY = C.REPLAY
CLOSE = ROOT / 'data/calibration/kalshi_close.csv'
LEDGER = ROOT / 'data/calibration/card_ledger.csv'
OUT_DIR = ROOT / 'data/scoreboard'
SINCE = '2026-11-11'                 # first slate with Kalshi player-prop quotes (D12)
MIN_TRAIN_SLATES = 7                 # walk-forward card_cal: at least a week of slates before a slate is scored
N_BOOT = 2000
SEED = 20261201
CI = (5.0, 95.0)                     # 90% interval
EPS = C.EPS                          # same clip as the calibration report (1e-4)
SOURCES = ('market', 'card_raw', 'hist_only', 'card_cal', 'proj', 'proj_mkt')
EDGE_BUCKETS = [0.0, 0.02, 0.05, 0.10, 1.01]     # raw p - ask, in probability points
P_BINS = np.linspace(0, 1, 11)


# ── metrics ─────────────────────────────────────────────────────────────────

def log_loss_rows(p, y) -> np.ndarray:
    p = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    y = np.asarray(y, float)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def brier_rows(p, y) -> np.ndarray:
    return (np.asarray(p, float) - np.asarray(y, float)) ** 2


def cluster_bootstrap(values, clusters, n_boot: int = N_BOOT, seed: int = SEED) -> dict:
    """Mean of `values` with a 90% interval from resampling whole clusters (player-games) with replacement.
    Each draw is sum(cluster sums) / sum(cluster sizes), so a big cluster counts by its rows, as in the mean."""
    v = np.asarray(values, float)
    codes, _ = pd.factorize(np.asarray(clusters))
    k = int(codes.max()) + 1 if len(codes) else 0
    if k == 0:
        return {'mean': None, 'lo': None, 'hi': None, 'clusters': 0}
    sums, sizes = np.bincount(codes, v, minlength=k), np.bincount(codes, minlength=k).astype(float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, k, size=(n_boot, k))
    draws = sums[idx].sum(axis=1) / sizes[idx].sum(axis=1)
    lo, hi = np.percentile(draws, CI)
    return {'mean': float(v.mean()), 'lo': float(lo), 'hi': float(hi), 'clusters': k}


# ── rows and sources ────────────────────────────────────────────────────────

def tradeable(replay: pd.DataFrame) -> pd.Series:
    """A real two-sided quote: both asks strictly between 0 and 1. yes_ask 0 / no_ask 1 is an empty order book
    (nothing for sale), not a price: its 'mid' of 0 is meaningless and would dominate log loss (D26)."""
    return replay['yes_ask'].between(0, 1, inclusive='neither') & replay['no_ask'].between(0, 1, inclusive='neither')


def region_rows(replay: pd.DataFrame) -> pd.DataFrame:
    """Card-region sides with every source's p as a column. Uses only pick-time columns of the replay."""
    a = C.card_region(C.sides(replay)).copy()
    yes = a['side_c'] == 'YES'
    h = (a['l10_hits'] + 0.5) / (a['l10_n'] + 1)
    a['market'] = a['mid_s']
    a['card_raw'] = a['p']
    a['hist_only'] = np.where(yes, h, 1 - h)
    a['card_cal'] = np.nan
    a['proj'] = np.nan
    a['proj_mkt'] = np.nan
    a['cluster'] = a['date'].astype(str) + ':' + a['player_id'].astype(str)
    a['week'] = pd.to_datetime(a['date']).dt.strftime('%G-W%V')
    a['edge_bucket'] = pd.cut(a['edge_raw'], EDGE_BUCKETS, right=False,
                              labels=['0-2c', '2-5c', '5-10c', '10c+']).astype(str)
    return a.reset_index(drop=True)


def walk_forward_cal(a: pd.DataFrame, min_train: int = MIN_TRAIN_SLATES) -> pd.Series:
    """card_cal for each slate from a map fit on strictly earlier slates only. NaN until min_train slates exist."""
    out = pd.Series(np.nan, index=a.index)
    dates = sorted(a['date'].unique())
    for i, d in enumerate(dates):
        if i < min_train:
            continue
        train = a[a['date'] < d]
        maps = C.fit_kalshi(train)
        rows = a[a['date'] == d]
        out.loc[rows.index] = C._cal(maps, rows)
    return out


def shipped_cal(a: pd.DataFrame, artifact: Path = C.ARTIFACT) -> pd.Series | None:
    try:
        art = json.loads(Path(artifact).read_text())
    except (OSError, ValueError):
        return None
    return pd.Series(C._cal(art['kalshi']['maps'], a), index=a.index)


# ── scoring ─────────────────────────────────────────────────────────────────

def score(g: pd.DataFrame, sources=SOURCES, n_boot: int = N_BOOT, seed: int = SEED) -> dict:
    """Log loss / Brier per source and each source's difference vs market (negative = better than market),
    on rows where market and the source both exist."""
    out = {'rows': int(len(g)), 'player_games': int(g['cluster'].nunique()), 'slates': int(g['date'].nunique()),
           'hit_rate': round(float(g['y'].mean()), 4) if len(g) else None, 'sources': {}}
    for s in sources:
        k = g[s].notna() & g['market'].notna()
        if not k.any():
            out['sources'][s] = {'n': 0}
            continue
        x = g[k]
        ll, br = log_loss_rows(x[s], x['y']), brier_rows(x[s], x['y'])
        e = {'n': int(k.sum()), 'mean_p': round(float(x[s].mean()), 4),
             'log_loss': round(float(ll.mean()), 5), 'brier': round(float(br.mean()), 5)}
        if s != 'market':
            dll = ll - log_loss_rows(x['market'], x['y'])
            dbr = br - brier_rows(x['market'], x['y'])
            e['d_log_loss'] = _r(cluster_bootstrap(dll, x['cluster'], n_boot, seed))
            e['d_brier'] = _r(cluster_bootstrap(dbr, x['cluster'], n_boot, seed))
            e['beats_market'] = bool(e['d_log_loss']['hi'] < 0 and e['d_brier']['hi'] < 0)
        out['sources'][s] = e
    return out


def _r(b: dict) -> dict:
    return {k: (round(v, 5) if isinstance(v, float) else v) for k, v in b.items()}


def calibration_table(g: pd.DataFrame, source: str) -> list[dict]:
    """10 bins of predicted p: n, mean predicted, actual hit rate."""
    x = g[g[source].notna()]
    bins = pd.cut(x[source], P_BINS, include_lowest=True)
    rows = []
    for b, grp in x.groupby(bins, observed=True):
        rows.append({'bin': f'{max(b.left, 0):.1f}-{b.right:.1f}', 'n': int(len(grp)),
                     'pred': round(float(grp[source].mean()), 4), 'hit': round(float(grp['y'].mean()), 4)})
    return rows


def attach_close(a: pd.DataFrame, close: pd.DataFrame | None) -> pd.DataFrame:
    """Side's closing ask and mid, joined on (game, player, stat, line). CLV only."""
    a = a.copy()
    a['close_ask_s'] = np.nan
    a['close_mid_s'] = np.nan
    if close is None or close.empty:
        return a
    c = close.drop_duplicates(['game_id', 'player_id', 'stat', 'line'])
    m = a[['game_id', 'player_id', 'stat', 'line']].merge(c, how='left', on=['game_id', 'player_id', 'stat', 'line'])
    ya, na = m['close_yes_ask'].values, m['close_no_ask'].values
    mid_yes = np.where(np.isnan(na), ya, np.where(np.isnan(ya), 1 - na, (ya + 1 - na) / 2))
    yes = (a['side_c'] == 'YES').values
    a['close_ask_s'] = np.where(yes, ya, na)
    a['close_mid_s'] = np.where(yes, mid_yes, 1 - mid_yes)
    return a


def legs_summary(legs: pd.DataFrame) -> dict:
    """Selected legs: count, hit rate, average price, P&L per contract and ROI after the Kalshi fee, CLV."""
    if legs.empty:
        return {'n': 0}
    y, price = legs['y'].values.astype(float), legs['price_s'].values.astype(float)
    fee = 0.07 * price * (1 - price)              # same fee as the calibration report
    out = {'n': int(len(legs)), 'player_games': int(legs['cluster'].nunique()),
           'hit_rate': round(float(y.mean()), 4), 'avg_price': round(float(price.mean()), 4),
           'pnl_per_contract': round(float(np.mean(y - price - fee)), 4),
           'roi': round(float(np.sum(y - price - fee) / np.sum(price + fee)), 4)}
    k = legs['close_ask_s'].notna()
    if k.any():
        ask = (legs.loc[k, 'close_ask_s'] - legs.loc[k, 'price_s']) * 100
        mid = (legs.loc[k, 'close_mid_s'] - legs.loc[k, 'mid_s']) * 100
        out['clv'] = {'n': int(k.sum()), 'ask_cents': round(float(ask.mean()), 2),
                      'mid_cents': round(float(mid.mean()), 2), 'share_positive': round(float((ask > 0).mean()), 3),
                      'ask_ci_cents': _r(cluster_bootstrap(ask.values, legs.loc[k, 'cluster']))}
    else:
        out['clv'] = {'n': 0}
    return out


# ── the ledger (Sleeper + live Kalshi legs) ──────────────────────────────────

def load_ledger_rows(conn=None) -> pd.DataFrame:
    """Graded card legs with slate date and player (for clustering), raw p and the stored side mid. Read-only."""
    if conn is None:
        sys.path.insert(0, str(ROOT / 'worker'))
        from prop_worker.db import connect
        with connect() as c:
            return load_ledger_rows(c)
    conn.read_only = True
    rows = conn.execute(
        """select slate_date, player_id, platform, stat, p_at_placement, result, note from bets
           where sport = 'nba' and source = 'card' and result in ('win', 'loss') and p_at_placement is not null""").fetchall()
    recs = []
    for d, pid, platform, stat, p, result, note in rows:
        p_raw = C._p_raw_from_note(note)
        recs.append({'date': d.isoformat(), 'player_id': pid, 'platform': platform,
                     'stat': C.LEDGER_STAT.get(stat, stat).lower(), 'p_cal': float(p),
                     'p_raw': float(p_raw if p_raw is not None else p), 'y': int(result == 'win'),
                     'mid': C._note_float(note, 'mid=')})
    return pd.DataFrame(recs, columns=['date', 'player_id', 'platform', 'stat', 'p_cal', 'p_raw', 'y', 'mid'])


def ledger_section(ledger: pd.DataFrame | None, n_boot: int = N_BOOT, seed: int = SEED) -> list[dict]:
    """Per platform: legs graded, how many carry a market mid, and (on those) card p vs market.
    These are live legs the card chose; the Sleeper map was fit on them (in-sample)."""
    if ledger is None or ledger.empty:
        return []
    out = []
    for platform, g in ledger.groupby('platform'):
        k = g[g['mid'].notna()].copy()
        e = {'platform': platform, 'graded': int(len(g)), 'hit_rate': round(float(g['y'].mean()), 4),
             'mean_p_raw': round(float(g['p_raw'].mean()), 4), 'with_mid': int(len(k))}
        if len(k):
            k['cluster'] = k['date'].astype(str) + ':' + k['player_id'].astype(str)
            k['market'], k['card_raw'], k['card_cal'] = k['mid'], k['p_raw'], k['p_cal']
            k['hist_only'] = k['proj'] = k['proj_mkt'] = np.nan
            e['score'] = score(k, ('market', 'card_raw', 'card_cal'), n_boot, seed)
        out.append(e)
    return out


# ── the whole board ─────────────────────────────────────────────────────────

def build(replay: pd.DataFrame, close: pd.DataFrame | None = None, ledger: pd.DataFrame | None = None,
          since: str = SINCE, until: str | None = None, n_boot: int = N_BOOT, seed: int = SEED,
          artifact: Path = C.ARTIFACT) -> dict:
    r = replay[replay['date'] >= since]
    if until:
        r = r[r['date'] <= until]
    ok = tradeable(r)
    empty_book = int((~ok).sum())
    r = r[ok]
    a = region_rows(r)
    a['card_cal'] = walk_forward_cal(a)
    shipped = shipped_cal(a, artifact)
    held = a[a['card_cal'].notna()]                                  # the rows every verdict uses
    split = {}
    for col in ('stat', 'week', 'edge_bucket', 'quote_kind'):
        split[col] = {str(k): score(g, n_boot=n_boot, seed=seed) for k, g in held.groupby(col)}
    a = attach_close(a, close)
    held = a[a['card_cal'].notna()]
    raw_legs = held[held['selected_s']]
    cal_legs = held[C.card_rules(held['card_cal'], held['price_s'])]
    in_sample = None
    if shipped is not None:
        x = a.assign(card_cal=shipped)
        in_sample = score(x, ('market', 'card_cal'), n_boot, seed)
    yes_all = C.sides(r)
    yes_all = yes_all[yes_all['side_c'] == 'YES']
    return {
        'generated': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'window': {'since': since, 'until': str(max(a['date'])) if len(a) else None,
                   'held_out_from': str(min(held['date'])) if len(held) else None,
                   'min_train_slates': MIN_TRAIN_SLATES},
        'sample': {'slates': int(r['date'].nunique()), 'strikes': int(len(r)), 'empty_book_excluded': empty_book,
                   'player_games': int(r.groupby(['date', 'player_id']).ngroups),
                   'region_rows': int(len(a)), 'held_out_rows': int(len(held)),
                   'held_out_player_games': int(held['cluster'].nunique()),
                   'held_out_slates': int(held['date'].nunique()),
                   'all_strikes_yes_rows': int(len(yes_all))},
        'bootstrap': {'n': n_boot, 'seed': seed, 'interval': '90%', 'cluster': 'player-game (slate date, player)'},
        'overall': score(held, n_boot=n_boot, seed=seed),
        'split': split,
        'calibration': {s: calibration_table(held, s) for s in ('market', 'card_raw', 'hist_only', 'card_cal')},
        'legs': {'raw_rules': legs_summary(raw_legs), 'calibrated_rules': legs_summary(cal_legs)},
        'shipped_map_in_sample': in_sample,
        'ledger': ledger_section(ledger, n_boot, seed),
    }


def headline(board: dict, source: str = 'card_cal') -> dict:
    """The one number for the health tile: source's log-loss difference vs market with its interval."""
    e = board['overall']['sources'].get(source) or {}
    d = e.get('d_log_loss') or {}
    return {'source': source, 'd_log_loss': d.get('mean'), 'lo': d.get('lo'), 'hi': d.get('hi'),
            'beats_market': e.get('beats_market'), 'rows': e.get('n'),
            'player_games': board['overall']['player_games'], 'slates': board['overall']['slates'],
            'generated': board['generated'], 'window': board['window']}


# ── markdown ────────────────────────────────────────────────────────────────

def _ci(d: dict | None, scale: float = 1.0, fmt: str = '{:+.4f}') -> str:
    if not d or d.get('mean') is None:
        return '-'
    return f"{fmt.format(d['mean'] * scale)} [{fmt.format(d['lo'] * scale)}, {fmt.format(d['hi'] * scale)}]"


def _score_table(sc: dict, label: str) -> list[str]:
    lines = [f'| {label} | n | mean p | log loss | Brier | Δ log loss vs market [90%] | Δ Brier vs market [90%] | beats market |',
             '|---|---|---|---|---|---|---|---|']
    for s, e in sc['sources'].items():
        if not e.get('n'):
            lines.append(f'| {s} | 0 | - | - | - | - | - | (no data yet) |')
            continue
        beats = '-' if s == 'market' else ('**yes**' if e['beats_market'] else 'no')
        lines.append(f"| {s} | {e['n']:,} | {e['mean_p']:.3f} | {e['log_loss']:.4f} | {e['brier']:.4f} | "
                     f"{_ci(e.get('d_log_loss'))} | {_ci(e.get('d_brier'))} | {beats} |")
    return lines


def render_md(b: dict) -> str:
    s, w = b['sample'], b['window']
    L = [f"# Scoreboard {w['since']} → {w['until']}", '',
         f"Generated {b['generated']}. **Effective sample: {s['held_out_player_games']:,} player-games over "
         f"{s['held_out_slates']} slates** held out ({s['held_out_rows']:,} card-region sides; scored from "
         f"{w['held_out_from']}, after {w['min_train_slates']} training slates). Whole replay: {s['slates']} slates, "
         f"{s['strikes']:,} strikes, {s['player_games']:,} player-games; {s['empty_book_excluded']:,} empty-book quotes "
         "(yes ask 0 / no ask 1: nothing for sale) excluded.", '',
         'Rule: a source earns a place only if Δ log loss AND Δ Brier vs market are below zero with the whole 90% '
         f"interval below zero ({b['bootstrap']['n']} resamples of player-games, seed {b['bootstrap']['seed']}). "
         'Negative Δ = better than the market price.', '', '## Overall (held out, card region)', '']
    L += _score_table(b['overall'], 'source')
    for col, title in (('stat', 'By stat'), ('week', 'By week'), ('edge_bucket', 'By edge bucket (raw p − ask)'),
                       ('quote_kind', 'By quote kind')):
        L += ['', f'## {title}', '', '| ' + col + ' | rows | player-games | card_cal Δ log loss [90%] | '
              'card_raw Δ log loss [90%] | hist_only Δ log loss [90%] |', '|---|---|---|---|---|---|']
        for k, sc in b['split'][col].items():
            src = sc['sources']
            L.append(f"| {k} | {sc['rows']:,} | {sc['player_games']:,} | {_ci(src['card_cal'].get('d_log_loss'))} | "
                     f"{_ci(src['card_raw'].get('d_log_loss'))} | {_ci(src['hist_only'].get('d_log_loss'))} |")
    L += ['', '## Calibration (held out): predicted p vs actual hit rate', '',
          '| bin | ' + ' | '.join(f'{s} n / pred / hit' for s in b['calibration']) + ' |',
          '|---|' + '---|' * len(b['calibration'])]
    bins = sorted({r['bin'] for rows in b['calibration'].values() for r in rows})
    for bn in bins:
        cells = []
        for rows in b['calibration'].values():
            r = next((x for x in rows if x['bin'] == bn), None)
            cells.append(f"{r['n']:,} / {r['pred']:.3f} / {r['hit']:.3f}" if r else '-')
        L.append(f'| {bn} | ' + ' | '.join(cells) + ' |')
    L += ['', '## Legs the card would select (held out)', '',
          '| rules | legs | player-games | hit | avg price | P&L / contract after fee | ROI | CLV n | CLV ask (¢) [90%] | CLV mid (¢) | CLV > 0 |',
          '|---|---|---|---|---|---|---|---|---|---|---|']
    for k, e in b['legs'].items():
        if not e.get('n'):
            L.append(f'| {k} | 0 | | | | | | | | | |')
            continue
        c = e['clv']
        clv = (f"| {c['n']} | {_ci(c['ask_ci_cents'], 1, '{:+.2f}')} | {c['mid_cents']:+.2f} | {c['share_positive']:.0%} |"
               if c.get('n') else '| 0 | - | - | - |')
        L.append(f"| {k} | {e['n']} | {e['player_games']} | {e['hit_rate']:.3f} | {e['avg_price']:.3f} | "
                 f"{e['pnl_per_contract']:+.4f} | {e['roi']:+.1%} {clv}")
    L += ['', 'CLV = closing price − pick-time price on the side we picked (ask vs ask, and mid vs mid), in cents. '
          'Positive = the price moved toward our side after the pick. Closing = last price at or before tip-off.']
    if b['shipped_map_in_sample']:
        L += ['', '## Shipped calibration map, IN-SAMPLE (fit on these same slates: not evidence)', '']
        L += _score_table(b['shipped_map_in_sample'], 'source')
    L += ['', '## Live ledger (graded card legs)', '']
    if not b['ledger']:
        L.append('No ledger cache: run with `--fetch`.')
    for e in b['ledger']:
        L.append(f"- **{e['platform']}**: {e['graded']} graded, hit {e['hit_rate']:.3f}, mean raw p "
                 f"{e['mean_p_raw']:.3f}; {e['with_mid']} carry a market mid.")
        if e.get('score'):
            L += [''] + _score_table(e['score'], f"{e['platform']} source") + ['']
    return '\n'.join(L) + '\n'


# ── CLI ─────────────────────────────────────────────────────────────────────

def fetch(since: str) -> int:
    """Read-only Supabase: closing prices (via the replay module) and the graded ledger, cached locally."""
    cmd = [sys.executable, '-m', 'prop_worker.replay', '--since', since, '--close-out', str(CLOSE)]
    rc = subprocess.run(cmd, cwd=ROOT / 'worker').returncode
    if rc:
        print(f'closing-price fetch failed (exit {rc})')
        return rc
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    load_ledger_rows().to_csv(LEDGER, index=False)
    print(f'ledger -> {LEDGER}')
    return 0


def _read(path: Path) -> pd.DataFrame | None:
    return pd.read_csv(path) if Path(path).exists() else None


def save(board: dict, out_dir: Path = OUT_DIR, day: date | None = None) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = (day or date.today()).isoformat()
    md, js = out_dir / f'{stem}.md', out_dir / f'{stem}.json'
    md.write_text(render_md(board))
    js.write_text(json.dumps({**board, 'headline': headline(board)}, indent=1, default=str))
    return md, js


def latest(out_dir: Path = OUT_DIR) -> dict | None:
    """Newest scoreboard JSON (for the dashboard), or None."""
    files = sorted(Path(out_dir).glob('*.json'))
    try:
        return json.loads(files[-1].read_text()) if files else None
    except (OSError, ValueError):
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--fetch', action='store_true', help='read closing prices + ledger from Supabase first (read-only)')
    ap.add_argument('--since', default=SINCE)
    ap.add_argument('--until', default=None)
    ap.add_argument('--replay', type=Path, default=REPLAY)
    ap.add_argument('--boot', type=int, default=N_BOOT)
    ap.add_argument('--seed', type=int, default=SEED)
    ap.add_argument('--out', type=Path, default=OUT_DIR)
    args = ap.parse_args(argv)
    if not args.replay.exists():
        print(f'{args.replay} missing: run `./venv/bin/python -m src.models.calibration --refit` first')
        return 1
    if args.fetch and fetch(args.since):
        return 1
    board = build(pd.read_csv(args.replay), _read(CLOSE), _read(LEDGER), args.since, args.until, args.boot, args.seed)
    md, js = save(board, args.out)
    print(render_md(board))
    print(f'saved {md} and {js}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
