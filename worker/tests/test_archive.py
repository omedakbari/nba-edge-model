"""prop_worker.archive (docs/EDGE_V2_PLAN.md Phase 1.5): export -> local check -> iCloud copy + check -> delete only
when both copies and the live rows still match; the replay reads archived rows back unchanged; the PrizePicks flag
is refused until a verified archive exists; VACUUM FULL only in the quiet window with room to rewrite."""

from datetime import datetime, timedelta

import pytest

from prop_worker import archive, config, replay
from prop_worker.jobs import propline
from test_replay import TIP, PICK, _history, slate  # noqa: F401  (slate is a fixture)
from test_slate import D

CUT = D + timedelta(days=30)                       # everything in the fixture is older than this
QUIET = datetime(2026, 12, 2, 6, 30, tzinfo=config.ET)


def _snapshot(pg, gid, player, line, ticker, yes, no):
    pg.execute("""insert into kalshi_pick_snapshots (slate_date, pick_at, ticker, game_id, player_id, stat, line,
                                                     yes_ask, no_ask, fetched_at, last_seen_at)
                  values (%s, %s, %s, %s, %s, 'pts', %s, %s, %s, %s, %s)""",
               (D, PICK, ticker, gid, player, line, yes, no, PICK - timedelta(minutes=10), PICK))


def _gid(pg, player):
    return pg.execute("""select l.game_id from game_logs l join games g using (game_id)
                          where l.player_id = %s and g.game_date = %s""", (player, D)).fetchone()[0]


def _count(pg, table):
    return pg.execute(f"select count(*) from {table}").fetchone()[0]


def _export(pg, target, cutoff=CUT, icloud=True, now=None):
    run = archive.export(pg, target, cutoff, now=now)
    if icloud:
        assert archive.copy_to_icloud(run)["passed"]
    return run


def _replay(pg):
    """Replay rows and closing prices; close_src (intraday / history / archive) only says where a close was read."""
    close = [{k: v for k, v in r.items() if k != "close_src"} for r in replay.build_close(pg, D, D)]
    return replay.build(pg, D, D), sorted(close, key=lambda r: (r["player_id"], r["line"]))


@pytest.mark.parametrize("snap", [False, True])
def test_replay_is_identical_after_rows_move_to_the_archive(slate, pg, snap):
    """Opening prices (quote_history) and, when a game has no live quotes, its pick-time snapshot both come back
    from the archive. The replay uses a game's snapshot only when the game has no intraday quotes at all."""
    if snap:
        _snapshot(pg, _gid(pg, slate["c"]), slate["c"], 24.5, "TC", 0.58, 0.44)
        pg.commit()
    before = _replay(pg)
    kinds = {r["player_id"]: r["quote_kind"] for r in before[0]}
    assert kinds[slate["c"]] == ("archived" if snap else "opening") and kinds[slate["a"]] == "intraday"
    for target in ("quote_history", "snapshots"):
        run = _export(pg, target)
        assert archive.delete(pg, run, confirm=True, out=lambda *_: None) == 0
    assert _count(pg, "quote_history") == 0 and _count(pg, "kalshi_pick_snapshots") == 0
    archive._CACHE.clear()
    assert _replay(pg) == before                                   # nothing lost to the model
    markers = pg.execute("select meta->>'target', status from job_runs where job = 'db_archive' order by id").fetchall()
    assert markers == [("quote_history", "green"), ("snapshots", "green")]


def test_manifest_records_counts_hashes_dates_and_mb(slate, pg):
    run = _export(pg, "quote_history")
    m = archive.read_manifest(run)
    (t,) = m["tables"]
    assert t["sql_count"] == t["fetched"] == 2 and m["check"]["passed"] and m["icloud"]["passed"]
    assert t["date_min"] and t["date_max"] and t["data_mb"] >= 0 and len(t["sha256"]) == 64
    assert archive.check_both(run) == []


