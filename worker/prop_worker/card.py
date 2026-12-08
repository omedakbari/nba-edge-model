"""card: a short research-only shortlist built from the slate (PropLine consensus/no-vig, Sleeper, Kalshi).

Run:  python -m prop_worker.slate --card [--date 2026-11-17] [--out data/cards/2026-11-17.txt]

UNVALIDATED. These formulas were chosen by hand after one bad week; nothing here is backtested, and
the stake stays $0 until the bets ledger (prop_worker.bets) shows calibration.

Sleeper legs (one per player/stat that has a Sleeper line):
  line      Sleeper's line. Hit rates are taken AT that line. If it differs from the consensus line the
            leg is flagged "slp soft" (easier for the chosen side) or "slp hard" (harder).
  p_hist    (h10 + h15 + hszn + 1.5) / (n10 + n15 + nszn + 3)        for the over at the line
  p_blend   W_HIST * p_hist + (1 - W_HIST) * nv     nv = no-vig P(over) at the consensus line
            no nv -> 0.5 + (p_hist - 0.5) * NO_MARKET_SHRINK, flagged "no market"
            (W_HIST, NO_MARKET_SHRINK: config/model.yaml card section)
  side      over if p_blend >= .5 else under;  p = max(p_blend, 1 - p_blend)  (the model's favoured side only:
            the calibration was fit there)
  Caveat: when Sleeper's line differs, nv is still the consensus line's number (no line-shift model).
Kalshi strikes (line 3.5 = "4+"):
  pk        W_HIST * (h10_at_strike + .5) / (n10 + 1) + (1 - W_HIST) * yes_mid
            yes_mid = (yes_ask + 1 - no_ask) / 2 (yes_ask alone if there is no NO ask)
  YES       p = pk,     price = yes_ask;   NO  p = 1 - pk, price = no_ask
LEG GATE (2026-12-07; replaces the flat Sleeper p >= .62 gate and the Kalshi 5c raw-edge rule):
  edge = calibrated p - breakeven(venue price) >= MIN_EDGE      (config/model.yaml card.min_edge)
  breakeven  Sleeper: the pick's own American price -> implied probability (sleeper_gap.implied, D34).
                      No Sleeper price for the side -> the leg can't be gated and is hidden ("no Sleeper price").
             Kalshi:  ask + taker fee 0.07 * P * (1 - P) per contract (sleeper_gap.kalshi_breakeven).
  Kept extra guards: Kalshi price <= 85c and p >= .68; Sleeper "slp hard" legs need p >= .68.
  max (Kalshi) = the highest price that still clears MIN_EDGE after the fee (don't pay more; use limit orders).
  Both venues: when a Sleeper leg maps to a Kalshi strike (sleeper_gap.map_strike: Sleeper X.5 <-> Kalshi X+1,
  same side: over = YES, under = NO), both are evaluated and only the eligible venue with the higher edge is kept
  (tie -> Sleeper). The row records venue, price, breakeven, edge and the other venue's numbers in `alt`.
  `replay.py` still uses kalshi_pick (the old raw 5c rule) for its diagnostic "selected" column only.
Calibration (Phase 2, DECISIONS.md D9-D13): every p above is the RAW p; the gate runs on the CALIBRATED p from
prop_worker/calibration.py (Kalshi: logistic on market mid + history disagreement, fit on a no-lookahead
replay; Sleeper: shrunk ledger offset). Kalshi sides are only considered where raw p > ask (the region the
calibration was fit on). Rows carry p (calibrated), p_raw, breakeven, edge (p - breakeven) and mid (market
no-vig P / Kalshi mid for the side).
Flags:
  on the line      3+ of the last 10 played games landed exactly on the integer where the bet loses by
                   one (under 3.5 / 4+ NO -> 4; over 3.5 / 4+ YES -> 3; whole lines -> the push value)
  market disagrees |p_hist - nv| > .25 (Kalshi: |L10 rate - yes_mid| > .25)
  no market        no consensus no-vig price
Excluded (every one is listed by name with its reason in the card's "excluded" section):
  injury         OUT / D / Q / GTD / unknown status; the stricter of the official report and ESPN
                 (prop_worker/injury_status.py), with the source and timestamp that set it
  team mismatch  the roster team isn't one of the two teams in the prop's game (slate.resolve_team)
  started        the game has tipped
  stale quote    not seen within STALE_MIN of the slate's newest quote (pulled lines), with its age
  slp hard       a Sleeper leg harder than consensus with p < SLP_HARD_MIN_P
Market priority (tier): REB / AST / AR (0) > PRA (1) > PTS / 3PM (2). It decides what is cut when the card would
pass MAX_ROWS, and the order legs are taken for the SAFE cards (tier first, then edge).
SAFE cards (build_cards): a 3-leg and a 5-leg Sleeper entry with zero shared legs, from the gated Sleeper legs,
tier first then edge; max 2 legs per game, 1 prop per player per card (injured players never reach this point).
Payout = product of the legs' decimal prices (1 / breakeven), INDICATIVE: Sleeper sets the real entry payout in the
app. Model EV = product of p * payout - 1 (treats legs as independent). A card with EV <= 0 or payout < 1.85x is
rejected; a card is never forced ("not enough legs"). Kalshi legs are singles and never go on a card.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config
from . import injury_status as injury_rules
from . import sleeper_gap
from .calibration import Calibrator
from .hitrates import GameLine, _rate, hit_rates, played, stat_value

PT = ZoneInfo("America/Los_Angeles")
W_HIST = config.CARD_HIST_WEIGHT          # config/model.yaml
W_MKT = 1 - W_HIST
NO_MARKET_SHRINK = config.CARD_NO_MARKET_SHRINK
MIN_EDGE = config.CARD_MIN_EDGE          # config/model.yaml card.min_edge: p - breakeven(venue price)
SLP_HARD_MIN_P = 0.68
KALSHI_MIN_P = 0.68
KALSHI_MIN_EDGE = 0.05    # the OLD raw rule; only kalshi_pick (replay.py's diagnostic "selected" column) uses it
KALSHI_MAX_PRICE = 0.85
DISAGREE = 0.25
ON_LINE_MIN = 3
STALE_MIN = 45
MAX_ROWS = 50            # + header/footer stays under 60 lines
EXCLUDED = injury_rules.EXCLUDED
PRIORITY = {"reb": 0, "ast": 0, "ra": 0, "pra": 1, "pts": 2, "fg3m": 2}
TIER_LABEL = {0: "REB/AST/AR", 1: "PRA", 2: "PTS/3PM", 3: "other"}
STAT_LABEL = {"pts": "PTS", "reb": "REB", "ast": "AST", "fg3m": "3PM", "pra": "PRA", "ra": "RA"}
CARD_SIZES = (3, 5)
CARD_MIN_PAYOUT = 1.85
CARD_MAX_PER_GAME = 2


# ── formulas ────────────────────────────────────────────────────────────────

def p_hist(h10: int, n10: int, h15: int, n15: int, hszn: int, nszn: int) -> float:
    return (h10 + h15 + hszn + 1.5) / (n10 + n15 + nszn + 3)


def p_blend(ph: float, nv: float | None) -> tuple[float, bool]:
    """(blended P(over), has_market)."""
    if nv is None:
        return 0.5 + (ph - 0.5) * NO_MARKET_SHRINK, False
    return W_HIST * ph + W_MKT * nv, True


def side_and_p(pb: float) -> tuple[str, float]:
    return ("over", pb) if pb >= 0.5 else ("under", 1 - pb)


def yes_mid(yes_ask: float | None, no_ask: float | None) -> float | None:
    if yes_ask is None:
        return None
    return yes_ask if no_ask is None else (yes_ask + 1 - no_ask) / 2


def p_kalshi(h10: int, n10: int, mid: float) -> float:
    return W_HIST * (h10 + 0.5) / (n10 + 1) + W_MKT * mid


def kalshi_pick(pk: float, yes_ask: float | None, no_ask: float | None) -> tuple[str, float, float] | None:
    """OLD raw rule, kept for replay.py's diagnostic "selected" column (not the card gate):
    ('YES'|'NO', p, price) for the side that clears 5c raw edge, price <= 85c, p >= .68, else None."""
    best = None
    for side, p, price in (("YES", pk, yes_ask), ("NO", 1 - pk, no_ask)):
        if price is None:
            continue
        if p - price >= KALSHI_MIN_EDGE - 1e-9 and price <= KALSHI_MAX_PRICE and p >= KALSHI_MIN_P:
            if best is None or p - price > best[1] - best[2]:
                best = (side, p, price)
    return best


def kalshi_reject(p: float, price: float, edge: float | None) -> str | None:
    """Why a Kalshi side fails the card gate, or None if it passes."""
    if edge is None:
        return "no Kalshi price"
    if edge < MIN_EDGE - 1e-9:
        return "edge below min"
    if price > KALSHI_MAX_PRICE + 1e-9:
        return "price > 85c"
    if p < KALSHI_MIN_P - 1e-9:
        return "p < 0.68"
    return None


def kalshi_sides(pk: float, yes_ask: float | None, no_ask: float | None, mid: float, stat: str,
                 cal: Calibrator) -> list[dict]:
    """Every Kalshi side in the calibrated region (raw p > ask), with calibrated p, breakeven (ask + fee), edge and
    the reason it fails the card gate (None = eligible)."""
    out = []
    for side, p_raw, price, m in (("YES", pk, yes_ask, mid), ("NO", 1 - pk, no_ask, 1 - mid)):
        if price is None or p_raw - price <= 0:
            continue
        p = cal("kalshi", stat, p_raw, m)
        be = sleeper_gap.kalshi_breakeven(price)
        edge = None if be is None else p - be
        out.append({"side": side, "p": p, "price": price, "p_raw": p_raw, "mid": m, "breakeven": be, "edge": edge,
                    "reject": kalshi_reject(p, price, edge)})
    return out


def kalshi_pick_calibrated(pk: float, yes_ask: float | None, no_ask: float | None, mid: float, stat: str,
                           cal: Calibrator) -> tuple[str, float, float, float, float] | None:
    """The eligible Kalshi side with the higher edge (card gate on CALIBRATED p, fee included), or None.
    Returns (side, p_cal, price, p_raw, side_mid)."""
    ok = [s for s in kalshi_sides(pk, yes_ask, no_ask, mid, stat, cal) if s["reject"] is None]
    if not ok:
        return None
    b = max(ok, key=lambda s: s["edge"])
    return b["side"], b["p"], b["price"], b["p_raw"], b["mid"]


def kalshi_max_price(p: float, min_edge: float | None = None) -> float:
    """The highest Kalshi price (whole cents, rounded down) at which p - (price + fee) >= min_edge."""
    m = MIN_EDGE if min_edge is None else min_edge
    r = config.KALSHI_TAKER_FEE
    target = p - m
    if target <= 0:
        return 0.0
    if r == 0:
        x = target
    else:  # price + r*price*(1-price) = target  ->  r*P^2 - (1+r)*P + target = 0, smaller root
        x = ((1 + r) - math.sqrt((1 + r) ** 2 - 4 * r * target)) / (2 * r)
    return math.floor(x * 100 + 1e-9) / 100


def leg_stats(games: list[GameLine], stat: str, line: float, side: str, *, before: date, season_start: date,
              opp: str | None, h2h_since: date) -> dict:
    """The board's per-leg context, at the leg's own line and side ('over'/'under'; Kalshi YES = over the
    strike's .5 line, NO = under): L5 / L10 / L20 / season / H2H as 'hits/n', the last 10 values (newest
    first) and the average minutes over those 10 games."""
    past = sorted((g for g in games if played(g) and g.game_date < before), key=lambda g: g.game_date, reverse=True)

    def xn(gs):
        r = _rate(gs, stat, line, side)
        return f"{r.hits}/{r.n}" if r.n else ""
    l10 = past[:10]
    mins = [g.minutes for g in l10 if g.minutes is not None]
    return {"l5": xn(past[:5]), "l10": xn(l10), "l20": xn(past[:20]),
            "season": xn([g for g in past if g.game_date >= season_start]),
            "h2h": xn([g for g in past if opp and g.opp == opp and g.game_date >= h2h_since]),
            "l10_values": [stat_value(g, stat) for g in l10],
            "min_l10": round(sum(mins) / len(mins), 1) if mins else None}


def hinge(line: float, side: str) -> int:
    """The value at which this bet loses by the smallest margin (or pushes, on a whole line)."""
    if float(line).is_integer():
        return int(line)
    return math.ceil(line) if side in ("under", "NO") else math.floor(line)


def on_the_line(last10: list[float], line: float, side: str) -> bool:
    h = hinge(line, side)
    return sum(v == h for v in last10) >= ON_LINE_MIN


def last_values(games: list[GameLine], stat: str, before: date, n: int = 10) -> list[float]:
    past = sorted((g for g in games if played(g) and g.game_date < before), key=lambda g: g.game_date,
                  reverse=True)
    vals = [stat_value(g, stat) for g in past]
    return [v for v in vals if v is not None][:n]


# ── assembling ──────────────────────────────────────────────────────────────

@dataclass
class Row:
    tip: datetime | None
    game: str
    player: str
    stat: str
    platform: str            # sleeper | kalshi  (the venue)
    side: str                # over/under | YES/NO
    line: float
    p: float
    price: float | None = None           # Kalshi ask (dollars); None for Sleeper (see slp_price)
    max_price: float | None = None
    flags: list[str] = field(default_factory=list)
    player_id: int | None = None
    team: str | None = None
    opp: str | None = None
    injury: dict | None = None
    ctx: dict | None = None              # leg_stats(): hit rates at THIS line/side, L10 values, MIN L10
    p_raw: float | None = None           # the formula's p before calibration (p is calibrated)
    edge: float | None = None            # calibrated p - breakeven(venue price)
    mid: float | None = None             # market mid / no-vig for the chosen side
    breakeven: float | None = None       # Sleeper: implied prob of the pick's price; Kalshi: ask + fee
    slp_price: int | None = None         # Sleeper American price for the side
    alt: dict | None = None              # the other venue's numbers for the same outcome (or why it has none)

    @property
    def priority(self) -> int:
        return PRIORITY.get(self.stat, 3)


def _game(p) -> str:
    return getattr(p, "matchup", "") or (f"{p.team}-{p.opp}" if p.team and p.opp else p.team or "?")


def _r4(v):
    return None if v is None else round(float(v), 4)


def sleeper_reject(row: Row) -> str | None:
    """Why a Sleeper leg fails the card gate, or None if it passes."""
    if row.breakeven is None:
        return "no Sleeper price"
    if row.edge < MIN_EDGE - 1e-9:
        return "edge below min"
    if "slp hard" in row.flags and row.p < SLP_HARD_MIN_P - 1e-9:
        return "slp hard"
    return None


def build_rows(props, *, before: date, season_start: date, h2h_since: date, now: datetime | None = None,
               cal: Calibrator | None = None) -> tuple[list[Row], dict]:
    """props: slate.Prop list from slate.build (needs .games and .kalshi_all).
    cal: calibration to apply (slate.main passes Calibrator.load()); None = Calibrator.identity() (raw p,
         tests/research). A MISSING artifact (cal.missing) fails closed: no Kalshi legs at all.

    Returns (rows, stats); stats["excluded"] lists every hidden prop/quote with its reason, stats["candidates"]
    every evaluated leg (both venues) with venue, price, breakeven, edge, tier and verdict."""
    cal = cal if cal is not None else Calibrator.identity()
    stats = {"excluded_injured": 0, "started": 0, "stale": 0, "slp_hard_hidden": 0, "team_mismatch": 0,
             "below_edge": 0, "no_price": 0, "venue_kalshi": 0, "venue_sleeper": 0}
    if cal.missing:
        stats["kalshi_withheld"] = 0
    excluded: list[dict] = []
    candidates: list[dict] = []
    rows: list[Row] = []
    ladders: list[dict] = []
    gap_cands: list[dict] = []
    gap_unmapped: list[dict] = []
    gap_rejected: list[dict] = []
    seen_all = [b["seen"] for p in props for b in p.books.values() if b.get("seen")]
    seen_all += [k["seen"] for p in props for k in getattr(p, "kalshi_all", p.kalshi) if k.get("seen")]
    newest_seen = max(seen_all) if seen_all else None
    fresh_after = newest_seen - timedelta(minutes=STALE_MIN) if seen_all else None

    def drop(p, reason, detail, venue="", line=None):
        excluded.append({"player": p.name, "player_id": p.player_id, "team": p.team, "game": _game(p),
                         "stat": STAT_LABEL.get(p.stat, p.stat), "venue": venue, "line": line,
                         "reason": reason, "detail": detail})

    def age(seen) -> str:
        return f"quote {round((newest_seen - seen).total_seconds() / 60)} min older than newest"

    def cand(p, venue, side, line, prob, price, be, edge, verdict, **extra) -> dict:
        tier = PRIORITY.get(p.stat, 3)
        return {"player": p.name, "player_id": p.player_id, "team": p.team, "game": _game(p),
                "tip": p.tip.isoformat() if p.tip else None, "tip_pt": _tip(p.tip).strip(),
                "stat": STAT_LABEL.get(p.stat, p.stat), "tier": tier, "tier_label": TIER_LABEL[tier],
                "venue": venue, "side": side, "line": line, "p": _r4(prob), "price": price,
                "breakeven": _r4(be), "edge": _r4(edge), "verdict": verdict, "card": "", **extra}

    for p in props:
        if getattr(p, "mismatch", None):
            stats["team_mismatch"] += 1
            drop(p, "team mismatch", p.mismatch)
            continue
        if p.injury and p.injury.get("code") in EXCLUDED:
            stats["excluded_injured"] += 1
            drop(p, "injury", injury_rules.label(p.injury))
            continue
        if now is not None and p.tip is not None and p.tip <= now:
            stats["started"] += 1
            drop(p, "started", f"tipped {p.tip.astimezone(PT):%-I:%M %p} PT")
            continue
        games = getattr(p, "games", [])
        last10 = last_values(games, p.stat, before)
        g_c, g_u, g_r = sleeper_gap.legs_for(p, fresh_after)       # Phase 2 block (sleeper_gap.py)
        gap_cands += g_c
        gap_unmapped += g_u
        gap_rejected += g_r
        strikes = getattr(p, "kalshi_all", p.kalshi)

        def rates(line):
            return hit_rates(games, p.stat, line, before=before, season_start=season_start, opp=p.opp,
                             h2h_since=h2h_since, side="over")

        # Sleeper candidate: the model's favoured side at Sleeper's main line, gated on its own price
        s_row = None
        slp = p.books.get("sleeper")
        if slp and slp.get("line") is not None:
            if fresh_after is not None and slp.get("seen") and slp["seen"] < fresh_after:
                stats["stale"] += 1
                drop(p, "stale quote", age(slp["seen"]), "Sleeper", slp.get("line"))
            else:
                line = float(slp["line"])
                r = rates(line)
                if r["l10"].n:
                    ph = p_hist(r["l10"].hits, r["l10"].n, r["l15"].hits, r["l15"].n, r["season"].hits,
                                r["season"].n)
                    pb, has_mkt = p_blend(ph, p.no_vig_over)
                    side, prob_raw = side_and_p(pb)
                    prob = cal("sleeper", p.stat, prob_raw)
                    nv_side = (p.no_vig_over if side == "over" else 1 - p.no_vig_over) if has_mkt else None
                    price = sleeper_gap.side_price(slp, side)
                    be = sleeper_gap.implied(price)
                    flags = []
                    if p.consensus is not None and line != p.consensus:
                        easier = (line < p.consensus) if side == "over" else (line > p.consensus)
                        flags.append("slp soft" if easier else "slp hard")
                    if not has_mkt:
                        flags.append("no market")
                    elif abs(ph - p.no_vig_over) > DISAGREE:
                        flags.append("market disagrees")
                    if on_the_line(last10, line, side):
                        flags.append("on the line")
                    s_row = Row(p.tip, _game(p), p.name, p.stat, "sleeper", side, line, prob, flags=flags,
                                player_id=p.player_id, team=p.team, opp=p.opp, injury=p.injury,
                                ctx=leg_stats(games, p.stat, line, side, before=before, season_start=season_start,
                                              opp=p.opp, h2h_since=h2h_since),
                                p_raw=prob_raw, edge=None if be is None else prob - be, mid=nv_side,
                                breakeven=be, slp_price=int(price) if be is not None else None)

        # Full Kalshi ladder for the board (every strike, not just the shown legs)
        if strikes:
            ladders.append(ladder(p, strikes, rates, cal, fresh_after))

        # Kalshi strikes (none without a calibration artifact: fail closed)
        k_rows: list[Row] = []
        k_sides: list[tuple[float, dict]] = []          # (line, evaluated side) for the candidate list
        if cal.missing:
            stats["kalshi_withheld"] += len(strikes)
        else:
            for k in strikes:
                if fresh_after is not None and k.get("seen") and k["seen"] < fresh_after:
                    stats["stale"] += 1
                    drop(p, "stale quote", age(k["seen"]), "Kalshi", f"{_strike(k['line'])}+")
                    continue
                mid = yes_mid(k.get("yes_ask"), k.get("no_ask"))
                if mid is None:
                    continue
                l10 = rates(k["line"])["l10"]
                if not l10.n:
                    continue
                pk = p_kalshi(l10.hits, l10.n, mid)
                sides = kalshi_sides(pk, k.get("yes_ask"), k.get("no_ask"), mid, p.stat, cal)
                k_sides += [(float(k["line"]), s) for s in sides]
                ok = [s for s in sides if s["reject"] is None]
                if not ok:
                    continue
                b = max(ok, key=lambda s: s["edge"])
                flags = []
                if abs((l10.hits + 0.5) / (l10.n + 1) - mid) > DISAGREE:
                    flags.append("market disagrees")
                if on_the_line(last10, k["line"], b["side"]):
                    flags.append("on the line")
                k_rows.append(Row(p.tip, _game(p), p.name, p.stat, "kalshi", b["side"], float(k["line"]), b["p"],
                                  b["price"], kalshi_max_price(b["p"]), flags, p.player_id, p.team, p.opp, p.injury,
                                  p_raw=b["p_raw"], edge=b["edge"], mid=b["mid"], breakeven=b["breakeven"],
                                  ctx=leg_stats(games, p.stat, float(k["line"]),
                                                "over" if b["side"] == "YES" else "under",
                                                before=before, season_start=season_start, opp=p.opp,
                                                h2h_since=h2h_since)))

        # Venue choice: the Sleeper leg vs the Kalshi strike for the same outcome (sleeper_gap's mapping)
        s_verdict = None
        lost_to_sleeper = None
        if s_row is not None:
            s_reject = sleeper_reject(s_row)
            strike, why = sleeper_gap.map_strike(s_row.line, p.stat, strikes)
            ks = "YES" if s_row.side == "over" else "NO"
            k_eval = next((s for ln, s in k_sides if strike is not None and ln == float(strike["line"])
                           and s["side"] == ks), None)
            k_same = next((r for r in k_rows if strike is not None and r.line == float(strike["line"])
                           and r.side == ks), None)
            if k_eval is not None:
                s_row.alt = {"venue": "kalshi", "side": ks, "strike": _strike(s_row.line), "price": k_eval["price"],
                             "p": _r4(k_eval["p"]), "breakeven": _r4(k_eval["breakeven"]),
                             "edge": _r4(k_eval["edge"]), "verdict": k_eval["reject"] or "eligible"}
            else:
                s_row.alt = {"venue": "kalshi", "verdict": why or "no Kalshi side in the calibrated region"}
            if k_same is not None:
                k_same.alt = {"venue": "sleeper", "side": s_row.side, "line": s_row.line, "price": s_row.slp_price,
                              "p": _r4(s_row.p), "breakeven": _r4(s_row.breakeven), "edge": _r4(s_row.edge),
                              "verdict": s_reject or "eligible"}
            if s_reject == "slp hard":
                stats["slp_hard_hidden"] += 1
                drop(p, "slp hard", f"{s_row.side} p {s_row.p:.2f} < {SLP_HARD_MIN_P:.2f} (line harder than "
                                    f"consensus {p.consensus:g})", "Sleeper", s_row.line)
            elif s_reject == "edge below min":
                stats["below_edge"] += 1
            elif s_reject == "no Sleeper price":
                stats["no_price"] += 1
            if s_reject is None and k_same is not None and k_same.edge > s_row.edge:
                stats["venue_kalshi"] += 1
                s_verdict = "lost venue to Kalshi"
            elif s_reject is None:
                if k_same is not None:
                    k_rows.remove(k_same)
                    lost_to_sleeper = k_same
                    stats["venue_sleeper"] += 1
                rows.append(s_row)
                s_verdict = "shown"
            else:
                s_verdict = s_reject
            candidates.append(cand(p, "sleeper", s_row.side, s_row.line, s_row.p, s_row.slp_price, s_row.breakeven,
                                   s_row.edge, s_verdict, flags=list(s_row.flags), alt=s_row.alt))
        rows += k_rows
        for ln, s in k_sides:
            shown = any(r.line == ln and r.side == s["side"] for r in k_rows)
            if shown:
                verdict = "shown"
            elif lost_to_sleeper is not None and lost_to_sleeper.line == ln and lost_to_sleeper.side == s["side"]:
                verdict = "lost venue to Sleeper"
            elif s["reject"] is None:
                verdict = "other Kalshi side better"
            else:
                verdict = s["reject"]
            candidates.append(cand(p, "kalshi", s["side"], ln, s["p"], s["price"], s["breakeven"], s["edge"], verdict,
                                   strike=_strike(ln)))
    stats["excluded"] = excluded
    stats["ladders"] = ladders
    stats["candidates"] = candidates
    g = config.SLEEPER_GAP
    stats["sleeper_gap"] = {"shown": sleeper_gap.select(gap_cands, g["min_gap"]), "candidates": len(gap_cands),
                            "unmapped": gap_unmapped, "rejected": gap_rejected,
                            "min_gap": g["min_gap"], "max_spread": g["max_spread"],
                            "card_breakevens": sleeper_gap.card_breakevens(g["payouts"]),
                            "payouts_warning": sleeper_gap.payouts_stale(g["payouts_as_of"], before, g["payouts"])}
    return rows, stats


# ── SAFE cards ──────────────────────────────────────────────────────────────

def _leg_key(r) -> tuple:
    return (r.player_id, r.stat, r.side.lower(), float(r.line))


def _card_leg(r: Row) -> dict:
    return {"player": r.player, "player_id": r.player_id, "game": r.game, "tip_pt": _tip(r.tip).strip(),
            "stat": STAT_LABEL.get(r.stat, r.stat), "tier": r.priority, "side": r.side, "line": r.line,
            "venue": r.platform, "price": r.slp_price, "p": _r4(r.p), "breakeven": _r4(r.breakeven),
            "edge": _r4(r.edge)}


def build_cards(rows: list[Row], sizes=CARD_SIZES, min_payout: float = CARD_MIN_PAYOUT,
                max_per_game: int = CARD_MAX_PER_GAME) -> list[dict]:
    """SAFE Sleeper cards from the gated rows: one per size, zero shared legs between ACCEPTED cards.
    Legs are taken tier first (REB/AST/AR > PRA > PTS/3PM), then edge, then p; a PTS/3PM leg only gets in when no
    higher-tier eligible leg can fill the slot. Max `max_per_game` legs per game and one prop per player per card;
    Q/D/GTD/OUT players never get here (build_rows excludes them) and are skipped again defensively.
    status: ok | rejected (EV <= 0 or payout < min_payout) | not enough legs."""
    pool = sorted([r for r in rows if r.platform == "sleeper" and r.breakeven and r.edge is not None
                   and not (r.injury and r.injury.get("code") in EXCLUDED)],
                  key=lambda r: (r.priority, -r.edge, -r.p, r.player))
    used: set = set()
    cards = []
    for n in sizes:
        picked: list[Row] = []
        per_game: dict = {}
        players: set = set()
        for r in pool:
            if _leg_key(r) in used or r.player_id in players or per_game.get(r.game, 0) >= max_per_game:
                continue
            picked.append(r)
            players.add(r.player_id)
            per_game[r.game] = per_game.get(r.game, 0) + 1
            if len(picked) == n:
                break
        card = {"size": n, "legs": [_card_leg(r) for r in picked], "payout": None, "p_joint": None, "ev": None,
                "same_game_legs": any(v > 1 for v in per_game.values())}
        if len(picked) < n:
            card.update(status="not enough legs", reason=f"only {len(picked)} eligible leg(s) left for a {n}-leg card")
            cards.append(card)
            continue
        payout = math.prod(1 / r.breakeven for r in picked)
        p_joint = math.prod(r.p for r in picked)
        ev = p_joint * payout - 1
        card.update(payout=round(payout, 3), p_joint=round(p_joint, 4), ev=round(ev, 4))
        if ev <= 0:
            card.update(status="rejected", reason=f"model EV {ev:+.1%} <= 0")
        elif payout < min_payout - 1e-9:
            card.update(status="rejected", reason=f"payout {payout:.2f}x < {min_payout:.2f}x")
        else:
            card.update(status="ok", reason="")
            used |= {_leg_key(r) for r in picked}
        cards.append(card)
    return cards


def mark_candidates(candidates: list[dict], cards: list[dict]) -> list[dict]:
    """Set cand['card'] to '3-leg' / '5-leg' for the Sleeper candidates on an ACCEPTED card."""
    on = {}
    for c in cards:
        if c.get("status") == "ok":
            for leg in c["legs"]:
                on[(leg["player_id"], leg["stat"], leg["side"].lower(), float(leg["line"]))] = f"{c['size']}-leg"
    for c in candidates:
        if c["venue"] == "sleeper":
            c["card"] = on.get((c["player_id"], c["stat"], str(c["side"]).lower(), float(c["line"])), "")
    return candidates


def card_lines(cards: list[dict] | None) -> list[str]:
    """The text card's SAFE CARDS block."""
    if not cards:
        return []
    out = ["", f"SAFE CARDS (Sleeper; tier then edge; payout INDICATIVE = product of 1/breakeven, verify in app; "
               f"reject if EV <= 0 or payout < {CARD_MIN_PAYOUT:.2f}x)"]
    for c in cards:
        if c["status"] == "not enough legs":
            out.append(f"  {c['size']}-leg: none — {c['reason']}")
            continue
        legs = "; ".join(f"{leg['player']} {leg['stat']} {leg['side'].upper()} {leg['line']:g} ({leg['price']:+d})"
                         for leg in c["legs"])
        head = (f"  {c['size']}-leg: {'OK' if c['status'] == 'ok' else 'REJECTED'} payout {c['payout']:.2f}x, "
                f"model p {c['p_joint']:.3f}, EV {c['ev']:+.1%}" + (f" — {c['reason']}" if c["reason"] else "")
                + (" [same-game legs: correlated]" if c.get("same_game_legs") else ""))
        out += [head, f"    {legs}"]
    return out


