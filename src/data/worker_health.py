"""Worker (cloud ingest) health, read-only from Supabase job_runs. Never writes.

job_status() -> {"ok": bool, "error": str | None, "jobs": [ {job, status, started_at, age_h, rows_in,
rows_out, reasons: [str], level: green|yellow|red}, ... ]}

level: the job's own status (green/red; 'warn'/'yellow' -> yellow) with red_reasons / warnings attached
verbatim, so e.g. validate's "AJ Green (MIL): minutes ESPN None vs PropLine 0.15" names the player.
A job whose newest run is older than STALE_H[job] is yellow ("no run for N h").
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOOKBACK_DAYS = 3
# Expected cadence: market/injury jobs every ~15 min on game days, nightly jobs once a day.
STALE_H = {'injuries': 2, 'kalshi': 2, 'propline': 2, 'schedule': 6, 'rosters': 30, 'boxscores': 30,
           'validate': 30, 'grade': 30, 'bets': 30, 'prune': 30}
# Intraday jobs only keep a ~15-min cadence on game days from posting open (12:00 ET); overnight a 5-hour gap is
# normal, so their staleness is only checked from ACTIVE_FROM_ET to midnight ET (2026-11-25: false yellows at 2 am PT).
INTRADAY = {'injuries', 'kalshi', 'propline', 'schedule'}
ACTIVE_FROM_ET = 13
NOT_JOBS = {'db_archive'}       # job_runs rows written by prop_worker.archive (worker config.ARCHIVE_MARKER_JOB)
LEVEL = {'green': 'green', 'ok': 'green', 'red': 'red', 'failed': 'red', 'error': 'red',
         'yellow': 'yellow', 'warn': 'yellow', 'warning': 'yellow'}


def _reasons(red_reasons, warnings, error) -> list[str]:
    out = []
    for v in (red_reasons, warnings):
        if isinstance(v, (list, tuple)):
            out += [str(x) for x in v if x]
        elif v:
            out.append(str(v))
    if error:
        out.append(str(error))
    return out


def summarize(rows, now: datetime | None = None) -> list[dict]:
    """rows: (job, status, started_at, rows_in, rows_out, red_reasons, warnings, error), newest per job."""
    now = now or datetime.now(timezone.utc)
    jobs = []
    for job, status, started, n_in, n_out, red, warns, err in rows:
        if job in NOT_JOBS:
            continue                                           # an archive marker, not a scheduled job
        age_h = (now - started).total_seconds() / 3600 if started else None
        level = LEVEL.get((status or '').lower(), 'yellow')
        reasons = _reasons(red, warns, err)
        if level == 'green' and reasons:
            level = 'yellow'                                   # green run that still logged warnings
        from zoneinfo import ZoneInfo
        active = job not in INTRADAY or now.astimezone(ZoneInfo('America/New_York')).hour >= ACTIVE_FROM_ET
        if active and age_h is not None and age_h > STALE_H.get(job, 30) and level == 'green':
            level = 'yellow'
            reasons.append(f'no run for {age_h:.0f} h')
        jobs.append({'job': job, 'status': status, 'started_at': started.isoformat() if started else None,
                     'age_h': round(age_h, 1) if age_h is not None else None, 'rows_in': n_in,
                     'rows_out': n_out, 'reasons': reasons, 'level': level})
    return sorted(jobs, key=lambda j: ({'red': 0, 'yellow': 1, 'green': 2}[j['level']], j['job']))


# Database size (Supabase free tier): prune logs the size after every nightly in job_runs.meta.db_mb (MB = 1e6 bytes).
DB_CAP_MB = 500
DB_YELLOW_MB = 400            # health tile yellow from here (prune itself goes red above 400: worker PRUNE_RED_MB)
DB_TREND_DAYS = 14


def project_db(points, cap: float = DB_CAP_MB, yellow: float = DB_YELLOW_MB) -> dict | None:
    """points: [(datetime, mb)] from prune runs. Latest size, growth (least squares over the newest reading per
    day), and the dates the trend reaches `yellow` and `cap`. None without data; no dates when not growing."""
    per_day = {}
    for t, mb in sorted(points, key=lambda x: x[0]):
        if mb is not None:
            per_day[t.date()] = (t, float(mb))
    if not per_day:
        return None
    pts = sorted(per_day.values())
    t_last, mb_last = pts[-1]
    out = {'mb': round(mb_last, 1), 'at': t_last.isoformat(), 'cap_mb': cap, 'yellow_mb': yellow,
           'mb_per_day': None, 'yellow_on': None, 'full_on': None, 'days': len(pts)}
    if len(pts) >= 3:
        import numpy as np
        x = np.array([(t - pts[0][0]).total_seconds() / 86400 for t, _ in pts])
        y = np.array([mb for _, mb in pts])
        slope = float(np.polyfit(x, y, 1)[0])
        out['mb_per_day'] = round(slope, 2)
        if slope > 0:
            from datetime import timedelta
            for key, level in (('yellow_on', yellow), ('full_on', cap)):
                if mb_last < level:
                    out[key] = (t_last + timedelta(days=(level - mb_last) / slope)).date().isoformat()
    return out


def db_size(conn) -> dict | None:
    rows = conn.execute(
        """select started_at, (meta->>'db_mb')::float from job_runs
           where sport = 'nba' and job = 'prune' and meta ? 'db_mb' and coalesce((meta->>'dry_run')::boolean, false) = false
             and started_at > now() - make_interval(days => %s) order by started_at""", (DB_TREND_DAYS,)).fetchall()
    return project_db(rows)


def job_status(conn=None, now: datetime | None = None) -> dict:
    """Newest job_runs row per job in the last LOOKBACK_DAYS. Read-only; never raises."""
    try:
        if conn is None:
            sys.path.insert(0, str(ROOT / 'worker'))
            from prop_worker.db import connect
            with connect() as c:
                return job_status(c, now)
        conn.read_only = True
        rows = conn.execute(
            """select distinct on (job) job, status, started_at, rows_in, rows_out, red_reasons, warnings, error
               from job_runs where sport = 'nba' and started_at > now() - make_interval(days => %s)
               order by job, started_at desc""", (LOOKBACK_DAYS,)).fetchall()
        last_green = dict(conn.execute(
            """select job, max(started_at) from job_runs where sport = 'nba' and status = 'green'
               and started_at > now() - make_interval(days => 7) group by job""").fetchall())
        jobs = summarize(rows, now)
        for j in jobs:
            t = last_green.get(j['job'])
            j['last_green'] = t.isoformat() if t else None
        try:
            db = db_size(conn)
        except Exception:  # noqa: BLE001 — a size readout must never hide the job tiles
            conn.rollback()
            db = None
        return {'ok': True, 'error': None, 'jobs': jobs, 'db': db}
    except Exception as exc:  # noqa: BLE001 — health must degrade to "unknown", never crash the page
        msg = f'{type(exc).__name__}'
        try:
            sys.path.insert(0, str(ROOT / 'worker'))
            from prop_worker.masking import redact
            msg = redact(f'{type(exc).__name__}: {exc}')
        except Exception:  # noqa: BLE001
            pass
        return {'ok': False, 'error': msg, 'jobs': []}


def status_lines(health: dict) -> list[str]:
    """Run-log text: one line per non-green job, plus a one-line all-clear."""
    if not health['ok']:
        return [f"Worker jobs: UNKNOWN (Supabase unreadable: {health['error']})"]
    bad = [j for j in health['jobs'] if j['level'] != 'green']
    lines = [f"Worker jobs: {len(health['jobs']) - len(bad)}/{len(health['jobs'])} green"]
    for j in bad:
        lines.append(f"  {j['level'].upper()} {j['job']} ({j['started_at']}): " + ('; '.join(j['reasons']) or j['status']))
    return lines