def test_multi_column_keys_game_logs(slate, pg):
    n = pg.execute("select count(*) from game_logs l join games g using (game_id) where g.game_date < %s",
                   (D,)).fetchone()[0]
    run = _export(pg, "game_logs", cutoff=D)
    assert archive.read_manifest(run)["tables"][0]["sql_count"] == n > 0
    assert archive.delete(pg, run, confirm=True, out=lambda *_: None) == 0
    assert pg.execute("select count(*) from game_logs l join games g using (game_id) where g.game_date < %s",
                      (D,)).fetchone()[0] == 0
    assert _count(pg, "game_logs") == 5                            # the slate night itself stays


# ── delete refuses ──────────────────────────────────────────────────────────

def test_dry_run_is_the_default_and_prints_what_it_would_delete(slate, pg):
    run = _export(pg, "quote_history")
    out = []
    assert archive.delete(pg, run, out=out.append) == 0
    assert _count(pg, "quote_history") == 2
    assert "would delete (dry run): quote_history: 2 rows" in out[0] and "MB" in out[0]
    assert "nothing deleted" in out[-1] and "--confirm" in out[-1]


def test_refuses_without_a_verified_icloud_copy(slate, pg):
    run = _export(pg, "quote_history", icloud=False)
    out = []
    assert archive.delete(pg, run, confirm=True, out=out.append) == 2
    assert out[0].startswith("REFUSED") and any("iCloud" in line for line in out)
    assert _count(pg, "quote_history") == 2


@pytest.mark.parametrize("where", ["local", "icloud"])
def test_refuses_when_either_copy_is_damaged(slate, pg, where):
    run = _export(pg, "quote_history")
    m = archive.read_manifest(run)
    path = (run if where == "local" else archive.icloud_run(run, m, archive.ICLOUD_DIR)) / "quote_history.parquet"
    path.write_bytes(path.read_bytes()[:-10] + b"0123456789")
    assert archive.delete(pg, run, confirm=True, out=lambda *_: None) == 2
    assert _count(pg, "quote_history") == 2


def test_refuses_when_icloud_file_is_missing(slate, pg):
    run = _export(pg, "quote_history")
    (archive.icloud_run(run, archive.read_manifest(run), archive.ICLOUD_DIR) / "quote_history.parquet").unlink()
    assert archive.check_both(run) and archive.delete(pg, run, confirm=True, out=lambda *_: None) == 2


@pytest.mark.parametrize("change", ["update", "insert"])
def test_refuses_when_supabase_rows_changed_since_export(slate, pg, change):
    run = _export(pg, "quote_history")
    if change == "update":
        pg.execute("update quote_history set close_over = 0.5 where player_id = %s", (slate["c"],))
    else:
        _history(pg, _gid(pg, slate["a"]), slate["a"], 30.5, 0.5, 0.5, 0.5, 0.5, PICK - timedelta(hours=3))
    pg.commit()
    out = []
    assert archive.delete(pg, run, confirm=True, out=out.append) == 2
    assert any("export again" in line for line in out) and _count(pg, "quote_history") == 2 + (change == "insert")


def test_icloud_folder_missing_fails_the_export_copy(slate, pg, monkeypatch, tmp_path):
    monkeypatch.setattr(archive, "ICLOUD_DIR", tmp_path / "no-icloud-drive" / "nba-edge-archive")
    run = archive.export(pg, "quote_history", CUT)
    r = archive.copy_to_icloud(run)
    assert not r["passed"] and "iCloud Drive folder not found" in r["problems"][0]


def test_archive_rows_skip_failed_runs_and_dedupe(slate, pg):
    run1 = _export(pg, "quote_history")
    _export(pg, "quote_history", now=datetime(2026, 12, 1, 9, tzinfo=config.ET))   # same rows archived twice
    assert len(archive.archive_rows("quote_history")) == 2
    m = archive.read_manifest(run1)
    m["check"]["passed"] = False
    archive.write_manifest(run1, m)
    archive._CACHE.clear()
    assert len(archive.archive_rows("quote_history")) == 2              # the second run still has them
    assert archive.archive_rows("kalshi_pick_snapshots") == []


# ── PrizePicks flag ─────────────────────────────────────────────────────────