def gap_rows(shown: list[dict]) -> list[Row]:
    """Sleeper-gap legs as ledger rows: p = the Kalshi fair p for the side, gap and breakeven in the note."""
    return [Row(c["tip"], c["game"], c["player"], c["stat"], "sleeper", c["side"], c["line"], c["fair"],
                flags=sleeper_gap.note(c), player_id=c["player_id"], team=c["team"], mid=c["fair"], edge=c["gap"])
            for c in shown]


def merge_for_ledger(card_rows: list[Row], gaps: list[Row]) -> list[Row]:
    """The ledger keys a leg by (platform, player, stat, side, line), so a gap leg and a card Sleeper leg on the same
    pick share one row. The gap version is logged (p = Kalshi fair p, as Phase 2 asks) and the card's own p goes
    into the note as card_p=."""
    def key(r):
        return (r.platform, r.player_id, r.stat, r.side.lower(), float(r.line))
    card_by = {key(r): r for r in card_rows}
    out = [r for r in card_rows if key(r) not in {key(g) for g in gaps}]
    for g in gaps:
        c = card_by.get(key(g))
        if c is not None:
            g.flags = list(g.flags) + [f"card_p={c.p:.4f}"] + [f for f in c.flags if f not in g.flags]
        out.append(g)
    return out


