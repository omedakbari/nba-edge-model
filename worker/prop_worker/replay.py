"""replay: what the card's Kalshi rule would have computed on past slates, with NO lookahead. Read-only.

Run (Mac, against Supabase):
  python -m prop_worker.replay [--since 2026-11-01] [--until 2026-11-23] [--out ../data/calibration/kalshi_replay.csv]

Per slate date D (ET):
  pick time   the slate's first tip minus PICK_LEAD_MIN (the card runs before the first game)
  quote       the price IN EFFECT at pick time: the newest kalshi_quotes row fetched at or before pick
              time (rows are stored only when the price changes; last_seen_at is bumped while it holds),
              kept only if it was still being seen within STALE_MIN of pick time          (kind 'intraday')
              else the archived pick-time snapshot (kalshi_pick_snapshots, when that table exists and
              the nightly archive step is on)                                              (kind 'archived')
              else, for games prune already compacted, the OPENING quote from quote_history when it was
              first seen at or before pick time                                            (kind 'opening')
              Closing prices and anything first stored after pick time are never used.
  history     game_logs strictly before D (the same L10 hit rate at the strike the card uses)
  pk          card.p_kalshi(h10, n10, mid): the card's raw P(YES)
  outcome     the player's stat in that game (DNP / no box score -> row skipped)
Each row is one strike: p_raw = max(pk, 1 - pk) on the favoured side with that side's outcome, plus what
the card would have shown with its raw rules (selected, side, p, price, outcome) so the calibration report
can look at the selected subset separately.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config
from .card import STALE_MIN, kalshi_pick, p_kalshi, yes_mid
from .db import connect
from .hitrates import GameLine, hit_rates, played, stat_value
from .masking import redact
from .names import season_start
from .slate import read_only

PICK_LEAD_MIN = 60
STATS = tuple(config.KALSHI_SERIES.values())          # pts reb ast fg3m pra
FIELDS = ["date", "game_id", "player_id", "stat", "line", "strike", "quote_kind", "quote_age_min", "yes_ask",
          "no_ask", "mid", "l10_hits", "l10_n", "pk", "side", "p_raw", "price", "outcome", "actual",
          "selected", "sel_side", "sel_p", "sel_price", "sel_outcome"]


def slates(conn, since: date, until: date) -> dict[date, dict]:
    """{D: {'pick': datetime, 'games': {game_id: tip}}} for slates with every game final."""
    out: dict[date, dict] = {}
    for gid, d, tip, status in conn.execute(
            """select game_id, game_date, start_time, status from games
               where sport = %s and game_date between %s and %s and start_time is not null""",
            (config.SPORT, since, until)):
        s = out.setdefault(d, {"games": {}, "final": True})
        s["games"][gid] = tip
        s["final"] &= (status == "final")
    for d, s in list(out.items()):
        if not s["final"]:
            del out[d]
            continue
        s["pick"] = min(s["games"].values()) - timedelta(minutes=PICK_LEAD_MIN)
    return out


PICK_TIME_SQL = """
    select m.ticker, m.game_id, m.player_id, m.stat, m.line, q.yes_ask, q.no_ask, q.fetched_at, q.last_seen_at
    from kalshi_markets m
    join lateral (select yes_ask, no_ask, fetched_at, last_seen_at from kalshi_quotes k
                  where k.sport = m.sport and k.ticker = m.ticker and k.fetched_at <= %(pick)s
                  order by k.fetched_at desc, k.id desc limit 1) q on true
    where m.sport = %(s)s and m.market_kind = 'player_prop' and m.game_id = any(%(g)s)
      and m.player_id is not null and m.line is not null and q.last_seen_at >= %(from)s"""


def pick_time_rows(conn, gids: list[int], pick: datetime) -> list[tuple]:
    """(ticker, game_id, player_id, stat, line, yes_ask, no_ask, fetched_at, last_seen_at): the price in effect
    at pick time per strike, if it was still being seen within STALE_MIN of pick. Shared with the archive job."""
    return conn.execute(PICK_TIME_SQL, {"s": config.SPORT, "g": gids, "pick": pick,
                                        "from": pick - timedelta(minutes=STALE_MIN)}).fetchall()


def intraday_quotes(conn, gids: list[int], pick: datetime) -> list[tuple]:
    """(game_id, player_id, stat, line, yes_ask, no_ask, fetched_at) at pick time."""
    return [r[1:8] for r in pick_time_rows(conn, gids, pick)]


def _with_archive(sql_rows: list[tuple], archived: list[tuple]) -> list[tuple]:
    """Supabase rows plus rows moved to the local Parquet archive (prop_worker.archive), one per
    (game, player, stat, line); Supabase wins when both still exist (archived but not yet deleted)."""
    have = {(r[0], r[1], r[2], float(r[3])) for r in sql_rows}
    out = list(sql_rows)
    for r in archived:
        k = (r[0], r[1], r[2], float(r[3]))
        if k not in have:
            have.add(k)
            out.append(r)
    return out


def _archive(table: str) -> list[dict]:
    from .archive import archive_rows
    return archive_rows(table)


def archived_quotes(conn, gids: list[int]) -> list[tuple]:
    """Same shape from kalshi_pick_snapshots (sql/011), if the table exists, plus its local archive."""
    g = set(gids)
    arch = [(r["game_id"], r["player_id"], r["stat"], r["line"], r["yes_ask"], r["no_ask"], r["fetched_at"])
            for r in _archive("kalshi_pick_snapshots") if r["game_id"] in g]
    if conn.execute("select to_regclass('public.kalshi_pick_snapshots')").fetchone()[0] is None:
        return _with_archive([], arch)
    return _with_archive(conn.execute(
        """select game_id, player_id, stat, line, yes_ask, no_ask, fetched_at from kalshi_pick_snapshots
           where sport = %s and game_id = any(%s)""", (config.SPORT, gids)).fetchall(), arch)


def _kalshi_history_archive(gids) -> list[dict]:
    g = set(gids)
    return [r for r in _archive("quote_history") if r["venue"] == "kalshi" and r["game_id"] in g
            and r["player_id"] is not None and r["line"] is not None and r["stat"] in STATS]


def opening_quotes(conn, gids: list[int], pick: datetime) -> list[tuple]:
    """Same shape from quote_history: the opening quote, only when it was first seen at/before pick.
    Includes the local archive of quote_history (rows deleted from Supabase after archiving)."""
    arch = [(r["game_id"], r["player_id"], r["stat"], r["line"], r["open_over"], r["open_under"], r["opened_at"])
            for r in _kalshi_history_archive(gids) if r["opened_at"] is not None and r["opened_at"] <= pick]
    return _with_archive(_opening_sql(conn, gids, pick), arch)


def _opening_sql(conn, gids: list[int], pick: datetime) -> list[tuple]:
    return conn.execute(
        """select game_id, player_id, stat, line, open_over, open_under, opened_at from quote_history
           where sport = %s and venue = 'kalshi' and game_id = any(%s) and player_id is not null
             and line is not null and stat = any(%s) and opened_at <= %s""",
        (config.SPORT, gids, list(STATS), pick)).fetchall()


def logs(conn, pids: list[int], since: date, until: date) -> dict[int, dict[int, GameLine]]:
    """{player_id: {game_id: GameLine}} for since <= game_date <= until."""
    out: dict[int, dict[int, GameLine]] = defaultdict(dict)
    for pid, gid, gd, opp, mins, dnp, pts, reb, ast, fg3m in conn.execute(
            """select gl.player_id, gl.game_id, g.game_date, gl.opp_abbr, gl.min, gl.did_not_play,
                      gl.pts, gl.reb, gl.ast, gl.fg3m
               from game_logs gl join games g on g.game_id = gl.game_id
               where gl.sport = %s and gl.player_id = any(%s) and g.game_date between %s and %s""",
            (config.SPORT, pids, since, until)):
        out[pid][gid] = GameLine(gd, opp, float(mins) if mins is not None else None, dnp, pts, reb, ast, fg3m)
    return out


def _f(v):
    return float(v) if v is not None else None


def rows_for_slate(d: date, s: dict, quotes: list[tuple], kind: str, history: dict, keep_dnp: bool = False) -> list[dict]:
    """keep_dnp: keep strikes of players who didn't play, with actual 0 and dnp 1 (DECISIONS.md D40). Their outcome 0
    is NOT how Kalshi settles them: an inactive or never-entered player's market settles at a fair price (D41), so
    a DNP-inclusive replay must not be used for calibration or scoring. Default False (played games only) is right."""
    out = []
    start = season_start(d)
    for gid, pid, stat, line, yes, no, seen in quotes:
        if stat not in STATS:
            continue
        line, yes, no = float(line), _f(yes), _f(no)
        mid = yes_mid(yes, no)
        if mid is None:
            continue
        games = history.get(pid, {})
        g = games.get(gid)
        dnp = g is None or not played(g) or stat_value(g, stat) is None
        if dnp and not keep_dnp:
            continue                                            # DNP / no box score: left out (played-only replay)
        past = [x for x in games.values() if x.game_date < d]
        l10 = hit_rates(past, stat, line, before=d, season_start=start, opp=None,
                        h2h_since=start, side="over")["l10"]
        if not l10.n:
            continue
        pk = p_kalshi(l10.hits, l10.n, mid)
        actual = 0.0 if dnp else stat_value(g, stat)
        yes_won = int(actual > line)
        side = "YES" if pk >= 0.5 else "NO"
        pick = kalshi_pick(pk, yes, no)
        row = {"date": d.isoformat(), "game_id": gid, "player_id": pid, "stat": stat, "line": line,
               "strike": int(line + 0.5), "quote_kind": kind,
               "quote_age_min": round((s["pick"] - seen).total_seconds() / 60, 1), "yes_ask": yes, "no_ask": no,
               "mid": round(mid, 4), "l10_hits": l10.hits, "l10_n": l10.n, "pk": round(pk, 5), "side": side,
               "p_raw": round(max(pk, 1 - pk), 5), "price": yes if side == "YES" else no,
               "outcome": yes_won if side == "YES" else 1 - yes_won, "actual": actual,
               "selected": int(pick is not None), "sel_side": "", "sel_p": "", "sel_price": "", "sel_outcome": ""}
        if keep_dnp:
            row["dnp"] = int(dnp)
        if pick:
            ps, pp, price = pick
            row.update(sel_side=ps, sel_p=round(pp, 5), sel_price=price,
                       sel_outcome=yes_won if ps == "YES" else 1 - yes_won)
        out.append(row)
    return out


def pick_quotes(conn, gids: list[int], pick: datetime) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """(intraday, archived, opening) Kalshi quotes in effect at pick time. A game uses intraday quotes if it has
    any, else its archived snapshot, else opening prices first seen before pick (game-level precedence).
    Shared by build() and the Sleeper-gap backtest (sleeper_gap.backtest)."""
    intra = intraday_quotes(conn, gids, pick)
    have = {q[0] for q in intra}
    archived = [q for q in archived_quotes(conn, gids) if q[0] not in have]
    have |= {q[0] for q in archived}
    opening = [q for q in opening_quotes(conn, gids, pick) if q[0] not in have]
    return intra, archived, opening


def build(conn, since: date, until: date, keep_dnp: bool = False) -> list[dict]:
    rows: list[dict] = []
    for d, s in sorted(slates(conn, since, until).items()):
        gids = list(s["games"])
        intra, archived, opening = pick_quotes(conn, gids, s["pick"])
        pids = sorted({q[1] for q in intra + archived + opening})
        if not pids:
            continue
        hist = logs(conn, pids, date(season_start(d).year - 1, 10, 1), d)
        rows += rows_for_slate(d, s, intra, "intraday", hist, keep_dnp)
        rows += rows_for_slate(d, s, archived, "archived", hist, keep_dnp)
        rows += rows_for_slate(d, s, opening, "opening", hist, keep_dnp)
        print(f"{d}: {len(intra)} intraday + {len(archived)} archived + {len(opening)} opening quotes",
              file=sys.stderr)
    return rows


# ── closing prices: CLV measurement ONLY (docs/EDGE_V2_PLAN.md Phase 1, DECISIONS.md D27) ─────────────────
# Never read by build(), rows_for_slate() or any fit. src/evaluation/scoreboard.py joins them to the legs the
# card selected, to compare the pick-time price with the last pre-tip price. A price stored after tip-off
# (in-game) is never a close: quote_history's close falls back to a post-tip row when a line had none before
# tip, so closed_at <= tip is required there too.

CLOSE_FIELDS = ["game_id", "player_id", "stat", "line", "close_yes_ask", "close_no_ask", "closed_at", "close_src"]

CLOSE_INTRADAY_SQL = """
    select m.game_id, m.player_id, m.stat, m.line, q.yes_ask, q.no_ask, q.fetched_at
    from kalshi_markets m join games g on g.game_id = m.game_id
    join lateral (select yes_ask, no_ask, fetched_at from kalshi_quotes k
                  where k.sport = m.sport and k.ticker = m.ticker and k.fetched_at <= g.start_time
                  order by k.fetched_at desc, k.id desc limit 1) q on true
    where m.sport = %(s)s and m.market_kind = 'player_prop' and m.game_id = any(%(g)s)
      and m.player_id is not null and m.line is not null"""

CLOSE_HISTORY_SQL = """
    select h.game_id, h.player_id, h.stat, h.line, h.close_over, h.close_under, h.closed_at
    from quote_history h join games g on g.game_id = h.game_id
    where h.sport = %(s)s and h.venue = 'kalshi' and h.game_id = any(%(g)s) and h.player_id is not null
      and h.line is not null and h.stat = any(%(stats)s) and h.closed_at <= g.start_time"""


def closing_quotes(conn, gids: list[int], tips: dict | None = None) -> list[tuple]:
    """(game_id, player_id, stat, line, yes_ask, no_ask, closed_at, src): last price at or before each game's
    tip. Live kalshi_quotes win over compacted quote_history, which wins over its local archive."""
    params = {"s": config.SPORT, "g": gids, "stats": list(STATS)}
    live = [(*r, "intraday") for r in conn.execute(CLOSE_INTRADAY_SQL, params).fetchall()]
    hist = [(*r, "history") for r in conn.execute(CLOSE_HISTORY_SQL, params).fetchall()]
    arch = [(r["game_id"], r["player_id"], r["stat"], r["line"], r["close_over"], r["close_under"], r["closed_at"],
             "archive") for r in _kalshi_history_archive(gids)
            if tips and r["closed_at"] is not None and tips.get(r["game_id"]) and r["closed_at"] <= tips[r["game_id"]]]
    return _with_archive(_with_archive(live, hist), arch)


def build_close(conn, since: date, until: date) -> list[dict]:
    out = []
    for d, s in sorted(slates(conn, since, until).items()):
        for gid, pid, stat, line, ya, na, at, src in closing_quotes(conn, list(s["games"]), s["games"]):
            out.append({"game_id": gid, "player_id": pid, "stat": stat, "line": _f(line), "close_yes_ask": _f(ya),
                        "close_no_ask": _f(na), "closed_at": at.isoformat() if at else None, "close_src": src})
    return out


def write_csv(rows: list[dict], path: Path, fields: list[str] = FIELDS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main(argv=None, conn=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", type=date.fromisoformat, default=date(2026, 10, 1))
    ap.add_argument("--until", type=date.fromisoformat, default=None, help="default: yesterday (ET)")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[2] / "data/calibration/kalshi_replay.csv")
    ap.add_argument("--keep-dnp", action="store_true",
                    help="keep strikes of players who didn't play (actual 0, dnp 1; Kalshi settles them NO)")
    ap.add_argument("--close-out", type=Path, default=None,
                    help="instead of the replay, write pre-tip closing prices (CLV only) to this CSV")
    args = ap.parse_args(argv)
    from .util import slate_date, utcnow
    until = args.until or slate_date(utcnow()) - timedelta(days=1)
    fn = build_close if args.close_out else (lambda c, a, b: build(c, a, b, keep_dnp=args.keep_dnp))
    try:
        if conn is not None:
            rows = fn(read_only(conn), args.since, until)
        else:
            with connect() as c:
                rows = fn(read_only(c), args.since, until)
    except Exception as exc:  # noqa: BLE001
        print(redact(f"replay failed: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    if args.close_out:
        write_csv(rows, args.close_out, CLOSE_FIELDS)
        print(f"{len(rows)} closing prices -> {args.close_out}")
        return 0
    write_csv(rows, args.out, FIELDS + (["dnp"] if args.keep_dnp else []))
    print(f"{len(rows)} replayed strikes -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
