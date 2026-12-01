"""Calibration page, card section: reliability of the research card's p, raw vs calibrated
(artifact: data/processed/models/card_calibration.json, fit by src/models/calibration.py), then the Scoreboard
(newest data/scoreboard/*.json from src/evaluation/scoreboard.py): every probability source against the Kalshi price."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / 'data/processed/models/card_calibration.json'


def load(path: Path = ARTIFACT) -> dict | None:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def summary_frame(art: dict) -> pd.DataFrame:
    """One row per (venue, subset, stat): n, hit, raw p / Brier / log loss, calibrated p / Brier / log loss."""
    rows = []
    for r in art['report']['kalshi_test'] + art['report']['ledger']:
        raw = r['raw']['overall']
        cal = (r.get('calibrated') or {}).get('overall') or {}
        rows.append({'venue': r['venue'], 'subset': r['subset'], 'stat': r['stat'], 'n': raw['n'],
                     'hit rate': raw['hit'], 'raw p': raw['pred'], 'raw Brier': raw['brier'],
                     'raw log loss': raw['logloss'], 'cal p': cal.get('pred'), 'cal Brier': cal.get('brier'),
                     'cal log loss': cal.get('logloss'), 'market mid Brier': r.get('market_mid_brier'),
                     'P&L / contract (after fee)': r.get('pnl_per_contract_after_fee'),
                     'pass rules raw': r.get('clears_card_rules_raw'),
                     'pass rules cal': r.get('clears_card_rules_calibrated')})
    return pd.DataFrame(rows)


def bucket_frame(entry: dict) -> pd.DataFrame:
    """Reliability buckets for one report entry, raw and calibrated side by side (bucketed by each's own p)."""
    out = []
    for kind in ('raw', 'calibrated'):
        for b in ((entry.get(kind) or {}).get('buckets') or []):
            out.append({'p': kind, 'bucket': f"{b['lo']:.2f}-{b['hi']:.2f}", 'n': b['n'], 'predicted': b['pred'],
                        'actual': b['hit'], 'Brier': b['brier'], 'log loss': b['logloss']})
    return pd.DataFrame(out)


def scoreboard_frame(score: dict) -> pd.DataFrame:
    """One row per source: n, mean p, log loss, Brier, differences vs market with 90% intervals, verdict."""
    rows = []
    for src, e in score['sources'].items():
        d, b = e.get('d_log_loss') or {}, e.get('d_brier') or {}
        rows.append({'source': src, 'n': e.get('n', 0), 'mean p': e.get('mean_p'), 'log loss': e.get('log_loss'),
                     'Brier': e.get('brier'), 'Δ log loss': d.get('mean'), 'Δ LL lo': d.get('lo'), 'Δ LL hi': d.get('hi'),
                     'Δ Brier': b.get('mean'), 'Δ Brier lo': b.get('lo'), 'Δ Brier hi': b.get('hi'),
                     'beats market': ('-' if src == 'market' or not e.get('n')
                                      else 'YES' if e.get('beats_market') else 'no')})
    return pd.DataFrame(rows)


def split_frame(board: dict, col: str) -> pd.DataFrame:
    rows = []
    for key, sc in board['split'][col].items():
        row = {col: key, 'rows': sc['rows'], 'player-games': sc['player_games']}
        for src in ('card_cal', 'card_raw', 'hist_only'):
            d = sc['sources'][src].get('d_log_loss') or {}
            row[f'{src} Δ LL'], row[f'{src} lo'], row[f'{src} hi'] = d.get('mean'), d.get('lo'), d.get('hi')
        rows.append(row)
    return pd.DataFrame(rows)


def legs_frame(board: dict) -> pd.DataFrame:
    rows = []
    for rules, e in board['legs'].items():
        c = e.get('clv') or {}
        rows.append({'rules': rules, 'legs': e.get('n', 0), 'hit': e.get('hit_rate'), 'avg price': e.get('avg_price'),
                     'P&L / contract (after fee)': e.get('pnl_per_contract'), 'ROI': e.get('roi'),
                     'CLV n': c.get('n', 0), 'CLV ask ¢': c.get('ask_cents'), 'CLV mid ¢': c.get('mid_cents'),
                     'CLV > 0': c.get('share_positive')})
    return pd.DataFrame(rows)


def _gap_row(e: dict) -> dict:
    h, r = e.get('hit_minus_breakeven') or {}, e.get('single_pick_roi') or {}
    return {'n': e.get('n', 0), 'hit': e.get('hit_rate'), 'breakeven': e.get('mean_breakeven'), 'fair': e.get('mean_fair'),
            'hit − breakeven': h.get('mean'), 'lo': h.get('lo'), 'hi': h.get('hi'), 'single-pick ROI': r.get('mean')}


def render_scoreboard(st) -> None:
    from src.evaluation.scoreboard import latest
    st.header("Scoreboard: does anything beat the Kalshi price?")
    board = latest()
    if board is None:
        st.info("No scoreboard yet. Run `./venv/bin/python -m src.evaluation.scoreboard --fetch` "
                "(after `python -m src.models.calibration --refit`).")
        return
    s, w = board['sample'], board['window']
    st.markdown(
        f"Built **{board['generated'][:16].replace('T', ' ')} UTC** on {w['since']} → {w['until']}. "
        f"**Held out: {s['held_out_player_games']:,} player-games over {s['held_out_slates']} slates** "
        f"({s['held_out_rows']:,} card-region sides, scored from {w['held_out_from']}; card_cal is walk-forward: each "
        f"slate uses a map fit only on earlier slates). {s.get('empty_book_excluded', 0):,} empty-book quotes excluded. "
        "**Rule:** a source earns a place on the card only if Δ log loss and Δ Brier vs market are negative with the "
        "whole 90% interval (player-game bootstrap) below zero. Hit rate and ROI never decide on their own.")
    st.dataframe(scoreboard_frame(board['overall']), hide_index=True, width='stretch')
    split = st.selectbox("Split by", ['stat', 'week', 'edge_bucket', 'quote_kind'], key='scoreboard_split')
    st.dataframe(split_frame(board, split), hide_index=True, width='stretch')
    st.subheader("Legs the card would select (held out)")
    st.dataframe(legs_frame(board), hide_index=True, width='stretch')
    st.caption("CLV = closing price − pick-time price on our side, in cents (closing = last price at or before "
               "tip-off). Positive CLV is the earliest sign of real edge. Blank CLV: run the scoreboard with --fetch.")
    src = st.selectbox("Calibration table for", list(board['calibration']), key='scoreboard_cal')
    st.dataframe(pd.DataFrame(board['calibration'][src]), hide_index=True, width='stretch')
    gs = board.get('sleeper_gaps')
    if gs:
        st.subheader("Sleeper gaps (Phase 2 backtest)")
        kv = gs['kalshi_vs_sleeper']
        d = kv['d_log_loss']
        st.markdown(f"{gs['usable']:,} usable Sleeper sides on {gs['slates']} slates "
                    f"({', '.join(f'{v:,} {k}' for k, v in gs['sleeper_kind'].items())} Sleeper prices; 'opening_repriced' = "
                    f"Sleeper changed the price before tip, so the bettable price is unknown and the side is not scored). Kalshi fair p vs Sleeper's own no-vig price, Δ log loss "
                    f"{d['mean']:+.4f} [{d['lo']:+.4f}, {d['hi']:+.4f}] (negative = Kalshi knows more).")
        rows = [{'legs': 'card rule', **_gap_row(gs['card_rule'])}]
        rows += [{'legs': f'card rule, Sleeper {k}', **_gap_row(e)} for k, e in gs['card_rule_by_kind'].items()]
        rows += [{'legs': f'all usable, gap {k}', **_gap_row(e)} for k, e in gs['by_bucket'].items()]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width='stretch')
    for e in board.get('ledger') or []:
        st.markdown(f"**Live ledger, {e['platform']}:** {e['graded']} graded legs, hit {e['hit_rate']:.3f}, "
                    f"mean raw p {e['mean_p_raw']:.3f}; {e['with_mid']} carry a market mid.")
        if e.get('score'):
            st.dataframe(scoreboard_frame(e['score']), hide_index=True, width='stretch')