def ladder(p, strikes: list[dict], rates, cal: Calibrator, fresh_after) -> dict:
    """Every Kalshi strike for one player/stat: asks, mid, L10 at the strike, raw and calibrated P(YES).
    Calibrated p is None when the artifact is missing (fail closed) or there's no mid."""
    out = []
    for k in sorted(strikes, key=lambda k: k["line"]):
        mid = yes_mid(k.get("yes_ask"), k.get("no_ask"))
        l10 = rates(k["line"])["l10"]
        pk = p_kalshi(l10.hits, l10.n, mid) if (mid is not None and l10.n) else None
        p_cal = None if (pk is None or cal.missing) else round(cal("kalshi", p.stat, pk, mid), 4)
        out.append({"strike": _strike(k["line"]), "yes_ask": k.get("yes_ask"), "no_ask": k.get("no_ask"),
                    "mid": round(mid, 4) if mid is not None else None, "l10": f"{l10.hits}/{l10.n}" if l10.n else "",
                    "p_raw_yes": round(pk, 4) if pk is not None else None, "p_cal_yes": p_cal,
                    "stale": bool(fresh_after is not None and k.get("seen") and k["seen"] < fresh_after)})
    return {"player": p.name, "player_id": p.player_id, "team": p.team, "opp": p.opp, "game": _game(p),
            "tip": p.tip.isoformat() if p.tip else None, "stat": STAT_LABEL.get(p.stat, p.stat), "strikes": out}


