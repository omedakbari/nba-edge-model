"""Pipeline status: latest run per job, green/red by slate day, and database size vs the free-tier cap.

Run:  python -m prop_worker.status [--days 7]

The Phase 2 gate is "three game days in a row with every job green". A game day counts as ALL GREEN only if
  1. every ingest-time job stamped with that slate ran green (no red / error runs), AND
  2. the nightly that FINISHES that game day ran every nightly job, all green.
A nightly batch (all its jobs share meta.as_of) covers the game date box_refresh / validate record in meta.date
(bets: meta.through); without one, the day before the batch's slate. A nightly job is required from the first game day
it covers inside the window (so jobs added later, like box_refresh or sleeper_snapshots on 2026-12-01, aren't demanded
retroactively). Verdicts: ALL GREEN | HAS RED | NIGHTLY RED | NO NIGHTLY (nightly missing or incomplete) |
PENDING (the nightly isn't due yet: it runs the morning after). Off days are shown but neither count nor break the run.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from . import config
from .db import connect

CAP_MB = 500
GATE_DAYS = 3
# Must match nightly.NIGHTLY_ONLY (checked by tests/test_status_gate.py; not imported to keep status light).
NIGHTLY_JOBS = ("box_refresh", "validate", "pick_snapshots", "sleeper_snapshots", "prune", "grade", "bets")


def latest_runs(conn):
    return conn.execute(
        """select distinct on (job) job, started_at, status, duration_s, rows_out, red_reasons, error
           from job_runs where sport = %s order by job, started_at desc""", (config.SPORT,)).fetchall()


def by_day(conn, days: int):
    return conn.execute(
        """select (meta->>'slate')::date as slate, job, count(*) as runs,
                  count(*) filter (where status in ('red', 'error')) as bad,
                  bool_or(is_game_day) as game_day
           from job_runs
           where sport = %s and meta ? 'slate' and (meta->>'slate')::date >= current_date - %s
           group by 1, 2 order by 1 desc, 2""", (config.SPORT, days)).fetchall()


def nightly_runs(conn, days: int):
    """(job, status, batch, covers, slate) for every nightly-only job run in the window (+1 day for coverage)."""
    return conn.execute(
        """select job, status,
                  coalesce(meta->>'as_of', to_char(date_trunc('hour', started_at), 'YYYY-MM-DD"T"HH24')) as batch,
                  coalesce(meta->>'date', meta->>'through') as covers,
                  (meta->>'slate')::date as slate
           from job_runs
           where sport = %s and job = any(%s) and meta ? 'slate' and (meta->>'slate')::date >= current_date - %s
           order by started_at""", (config.SPORT, list(NIGHTLY_JOBS), days + 1)).fetchall()


def today_et() -> date:
    from .util import slate_date, utcnow
    return slate_date(utcnow())


def nightly_coverage(nightly) -> dict:
    """{game_day: {job: (runs, bad)}} from nightly_runs() rows."""
    cover: dict = {}
    for job, status, batch, covers, slate in nightly:
        if covers and batch not in cover:
            cover[batch] = date.fromisoformat(str(covers)[:10])
    out: dict = {}
    for job, status, batch, covers, slate in nightly:
        day = cover.get(batch) or (slate - timedelta(days=1))
        runs, bad = out.setdefault(day, {}).get(job, (0, 0))
        out[day][job] = (runs + 1, bad + (status in ("red", "error")))
    return out


def day_verdicts(days, nightly, today: date) -> list[dict]:
    """One dict per slate day, newest first: ingest jobs, nightly coverage, missing jobs and the verdict."""
    slates: dict = {}
    for slate, job, runs, bad, game_day in days:
        d = slates.setdefault(slate, {"jobs": {}, "game_day": False})
        d["game_day"] |= bool(game_day)
        if job not in NIGHTLY_JOBS:                     # nightly jobs are judged on the day they cover
            d["jobs"][job] = (runs, bad)
    cover = nightly_coverage(nightly)
    first = {}
    for day in sorted(cover):
        for job in cover[day]:
            first.setdefault(job, day)
    out = []
    for slate in sorted(slates, reverse=True):
        d = slates[slate]
        got = cover.get(slate, {})
        required = [j for j in NIGHTLY_JOBS if j in first and first[j] <= slate]
        missing = [j for j in required if j not in got]
        if any(bad for _, bad in d["jobs"].values()):
            verdict = "HAS RED"
        elif not got and slate + timedelta(days=1) >= today:
            verdict = "PENDING"
        elif missing:
            verdict = "NO NIGHTLY"
        elif any(bad for _, bad in got.values()):
            verdict = "NIGHTLY RED"
        else:
            verdict = "ALL GREEN"
        out.append({"slate": slate, "game_day": d["game_day"], "jobs": d["jobs"], "nightly": got,
                    "missing": missing, "verdict": verdict})
    return out


def gate_count(verdicts: list[dict]) -> int:
    """Consecutive ALL GREEN game days, newest first. Leading PENDING days and off days are skipped."""
    n = 0
    for v in verdicts:                                   # newest first
        if not v["game_day"]:
            continue
        if v["verdict"] == "PENDING" and n == 0:
            continue
        if v["verdict"] != "ALL GREEN":
            break
        n += 1
    return n


def db_size_mb(conn) -> float:
    return conn.execute("select pg_database_size(current_database())").fetchone()[0] / 1e6


def table_sizes(conn):
    return conn.execute(
        """select relname, pg_total_relation_size(relid) / 1e6 from pg_stat_user_tables
           order by 2 desc limit 8""").fetchall()


def render(latest, days, size_mb, tables, nightly=(), today: date | None = None) -> str:
    out = ["Latest run per job:"]
    for job, at, status, dur, rows, reasons, error in latest:
        why = "; ".join(reasons or []) or (error or "")
        out.append(f"  {job:10} {at.astimezone(config.ET):%m-%d %H:%M} ET  {status.upper():5} "
                   f"{float(dur or 0):5.1f}s  rows {rows if rows is not None else '-':>6}  {why}")
    out.append("")
    out.append("By slate day (ingest runs / red+error | nightly that finished the day):")
    verdicts = day_verdicts(days, list(nightly), today or today_et())
    for v in verdicts:
        cells = "  ".join(f"{j} {r}/{b}" for j, (r, b) in sorted(v["jobs"].items()))
        night = ("  ".join(f"{j} {r}/{b}" for j, (r, b) in sorted(v["nightly"].items())) or "none")
        miss = f"  MISSING: {', '.join(v['missing'])}" if v["missing"] and v["verdict"] != "PENDING" else ""
        out.append(f"  {v['slate']}  {'game day' if v['game_day'] else 'off day '}  {v['verdict']:11}  {cells}"
                   f"  | nightly: {night}{miss}")
    out.append("")
    out.append(f"Phase 2 gate: {gate_count(verdicts)} consecutive ALL GREEN game day(s) (need {GATE_DAYS}; "
               "a day needs its nightly too)")
    out.append("")
    out.append(f"Database: {size_mb:.0f} MB of {CAP_MB} MB ({size_mb / CAP_MB:.0%})")
    out += [f"  {name:16} {mb:7.1f} MB" for name, mb in tables]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args(argv)
    with connect() as conn:
        print(render(latest_runs(conn), by_day(conn, args.days), db_size_mb(conn), table_sizes(conn),
                     nightly_runs(conn, args.days)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
