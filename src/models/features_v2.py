"""As-of features for projection v2 (docs/EDGE_V2_PLAN.md Phase 3, DECISIONS.md D37).

Source: data/nba_edge.db game_logs (NBA.com box scores, 2019-20 onward). One row per player-game PLAYED. Every feature
of a row dated D is computed from rows with game_date < D only (groupby + shift), so the game itself and anything
later never leaks in. Box scores are "known" once a game has ended; NBA.com stat corrections that land later are
the one residual risk (±1 on a few rows), disclosed in D37.

Left out on purpose (data audit, D37): game spread/total (no pick-time history for the scored slates), the starter
flag (not in the training seasons), and teammate absences in the main model (no timestamped injury history before
2026-11-10; variant A1 only).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / 'data/nba_edge.db'
STATS = ('pts', 'reb', 'ast', 'fg3m')
FT_POSS = 0.44                      # standard possession estimate: FGA + 0.44 FTA - OREB + TOV


def cfg() -> dict:
    import yaml
    return yaml.safe_load((ROOT / 'config/model.yaml').read_text())['projection_v2']


def load_logs(db: Path = DB) -> pd.DataFrame:
    c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    try:
        df = pd.read_sql(
            """select player_id, game_id, game_date, season, season_type, team_abbr, opp_abbr, is_home, min,
                      pts, reb, ast, fg3m, fga, fta, oreb, tov from game_logs""", c)
    finally:
        c.close()
    df['game_date'] = pd.to_datetime(df['game_date'])
    df['min'] = df['min'].astype(float)
    return df.sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True)


def prev_season(season: str) -> str:
    y = int(season[:4]) - 1
    return f'{y}-{str(y + 1)[-2:]}'


# ── team-level, as of each game ────────────────────────────────────────────

def team_games(logs: pd.DataFrame, c: dict | None = None) -> pd.DataFrame:
    """One row per (team, game): as-of season-to-date margin and pace (games before this one only, shrunk toward
    the previous season), days of rest and the team's game number in the season."""
    c = c or cfg()
    t = (logs.assign(poss=logs.fga + FT_POSS * logs.fta - logs.oreb + logs.tov)
         .groupby(['team_abbr', 'game_id', 'game_date', 'season'], as_index=False)[['pts', 'poss']].sum())
    opp = t[['game_id', 'team_abbr', 'pts', 'poss']].rename(columns={'team_abbr': 'opp', 'pts': 'opp_pts', 'poss': 'opp_poss'})
    t = t.merge(opp, on='game_id')
    t = t[t.team_abbr != t.opp].copy()
    t['margin'] = t.pts - t.opp_pts
    t['pace'] = (t.poss + t.opp_poss) / 2
    t = t.sort_values(['team_abbr', 'game_date', 'game_id']).reset_index(drop=True)
    gs = t.groupby(['team_abbr', 'season'])
    t['team_game_no'] = gs.cumcount()
    for col in ('margin', 'pace'):
        t[f'cum_{col}'] = gs[col].cumsum() - t[col]                    # before this game
    season_avg = t.groupby(['team_abbr', 'season'])[['margin', 'pace']].mean()
    league_pace = t.groupby('season')['pace'].mean()
    prev = t.season.map(prev_season)
    sa = season_avg.reset_index().rename(columns={'season': 'prev', 'margin': 'pm', 'pace': 'pp'})
    t = t.assign(prev=prev).merge(sa, on=['team_abbr', 'prev'], how='left')
    prev, pm, pp = t['prev'], t['pm'], t['pp']
    k0, keep = float(c['team_prior_games']), float(c['prev_season_keep'])
    margin_prior = pm.fillna(0.0) * keep
    pace_prior = pp.fillna(prev.map(league_pace)).fillna(league_pace.mean())
    t['margin_asof'] = (t.cum_margin + k0 * margin_prior) / (t.team_game_no + k0)
    t['pace_asof'] = (t.cum_pace + k0 * pace_prior) / (t.team_game_no + k0)
    t['team_rest'] = t.groupby('team_abbr').game_date.diff().dt.days.clip(upper=7).fillna(7)
    return t[['team_abbr', 'game_id', 'game_date', 'season', 'team_game_no', 'margin_asof', 'pace_asof', 'team_rest']]


# ── player-level, as of each game ──────────────────────────────────────────