def _strike(line: float) -> int:
    return math.ceil(line) if not float(line).is_integer() else int(line)


def shortlist(rows: list[Row], max_rows: int = MAX_ROWS) -> tuple[list[Row], int]:
    keep = sorted(rows, key=lambda r: (r.priority, -r.p))[:max_rows]
    far = datetime.max.replace(tzinfo=PT)
    return sorted(keep, key=lambda r: (r.tip or far, -r.p, r.priority, r.player)), len(rows) - len(keep)


# ── output ──────────────────────────────────────────────────────────────────

def _tip(t: datetime | None) -> str:
    if t is None:
        return "  ?   "
    s = t.astimezone(PT).strftime("%I:%M%p").lstrip("0").lower()
    return s[:-1]                       # 4:30p


def _line(r: Row) -> str:
    if r.platform == "kalshi":
        return f"{math.ceil(r.line) if not r.line.is_integer() else int(r.line)}+"
    return f"{r.line:g}"


def _cents(v: float) -> str:
    return f"{round(v * 100):d}c"


def to_dict(rows: list[Row], cut: int, *, slate: str, stats: dict, excluded: list[dict] | None = None,
            injury: dict | None = None, calibration: str | None = None, ladders: list[dict] | None = None,
            gaps: dict | None = None, cards: list[dict] | None = None,
            candidates: list[dict] | None = None) -> dict:
    """Same shortlist as render(), structured for the dashboard (data/cards/<date>.json)."""
    legs = [{"tip": r.tip.isoformat() if r.tip else None, "tip_pt": _tip(r.tip).strip(), "game": r.game,
             "player": r.player, "player_id": r.player_id, "team": r.team, "opp": r.opp,
             "stat": STAT_LABEL.get(r.stat, r.stat),
             "platform": r.platform, "venue": r.platform, "side": r.side.upper() if r.platform == "sleeper" else r.side,
             "line": _line(r), "p": round(r.p, 4),
             "p_raw": round(r.p_raw, 4) if r.p_raw is not None else None,
             "edge": round(r.edge, 4) if r.edge is not None else None,
             "breakeven": round(r.breakeven, 4) if r.breakeven is not None else None,
             "slp_price": r.slp_price, "tier": r.priority, "alt": r.alt,
             "mid": round(r.mid, 4) if r.mid is not None else None, "price": r.price, "max_price": r.max_price,
             "flags": list(r.flags), "injury": r.injury,
             "market": f"{STAT_LABEL.get(r.stat, r.stat)} {_line(r)}" if r.platform == "kalshi"
             else f"{STAT_LABEL.get(r.stat, r.stat)} {r.side} {r.line:g}",
             **({k: v for k, v in (r.ctx or {}).items()})} for r in rows]
    return {"slate": slate, "research_only": True, "stake": 0, "shown": len(rows), "cut": cut,
            "min_edge": MIN_EDGE,
            "stats": {k: v for k, v in stats.items() if k not in ("excluded", "ladders", "candidates")}, "legs": legs,
            "cards": list(cards or []), "candidates": list(candidates or []),
            "kalshi_ladders": list(ladders or []),
            "sleeper_gaps": _gaps_json(gaps),
            "excluded": list(excluded or []), "injury": injury, "calibration": calibration}


