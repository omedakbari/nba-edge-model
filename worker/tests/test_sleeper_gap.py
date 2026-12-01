"""Phase 2 Sleeper vs Kalshi gaps (docs/EDGE_V2_PLAN.md, DECISIONS.md D34-D36): mapping, fair p, breakeven, gap,
card rules, ledger rows, the pick-time Sleeper archive job and the no-lookahead backtest."""

from datetime import timedelta

import pytest

from jobkit import run, seed_players
from prop_worker import archive, bets, card, config, nightly, sleeper_gap as G
from prop_worker.jobs import sleeper_snapshots
from test_card import prop, rows_for
from test_replay import PICK, TIP, slate  # noqa: F401  (fixture)
from test_slate import D

CFG = {"max_spread": 0.06, "min_gap": 0.02, "payouts": {}, "payouts_as_of": None}
AFTER = TIP + timedelta(hours=3)


# ── maths ───────────────────────────────────────────────────────────────────

def test_breakeven_from_american_price():
    assert G.implied(-145) == pytest.approx(145 / 245)                 # 0.5918
    assert G.implied(107) == pytest.approx(100 / 207)                  # 0.4831
    assert G.implied(-100) == G.implied(100) == pytest.approx(0.5)
    assert G.implied(None) is None and G.implied(0) is None and G.implied(50) is None


def test_card_payout_table_is_optional_and_flagged_when_old():
    assert G.card_breakevens({}) == {}
    assert G.card_breakevens({2: 3.0, 3: 6.0}) == {2: pytest.approx(3 ** -0.5, abs=1e-4), 3: pytest.approx(6 ** (-1 / 3), abs=1e-4)}
    assert G.payouts_stale(None, D, {}) is None
    assert "no payouts_as_of" in G.payouts_stale(None, D, {2: 3.0})
    assert G.payouts_stale(str(D - timedelta(days=10)), D, {2: 3.0}) is None
    assert "31 days old" in G.payouts_stale(str(D - timedelta(days=31)), D, {2: 3.0})


@pytest.mark.parametrize("line,stat,strikes,reason", [
    (6.5, "ra", [{"line": 6.5}], "Kalshi doesn't list ra"),
    (6.0, "reb", [{"line": 6.5}], "whole-number line 6"),
    (6.5, "reb", [{"line": 7.5}], "no Kalshi strike 7+ for this player"),
])
def test_unmapped_legs_name_the_reason(line, stat, strikes, reason):
    k, why = G.map_strike(line, stat, strikes)
    assert k is None and why.startswith(reason)


def test_sleeper_x5_maps_to_kalshi_strike_x_plus_1():
    k, why = G.map_strike(6.5, "reb", [{"line": 5.5}, {"line": 6.5, "ticker": "T7"}])
    assert why is None and k["ticker"] == "T7"


def test_fair_p_needs_a_fresh_tight_two_sided_quote():
    seen = TIP - timedelta(hours=1)
    k = {"yes_ask": 0.62, "no_ask": 0.40, "seen": seen}
    assert G.fair_side(k, "over", None, 0.06) == (pytest.approx(0.61), None, 0.02)
    assert G.fair_side(k, "under", None, 0.06)[0] == pytest.approx(0.39)
    assert G.fair_side(k, "over", seen + timedelta(minutes=1), 0.06)[1] == "stale Kalshi quote"
    assert G.fair_side({**k, "no_ask": 0.48}, "over", None, 0.06)[1].startswith("wide Kalshi spread 10c")
    assert G.fair_side({**k, "yes_ask": 0.0, "no_ask": 1.0}, "over", None, 0.06)[1].startswith("empty Kalshi book")


def _gap_prop(**kw):
    p = prop([7] * 10, stat="reb", sleeper=6.5, kalshi=[(6.5, 0.62, 0.40)], **kw)
    p.books["sleeper"]["over"], p.books["sleeper"]["under"] = (6.5, -120), (6.5, -105)
    return p


def test_legs_for_scores_both_sides():
    cands, unmapped, rejected = G.legs_for(_gap_prop(), None, CFG)
    by = {c["side"]: c for c in cands}
    assert by["over"]["breakeven"] == pytest.approx(120 / 220, abs=1e-4)
    assert by["over"]["fair"] == pytest.approx(0.61) and by["over"]["gap"] == pytest.approx(0.61 - 120 / 220, abs=1e-4)
    assert by["under"]["gap"] < 0 and unmapped == [] and rejected == []
    assert by["over"]["strike"] == 7 and by["over"]["sleeper_price"] == -120


def _c(player, game, gap, stat="reb", side="over"):
    return {"player": f"P{player}", "player_id": player, "game_id": game, "gap": gap, "stat": stat, "side": side}


