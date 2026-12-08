"""sleeper_gap: Sleeper legs whose Kalshi price says they beat their breakeven (docs/EDGE_V2_PLAN.md Phase 2, D34-D36).

Idea: Sleeper's lines and prices are set by the app and move slowly; Kalshi's are set by traders and move fast.
When the Kalshi price for the same outcome is above what the Sleeper pick needs to break even, the leg is a
candidate. No model: only data we already collect.

Mapping   Sleeper `X.5` on stat s  <->  the Kalshi strike `s >= X+1`, which our tables store with the same line
          value X.5 on the same game, player and stat. Only stats Kalshi lists (config.KALSHI_SERIES). Never guessed:
          a whole-number Sleeper line (a push is possible), a stat Kalshi doesn't list, or no strike at that line
          is listed as unmapped with the reason.
Fair p    Kalshi mid for the side (over = YES, under = NO), used only when the quote is fresh (seen within
          STALE_MIN of the newest quote on the slate, the card's rule) and the spread is tight:
          yes_ask + no_ask - 1 <= sleeper_gap.max_spread. An empty book (an ask of 0 or 1) is not a price.
Breakeven each Sleeper pick's own price: PropLine lists Sleeper per side in American odds; breakeven = the price's
          implied probability. Optional comparison, Omed's card payouts (config sleeper_gap.payouts):
          per-leg breakeven = payout ** (-1 / legs), flagged when the table is older than 30 days.
Gap       fair p - breakeven. Shown when >= sleeper_gap.min_gap. Card rules: no OUT/D/Q/GTD player (the card's
          stricter-of-two injury rule runs first), one prop per player (best gap), at most 2 legs per game.
"""

from __future__ import annotations

from datetime import date

from . import config

STALE_MIN = 45
KALSHI_STATS = frozenset(config.KALSHI_SERIES.values())
PAYOUTS_MAX_AGE_DAYS = 30
MAX_PER_GAME = 2


def implied(american) -> float | None:
    """Breakeven probability of an American price (-145 -> 0.5918, +107 -> 0.4831)."""
    if american is None:
        return None
    a = float(american)
    if a == 0 or -100 < a < 100:
        return None                                   # not a valid American price
    return -a / (-a + 100) if a < 0 else 100 / (a + 100)


def side_price(slp: dict | None, side: str):
    """The American price of one side of a book quote at its main line, or None. slate.build() stores the bare price,
    already filtered to the main line; a (line, price) pair (older callers, tests) must sit at the main line."""
    quote = (slp or {}).get(side)
    if not quote:
        return None
    if isinstance(quote, (tuple, list)):
        if slp.get("line") is None or float(quote[0]) != float(slp["line"]):
            return None
        return quote[1]
    return quote


def kalshi_fee(price: float) -> float:
    """Kalshi taker fee per contract at price P (dollars): config.KALSHI_TAKER_FEE * P * (1 - P)."""
    return config.KALSHI_TAKER_FEE * price * (1 - price)


def kalshi_breakeven(price) -> float | None:
    """What a Kalshi contract bought at `price` must win to break even after the taker fee: price + fee."""
    if price is None:
        return None
    p = float(price)
    if not 0 < p < 1:
        return None                                   # an empty book (0 or 1) is not a price
    return p + kalshi_fee(p)


def breakeven(venue: str, price) -> float | None:
    """Per-leg breakeven for the card's leg gate: Sleeper = the pick's own price (implied), Kalshi = ask + fee."""
    if venue == "sleeper":
        return implied(price)
    if venue == "kalshi":
        return kalshi_breakeven(price)
    raise ValueError(f"unknown venue {venue!r}")


def card_breakevens(payouts: dict[int, float]) -> dict[int, float]:
    """{legs: per-leg breakeven} from Omed's Sleeper card payouts: payout ** (-1 / legs)."""
    return {n: round(x ** (-1 / n), 4) for n, x in sorted(payouts.items())}


def payouts_stale(as_of: str | None, today: date, payouts: dict) -> str | None:
    if not payouts:
        return None
    if not as_of:
        return "sleeper_gap.payouts has no payouts_as_of date"
    age = (today - date.fromisoformat(as_of[:10])).days
    return f"sleeper_gap.payouts is {age} days old (> {PAYOUTS_MAX_AGE_DAYS}): re-check the Sleeper app" \
        if age > PAYOUTS_MAX_AGE_DAYS else None