def _gaps_json(gaps: dict | None) -> dict | None:
    if gaps is None:
        return None
    tip = lambda c: {**c, "tip": c["tip"].isoformat() if c.get("tip") else None, "tip_pt": _tip(c.get("tip")).strip(),  # noqa: E731
                     "stat": STAT_LABEL.get(c["stat"], c["stat"])}
    return {**gaps, "shown": [tip(c) for c in gaps["shown"]], "unmapped": [tip(c) for c in gaps["unmapped"]],
            "rejected": [tip(c) for c in gaps["rejected"]]}


def _reason_key(reason: str) -> str:
    """Group unmapped / rejected reasons for the one-line count ('wide Kalshi spread 9c (> 6c)' -> 'wide Kalshi spread')."""
    for prefix, label in (("whole-number line", "whole-number Sleeper line"), ("no Kalshi strike", "no Kalshi strike at the line"),
                          ("wide Kalshi spread", "wide Kalshi spread"), ("no usable Sleeper price", "no Sleeper price"),
                          ("Kalshi doesn't list", "stat not on Kalshi")):
        if reason.startswith(prefix):
            return label
    return reason


def gap_lines(gaps: dict | None) -> list[str]:
    """The card's 'Sleeper gaps' block."""
    if not gaps:
        return []
    out = ["", f"SLEEPER GAPS (research only, NOT validated: the backtest has 2 slates of real pick-time prices; see the "
               f"scoreboard): "
               f"Kalshi fair p for the side - the Sleeper pick's breakeven "
               f">= {gaps['min_gap'] * 100:.0f}c; Kalshi spread <= {gaps['max_spread'] * 100:.0f}c, quotes <= "
               f"{sleeper_gap.STALE_MIN} min old; 1 prop per player, <= {sleeper_gap.MAX_PER_GAME} per game"]
    if gaps.get("payouts_warning"):
        out.append(f"  ! {gaps['payouts_warning']}")
    head = f"  {'tip PT':<6} {'game':<7} {'player':<24} {'stat':<4} {'side':<5} {'line':>5} {'slp':>5} {'be':>5} {'fair':>5} {'gap':>6}  kalshi"
    out += [head, "  " + "-" * (len(head) - 2)]
    for c in gaps["shown"]:
        out.append(f"  {_tip(c['tip']):<6} {c['game'][:7]:<7} {c['player'][:24]:<24} {STAT_LABEL.get(c['stat'], c['stat']):<4} "
                   f"{c['side'].upper():<5} {c['line']:>5g} {c['sleeper_price']:>+5d} {c['breakeven']:>5.3f} "
                   f"{c['fair']:>5.3f} {c['gap'] * 100:>+5.1f}c  {c['strike']}+ {_cents(c['yes_ask'])}/{_cents(c['no_ask'])}")
    if not gaps["shown"]:
        out.append("  (no Sleeper leg clears the gap)")
    reasons: dict[str, int] = {}
    for r in gaps["unmapped"] + gaps["rejected"]:
        k = _reason_key(r["reason"])
        reasons[k] = reasons.get(k, 0) + 1
    out.append(f"  {len(gaps['shown'])} shown of {gaps['candidates']} usable sides; "
               f"{len(gaps['unmapped'])} unmapped, {len(gaps['rejected'])} rejected"
               + (": " + ", ".join(f"{n} {k}" for k, n in sorted(reasons.items(), key=lambda x: -x[1])) if reasons else ""))
    return out


