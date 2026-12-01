"""box_refresh: the nightly re-downloads last night's ESPN box scores before validate (DECISIONS.md D23).

Regression for nightly run 46533563021 (2026-11-30): validate went red on 11-29 because the stored ESPN
rows were the first copy (Mike Conley ast 1, Mohamed Diawara blk 0) while ESPN and PropLine had since
corrected them (0 and 1). Same LAC@SA 2026-11-19 fixture as test_validate_severity: Kris Dunn's rebounds are
stored as 3 and ESPN later says 2 (reb is a headline stat, so a mismatch on it is red, like Conley's ast).
"""

from datetime import date

from jobkit import run as _run
from prop_worker import bets, nightly
from prop_worker.jobs import boxscores, validate
from test_validate_severity import ALL, NEXT_NIGHTLY, NIGHTLY, _espn, _ingest, _net, _pid, _stored

D = date(2026, 11, 19)


def _refresh(pg, summary, now=NIGHTLY):
    return _run(pg, _net(summary), "box_refresh", boxscores.refresh_run, now=now)


def _validate(pg, summary):
    return _run(pg, _net(summary), "validate", validate.run, now=NIGHTLY, propline_key="k", players=ALL)


def test_espn_correction_is_saved_and_regraded_before_validate(pg):
    _ingest(pg, _espn(reb=3, dreb=3))                            # first copy: 3 rebounds
    pid = _pid(pg, "Kris Dunn")
    over = bets.add_bet(pg, slate_date=D, player_id=pid, stat="reb", side="over", line=2.5, source="own")
    bets.grade_pending(pg, D, now=NIGHTLY)
    assert pg.execute("select result from bets where id = %s", (over,)).fetchone()[0] == "win"

    out = _refresh(pg, _espn())                                  # ESPN now says 2 (PropLine agrees)
    assert out.status == "green" and out.red_reasons == []
    assert _stored(pg, "Kris Dunn", "reb") == 2 and _stored(pg, "Kris Dunn", "dreb") == 2
    assert pg.execute("select result, actual_value from bets where id = %s", (over,)).fetchone() == ("loss", 2)
    assert out.warnings == [f"ESPN corrected Kris Dunn (LAC) on 2026-11-19: reb 3 -> 2, dreb 3 -> 2; "
                            f"1 bet(s) regraded (bet {over} win->loss)"]
    assert out.meta["corrections"][0]["changes"] == {"reb": [3, 2], "dreb": [3, 2]}

    v = _validate(pg, _espn())                                   # PropLine has the corrected box score
    assert v.status == "green" and v.meta["mismatch_severity"] == "green" and v.red_reasons == []


def test_without_the_refresh_validate_is_red(pg):
    """What happened on 11-30: the stale copy against PropLine's corrected numbers."""
    _ingest(pg, _espn(reb=3, dreb=3))
    v = _validate(pg, _espn())
    assert v.status == "red" and "Kris Dunn (LAC): reb ESPN 3 vs PropLine 2.0" in v.red_reasons[0]


def test_espn_still_disagreeing_with_propline_stays_red(pg):
    _ingest(pg, _espn(reb=3, dreb=3))
    out = _refresh(pg, _espn(reb=3, dreb=3))                     # ESPN unchanged: nothing to correct
    assert out.status == "green" and out.warnings == [] and out.meta["corrections"] == []
    v = _validate(pg, _espn())
    assert v.status == "red"


def test_no_change_writes_nothing(pg):
    _ingest(pg, _espn())
    before = pg.execute("select max(fetched_at), count(*) from game_logs").fetchone()
    out = _refresh(pg, _espn(), now=NEXT_NIGHTLY.replace(day=20, hour=9))
    assert out.status == "green" and out.rows_out > 0 and out.warnings == []
    assert pg.execute("select max(fetched_at), count(*) from game_logs").fetchone() == before


def test_nba_edge_db_rows_are_never_overwritten(pg):
    _ingest(pg, _espn(reb=3, dreb=3))
    pg.execute("""update game_logs set source = 'nba_edge_db'
                  where player_id = (select player_id from players where full_name = 'Kris Dunn')""")
    out = _refresh(pg, _espn())
    assert out.meta["corrections"] == [] and _stored(pg, "Kris Dunn", "reb") == 3


def test_open_recheck_for_a_corrected_cell_is_settled(pg):
    _ingest(pg, _espn(reb=3, dreb=3))
    assert _validate(pg, _espn()).meta["rechecks_queued"] >= 1   # an earlier run queued it
    _refresh(pg, _espn())                                        # a later refresh of 11-19 finds ESPN corrected
    row = pg.execute("select outcome, espn_value, checked_at is not null from validate_rechecks "
                     "where stat = 'reb'").fetchone()
    assert row == ("updated", 2, True)
    again = _run(pg, _net(_espn()), "validate", validate.run, now=NEXT_NIGHTLY, propline_key="k", players=ALL)
    assert not [r for r in again.meta["rechecks"] if r["stat"] == "reb"]   # not reported twice


def test_nightly_order_refresh_after_boxscores_before_validate():
    order = list(nightly.JOBS)
    assert order.index("boxscores") < order.index("box_refresh") < order.index("validate")
    assert order.index("pick_snapshots") < order.index("prune")
    assert "box_refresh" in nightly.NIGHTLY_ONLY