def player_features(logs: pd.DataFrame, teams: pd.DataFrame | None = None, c: dict | None = None) -> pd.DataFrame:
    """Features for every player-game row from that player's EARLIER games only, plus the targets (min and stats)."""
    c = c or cfg()
    teams = team_games(logs, c) if teams is None else teams
    df = logs.copy()
    g = df.groupby('player_id')
    df['_prior_min'] = g['min'].shift(1)
    pg = df.groupby('player_id')['_prior_min']
    for k in (3, 5, 10):
        df[f'min_l{k}'] = pg.rolling(k, min_periods=1).mean().reset_index(level=0, drop=True)
    df['min_sd_l10'] = pg.rolling(10, min_periods=2).std().reset_index(level=0, drop=True)
    df = df.drop(columns='_prior_min')
    df['n_career'] = g.cumcount()
    gs = df.groupby(['player_id', 'season'])
    df['n_szn'] = gs.cumcount()
    df['min_szn'] = (df['min'].fillna(0).groupby([df.player_id, df.season]).cumsum() - df['min'].fillna(0)) / df['n_szn'].replace(0, np.nan)
    season_min = df.groupby(['player_id', 'season'], as_index=False)['min'].mean().rename(
        columns={'season': 'prev_season', 'min': 'min_prev_szn'})
    df['prev_season'] = df.season.map(prev_season)
    df = df.merge(season_min, on=['player_id', 'prev_season'], how='left')
    df['days_rest'] = g.game_date.diff().dt.days.clip(upper=10)

    # team context for this game (as of before it) and the opponent's
    own = teams.rename(columns={'team_abbr': 'team_abbr'})
    df = df.merge(own[['team_abbr', 'game_id', 'team_game_no', 'margin_asof', 'pace_asof', 'team_rest']],
                  on=['team_abbr', 'game_id'], how='left')
    opp = teams.rename(columns={'team_abbr': 'opp_abbr', 'margin_asof': 'opp_margin_asof', 'pace_asof': 'opp_pace_asof',
                                'team_rest': 'opp_rest'})[['opp_abbr', 'game_id', 'opp_margin_asof', 'opp_pace_asof', 'opp_rest']]
    df = df.merge(opp, on=['opp_abbr', 'game_id'], how='left')
    df['margin_diff'] = df.margin_asof - df.opp_margin_asof
    df['abs_margin_diff'] = df.margin_diff.abs()
    df['b2b'] = (df.team_rest <= 1).astype(int)

    # absences from the team schedule: team games missed between this player's previous game and this one
    df = df.sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True)
    g = df.groupby('player_id')
    same_season = df.season.eq(g.season.shift(1))
    gap = (df.team_game_no - g.team_game_no.shift(1) - 1).where(same_season & df.team_abbr.eq(g.team_abbr.shift(1)))
    df['missed_before'] = gap.fillna(0).clip(lower=0, upper=20)
    returned = (df.missed_before > 0).astype(int)
    block = returned.groupby(df.player_id).cumsum()
    df['games_since_return'] = df.groupby([df.player_id, block]).cumcount().where(block > 0, 99).clip(upper=99)

    # per-minute sums for the rates model: current season to date, previous season, career before this season
    for s in STATS:
        v = df[s].fillna(0)                      # a stat-less (synthetic DNP) row adds nothing
        df[f'{s}_szn'] = v.groupby([df.player_id, df.season]).cumsum() - v        # own game excluded
    m0 = df['min'].fillna(0)
    df['min_szn_sum'] = m0.groupby([df.player_id, df.season]).cumsum() - m0
    cols = list(STATS) + ['min']
    tot = df.groupby(['player_id', 'season'])[cols].sum().sort_index()
    prev_tot = tot.reset_index().rename(columns={'season': 'prev_season', **{c: f'{c}_prev' for c in cols}})
    cum = (tot.groupby(level=0).cumsum() - tot).reset_index().rename(columns={c: f'{c}_career' for c in cols})
    df = df.merge(prev_tot, on=['player_id', 'prev_season'], how='left').merge(cum, on=['player_id', 'season'], how='left')
    for c in cols:
        df[f'{c}_prev'] = df[f'{c}_prev'].fillna(0.0)
        df[f'{c}_career'] = df[f'{c}_career'].fillna(0.0)
    return df.sort_values(['player_id', 'game_date', 'game_id']).reset_index(drop=True)


MINUTES_FEATURES = ['min_l3', 'min_l5', 'min_l10', 'min_sd_l10', 'min_szn', 'min_prev_szn', 'n_szn', 'n_career',
                    'days_rest', 'team_rest', 'b2b', 'is_home', 'margin_asof', 'opp_margin_asof', 'margin_diff',
                    'abs_margin_diff', 'pace_asof', 'opp_pace_asof', 'missed_before', 'games_since_return',
                    'team_game_no']


# ── teammate absences (VARIANT A1 only) ────────────────────────────────────

def realized_absent_rotation_minutes(df: pd.DataFrame, rotation_min: float) -> pd.Series:
    """TRAINING feature for variant A1: L10 minutes of rotation teammates who appeared in the team's previous 5
    games but did not play this one (a realized absence: used to LEARN the effect only; at scoring time only
    timestamped OUT reports are used, see absent_minutes_served)."""
    out = pd.Series(0.0, index=df.index)
    post_l10 = df.groupby('player_id')['min'].transform(lambda s: s.rolling(10, min_periods=1).mean())
    d = df.assign(post_l10=post_l10).sort_values(['team_abbr', 'game_date'])
    for team, tg in d.groupby('team_abbr'):
        games = tg.drop_duplicates('game_id')[['game_id', 'game_date']].reset_index(drop=True)
        by_game = {gid: grp for gid, grp in tg.groupby('game_id')}
        for i in range(len(games)):
            gid = games.game_id[i]
            recent = pd.concat([by_game[games.game_id[j]] for j in range(max(0, i - 5), i)]) if i else None
            if recent is None or recent.empty:
                continue
            last = recent.sort_values('game_date').groupby('player_id').post_l10.last()
            rot = last[last >= rotation_min]
            here = set(by_game[gid].player_id)
            missing = rot[~rot.index.isin(here)].sum()
            out.loc[by_game[gid].index] = missing
    return out