def _excluded_lines(excluded: list[dict], injury: dict | None) -> list[str]:
    """Compact, named exclusions for the text card (one line per player for injuries / mismatches)."""
    out = []
    if injury:
        stale = "  STALE" if injury.get("stale") else ""
        out.append(f"injury data: official {injury.get('official_as_of') or 'none'}, "
                   f"ESPN {injury.get('espn_as_of') or 'none'}{stale}")
    per: dict[tuple, dict] = {}
    for e in excluded:
        if e["reason"] in ("injury", "team mismatch", "injury name not matched"):
            per.setdefault((e["reason"], e["player"]), e)
    for (reason, player), e in sorted(per.items()):
        out.append(f"excluded {reason}: {player} — {e['detail']}")
    other = [e for e in excluded if e["reason"] in ("stale quote", "slp hard")]   # 'started': footer count only
    if other:
        out.append("excluded quotes: " + "; ".join(
            f"{e['player']} {e['stat']} {e['venue']} {e['line'] if e['line'] is not None else ''} "
            f"({e['reason']}: {e['detail']})".replace("  ", " ") for e in other[:12]) +
            (f"; +{len(other) - 12} more (dashboard)" if len(other) > 12 else ""))
    return out


def _price_cell(r: Row) -> str:
    if r.platform == "kalshi":
        return f"{_cents(r.price)}/{_cents(r.max_price)}" if r.price is not None and r.max_price is not None else "?"
    return f"slp {r.slp_price:+d}" if r.slp_price is not None else "slp"