def test_prizepicks_flag_is_refused_until_a_verified_archive_exists(slate, pg, monkeypatch):
    assert propline.ingest_books(pg) == (config.BOOK_QUOTE_BOOKS, [])              # flag off: unchanged
    monkeypatch.setattr(config, "DROP_PRIZEPICKS", True)
    books, warn = propline.ingest_books(pg)
    assert "prizepicks" in books and "refused" in warn[0]                         # no archive yet: refused
    pg.execute("""insert into quote_history (line_key, sport, venue, source, book, event_key, player_key, market, line,
                                             price_unit, open_over, close_over, opened_at, closed_at, rows_compacted)
                  values (gen_random_uuid(), 'nba', 'book', 'propline', 'prizepicks', 'ev', 'nba:1', 'player_points',
                          20.5, 'american', -110, -115, %s, %s, 3)""", (TIP - timedelta(hours=5), TIP))
    pg.commit()
    run = _export(pg, "prizepicks")
    assert propline.ingest_books(pg)[0] == config.BOOK_QUOTE_BOOKS                # archived, not yet deleted
    assert archive.delete(pg, run, confirm=True, out=lambda *_: None) == 0
    books, warn = propline.ingest_books(pg)
    assert "prizepicks" not in books and warn == [] and "pinnacle" in books
    assert _count(pg, "quote_history") == 2                                        # Kalshi rows untouched


def test_prune_never_deletes_archive_markers(pg):
    from prop_worker.jobs import prune
    old = datetime(2026, 8, 1, tzinfo=config.ET)
    for job in ("db_archive", "kalshi"):
        pg.execute("insert into job_runs (job, started_at, status) values (%s, %s, 'green')", (job, old))
    pg.commit()
    prune.prune(pg, datetime(2026, 12, 1, 12, tzinfo=config.ET))
    assert [r[0] for r in pg.execute("select job from job_runs where started_at = %s", (old,)).fetchall()] == ["db_archive"]


# ── vacuum ──────────────────────────────────────────────────────────────────

def _vac(pg, **kw):
    out = []
    pg.commit()
    pg.autocommit = True
    try:
        code = archive.vacuum(pg, out=out.append, **kw)
    finally:
        pg.autocommit = False
    return code, out


def test_vacuum_refuses_outside_4_to_10_am_et(pg):
    code, out = _vac(pg, now=datetime(2026, 12, 2, 15, 0, tzinfo=config.ET), confirm=True)
    assert code == 2 and "15:00 ET" in out[0] and "04:00 and 10:00" in out[0]


def test_vacuum_refuses_while_a_job_is_running(pg):
    pg.execute("insert into job_runs (job, started_at, status) values ('kalshi', %s, 'running')",
               (QUIET - timedelta(minutes=5),))
    code, out = _vac(pg, now=QUIET, confirm=True)
    assert code == 2 and "kalshi" in out[0]


def test_vacuum_dry_run_then_confirm(pg):
    code, out = _vac(pg, now=QUIET, tables=["kalshi_pick_snapshots"])
    assert code == 0 and "would VACUUM FULL" in out[1] and "Dry run" in out[-1]
    code, out = _vac(pg, now=QUIET, tables=["kalshi_pick_snapshots"], confirm=True)
    assert code == 0 and "->" in out[1] and out[-1].startswith("database now")


def test_vacuum_refuses_a_table_it_has_no_room_to_rewrite(pg, monkeypatch):
    monkeypatch.setattr(archive, "DB_CAP_MB", 1)                     # quota smaller than the test database
    code, out = _vac(pg, now=QUIET, tables=["game_logs"], confirm=True)
    assert code == 2 and "REFUSED" in out[1] and "free" in out[1]


def test_vacuum_only_known_tables(pg):
    code, out = _vac(pg, now=QUIET, tables=["bets; drop table bets"], confirm=True)
    assert code == 2 and "not an allowed table" in out[0]


# ── hashing ─────────────────────────────────────────────────────────────────

def test_row_hash_is_order_independent_and_content_sensitive():
    a = [(1, "x", None), (2, "y", 0.5)]
    assert archive.rows_hash(a) == archive.rows_hash(list(reversed(a)))
    assert archive.rows_hash(a) != archive.rows_hash([(1, "x", None), (2, "y", 0.6)])
