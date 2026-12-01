"""sleeper_snapshots: archive each slate's pick-time Sleeper lines before prune compacts them (DECISIONS.md D35).

Runs in the nightly BEFORE prune. For every slate in the last LOOKBACK_DAYS whose pick time (first tip - 60 min,
replay.PICK_LEAD_MIN) has passed, copies Sleeper's main line and price in effect at pick time (the newest book_quotes
row stored at/before pick, still seen within STALE_MIN of it) per player, stat and side into sleeper_pick_snapshots.
Idempotent: an archived slate is skipped.

OFF until migration 012_sleeper_pick_snapshots is applied: config.SLEEPER_SNAPSHOTS_ENABLED (NBA_SLEEPER_SNAPSHOTS=1).
Disabled -> a green, not-expected run. On with the table missing -> red, naming the migration.
"""
from __future__ import annotations

from datetime import timedelta

from .. import config
from ..card import STALE_MIN
from ..replay import PICK_LEAD_MIN
from ..runner import Context, JobResult

LOOKBACK_DAYS = 3          # prune keeps full intraday history until a game is 2 days old

PICK_TIME_SQL = """
    select distinct on (q.game_id, q.player_key, q.stat, q.side)
           q.game_id, q.player_key, q.player_id, q.stat, q.side, q.line, q.price_american, q.fetched_at, q.last_seen_at
    from book_quotes q
    where q.sport = %(s)s and q.book = 'sleeper' and q.game_id = any(%(g)s) and coalesce(q.line_type, 'main') = 'main'
      and q.fetched_at <= %(pick)s and q.last_seen_at >= %(from)s
    order by q.game_id, q.player_key, q.stat, q.side, q.fetched_at desc, q.id desc"""


def pick_time_rows(conn, gids: list[int], pick) -> list[tuple]:
    """(game_id, player_key, player_id, stat, side, line, price, fetched_at, last_seen_at) in effect at pick."""
    return conn.execute(PICK_TIME_SQL, {"s": config.SPORT, "g": gids, "pick": pick,
                                        "from": pick - timedelta(minutes=STALE_MIN)}).fetchall()


def slates_to_archive(conn, today, lookback: int = LOOKBACK_DAYS) -> dict:
    out = {}
    for d, gids, first_tip in conn.execute(
            """select game_date, array_agg(game_id), min(start_time) from games
               where sport = %s and game_date between %s and %s and start_time is not null
               group by game_date""", (config.SPORT, today - timedelta(days=lookback), today)):
        done = conn.execute("select 1 from sleeper_pick_snapshots where sport = %s and slate_date = %s limit 1",
                            (config.SPORT, d)).fetchone()
        if not done:
            out[d] = (first_tip - timedelta(minutes=PICK_LEAD_MIN), list(gids))
    return out


def run(ctx: Context) -> JobResult:
    if not config.SLEEPER_SNAPSHOTS_ENABLED:
        return JobResult(0, 0, expected=False, meta={"disabled": "NBA_SLEEPER_SNAPSHOTS unset (migration 012 first)"})
    if ctx.conn.execute("select to_regclass('public.sleeper_pick_snapshots')").fetchone()[0] is None:
        return JobResult(0, 0, red_reasons=["sleeper_pick_snapshots table missing: apply "
                                            "worker/migrations/012_sleeper_pick_snapshots.sql (prop_worker.migrate)"])
    rows_in = rows_out = 0
    archived = {}
    for d, (pick_at, gids) in sorted(slates_to_archive(ctx.conn, ctx.slate).items()):
        if pick_at > ctx.now:
            continue
        rows = pick_time_rows(ctx.conn, gids, pick_at)
        rows_in += len(rows)
        for gid, key, pid, stat, side, line, price, fetched, seen in rows:
            rows_out += ctx.conn.execute(
                """insert into sleeper_pick_snapshots (sport, slate_date, pick_at, game_id, player_key, player_id, stat,
                                                       side, line, price_american, fetched_at, last_seen_at, archived_at)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   on conflict (sport, slate_date, game_id, player_key, stat, side) do nothing""",
                (config.SPORT, d, pick_at, gid, key, pid, stat, side, line, price, fetched, seen, ctx.now)).rowcount
        archived[d.isoformat()] = len(rows)
    ctx.conn.commit()
    warnings = [f"slate {d}: 0 pick-time Sleeper lines to archive" for d, n in archived.items() if n == 0]
    return JobResult(rows_in, rows_out, expected=bool(archived), warnings=warnings, meta={"archived": archived},
                     volume_rule="warn")
