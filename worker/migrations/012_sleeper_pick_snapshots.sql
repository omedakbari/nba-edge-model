-- Phase 2 (docs/EDGE_V2_PLAN.md, DECISIONS.md D35). Omed applies it: cd worker && ../venv/bin/python -m prop_worker.migrate
-- (no workflow runs migrations). Then turn the nightly step on with the repo variable NBA_SLEEPER_SNAPSHOTS=1.
-- Numbering: sql/012_model_artifacts.sql is an unapplied PROPOSAL outside worker/migrations; if it is ever applied
-- it takes the next free number (013+).
--
-- sleeper_pick_snapshots: Sleeper's main line and price IN EFFECT at each slate's pick time (first tip - 60 min), per
-- player, stat and side, archived by the nightly job sleeper_snapshots BEFORE prune compacts book_quotes into
-- quote_history (which keeps only opening/closing prices). The Sleeper-gap backtest (prop_worker.sleeper_gap) reads
-- it so the gap rule can be graded on real pick-time Sleeper lines going forward.
create table if not exists sleeper_pick_snapshots (
    sport           text not null default 'nba',
    slate_date      date not null,
    pick_at         timestamptz not null,          -- first tip of the slate - 60 min
    game_id         bigint references games (game_id) on delete cascade,
    player_key      text not null,                 -- PropLine player key (player_id may be null)
    player_id       bigint references players (player_id),
    stat            text not null,
    side            text not null check (side in ('over', 'under')),
    line            numeric(6, 2) not null,
    price_american  integer,
    fetched_at      timestamptz not null,          -- when this price was first stored (<= pick_at)
    last_seen_at    timestamptz not null,          -- last time it was still quoted
    archived_at     timestamptz not null default now(),
    primary key (sport, slate_date, game_id, player_key, stat, side)
);
create index if not exists sleeper_pick_snapshots_game on sleeper_pick_snapshots (sport, game_id);

-- Same lockdown as 004/007/010/011: RLS on, no API-role access.
alter table sleeper_pick_snapshots enable row level security;
do $$
declare api_role text;
begin
    foreach api_role in array array['anon', 'authenticated'] loop
        if exists (select 1 from pg_roles where rolname = api_role) then
            execute format('revoke all on sleeper_pick_snapshots from %I', api_role);
        end if;
    end loop;
end $$;