def test_select_min_gap_one_prop_per_player_two_per_game():
    cands = [_c(1, 10, 0.05), _c(1, 10, 0.08, stat="ast"), _c(2, 10, 0.04), _c(3, 10, 0.03), _c(4, 11, 0.019),
             _c(5, 11, 0.021)]
    shown = G.select(cands, 0.02)
    assert [(c["player_id"], c["stat"]) for c in shown] == [(1, "ast"), (2, "reb"), (5, "reb")]


# ── card and ledger ─────────────────────────────────────────────────────────

def test_card_shows_the_gap_block_and_skips_injured_players():
    ok = _gap_prop()
    hurt = _gap_prop(name="Kevin Durant", injury={"code": "Q", "status": "Questionable", "source": "official"})
    hurt.player_id = 2
    _, stats = rows_for(ok, hurt)
    g = stats["sleeper_gap"]
    assert [(c["player"], c["side"]) for c in g["shown"]] == [("Devin Booker", "over")]
    assert g["candidates"] == 2                                     # the injured player never got scored
    text = "\n".join(card.gap_lines(g))
    assert "SLEEPER GAPS" in text and "Devin Booker" in text and "+6.5c" in text
    assert card.to_dict([], 0, slate=str(D), stats={"excluded_injured": 0}, gaps=g)["sleeper_gaps"]["shown"][0]["stat"] == "REB"


def test_gap_and_card_leg_on_the_same_pick_share_one_ledger_row():
    g = card.gap_rows([{**G.legs_for(_gap_prop(), None, CFG)[0][0], "player_id": 1}])
    c = card.Row(None, "x", "Devin Booker", "reb", "sleeper", "over", 6.5, 0.66, flags=["on the line"], player_id=1)
    other = card.Row(None, "x", "Devin Booker", "pts", "sleeper", "under", 20.5, 0.64, player_id=1)
    merged = card.merge_for_ledger([c, other], g)
    assert len(merged) == 2 and merged[0] is other
    assert merged[1].p == pytest.approx(0.61) and "card_p=0.6600" in merged[1].flags and "on the line" in merged[1].flags


def test_gap_legs_are_logged_with_fair_p_and_the_gap_in_the_note(pg):
    seed_players(pg, [(1, "Devin Booker", "PHX")])
    pid = pg.execute("select player_id from players where full_name = 'Devin Booker'").fetchone()[0]
    leg = {**G.legs_for(_gap_prop(), None, CFG)[0][0], "player_id": pid, "tip": AFTER + timedelta(days=30)}
    bets.log_card(pg, D, card.gap_rows([leg]), now=TIP)
    p, note, platform = pg.execute("select p_at_placement, note, platform from bets").fetchone()
    assert float(p) == pytest.approx(0.61) and platform == "sleeper"
    assert "sleeper gap" in note and "gap=0.0645" in note and "breakeven=0.5455" in note and "mid=0.6100" in note


# ── pick-time Sleeper archive (nightly) ─────────────────────────────────────

def _sleeper(pg, gid, player, line, over, under, fetched, seen):
    for side, price in (("over", over), ("under", under)):
        qid = pg.execute("""insert into book_quotes (source, book, event_id, game_id, player_key, player_id, market, stat,
                                                     line_type, line, side, price_american, fetched_at)
                            values ('propline', 'sleeper', 'e1', %s, %s, %s, 'player_points', 'pts', 'main', %s, %s, %s, %s)
                            returning id""", (gid, f"nba:{player}", player, line, side, price, fetched)).fetchone()[0]
        pg.execute("update book_quotes set last_seen_at = %s where id = %s", (seen, qid))   # what ingest does while it holds


def _sleeper_history(pg, gid, player, line, over, under, opened, closed, close=None, rows=2):
    """close=None: Sleeper never repriced (close == open, one row per side)."""
    c_over, c_under = close or (over, under)
    pg.execute("""insert into quote_history (line_key, sport, venue, source, book, event_key, player_key, market, line,
                                             game_id, player_id, stat, price_unit, open_over, open_under, close_over,
                                             close_under, opened_at, closed_at, rows_compacted)
                  values (gen_random_uuid(), 'nba', 'book', 'propline', 'sleeper', 'e1', %s, 'player_points', %s, %s, %s,
                          'pts', 'american', %s, %s, %s, %s, %s, %s, %s)""",
               (f"nba:{player}", line, gid, player, over, under, c_over, c_under, opened, closed, rows))


def _gid(pg, player):
    return pg.execute("""select l.game_id from game_logs l join games g using (game_id)
                         where l.player_id = %s and g.game_date = %s""", (player, D)).fetchone()[0]


