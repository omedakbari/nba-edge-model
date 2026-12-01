"""Today health panel tiles (Phase 4a): one per source, green/yellow/red, last success, 1b statuses reflected."""
import sys

import pytest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'dashboard')]
import health_view as H  # noqa: E402

TODAY = date(2026, 11, 25)


def job(name, level='green', reasons=(), last='2026-11-25T14:00:00+00:00'):
    return {'job': name, 'level': level, 'reasons': list(reasons), 'last_green': last, 'status': level}


HEALTH = {'ok': True, 'error': None, 'jobs': [
    job('boxscores'), job('validate', 'red', ['1 mismatch(es) vs PropLine on 2026-11-23: AJ Green (MIL)']),
    job('rosters'), job('injuries'), job('kalshi'), job('propline'), job('grade'), job('bets')]}


def tiles(**kw):
    base = dict(health=HEALTH, today=TODAY, local_max_game_date='2026-11-24', card={'injury': {'stale': False}},
                feed_lines=['DK via ESPN: 0/506 passed (406 stale, 100 future-skew)'], grading_lag=[],
                team_last_graded='2026-11-24', calibration_warnings=['calibration fit on 14 slates (< 20): provisional'],
                calibration_fit='2026-11-25T10:28:39+00:00', run={'exit': 3, 'started': '2026-11-25T00:42:59+00:00'})
    base.update(kw)
    return {t['source']: t for t in H.sources(**base)}


def test_every_source_has_a_tile():
    assert list(tiles()) == ['Game logs', 'Rosters', 'Injuries', 'DK (ESPN)', 'Kalshi', 'PropLine / Sleeper',
                             'Grading', 'Calibration', 'Daily run', 'Scoreboard']


def test_levels_reflect_todays_problems():
    t = tiles()
    assert t['Game logs']['level'] == 'red' and 'AJ Green' in t['Game logs']['detail']
    assert t['DK (ESPN)']['level'] == 'yellow' and 'legacy' in t['DK (ESPN)']['detail']
    assert t['Calibration']['level'] == 'yellow' and t['Daily run']['level'] == 'yellow'
    assert t['Kalshi']['level'] == 'green' and t['Kalshi']['last_success'] == '2026-11-25T14:00:00+00:00'
    assert t['Grading']['level'] == 'green' and t['Grading']['last_success'] == '2026-11-24'


def test_stale_local_db_grading_lag_injury_stale_missing_calibration_failed_run():
    t = tiles(local_max_game_date='2026-11-20', grading_lag=['team grading lags 3 game day(s) since 2026-11-19: x'],
              card={'injury': {'stale': True}}, calibration_warnings=['calibration artifact missing (x)'],
              run={'exit': 2, 'started': 'x'})
    assert t['Game logs']['level'] == 'red' and '4 days behind' in t['Game logs']['detail']
    assert t['Grading']['level'] == 'yellow' and t['Injuries']['level'] == 'red'
    assert t['Calibration']['level'] == 'red' and t['Daily run']['level'] == 'red'


def test_supabase_unreadable_is_unknown_not_green():
    t = tiles(health={'ok': False, 'error': 'DatabaseUnavailable', 'jobs': []})
    assert t['Kalshi']['level'] == 'unknown' and 'unreadable' in t['Kalshi']['detail']


def test_panel_html_escapes_and_shows_last_success():
    html = H.panel_html(list(tiles().values()), lambda s: str(s).replace('<', '&lt;'), lambda iso: '3h ago')
    assert html.count('class="htile') == 10 and 'last ok: 3h ago' in html and 'last ok: 2026-11-24' in html


# ── Scoreboard tile + database size (docs/EDGE_V2_PLAN.md Phase 1) ─────────────

SB = {'headline': {'source': 'card_cal', 'd_log_loss': 0.0005, 'lo': 0.0001, 'hi': 0.0009, 'beats_market': False,
                   'player_games': 1053, 'slates': 11, 'generated': '2026-11-24T08:30:00+00:00'}}
DB = {'mb': 301.4, 'at': '2026-11-30T23:07:59+00:00', 'mb_per_day': 3.7, 'yellow_on': '2026-12-27',
      'full_on': '2027-01-23'}


def test_scoreboard_tile_shows_the_verdict_and_db_size():
    t = tiles(scoreboard=SB, health={**HEALTH, 'db': DB})['Scoreboard']
    assert t['level'] == 'green' and t['last_success'] == SB['headline']['generated']
    assert '+0.0005 [+0.0001, +0.0009]' in t['detail'] and 'does not beat the market' in t['detail']
    assert 'DB 301 MB of 500 (+3.7 MB/day; 400 MB ~2026-12-27; full ~2027-01-23)' in t['detail']


@pytest.mark.parametrize('mb,level', [(399.9, 'green'), (400, 'yellow'), (480, 'yellow'), (500, 'red')])
def test_db_size_yellow_from_400_red_at_the_cap(mb, level):
    t = tiles(scoreboard=SB, health={**HEALTH, 'db': {**DB, 'mb': mb}})['Scoreboard']
    assert t['level'] == level


def test_missing_or_old_scoreboard():
    assert tiles()['Scoreboard']['level'] == 'unknown' and '--fetch' in tiles()['Scoreboard']['detail']
    old = {'headline': {**SB['headline'], 'generated': '2026-11-10T00:00:00+00:00'}}
    t = tiles(scoreboard=old, health={**HEALTH, 'db': DB})['Scoreboard']
    assert t['level'] == 'yellow' and '15 days old' in t['detail']


def test_db_projection_least_squares():
    from datetime import datetime, timedelta, timezone
    from src.data.worker_health import project_db
    t0 = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    pts = [(t0 + timedelta(days=i), 300 + 5 * i) for i in range(5)]           # +5 MB/day, 320 on 11-24
    pts.append((t0 + timedelta(days=4, hours=-2), 999))                        # earlier same-day reading: ignored
    p = project_db(pts)
    assert p['mb'] == 320 and p['mb_per_day'] == pytest.approx(5.0)
    assert p['yellow_on'] == '2026-12-10' and p['full_on'] == '2026-12-30'     # from 11-24: 80 / 5 = 16 days; 180 / 5 = 36
    assert project_db([]) is None
    flat = project_db([(t0 + timedelta(days=i), 300) for i in range(4)])
    assert flat['mb_per_day'] == pytest.approx(0) and flat['full_on'] is None


def test_archive_markers_are_not_shown_as_jobs():
    from datetime import datetime, timezone
    from src.data.worker_health import summarize
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    rows = [('db_archive', 'green', datetime(2026, 12, 1, tzinfo=timezone.utc), 10, 10, None, None, None),
            ('kalshi', 'green', now, 1, 1, None, None, None)]
    assert [j['job'] for j in summarize(rows, now)] == ['kalshi']
