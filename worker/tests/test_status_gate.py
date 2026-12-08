"""prop_worker.status: a game day is green only if its ingest jobs AND the nightly that finishes it are all green."""

from datetime import date

from prop_worker import nightly, status

D = date


def ingest(day, bad=0, game_day=True, jobs=("rosters", "schedule", "boxscores", "injuries", "kalshi", "propline")):
    return [(day, j, 64, bad if j == "propline" else 0, game_day) for j in jobs]


def night(slate, covers, jobs=status.NIGHTLY_JOBS, red=()):
    batch = f"{slate}T18:30"
    return [(j, "red" if j in red else "green", batch, str(covers) if j in ("box_refresh", "validate") else None, slate)
            for j in jobs]


def test_nightly_job_list_matches_nightly_module():
    assert status.NIGHTLY_JOBS == nightly.NIGHTLY_ONLY


def test_day_needs_its_own_nightly():
    days = ingest(D(2026, 12, 5)) + ingest(D(2026, 12, 6)) + ingest(D(2026, 12, 7))
    n = night(D(2026, 12, 6), D(2026, 12, 5))                          # 12-06 morning nightly finishes 12-05
    v = {x["slate"]: x for x in status.day_verdicts(days, n, today=D(2026, 12, 8))}
    assert v[D(2026, 12, 5)]["verdict"] == "ALL GREEN"
    assert v[D(2026, 12, 6)]["verdict"] == "NO NIGHTLY" and "validate" in v[D(2026, 12, 6)]["missing"]
    assert v[D(2026, 12, 7)]["verdict"] == "PENDING"                   # its nightly runs on 12-08: not due yet


def test_gate_counts_only_days_with_a_green_nightly():
    days = sum((ingest(D(2026, 12, d)) for d in (3, 4, 5, 6, 7)), [])
    n = sum((night(D(2026, 12, d + 1), D(2026, 12, d)) for d in (3, 4, 5)), [])
    v = status.day_verdicts(days, n, today=D(2026, 12, 7))
    # 12-07 PENDING (skipped), 12-06 nightly not run yet but due today -> PENDING too, then 12-05, 12-04, 12-03 green
    assert [x["verdict"] for x in v][:2] == ["PENDING", "PENDING"]
    assert status.gate_count(v) == 3


def test_red_ingest_red_nightly_and_off_days():
    days = ingest(D(2026, 12, 3), bad=1) + ingest(D(2026, 12, 4)) + ingest(D(2026, 12, 5), game_day=False) \
        + ingest(D(2026, 12, 6))
    n = night(D(2026, 12, 4), D(2026, 12, 3)) + night(D(2026, 12, 5), D(2026, 12, 4), red=("validate",)) \
        + night(D(2026, 12, 6), D(2026, 12, 5)) + night(D(2026, 12, 7), D(2026, 12, 6))
    v = {x["slate"]: x for x in status.day_verdicts(days, n, today=D(2026, 12, 8))}
    assert v[D(2026, 12, 3)]["verdict"] == "HAS RED" and v[D(2026, 12, 4)]["verdict"] == "NIGHTLY RED"
    assert v[D(2026, 12, 6)]["verdict"] == "ALL GREEN"
    assert status.gate_count(sorted(v.values(), key=lambda x: x["slate"], reverse=True)) == 1   # off day 12-05 skipped


def test_jobs_added_later_are_not_required_retroactively():
    old = ("validate", "pick_snapshots", "prune", "grade", "bets")
    days = ingest(D(2026, 11, 29)) + ingest(D(2026, 11, 30))
    n = night(D(2026, 11, 30), D(2026, 11, 29), jobs=old) + night(D(2026, 12, 1), D(2026, 11, 30))
    v = {x["slate"]: x for x in status.day_verdicts(days, n, today=D(2026, 12, 7))}
    assert v[D(2026, 11, 29)]["verdict"] == "ALL GREEN"                # box_refresh didn't exist yet
    assert v[D(2026, 11, 30)]["verdict"] == "ALL GREEN"


def test_render_prints_the_gate_line():
    days = ingest(D(2026, 12, 5))
    text = status.render([], days, 236.0, [], night(D(2026, 12, 6), D(2026, 12, 5)), today=D(2026, 12, 7))
    assert "2026-12-05  game day  ALL GREEN" in text and "Phase 2 gate: 1 consecutive" in text
