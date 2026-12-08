"""Card leg gate (edge = calibrated p - breakeven(venue price)), venue choice, market tiers and SAFE cards.

Regression (2026-12-07): slate.build() stores each book's over/under as a BARE American price, already filtered to the
main line. sleeper_gap.legs_for assumed a (line, price) pair and crashed the whole card ("'int' object is not
subscriptable") whenever a Sleeper .5 line mapped to a Kalshi strike. The first test builds the card from props in
exactly that shape, through legs_for and the gate.
"""

from datetime import timedelta

import pytest

from prop_worker import card, sleeper_gap
from test_card import D, H2H, SZN, TIP, prop, rows_for


# ── regression: real slate.build() shape through legs_for and the gate ────────

def test_card_from_build_shaped_props_runs_sleeper_gap_and_the_gate():
    # Sleeper REB over 6.5 at -120 / under -105 (bare ints, as slate.build() leaves them) + Kalshi 7+ at 62c/40c
    p = prop([7] * 10, stat="reb", sleeper=6.5, consensus=6.5, nv=0.6, kalshi=[(6.5, 0.62, 0.40)],
             slp_price=(-120, -105))
    assert p.books["sleeper"]["over"] == -120 and isinstance(p.books["sleeper"]["over"], int)
    cands, unmapped, rejected = sleeper_gap.legs_for(p, None)          # crashed before the fix
    assert {c["side"] for c in cands} == {"over", "under"} and unmapped == [] and rejected == []
    by = {c["side"]: c for c in cands}
    assert by["over"]["sleeper_price"] == -120 and by["over"]["breakeven"] == pytest.approx(120 / 220, abs=1e-4)
    rows, stats = rows_for(p)                                          # build_rows calls legs_for for every prop
    assert stats["sleeper_gap"]["candidates"] == 2
    (r,) = rows
    assert r.edge == pytest.approx(r.p - r.breakeven) and r.edge >= card.MIN_EDGE
    assert {c["venue"] for c in stats["candidates"]} == {"sleeper", "kalshi"}


def test_side_price_accepts_bare_price_and_main_line_pair():
    assert sleeper_gap.side_price({"line": 6.5, "over": -120}, "over") == -120
    assert sleeper_gap.side_price({"line": 6.5, "over": (6.5, -120)}, "over") == -120
    assert sleeper_gap.side_price({"line": 6.5, "over": (7.5, -120)}, "over") is None      # not the main line
    assert sleeper_gap.side_price({"line": 6.5, "over": None}, "over") is None


# ── breakevens ───────────────────────────────────────────────────────────────

def test_kalshi_breakeven_adds_the_taker_fee():
    assert sleeper_gap.kalshi_fee(0.50) == pytest.approx(0.0175)
    assert sleeper_gap.kalshi_breakeven(0.62) == pytest.approx(0.62 + 0.07 * 0.62 * 0.38)
    assert sleeper_gap.kalshi_breakeven(0) is None and sleeper_gap.kalshi_breakeven(1) is None
    assert sleeper_gap.breakeven("sleeper", -217) == pytest.approx(217 / 317)
    assert sleeper_gap.breakeven("kalshi", 0.5) == pytest.approx(0.5175)


def test_kalshi_max_price_is_the_last_cent_that_clears_min_edge():
    for p in (0.70, 0.80, 0.91):
        m = card.kalshi_max_price(p)
        assert p - sleeper_gap.kalshi_breakeven(m) >= card.MIN_EDGE - 1e-9
        assert p - sleeper_gap.kalshi_breakeven(round(m + 0.01, 2)) < card.MIN_EDGE


def test_min_edge_comes_from_model_yaml():
    from prop_worker import config
    assert card.MIN_EDGE == config.CARD_MIN_EDGE == 0.03


# ── the leg gate ─────────────────────────────────────────────────────────────

def test_heavy_favourite_price_kills_a_high_p_leg():
    # 3PM under 0.5 on a player who made one 3 in 2 of 10: p ~.66-.69, but Sleeper prices it -370 (breakeven .787)
    vals = [0, 0, 1, 0, 1, 0, 0, 0, 0, 0]
    rows, stats = rows_for(prop(vals, stat="fg3m", sleeper=0.5, consensus=0.5, nv=0.3, slp_price=(270, -370)))
    assert rows == [] and stats["below_edge"] == 1
    (c,) = stats["candidates"]
    assert c["verdict"] == "edge below min" and c["breakeven"] == pytest.approx(370 / 470, abs=1e-4) and c["edge"] < 0
    assert c["tier"] == 2 and c["tier_label"] == "PTS/3PM"
    # the same leg at -110 clears
    rows, _ = rows_for(prop(vals, stat="fg3m", sleeper=0.5, consensus=0.5, nv=0.3))
    assert len(rows) == 1 and rows[0].side == "under"


def test_no_sleeper_price_means_no_leg():
    rows, stats = rows_for(prop([8] * 15, sleeper=4.5, consensus=4.5, nv=0.8, slp_price=None))
    assert rows == [] and stats["no_price"] == 1
    assert stats["candidates"][0]["verdict"] == "no Sleeper price"


def test_kalshi_gate_includes_the_fee():
    # NO side p .70 at 66c: raw edge 4c, but breakeven 66c + 1.57c fee -> edge 2.4c < 3c -> nothing
    assert card.kalshi_reject(0.70, 0.66, 0.70 - sleeper_gap.kalshi_breakeven(0.66)) == "edge below min"
    assert card.kalshi_reject(0.75, 0.66, 0.75 - sleeper_gap.kalshi_breakeven(0.66)) is None
    assert card.kalshi_reject(0.95, 0.87, 0.95 - sleeper_gap.kalshi_breakeven(0.87)) == "price > 85c"