def render(st) -> None:
    st.header("Research card calibration (what the card uses)")
    art = load()
    if art is None:
        st.warning("No card calibration yet. Build it: `cd worker && ../venv/bin/python -m prop_worker.replay`, "
                   "then `./venv/bin/python -m src.models.calibration --fit`. Until then the card's p is raw.")
        render_scoreboard(st)
        return
    k = art['kalshi']
    pooled = k['maps']['_pooled']
    st.markdown(
        f"Fit **{art['fit_date'][:16].replace('T', ' ')} UTC** on **{k.get('n_slates', '?')} slates**. "
        f"Kalshi: no-lookahead replay of the card formula on "
        f"{k['dates'][0]} → {k['dates'][1]} ({k['n_region']:,} candidate sides in the card region, "
        f"{k['n_players_games']:,} player-games). Time split: fit {k['time_split']['fit'][0]} → "
        f"{k['time_split']['fit'][1]}, **tested on {k['time_split']['test'][0]} → {k['time_split']['test'][1]}** "
        f"(the tables below). Method: `{pooled['method']}` (market mid + history disagreement; "
        f"b_mid {pooled.get('b_mid', 0):.2f}, b_dev {pooled.get('b_dev', 0):+.2f}). "
        f"Sleeper: `{art['sleeper']['method']}` {art['sleeper'].get('offset', 0):+.4f} from n={art['sleeper']['n']} "
        "graded ledger legs (shrunk). See DECISIONS.md D9–D13.")
    from src.models.calibration import MAX_AGE_DAYS, MIN_SLATES, health
    for w in health():
        st.warning(f"{w}  (refit at least every {MAX_AGE_DAYS} days; under {MIN_SLATES} slates is provisional)")
    df = summary_frame(art)
    st.dataframe(df, hide_index=True, width='stretch', column_config={
        c: {'format': '%.3f'} for c in ('hit rate', 'raw p', 'cal p')})
    st.caption("Card region = sides where raw p > Kalshi ask (the only place the card can pick). "
               "Selected (raw rules) = what the old card would have shown; selected (calibrated rules) = what it "
               "shows now. Market mid Brier is the bar to beat: a lower Brier there means the hit-rate history adds "
               "nothing over the market price.")
    options = [f"{r['venue']} · {r['subset']} · {r['stat']}" for r in art['report']['kalshi_test'] + art['report']['ledger']]
    default = next((i for i, o in enumerate(options) if 'selected (raw rules) · all' in o), 0)
    pick = st.selectbox("Reliability buckets for", options, index=default)
    entry = (art['report']['kalshi_test'] + art['report']['ledger'])[options.index(pick)]
    st.dataframe(bucket_frame(entry), hide_index=True, width='stretch')
    render_scoreboard(st)