def map_strike(line: float, stat: str, strikes: list[dict]) -> tuple[dict | None, str | None]:
    """(the Kalshi strike for this Sleeper line, None) or (None, why it is unmapped)."""
    if stat not in KALSHI_STATS:
        return None, f"Kalshi doesn't list {stat}"
    if float(line) % 1 != 0.5:
        return None, f"whole-number line {line:g}: a push is possible, no Kalshi strike matches"
    hit = next((k for k in strikes if float(k["line"]) == float(line)), None)
    if hit is None:
        return None, f"no Kalshi strike {int(line + 0.5)}+ for this player"
    return hit, None


def fair_side(strike: dict, side: str, fresh_after, max_spread: float) -> tuple[float | None, str | None, float | None]:
    """(fair p for the Sleeper side, why rejected, spread)."""
    ya, na = strike.get("yes_ask"), strike.get("no_ask")
    if fresh_after is not None and strike.get("seen") and strike["seen"] < fresh_after:
        return None, "stale Kalshi quote", None
    if ya is None or na is None or not (0 < ya < 1 and 0 < na < 1):
        return None, "empty Kalshi book (nothing for sale on a side)", None
    spread = round(ya + na - 1, 4)
    if spread > max_spread + 1e-9:
        return None, f"wide Kalshi spread {spread * 100:.0f}c (> {max_spread * 100:.0f}c)", spread
    mid = (ya + 1 - na) / 2
    return (mid if side == "over" else 1 - mid), None, spread


