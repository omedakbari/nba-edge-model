"""archive: move old rows out of Supabase without losing them (docs/EDGE_V2_PLAN.md Phase 1.5, DECISIONS.md D31-D33).

Run from the repo root on the Mac (needs pyarrow: in the root venv and worker/requirements-dev.txt):
  PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive export TARGET [--cutoff YYYY-MM-DD]
  PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive check  data/archive/TARGET/STAMP
  PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive delete data/archive/TARGET/STAMP [--confirm]
  PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive vacuum [--tables t1,t2] [--confirm]

export  READ-ONLY. One REPEATABLE READ snapshot: every row of the target older than the cutoff goes to
        data/archive/<target>/<stamp>/<table>.parquet (gitignored), plus manifest.json with the SQL row count, the
        Parquet row count read back from disk, a hash of the primary keys, a hash of every row's content, the date
        range, the row-data MB and the file's sha256. Only if all of that matches is the run copied to iCloud Drive
        (~/Library/Mobile Documents/com~apple~CloudDocs/nba-edge-archive/, or NBA_ICLOUD_ARCHIVE_DIR) and the copy's
        sha256 checked. Exit 0 only when both copies check out.
check   re-verifies both copies of a run (local and iCloud), read-only, no database.
delete  DRY RUN by default: prints each table's row count, date range and MB it would delete. Refuses unless both
        copies check out AND a fresh read of the same rows in Supabase still has the archived count and content hash.
        --confirm deletes exactly the archived primary keys in one transaction (rolled back unless the deleted count
        equals the archived count), then writes a green job_runs marker (job 'db_archive'). The PrizePicks flag
        (config.DROP_PRIZEPICKS) only takes effect once that marker exists.
vacuum  VACUUM FULL (gives deleted space back to the 500 MB quota). Dry run by default; --confirm to run. Refuses
        outside 04:00-10:00 ET, while any worker job is running, and for any table whose rewrite needs more free space
        than the quota has left (a rewrite needs room for a full new copy before the old one is dropped).

Targets (cutoff default):
  prizepicks     quote_history PrizePicks rows closed before the cutoff (3 days ago: those lines are settled)
  quote_history  quote_history rows closed before the cutoff (21 days ago)
  snapshots      kalshi_pick_snapshots for slates before the cutoff (21 days ago)
  sleeper_snapshots  sleeper_pick_snapshots for slates before the cutoff (21 days ago; Phase 2, D35)
  game_logs      game_logs for games before the start of LAST season (2025-10-01 in 2026-27). The card and the replay
                 read only from last season on (slate.py h2h_since, replay.build); training reads data/nba_edge.db.
The replay reads archived quote_history and snapshot rows back from data/archive/ (archive_rows), so no history
is lost to the model. The cloud never runs the replay, so it never needs the archive.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from . import config
from .util import utcnow

ICLOUD_DIR = Path(os.getenv("NBA_ICLOUD_ARCHIVE_DIR") or
                  Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "nba-edge-archive")
DB_CAP_MB = 500
VACUUM_HOURS_ET = (4, 10)            # [04:00, 10:00) ET: ingest is idle 01:00-09:00 ET and the nightly usually
                                     # starts hours late; a job still running is checked separately
VACUUM_SAFETY_MB = 20                # keep this much of the quota free during a rewrite
VACUUM_TABLES = ("kalshi_quotes", "book_quotes", "game_logs", "quote_history", "kalshi_pick_snapshots",
                 "sleeper_pick_snapshots")
RUNNING_RECENT_MIN = 60


@dataclass(frozen=True)
class Spec:
    table: str
    frm: str                 # FROM clause, the archived table aliased t
    where: str               # uses %(sport)s and %(cutoff)s
    keys: tuple[str, ...]
    key_types: tuple[str, ...]
    date_expr: str


QH = "quote_history t"
TARGETS: dict[str, tuple[Spec, ...]] = {
    "prizepicks": (Spec("quote_history", QH, "t.sport = %(sport)s and t.venue = 'book' and t.book = 'prizepicks' "
                        "and t.closed_at < %(cutoff)s", ("line_key",), ("uuid",), "t.closed_at"),),
    "quote_history": (Spec("quote_history", QH, "t.sport = %(sport)s and t.closed_at < %(cutoff)s",
                           ("line_key",), ("uuid",), "t.closed_at"),),
    "snapshots": (Spec("kalshi_pick_snapshots", "kalshi_pick_snapshots t",
                       "t.sport = %(sport)s and t.slate_date < %(cutoff)s::date",
                       ("sport", "slate_date", "ticker"), ("text", "date", "text"), "t.slate_date"),),
    "sleeper_snapshots": (Spec("sleeper_pick_snapshots", "sleeper_pick_snapshots t",
                               "t.sport = %(sport)s and t.slate_date < %(cutoff)s::date",
                               ("sport", "slate_date", "game_id", "player_key", "stat", "side"),
                               ("text", "date", "bigint", "text", "text", "text"), "t.slate_date"),),
    "game_logs": (Spec("game_logs", "game_logs t join games g on g.game_id = t.game_id",
                       "t.sport = %(sport)s and g.game_date < %(cutoff)s::date",
                       ("sport", "game_id", "player_id"), ("text", "bigint", "bigint"), "g.game_date"),),
}


def default_cutoff(target: str, today: date) -> date:
    if target == "game_logs":
        from .names import season_start
        return date(season_start(today).year - 1, 10, 1)
    return today - timedelta(days=3 if target == "prizepicks" else 21)


def cutoff_ts(d: date) -> datetime:
    """Midnight ET at the start of the cutoff date."""
    return datetime.combine(d, time(0), tzinfo=config.ET)


# ── hashing (same canonical form for rows from psycopg at export and at delete time) ─────────────────────

def _canon(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, (Decimal, uuid.UUID)):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, sort_keys=True, default=str)
    if isinstance(v, (bytes, memoryview)):
        return bytes(v).hex()
    return str(v)


def _digest(lines) -> str:
    h = hashlib.sha256()
    for line in sorted(lines):
        h.update(line.encode())
        h.update(b"\n")
    return h.hexdigest()


def rows_hash(rows: list[tuple]) -> str:
    return _digest(json.dumps([_canon(v) for v in r]) for r in rows)


def keys_hash(keys) -> str:
    return _digest(json.dumps([str(v) for v in k]) for k in keys)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ── reading the rows ────────────────────────────────────────────────────────

def select_rows(conn, spec: Spec, cutoff: date) -> tuple[list[str], list[tuple]]:
    cur = conn.execute(f"select t.* from {spec.frm} where {spec.where} order by {', '.join('t.' + k for k in spec.keys)}",
                       {"sport": config.SPORT, "cutoff": cutoff_ts(cutoff)})
    return [d.name for d in cur.description], cur.fetchall()


def live_summary(conn, spec: Spec, cutoff: date) -> dict:
    p = {"sport": config.SPORT, "cutoff": cutoff_ts(cutoff)}
    n, lo, hi, nbytes = conn.execute(
        f"select count(*), min({spec.date_expr}), max({spec.date_expr}), coalesce(sum(pg_column_size(t.*)), 0) "
        f"from {spec.frm} where {spec.where}", p).fetchone()
    return {"rows": n, "date_min": _canon(lo), "date_max": _canon(hi), "data_mb": round(float(nbytes) / 1e6, 2)}


# ── parquet ────────────────────────────────────────────────────────────────

def _pa():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - the Mac venv and the test extras have it
        raise RuntimeError("pyarrow is needed for the archive (pip install pyarrow)") from exc
    return pa, pq


def _pq_value(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, sort_keys=True, default=str)
    if isinstance(v, memoryview):
        return bytes(v)
    return v


def write_parquet(path: Path, cols: list[str], rows: list[tuple]) -> None:
    pa, pq = _pa()
    data = {c: pa.array([_pq_value(r[i]) for r in rows]) for i, c in enumerate(cols)}
    pq.write_table(pa.table(data) if rows else pa.table({c: pa.array([], pa.null()) for c in cols}), path)


def read_parquet(path: Path) -> list[dict]:
    _, pq = _pa()
    return pq.read_table(path).to_pylist()


# ── export ─────────────────────────────────────────────────────────────────

def export(conn, target: str, cutoff: date, root: Path = None, now: datetime | None = None) -> Path:
    """Write one archive run (READ ONLY snapshot) and verify it locally. Returns the run directory."""
    from psycopg import IsolationLevel

    root = Path(root or config.ARCHIVE_DIR)
    now = now or utcnow()
    run = root / target / now.strftime("%Y%m%dT%H%M%SZ")
    run.mkdir(parents=True, exist_ok=False)
    if conn.info.transaction_status != 0:
        conn.rollback()
    saved = (conn.isolation_level, conn.read_only)
    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    tables = []
    try:
        for spec in TARGETS[target]:
            cols, rows = select_rows(conn, spec, cutoff)
            live = live_summary(conn, spec, cutoff)                 # same snapshot
            path = run / f"{spec.table}.parquet"
            write_parquet(path, cols, rows)
            ki = [cols.index(k) for k in spec.keys]
            tables.append({"table": spec.table, "file": path.name, "sha256": file_sha256(path),
                           "bytes": path.stat().st_size, "sql_count": live["rows"], "fetched": len(rows),
                           "key_cols": list(spec.keys), "key_hash": keys_hash([[r[i] for i in ki] for r in rows]),
                           "rows_hash": rows_hash(rows), "date_min": live["date_min"], "date_max": live["date_max"],
                           "data_mb": live["data_mb"], "where": spec.where})
    finally:
        conn.rollback()
        conn.isolation_level, conn.read_only = saved
    manifest = {"target": target, "cutoff": cutoff.isoformat(), "created_at": now.isoformat(), "tables": tables}
    manifest["check"] = verify_local(run, manifest)
    write_manifest(run, manifest)
    return run


def write_manifest(run: Path, manifest: dict) -> None:
    (run / "manifest.json").write_text(json.dumps(manifest, indent=1, default=str))


def read_manifest(run: Path) -> dict:
    return json.loads((Path(run) / "manifest.json").read_text())


def verify_copy(run: Path, manifest: dict) -> list[str]:
    """Problems with one copy of a run: missing file, sha256, Parquet row count or key hash."""
    problems = []
    for t in manifest["tables"]:
        path = Path(run) / t["file"]
        if not path.exists():
            problems.append(f"{path}: missing (iCloud may have evicted it: open the folder in Finder to download)")
            continue
        if file_sha256(path) != t["sha256"]:
            problems.append(f"{path}: sha256 differs from the manifest")
            continue
        rows = read_parquet(path)
        if len(rows) != t["sql_count"] or t["fetched"] != t["sql_count"]:
            problems.append(f"{path}: {len(rows)} rows in Parquet, {t['fetched']} fetched, {t['sql_count']} counted in SQL")
        if keys_hash([[r[k] for k in t["key_cols"]] for r in rows]) != t["key_hash"]:
            problems.append(f"{path}: primary keys read back differ from the ones exported")
    return problems


def verify_local(run: Path, manifest: dict) -> dict:
    problems = verify_copy(run, manifest)
    return {"passed": not problems, "problems": problems, "checked_at": utcnow().isoformat()}


def icloud_run(run: Path, manifest: dict, icloud: Path) -> Path:
    return Path(icloud) / manifest["target"] / Path(run).name


def copy_to_icloud(run: Path, icloud: Path = None) -> dict:
    """Copy a locally verified run to iCloud Drive and verify the copy. Records the result in both manifests."""
    icloud = Path(icloud or ICLOUD_DIR)
    manifest = read_manifest(run)
    if not manifest["check"]["passed"]:
        result = {"passed": False, "problems": ["local archive check failed: not copied"], "path": None}
    elif not icloud.parent.exists():
        result = {"passed": False, "problems": [f"iCloud Drive folder not found: {icloud.parent}"], "path": None}
    else:
        dest = icloud_run(run, manifest, icloud)
        dest.mkdir(parents=True, exist_ok=True)
        for t in manifest["tables"]:
            shutil.copy2(Path(run) / t["file"], dest / t["file"])
        problems = verify_copy(dest, manifest)
        result = {"passed": not problems, "problems": problems, "path": str(dest)}
    result["checked_at"] = utcnow().isoformat()
    manifest["icloud"] = result
    write_manifest(run, manifest)
    if result.get("path"):
        write_manifest(Path(result["path"]), manifest)
    return result


def check_both(run: Path, icloud: Path = None) -> list[str]:
    """Every problem with the local and the iCloud copy of a run (empty = both check out)."""
    run = Path(run)
    if not (run / "manifest.json").exists():
        return [f"{run}: no manifest.json (not an archive run)"]
    m = read_manifest(run)
    problems = [] if m.get("check", {}).get("passed") else ["the local check at export did not pass"]
    if m["target"] not in TARGETS:
        problems.append(f"unknown target {m['target']!r}")
    else:
        wheres = [s.where for s in TARGETS[m["target"]]]
        if [t["where"] for t in m["tables"]] != wheres:
            problems.append("manifest filter differs from this code's target definition")
    problems += [f"local: {p}" for p in verify_copy(run, m)]
    dest = icloud_run(run, m, Path(icloud or ICLOUD_DIR))
    if not (m.get("icloud") or {}).get("passed"):
        problems.append("the iCloud copy was never verified (export copies it once the local check passes)")
    problems += [f"iCloud: {p}" for p in verify_copy(dest, m)]
    return problems


# ── delete ─────────────────────────────────────────────────────────────────

def delete(conn, run: Path, confirm: bool = False, icloud: Path = None, now: datetime | None = None,
           out=print) -> int:
    """Dry run unless confirm. 0 = done (or dry run clean), 2 = refused."""
    run = Path(run)
    problems = check_both(run, icloud)
    m = read_manifest(run) if (run / "manifest.json").exists() else None
    if m and not problems:
        cutoff = date.fromisoformat(m["cutoff"])
        for spec, t in zip(TARGETS[m["target"]], m["tables"]):
            _, rows = select_rows(conn, spec, cutoff)
            if len(rows) != t["sql_count"] or rows_hash(rows) != t["rows_hash"]:
                problems.append(f"{spec.table}: Supabase now has {len(rows)} matching rows (archived {t['sql_count']}) "
                                "or their content changed since the export: export again")
        conn.rollback()
    if problems:
        out("REFUSED: nothing deleted.")
        for p in problems:
            out(f"  - {p}")
        return 2
    verb = "deleting" if confirm else "would delete (dry run)"
    for t in m["tables"]:
        out(f"{verb}: {t['table']}: {t['sql_count']:,} rows, {t['date_min']} -> {t['date_max']}, "
            f"~{t['data_mb']} MB of row data (plus its share of the indexes)")
    if not confirm:
        out("Dry run: nothing deleted. Both copies check out. Re-run with --confirm to delete.")
        return 0
    cutoff = date.fromisoformat(m["cutoff"])
    deleted = {}
    try:
        _delete_all(conn, run, m, cutoff, deleted, now)
    except RuntimeError as exc:
        out(f"REFUSED: {exc}. Nothing deleted.")
        return 2
    out(f"Deleted {deleted}; marker written (job_runs job '{config.ARCHIVE_MARKER_JOB}', target {m['target']}). "
        "Space comes back to the quota only after `vacuum`.")
    return 0


def _delete_all(conn, run: Path, m: dict, cutoff: date, deleted: dict, now) -> None:
    """One transaction: re-check content, delete exactly the archived keys, write the marker. Any mismatch rolls back."""
    with conn.transaction():
        for spec, t in zip(TARGETS[m["target"]], m["tables"]):
            cols, rows = select_rows(conn, spec, cutoff)
            if rows_hash(rows) != t["rows_hash"]:
                raise RuntimeError(f"{spec.table} changed during the delete; rolled back")
            ki = [cols.index(k) for k in spec.keys]
            n = _delete_keys(conn, spec, [[r[i] for i in ki] for r in rows])
            if n != t["sql_count"]:
                raise RuntimeError(f"{spec.table}: deleted {n}, archived {t['sql_count']}; rolled back")
            deleted[spec.table] = n
        now = now or utcnow()
        conn.execute(
            """insert into job_runs (sport, job, started_at, finished_at, status, rows_in, rows_out, meta)
               values (%s, %s, %s, %s, 'green', %s, %s, %s::jsonb)""",
            (config.SPORT, config.ARCHIVE_MARKER_JOB, now, now, sum(t["sql_count"] for t in m["tables"]),
             sum(deleted.values()),
             json.dumps({"target": m["target"], "cutoff": m["cutoff"], "run": run.name, "deleted": deleted,
                         "local": str(run), "icloud": m["icloud"]["path"],
                         "sha256": {t["table"]: t["sha256"] for t in m["tables"]}})))


def _delete_keys(conn, spec: Spec, keys: list[list]) -> int:
    if not keys:
        return 0
    cols = list(zip(*keys))
    arrays = [[str(v) for v in c] if ty in ("uuid", "date") else list(c) for c, ty in zip(cols, spec.key_types)]
    unnest = ", ".join(f"%s::{ty}[]" for ty in spec.key_types)
    match = " and ".join(f"t.{k} = k.{k}" for k in spec.keys)
    return conn.execute(f"delete from {spec.table} t using unnest({unnest}) as k({', '.join(spec.keys)}) where {match}",
                        arrays).rowcount


# ── vacuum ─────────────────────────────────────────────────────────────────

def vacuum(conn, tables=VACUUM_TABLES, confirm: bool = False, now: datetime | None = None, out=print) -> int:
    now = now or utcnow()
    et = now.astimezone(config.ET)
    bad = [t for t in tables if t not in VACUUM_TABLES]
    if bad:
        out(f"REFUSED: not an allowed table: {bad} (allowed: {', '.join(VACUUM_TABLES)})")
        return 2
    lo, hi = VACUUM_HOURS_ET
    if not lo <= et.hour < hi:
        out(f"REFUSED: it is {et:%H:%M} ET. VACUUM FULL locks each table while it rewrites it; run it between "
            f"{lo:02d}:00 and {hi:02d}:00 ET, when ingest is idle.")
        return 2
    running = conn.execute("select job, started_at from job_runs where status = 'running' and started_at > %s",
                           (now - timedelta(minutes=RUNNING_RECENT_MIN),)).fetchall()
    if running:
        out(f"REFUSED: worker job(s) running now: {', '.join(j for j, _ in running)}. Try again in a few minutes.")
        return 2
    size = _db_mb(conn)
    out(f"database {size:.1f} MB of {DB_CAP_MB} ({DB_CAP_MB - size:.1f} MB free)")
    code = 0
    for t in tables:
        if conn.execute("select to_regclass(%s)", (f"public.{t}",)).fetchone()[0] is None:
            out(f"  {t}: not in this database yet, skipped")
            continue
        tmb = _table_mb(conn, t)
        free = DB_CAP_MB - _db_mb(conn)
        if tmb + VACUUM_SAFETY_MB > free:
            out(f"  {t}: {tmb:.1f} MB; REFUSED: a rewrite needs ~{tmb:.1f} MB + {VACUUM_SAFETY_MB} MB margin and only "
                f"{free:.1f} MB is free. Delete archived rows first, or vacuum smaller tables first.")
            code = 2
            continue
        if not confirm:
            out(f"  {t}: {tmb:.1f} MB; would VACUUM FULL (needs ~{tmb:.1f} MB free, {free:.1f} MB is)")
            continue
        conn.execute("set lock_timeout = '30s'")
        conn.execute("set statement_timeout = '15min'")
        conn.execute(f"vacuum (full, analyze) {t}")
        out(f"  {t}: {tmb:.1f} MB -> {_table_mb(conn, t):.1f} MB")
    if not confirm:
        out("Dry run: nothing changed. Re-run with --confirm.")
    else:
        out(f"database now {_db_mb(conn):.1f} MB")
    return code


def _db_mb(conn) -> float:
    return float(conn.execute("select pg_database_size(current_database()) / 1e6").fetchone()[0])


def _table_mb(conn, table: str) -> float:
    return float(conn.execute("select pg_total_relation_size(%s::regclass) / 1e6", (table,)).fetchone()[0])


# ── the replay reads archived rows back ─────────────────────────────────────

_CACHE: dict = {}


def archive_rows(table: str, root: Path = None) -> list[dict]:
    """Every archived row of `table` under the archive folder (only runs whose local check passed), deduplicated
    by primary key. [] when there is no archive (the cloud)."""
    root = Path(root or config.ARCHIVE_DIR)
    runs = sorted(p.parent for p in root.glob(f"*/*/{table}.parquet")) if root.exists() else []
    stamp = tuple((str(r), (r / f"{table}.parquet").stat().st_mtime) for r in runs)
    hit = _CACHE.get((table, str(root)))
    if hit and hit[0] == stamp:
        return hit[1]
    out, seen = [], set()
    for run in runs:
        try:
            m = read_manifest(run)
        except (OSError, ValueError):
            continue
        if not m.get("check", {}).get("passed"):
            continue
        t = next((x for x in m["tables"] if x["table"] == table), None)
        if t is None:
            continue
        for row in read_parquet(run / t["file"]):
            k = tuple(str(row[c]) for c in t["key_cols"])
            if k not in seen:
                seen.add(k)
                out.append(row)
    _CACHE[(table, str(root))] = (stamp, out)
    return out


# ── CLI ────────────────────────────────────────────────────────────────────

def main(argv=None, conn=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("target", choices=list(TARGETS))
    e.add_argument("--cutoff", type=date.fromisoformat)
    e.add_argument("--no-icloud", action="store_true", help="local copy only (delete will refuse)")
    c = sub.add_parser("check")
    c.add_argument("run", type=Path)
    d = sub.add_parser("delete")
    d.add_argument("run", type=Path)
    d.add_argument("--confirm", action="store_true")
    v = sub.add_parser("vacuum")
    v.add_argument("--tables", default=",".join(VACUUM_TABLES))
    v.add_argument("--confirm", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "check":
        problems = check_both(a.run)
        print("both copies check out" if not problems else "PROBLEMS:\n  - " + "\n  - ".join(problems))
        return 0 if not problems else 2

    from .db import connect
    own = conn is None
    conn = conn or connect()
    try:
        if a.cmd == "export":
            cutoff = a.cutoff or default_cutoff(a.target, utcnow().astimezone(config.ET).date())
            run = export(conn, a.target, cutoff)
            m = read_manifest(run)
            for t in m["tables"]:
                print(f"{t['table']}: {t['sql_count']:,} rows before {cutoff} ({t['date_min']} -> {t['date_max']}), "
                      f"~{t['data_mb']} MB of row data -> {run / t['file']} ({t['bytes'] / 1e6:.1f} MB on disk)")
            if not m["check"]["passed"]:
                print("LOCAL CHECK FAILED:\n  - " + "\n  - ".join(m["check"]["problems"]))
                return 2
            print(f"local check passed: {run}")
            if a.no_icloud:
                print("not copied to iCloud (--no-icloud): delete will refuse this run")
                return 0
            r = copy_to_icloud(run)
            if not r["passed"]:
                print("ICLOUD COPY FAILED:\n  - " + "\n  - ".join(r["problems"]))
                return 2
            print(f"iCloud copy checked (sha256 match): {r['path']}")
            return 0
        if a.cmd == "delete":
            return delete(conn, a.run, confirm=a.confirm)
        if a.cmd == "vacuum":
            conn.autocommit = True                       # VACUUM can't run inside a transaction
            return vacuum(conn, [t.strip() for t in a.tables.split(",") if t.strip()], confirm=a.confirm)
    finally:
        if own:
            conn.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