@pytest.fixture
def gaps(slate, pg):
    """A: live Sleeper quote at pick (+ a post-pick reprice that must be ignored). C: only the compacted opening line.
    D: a Sleeper line that was gone before pick. B: a whole-number Sleeper line."""
    a, b, c, d4 = slate["a"], slate["b"], slate["c"], slate["d"]
    _sleeper(pg, _gid(pg, a), a, 24.5, -120, -105, PICK - timedelta(hours=1), PICK - timedelta(minutes=5))
    _sleeper(pg, _gid(pg, a), a, 24.5, -300, 220, PICK + timedelta(minutes=10), PICK + timedelta(minutes=20))
    _sleeper(pg, _gid(pg, b), b, 25.0, -110, -110, PICK - timedelta(hours=1), PICK)
    _sleeper_history(pg, _gid(pg, c), c, 24.5, -110, -110, PICK - timedelta(hours=3), TIP)
    _sleeper_history(pg, _gid(pg, d4), d4, 24.5, -110, -110, PICK - timedelta(hours=5), PICK - timedelta(hours=1))
    pg.commit()
    return slate


def _bt(pg):
    return {(r["player_id"], r["side"]): r for r in G.backtest(pg, D, D, CFG)}


def test_backtest_uses_only_what_was_known_at_pick(gaps, pg):
    r = _bt(pg)
    a, c = gaps["a"], gaps["c"]
    assert r[(a, "over")]["slp_kind"] == "intraday" and r[(a, "over")]["slp_price"] == -120      # not the post-pick -300
    assert r[(a, "over")]["fair"] == pytest.approx(0.59) and r[(a, "over")]["gap"] == pytest.approx(0.59 - 120 / 220, abs=1e-4)
    assert r[(a, "over")]["outcome"] == 0 and r[(a, "under")]["outcome"] == 1                       # A scored 20
    assert r[(c, "over")]["slp_kind"] == "opening" and r[(c, "over")]["k_kind"] == "opening"
    assert r[(c, "over")]["outcome"] == 1 and r[(c, "over")]["nv_slp"] == pytest.approx(0.5)
    assert (gaps["d"], "over") not in r                                                            # line gone before pick
    assert r[(gaps["b"], "over")]["reject"].startswith("whole-number line 25") and r[(gaps["b"], "over")]["fair"] is None


def test_backtest_never_scores_an_opening_price_sleeper_repriced_before_tip(slate, pg):
    """The opening price is the pick-time price only if Sleeper never repriced the line. Otherwise the bettable
    price at pick is unknown: kept with a reason, never scored (D35 update)."""
    c = slate["c"]
    _sleeper_history(pg, _gid(pg, c), c, 24.5, -110, -110, PICK - timedelta(hours=3), TIP, close=(-160, 130), rows=12)
    pg.commit()
    r = _bt(pg)
    assert r[(c, "over")]["slp_kind"] == "opening_repriced" and r[(c, "over")]["fair"] is None
    assert r[(c, "over")]["reject"] == "Sleeper repriced before tip: pick-time price unknown"
    assert r[(c, "over")]["gap"] is None


def test_snapshot_job_is_off_until_enabled(pg):
    out = run(pg, None, "sleeper_snapshots", sleeper_snapshots.run, now=AFTER)
    assert out.status == "green", out.red_reasons
    assert out.rows_in == 0 and not config.SLEEPER_SNAPSHOTS_ENABLED


def test_snapshot_job_red_when_table_missing(pg, monkeypatch):
    monkeypatch.setattr(config, "SLEEPER_SNAPSHOTS_ENABLED", True)
    pg.execute("drop table sleeper_pick_snapshots")
    pg.commit()
    out = run(pg, None, "sleeper_snapshots", sleeper_snapshots.run, now=AFTER)
    assert out.status == "red" and "012_sleeper_pick_snapshots" in out.red_reasons[0]


def test_snapshot_then_prune_then_archive_keeps_the_backtest_identical(gaps, pg, monkeypatch):
    monkeypatch.setattr(config, "SLEEPER_SNAPSHOTS_ENABLED", True)
    out = run(pg, None, "sleeper_snapshots", sleeper_snapshots.run, now=AFTER)
    assert out.status == "green" and out.rows_out == 4                    # A (2 sides) + B (2 sides) at pick
    assert run(pg, None, "sleeper_snapshots", sleeper_snapshots.run, now=AFTER).rows_out == 0     # idempotent
    before = _bt(pg)
    pg.execute("delete from book_quotes where book = 'sleeper'")           # what prune does after 2 days
    pg.commit()
    after = _bt(pg)
    assert after[(gaps["a"], "over")]["slp_kind"] == "archived"
    strip = lambda r: {k: v for k, v in r.items() if k != "slp_kind"}     # noqa: E731
    assert {k: strip(v) for k, v in after.items()} == {k: strip(v) for k, v in before.items()}
    run_dir = archive.export(pg, "sleeper_snapshots", D + timedelta(days=30))
    assert archive.copy_to_icloud(run_dir)["passed"]
    assert archive.delete(pg, run_dir, confirm=True, out=lambda *_: None) == 0
    archive._CACHE.clear()
    assert _bt(pg) == after                                                # read back from the Parquet archive


def test_nightly_archives_sleeper_before_prune():
    order = list(nightly.JOBS)
    assert order.index("sleeper_snapshots") < order.index("prune")
    assert "sleeper_snapshots" in nightly.NIGHTLY_ONLY