def legs_for(p, fresh_after, cfg: dict = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(candidate sides with their gap, unmapped, rejected) for one slate.Prop. Candidates include every
    mapped, usable side; select() applies min_gap and the card rules."""
    cfg = cfg or config.SLEEPER_GAP
    slp = (p.books or {}).get("sleeper")
    base = {"player": p.name, "player_id": p.player_id, "team": p.team, "game": getattr(p, "matchup", "") or (f"{p.team}-{p.opp}" if p.team and p.opp else p.team or "?"),
            "game_id": p.game_id, "tip": p.tip, "stat": p.stat}
    if not slp or slp.get("line") is None:
        return [], [], []
    line = float(slp["line"])
    if fresh_after is not None and slp.get("seen") and slp["seen"] < fresh_after:
        return [], [], [{**base, "line": line, "side": "", "reason": "stale Sleeper quote"}]
    strike, why = map_strike(line, p.stat, getattr(p, "kalshi_all", p.kalshi) or [])
    if strike is None:
        return [], [{**base, "line": line, "reason": why}], []
    cands, rejected = [], []
    be_cards = card_breakevens(cfg.get("payouts") or {})
    for side in ("over", "under"):
        price = side_price(slp, side)
        if not price:
            continue                                   # this side isn't offered at the main line
        be = implied(price)
        if be is None:
            rejected.append({**base, "line": line, "side": side, "reason": f"no usable Sleeper price ({price})"})
            continue
        fair, why, spread = fair_side(strike, side, fresh_after, cfg["max_spread"])
        if fair is None:
            rejected.append({**base, "line": line, "side": side, "reason": why})
            continue
        cands.append({**base, "line": line, "side": side, "sleeper_price": int(price), "breakeven": round(be, 4),
                      "fair": round(fair, 4), "gap": round(fair - be, 4), "spread": spread,
                      "yes_ask": strike.get("yes_ask"), "no_ask": strike.get("no_ask"), "ticker": strike.get("ticker"),
                      "strike": int(line + 0.5),
                      "card_gaps": {n: round(fair - b, 4) for n, b in be_cards.items()}})
    return cands, [], rejected


def select(cands: list[dict], min_gap: float, max_per_game: int = MAX_PER_GAME) -> list[dict]:
    """Gap >= min_gap, best gap first; one prop per player, at most max_per_game legs per game."""
    out, players, per_game = [], set(), {}
    for c in sorted(cands, key=lambda c: (-c["gap"], c["player"], c["stat"], c["side"])):
        if c["gap"] < min_gap - 1e-9 or c["player_id"] in players or per_game.get(c["game_id"], 0) >= max_per_game:
            continue
        out.append(c)
        players.add(c["player_id"])
        per_game[c["game_id"]] = per_game.get(c["game_id"], 0) + 1
    return out


def note(c: dict) -> list[str]:
    """Ledger note flags for a gap leg (bets.card_note joins them; load_ledger reads mid= back)."""
    return ["sleeper gap", f"gap={c['gap']:.4f}", f"breakeven={c['breakeven']:.4f}", f"slp_price={c['sleeper_price']}",
            f"kalshi={c['ticker']}", f"spread={c['spread']:.2f}"]


# ── backtest: the gap rule on past slates, no lookahead (read-only) ─────────────────────────────────────────────
#
# Per slate (replay.slates: every game final; pick = first tip - 60 min):
#   Sleeper line + price at pick, per player/stat/side, best source first:
#     intraday  newest book_quotes row stored at/before pick, still seen within STALE_MIN   (last ~2 days only)
#     archived  sleeper_pick_snapshots (Phase 2 nightly job, + its local archive)          (from migration 012 on)
#     opening   quote_history: the line whose OPENING price was stored at/before pick and that was still quoted at
#               pick (opened_at <= pick <= closed_at), used ONLY when Sleeper never repriced it before tip (both
#               sides close == open, <= 2 rows), so the opening price provably was the pick-time price. A repriced
#               line is kept as 'opening_repriced' and rejected ("pick-time price unknown"), never scored (D35 update).
#   Kalshi price at pick: replay.pick_quotes (the calibration replay's exact rule).
#   Outcome: game_logs; DNP / no box score -> skipped. Closing prices are never read.

FIELDS = ["date", "game_id", "player_id", "stat", "line", "side", "slp_kind", "slp_price", "breakeven",
          "k_kind", "yes_ask", "no_ask", "spread", "fair", "reject", "gap", "nv_slp", "outcome", "actual"]


def _sleeper_at_pick(conn, gids: list[int], pick) -> dict:
    """{(game, player, stat): (line, {side: price}, kind)} best source first."""
    from datetime import timedelta as _td
    from .archive import archive_rows
    out: dict = {}
    g = set(gids)
    intra: dict = {}
    for gid, pid, stat, side, line, price in conn.execute(
            """select distinct on (q.game_id, q.player_id, q.stat, q.side)
                      q.game_id, q.player_id, q.stat, q.side, q.line, q.price_american
               from book_quotes q
               where q.sport = %(s)s and q.book = 'sleeper' and q.game_id = any(%(g)s) and q.player_id is not null
                 and coalesce(q.line_type, 'main') = 'main' and q.fetched_at <= %(pick)s and q.last_seen_at >= %(from)s
               order by q.game_id, q.player_id, q.stat, q.side, q.fetched_at desc, q.id desc""",
            {"s": config.SPORT, "g": gids, "pick": pick, "from": pick - _td(minutes=STALE_MIN)}):
        intra.setdefault((gid, pid, stat), []).append((side, float(line), price))
    snaps: dict = {}
    if conn.execute("select to_regclass('public.sleeper_pick_snapshots')").fetchone()[0] is not None:
        rows = conn.execute("""select game_id, player_id, stat, side, line, price_american from sleeper_pick_snapshots
                               where sport = %s and game_id = any(%s) and player_id is not null""",
                            (config.SPORT, gids)).fetchall()
    else:
        rows = []
    rows += [(r["game_id"], r["player_id"], r["stat"], r["side"], r["line"], r["price_american"])
             for r in archive_rows("sleeper_pick_snapshots") if r["game_id"] in g and r["player_id"] is not None]
    for gid, pid, stat, side, line, price in rows:
        snaps.setdefault((gid, pid, stat), {})[side] = (float(line), price)
    opening: dict = {}
    hist = conn.execute(
        """select game_id, player_id, stat, line, open_over, open_under, opened_at, close_over, close_under, rows_compacted
           from quote_history
           where sport = %s and venue = 'book' and book = 'sleeper' and game_id = any(%s) and player_id is not null
             and opened_at <= %s and closed_at >= %s""", (config.SPORT, gids, pick, pick)).fetchall()
    hist += [(r["game_id"], r["player_id"], r["stat"], r["line"], r["open_over"], r["open_under"], r["opened_at"],
              r["close_over"], r["close_under"], r["rows_compacted"])
             for r in archive_rows("quote_history") if r["venue"] == "book" and r["book"] == "sleeper"
             and r["game_id"] in g and r["player_id"] is not None and r["opened_at"] is not None
             and r["closed_at"] is not None and r["opened_at"] <= pick <= r["closed_at"]]
    for gid, pid, stat, line, over, under, opened, c_over, c_under, n_rows in hist:
        k = (gid, pid, stat)
        if k not in opening or opened > opening[k][2]:
            # The opening price is the pick-time price only if Sleeper never repriced the line before tip: both
            # sides' last pre-tip price equals the opening price and no other row was folded in (one per side).
            # Otherwise the price you could bet at pick is unknown (D35 update: Sleeper repriced all 41 legs of the
            # first backtest, 38 of them against us).
            same = _num(over) == _num(c_over) and _num(under) == _num(c_under) and (n_rows or 0) <= 2
            opening[k] = (float(line), {"over": over, "under": under}, opened, "opening" if same else "opening_repriced")
    for k, sides in intra.items():
        lines = {ln for _, ln, _ in sides}
        if len(lines) == 1:
            out[k] = (lines.pop(), {s: p for s, _, p in sides}, "intraday")
    for k, sides in snaps.items():
        lines = {ln for ln, _ in sides.values()}
        if k not in out and len(lines) == 1:
            out[k] = (lines.pop(), {s: p for s, (_, p) in sides.items()}, "archived")
    for k, (line, prices, _, kind) in opening.items():
        if k not in out:
            out[k] = (line, prices, kind)
    return out


def _num(v):
    return None if v is None else float(v)


def no_vig(prices: dict) -> float | None:
    """Sleeper's own no-vig P(over) when both sides are priced."""
    o, u = implied(prices.get("over")), implied(prices.get("under"))
    return o / (o + u) if o is not None and u is not None else None


def backtest(conn, since: date, until: date, cfg: dict = None) -> list[dict]:
    from . import replay
    from .hitrates import played, stat_value
    from .names import season_start
    cfg = cfg or config.SLEEPER_GAP
    out = []
    for d, s in sorted(replay.slates(conn, since, until).items()):
        gids = list(s["games"])
        slp = _sleeper_at_pick(conn, gids, s["pick"])
        if not slp:
            continue
        intra, archived, opening = replay.pick_quotes(conn, gids, s["pick"])
        kalshi = {}
        for kind, quotes in (("intraday", intra), ("archived", archived), ("opening", opening)):
            for gid, pid, stat, line, ya, na, _seen in quotes:
                kalshi.setdefault((gid, pid, stat, float(line)), (replay._f(ya), replay._f(na), kind))
        hist = replay.logs(conn, sorted({k[1] for k in slp}), date(season_start(d).year - 1, 10, 1), d)
        n = 0
        for (gid, pid, stat), (line, prices, skind) in slp.items():
            gl = hist.get(pid, {}).get(gid)
            if gl is None or not played(gl) or stat_value(gl, stat) is None:
                continue
            actual = stat_value(gl, stat)
            strike_rows = [{"line": ln, "yes_ask": v[0], "no_ask": v[1], "kind": v[2]}
                           for (g2, p2, s2, ln), v in kalshi.items() if (g2, p2, s2) == (gid, pid, stat)]
            strike, why = map_strike(line, stat, strike_rows)
            for side in ("over", "under"):
                price = prices.get(side)
                be = implied(price)
                if be is None:
                    continue
                row = {"date": d.isoformat(), "game_id": gid, "player_id": pid, "stat": stat, "line": line,
                       "side": side, "slp_kind": skind, "slp_price": int(price), "breakeven": round(be, 4),
                       "k_kind": "", "yes_ask": None, "no_ask": None, "spread": None, "fair": None, "reject": why or "",
                       "gap": None, "nv_slp": None, "outcome": int(actual > line) if side == "over" else int(actual < line),
                       "actual": actual}
                nv = no_vig(prices)
                if nv is not None:
                    row["nv_slp"] = round(nv if side == "over" else 1 - nv, 4)
                if skind == "opening_repriced":
                    row["reject"] = "Sleeper repriced before tip: pick-time price unknown"
                elif strike is not None:
                    fair, rej, spread = fair_side(strike, side, None, cfg["max_spread"])
                    row.update(k_kind=strike["kind"], yes_ask=strike["yes_ask"], no_ask=strike["no_ask"], spread=spread,
                               reject=rej or "")
                    if fair is not None:
                        row.update(fair=round(fair, 4), gap=round(fair - be, 4))
                out.append(row)
                n += 1
        import sys as _sys
        print(f"{d}: {len(slp)} Sleeper props at pick, {n} sides scored", file=_sys.stderr)
    return out


def main(argv=None, conn=None) -> int:
    """python -m prop_worker.sleeper_gap --backtest [--since 2026-11-11] [--until D] [--out CSV] (read-only)."""
    import argparse
    import csv
    import sys
    from datetime import timedelta
    from pathlib import Path

    from .db import connect
    from .masking import redact
    from .slate import read_only
    from .util import slate_date, utcnow
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--backtest", action="store_true", required=True)
    ap.add_argument("--since", type=date.fromisoformat, default=date(2026, 11, 11))
    ap.add_argument("--until", type=date.fromisoformat, default=None, help="default: yesterday (ET)")
    ap.add_argument("--out", type=Path,
                    default=Path(__file__).resolve().parents[2] / "data/calibration/sleeper_gap_replay.csv")
    a = ap.parse_args(argv)
    until = a.until or slate_date(utcnow()) - timedelta(days=1)
    try:
        if conn is not None:
            rows = backtest(read_only(conn), a.since, until)
        else:
            with connect() as c:
                rows = backtest(read_only(c), a.since, until)
    except Exception as exc:  # noqa: BLE001
        print(redact(f"sleeper gap backtest failed: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} Sleeper sides -> {a.out}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