# ── SAFE cards: tiers, limits, EV and payout ─────────────────────────────────

def _row(pid, stat, game, edge, price=-110, p=None, side="over", line=4.5):
    be = sleeper_gap.implied(price)
    p = be + edge if p is None else p
    return card.Row(TIP, game, f"P{pid}", stat, "sleeper", side, line, p, player_id=pid, edge=p - be, breakeven=be,
                    slp_price=price)


def test_higher_tier_fills_the_card_before_3pm_and_pts():
    rows = [_row(1, "fg3m", "A@B", 0.20), _row(2, "pts", "C@D", 0.18),             # big edges, bottom tier
            _row(3, "reb", "E@F", 0.06), _row(4, "ast", "G@H", 0.05), _row(5, "pra", "I@J", 0.07)]
    (c3,) = card.build_cards(rows, sizes=(3,))
    assert [leg["stat"] for leg in c3["legs"]] == ["REB", "AST", "PRA"]           # tier 0, 0, then 1
    # with only two higher-tier legs, the best PTS/3PM leg takes the last slot
    (c3,) = card.build_cards(rows[:4], sizes=(3,))
    assert [leg["stat"] for leg in c3["legs"]] == ["REB", "AST", "3PM"]


def test_ra_is_top_tier():
    assert card.PRIORITY["ra"] == card.PRIORITY["reb"] == card.PRIORITY["ast"] == 0
    assert card.PRIORITY["pra"] == 1 and card.PRIORITY["pts"] == card.PRIORITY["fg3m"] == 2


def test_max_two_per_game_and_one_prop_per_player():
    rows = [_row(1, "reb", "A@B", 0.10), _row(2, "reb", "A@B", 0.09), _row(3, "ast", "A@B", 0.08),
            _row(1, "ast", "C@D", 0.07), _row(4, "reb", "C@D", 0.06)]
    (c3,) = card.build_cards(rows, sizes=(3,))
    legs = [(leg["player_id"], leg["game"]) for leg in c3["legs"]]
    assert legs == [(1, "A@B"), (2, "A@B"), (4, "C@D")]          # 3rd A@B leg skipped; P1's second prop skipped


def test_cards_share_no_legs_and_never_force_a_5_leg():
    rows = [_row(i, "reb", f"G{i}", 0.10) for i in range(1, 7)]   # 6 legs at -110 each
    c3, c5 = card.build_cards(rows)
    assert c3["status"] == "ok" and c5["status"] == "not enough legs"
    assert "only 3" in c5["reason"]
    assert not {leg["player_id"] for leg in c3["legs"]} & {leg["player_id"] for leg in c5["legs"]}


def test_card_rejected_below_185x_or_at_non_positive_ev():
    # three -500 legs: payout 1.2^3 = 1.728x < 1.85x -> rejected even though the model EV is positive
    rows = [_row(i, "reb", f"G{i}", 0.12, price=-500) for i in range(1, 4)]
    (c,) = card.build_cards(rows, sizes=(3,))
    assert c["status"] == "rejected" and "payout" in c["reason"] and c["ev"] > 0
    # payout fine, but the model says EV < 0 (p below breakeven can't pass the leg gate, but the card rule is separate)
    rows = [_row(i, "reb", f"G{i}", -0.02) for i in range(1, 4)]
    (c,) = card.build_cards(rows, sizes=(3,))
    assert c["status"] == "rejected" and "EV" in c["reason"] and c["payout"] >= 1.85
    # a good card: -110 x3 = 6.9x, p .62 each
    rows = [_row(i, "reb", f"G{i}", 0.10) for i in range(1, 4)]
    (c,) = card.build_cards(rows, sizes=(3,))
    assert c["status"] == "ok" and c["payout"] == pytest.approx((210 / 110) ** 3, abs=1e-3)
    assert c["ev"] == pytest.approx(c["p_joint"] * c["payout"] - 1, abs=1e-3)


def test_kalshi_rows_never_go_on_a_card():
    k = card.Row(TIP, "A@B", "K", "reb", "kalshi", "YES", 4.5, 0.9, 0.6, 0.8, player_id=9, edge=0.25, breakeven=0.62)
    cards = card.build_cards([k] + [_row(i, "reb", f"G{i}", 0.10) for i in range(1, 3)], sizes=(3,))
    assert cards[0]["status"] == "not enough legs"


def test_candidates_are_marked_when_their_leg_makes_a_card():
    rows, stats = rows_for(*[prop([8] * 15, sleeper=4.5, consensus=4.5, nv=0.8, name=f"N{i}", pid=i)
                             for i in range(1, 4)])
    for i, r in enumerate(rows):
        r.game = f"G{i}"                                      # three different games
    cards = card.build_cards(rows, sizes=(3,))
    card.mark_candidates(stats["candidates"], cards)
    assert cards[0]["status"] == "ok"
    assert [c["card"] for c in stats["candidates"]] == ["3-leg"] * 3


def test_started_props_produce_no_candidates():
    rows, stats = rows_for(prop([8] * 15, sleeper=4.5, consensus=4.5, nv=0.8), now=TIP + timedelta(minutes=1))
    assert rows == [] and stats["candidates"] == [] and stats["started"] == 1


def test_render_shows_breakeven_edge_and_cards():
    rows = [_row(i, "reb", f"G{i}", 0.10) for i in range(1, 4)]
    cards = card.build_cards(rows, sizes=(3,))
    text = card.render(rows, 0, slate=str(D), stats={"excluded_injured": 0, "started": 0, "stale": 0}, cards=cards)
    assert "edge = p - breakeven >= 0.03" in text and "SAFE CARDS" in text and "3-leg: OK" in text
    assert "slp -110" in text and "+10.0c" in text
    _ = SZN, H2H