def render(rows: list[Row], cut: int, *, slate: str, stats: dict, excluded: list[dict] | None = None,
           injury: dict | None = None, calibration: str | None = None, gaps: dict | None = None,
           cards: list[dict] | None = None) -> str:
    head = (f"{'tip PT':<6} {'game':<7} {'player':<24} {'stat':<4} {'side':<5} {'line':>5} {'p':>4} {'raw':>4} "
            f"{'be':>5} {'edge':>6} {'price/max':>9}  flags")
    out = [f"CARD {slate}  RESEARCH-ONLY (UNVALIDATED): hand-set formulas, not backtested, stake $0",
           f"p_blend = {W_HIST:.2f} hist + {W_MKT:.2f} no-vig; leg gate on CALIBRATED p: edge = p - breakeven >= "
           f"{MIN_EDGE:.2f} (Sleeper: the pick's price; Kalshi: ask + fee 0.07*P*(1-P)); Kalshi price <= 85c, "
           f"p >= {KALSHI_MIN_P:.2f}; tier REB/AST/AR > PRA > PTS/3PM",
           f"p = {calibration or 'UNCALIBRATED (raw)'}; raw = the formula before calibration",
           head, "-" * len(head)]
    for r in rows:
        side = r.side.upper() if r.platform == "sleeper" else r.side
        be = f"{r.breakeven:>5.3f}" if r.breakeven is not None else f"{'-':>5}"
        edge = f"{r.edge * 100:>+5.1f}c" if r.edge is not None else f"{'-':>6}"
        out.append(f"{_tip(r.tip):<6} {r.game:<7} {r.player[:24]:<24} {STAT_LABEL.get(r.stat, r.stat):<4} "
                   f"{side:<5} {_line(r):>5} {r.p:>4.2f} {(r.p_raw if r.p_raw is not None else r.p):>4.2f} "
                   f"{be} {edge} {_price_cell(r):>9}  {', '.join(r.flags)}".rstrip())
    if not rows:
        out.append("(nothing clears the thresholds)")
    out.append(f"{len(rows)} shown" + (f", {cut} cut by stat priority/p" if cut else "") +
               f"; hidden: {stats['excluded_injured']} injured (OUT/D/Q/GTD), {stats['started']} started, "
               f"{stats['stale']} stale quotes, {stats.get('slp_hard_hidden', 0)} slp hard < {SLP_HARD_MIN_P:.2f}, "
               f"{stats.get('team_mismatch', 0)} team mismatch, {stats.get('below_edge', 0)} Sleeper edge < "
               f"{MIN_EDGE:.2f}, {stats.get('no_price', 0)} no Sleeper price")
    out.append("be = breakeven (Sleeper: the pick's price; Kalshi: ask + fee); edge = p - be. price/max: Kalshi ask / "
               "most to pay. slp soft/hard: Sleeper line easier/harder than consensus for this side.")
    out += card_lines(cards)
    out += gap_lines(gaps)
    out += _excluded_lines(list(excluded or []), injury)
    return "\n".join(out)
