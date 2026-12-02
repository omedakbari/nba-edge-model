# Decisions log

Design choices made while fixing the 2026-11-24 audit (AUDIT_2026-11-24.md). Newest phase last.

## Phase 1: data integrity (2026-11-24)

**D1. DK-via-ESPN parser stays strict.** All 506 of today's `updated_at` values are `YYYY-MM-DDTHH:MMZ` and
parse correctly. 406 are genuinely hours old and 100 are up to 169 min in the future at scattered offsets.
Naive strings and epoch numbers stay rejected, never reinterpreted. The window and the allowed future skew
are now config values (`config/settings.py`: `QUOTE_MAX_AGE_SECONDS` = 900, `QUOTE_MAX_FUTURE_SKEW_SECONDS` = 0;
env overrides `NBA_QUOTE_MAX_AGE_SECONDS`, `NBA_QUOTE_MAX_FUTURE_SKEW_SECONDS`). I didn't loosen either:
loosening would let 10-hour-old prices into "fair" probabilities. Each rejected side records
`detail` ("stale: age 957.2 min" / "future: skew +123.8 min").

**D2. WARN is a status, not an exit code, inside a run.** A step that warns still exits 0 so the remaining
steps run. It appends a JSON line to `$NBA_WARN_FILE` (`src/utils/step_status.py`; same protocol in
`worker/prop_worker/util.py`). `nba.py run()` reads that file per step and records WARN. `run_daily.py`
collects every warning and exits **3** if anything warned (0 = clean, other = failure). The dashboard treats 3 as a
yellow banner, not a red error.

**D3. What counts as "input > 0, output 0".**
- DK via ESPN: sides offered > 0 and 0 passed the timestamp check.
- Fair board: book prop lines > 0 and 0 eligible props.
- Grading: saved picks > 0 and 0 graded; no picks file for yesterday (daily not run, or no games); team picks
  but 0 final scores.
- Card: games > 0 and 0 props in Supabase; props > 0 and 0 legs; injury data STALE; any team mismatch.
- Worker job red in `job_runs`.
Not warned: an injury-report name that didn't map to a player. Today's one is a two-way G League player with no
props, and a daily yellow nobody acts on would train ignoring yellow. These names are listed in the card's
Excluded section instead.

**D4. Injury status: the stricter source wins, unknown fails closed.** `worker/prop_worker/injury_status.py`.
Order: OUT > D > Q > GTD (incl. Day-To-Day/DTD) > UNK > P > AVL. Excluded: OUT, D, Q, GTD, UNK. On a
tie, the official report is shown as the source. Both sources' statuses and timestamps are kept on each leg.
This reverses the previous "official always wins" rule; the test that encoded it was replaced
(`test_stricter_status_wins_across_official_and_espn`).

**D5. Unmapped injury names are matched by normalized name + team** (diacritics, Jr/II/III, punctuation,
case via `names.normalize_name`) before giving up. What stays unmatched is listed, never silently ignored.

**D6. Injury staleness:** the card is STALE when the newest injury row (official or ESPN) is older than
`INJURY_MAX_AGE_H` (worker config, default 3 h, env `NBA_INJURY_MAX_AGE_H`), checked only for today's live
slate. Both feed timestamps are stored in the card JSON and shown on the Props tab.

**D7. Team mismatch: the roster ingest is authoritative.** If `players.team_abbr` is one of the game's two
teams, use it. If the roster has no team, fall back to the newest game log only when that team is in the game
(flagged). Anything else is excluded as "team mismatch" with roster team, last game-log team and game.
Previously a disagreeing roster team was silently replaced by the game-log team.

**D8. Worker health reads `job_runs` read-only** (`src/data/worker_health.py`), newest row per job in 3 days.
A green job with warnings is shown yellow. Jobs older than their expected cadence are yellow ("no run for N h").
Red reasons are shown verbatim so validate names the player. The dashboard caches it for 5 min.
Supabase unreachable → "unknown" (yellow), never a crash.

## Between phases (2026-11-24)

**D8a. Validate: one-source DNP is a match.** Minutes missing in one source and under 1.0 in the other
(AJ Green, 11-23: ESPN None vs PropLine 0.15) count as a DNP match (`validate.dnp_match`, `DNP_MINUTES = 1.0`).
This applies both ways round. Both sources missing is still a mismatch.

**D8b. `run_daily.py --dry-run`.** No ledger or Supabase writes (card without `--log`). Today's card, brief and
picks files are untouched: the card goes to `data/runs/dry-<stamp>/`, boards run without `--save`, the brief is
skipped and grading runs with `--no-save` (rolled back). The data refresh is skipped. Append-only archives
(live and quote snapshots, fair-board and stack revisions) are still written. The Today page can launch it
(`start_run(dry_run=True)`) and labels it as a dry run.

**D8c. Unmapped injury name (Zack Austin, CLE)** is not a normalization miss: no such player is in `players`.
Two-way players aren't in the roster ingest (same for Jonas Aidoo and Rafael Castro).

## Phase 2: one blend config and calibration (2026-11-24)

**D9. One blend config: `config/model.yaml`** (loader `config/model_config.py`; the worker reads the same file).
It holds `props_model.l10_weight` 0.40, `card.hist_weight` 0.35 (+ `no_market_shrink` 0.5),
`team_ratings.season_weight` 0.65 and `prop_prior.signal_weight` 0.5. Values are unchanged; only their home
moved. Fitted artifacts (`market_blend.json`, `card_calibration.json`) are deliberately not in it.
`tests/test_model_config.py` fails on any new hard-coded blend ratio. Research scripts are allowlisted by name.

**D10. Card calibration is fit on what the card selects on, not on p alone.** The replay
(`worker/prop_worker/replay.py`, no lookahead) shows raw p is calibrated over all 20,152 strikes. But in the
legs the card's rules pick, raw p was .756 against a .670 hit rate. Within each edge bucket the hit rate
tracks the market mid, not the card's p. Isotonic regression on p alone (the brief's default) fixed the
average but not the slice that matters: legs passing the card's rules after isotonic calibration hit 71% at an
80¢ average price. So Kalshi uses **`logit2`**: logistic regression on logit(market mid for the side) and
dev = (raw p − mid)/W_HIST (history − market), fit only on the **card region** (sides with raw p > ask).
On held-out 11-18 → 11-23 data, for legs the raw rules selected, Brier went .2323 → .2238 (isotonic .2325,
market mid .2241) and mean p went .756 → .635 against .670 actual. Isotonic stays in the report for comparison.

**D11. One pooled Kalshi map.** Per-stat maps (≈1-2k fit rows each) had unstable coefficients (PRA b_mid .35,
b_dev 3.3) and were no better on the test split. Per-stat maps kick in at ≥ 5,000 fit rows (`MIN_FIT`).

**D12. Time split with only 13 slates of history.** Kalshi player-prop quotes exist from 2026-11-11, so a
2-week holdout would leave nothing to fit. Fit on 11-11 → 11-17, test on 11-18 → 11-23. The shipped map
is refit on all dates (n and dates are in the artifact). Opening quotes (pruned days) are used only when first
seen before pick time (first tip − 60 min), and never the closing price. Intraday quotes must be the newest within 45 min before
pick time. Rows are correlated (many strikes per player-game; 1,244 player-games), so the effective n is
far below 20k.

**D13. Sleeper: shrunk ledger offset, no replay yet.** n=75 graded legs, hit .640 vs p .648. Offset
−0.0078, shrunk by n/(n+100) to −0.0033. The ledger joins the Kalshi fit once n ≥ 300 per bucket family.
The ledger keeps `p_at_placement` = **calibrated** p (what the rules used). Raw p and the side's mid go into
`note` (`p_raw=…, mid=…`) so the ledger can still be scored raw, with no schema change. Optional schema
change for a proper column: `sql/proposed_2026-11-24_bets_p_raw.sql` (not applied).

**Consequence (2026-11-24 slate):** the calibrated card shows 0 Kalshi legs where the raw card showed 8.
On the test split, the raw card's selected Kalshi legs lost 3.6¢ per contract after fees. The hit-rate history
adds no information over the Kalshi price in this sample.

## Phase 3: cloud safety, replay archive, refit cadence, grading, backtest (2026-11-25)

**D14. The card is built only on the Mac; a missing calibration artifact fails closed.** No workflow runs
`prop_worker.slate --card` (ingest, nightly, tests and healthcheck don't touch it), so the cloud never needs
the gitignored `card_calibration.json`. If the artifact is missing anywhere, `Calibrator.load()` returns a
*missing* calibrator: the card withholds every Kalshi leg (`stats.kalshi_withheld`), labels Sleeper p
"UNCALIBRATED (raw p)", the card step goes WARN naming the file, and the Today page and run log carry a
calibration WARN. `Calibrator.identity()` is the explicit raw-p calibrator for tests and research only.
How the cloud would get the map if it ever builds the card: **a Supabase `model_artifacts` row**
(`sql/012_model_artifacts.sql`), upserted by the local refit and read-only in the cloud. Rejected:
committing the JSON (the repo is public and the report embeds ledger and replay aggregates) and refitting in the
nightly (it would need sklearn plus the private replay in CI). Not built now because no cloud consumer exists.

**D15. Pick-time Kalshi snapshots are archived before prune.** Prune compacts intraday quotes 2 days after
tip into opening and closing prices only, which loses the pick-time price the replay needs.
- New nightly job `pick_snapshots`, ordered before `prune`. It copies the price in effect at each slate's
  pick time (first tip − 60 min) for every player-prop strike into `kalshi_pick_snapshots`
  (`sql/011_kalshi_pick_snapshots.sql`). It's idempotent per slate and ticker.
- The replay reads it ahead of opening quotes.
- OFF until the SQL is applied: `config.PICK_SNAPSHOTS_ENABLED` (env `NBA_PICK_SNAPSHOTS`). When off, it's a
  green no-op; when on with the table missing, it's red and names the migration.
- Also fixed in the replay: `kalshi_quotes` stores a row only when the price changes. The pick-time price is
  the newest row fetched at or before pick time that was still seen within 45 min, not "a row fetched inside
  the window". The old query dropped every held price. Replay rows went from 20,152 to 22,048 over 14 slates.

**D16. Two-way / G League injury rows aren't a mapping problem.** Reasons matching "two-way" or "G League"
don't count toward the injuries job's "stored without a player_id" warning (listed in
`meta.two_way_not_in_roster`). The card lists them as "not in roster ingest — two-way". They aren't added to
the roster ingest.

**D17. Catch-up grading.** Both graders take `--catch-up [--since D]`: every date with a picks file that is
before today, after the last successful grade and not yet graded (`src/utils/grading.py`). `nba daily` uses it
in place of "yesterday". It's idempotent: graded dates are skipped and writers dedupe. Lag = game days with
box scores after the last success, up to yesterday; more than 1 is a WARN naming each day and why. Holes
before the last success (11-21 → 11-23: no picks were saved) can't be graded and don't count. Backfilled
11-20 (9 games, no picks) and 11-24 (BOS −10.5 LEAN won ATS; DAL@DEN UNDER STRONG won).
Market props: every market file since 11-15 holds 0 picks (no +EV candidates), so there is nothing to grade.

**D18. Backtest = the held-out season only.** All six models were refit on 2019-20 → 2025-26
(`test_season: None`), so the old "2024-25 test set" pages were in-sample. They're kept, labelled
IN-SAMPLE. `src/backtest/model_backtest.py` scores 2026-27 at Kalshi N+ thresholds (7 strikes around each
projection) and at the legacy L10 line. Null features are never filtered: every row with a box score and
min_L10 ≥ 20 is scored and every drop is counted (test asserts in = scored + counted drops).

**D19. Worker health: intraday jobs aren't stale overnight.** injuries, kalshi, propline and schedule are
checked for staleness only from 13:00 ET (posting opens at 12:00) to midnight. A 5-hour gap at 2 AM PT was a
false yellow.

**D15 update (2026-11-25).** Migration 011 applied to Supabase by the user (`worker/migrations/011_kalshi_pick_snapshots.sql`,
identical to `sql/011`). `PICK_SNAPSHOTS_ENABLED` now defaults ON (`NBA_PICK_SNAPSHOTS=0` disables). Scheduled nightly
runs check out the default branch, so the job starts after the merge to main. Its first run archives every slate in
the last 3 days whose intraday quotes prune hasn't compacted yet. `sql/012_model_artifacts.sql` stays unapplied.

## Phase 4: dashboard (2026-11-25)

**D20. Projection column is partial.** It's the ML projection from the fair board (`data/fair/<date>.json`),
which only covers props with a fresh DK-via-ESPN line, so it's usually blank and the page says so. A projection
for every card leg needs the six models run for every slate player, independent of book lines (follow-up).

**D21. Health panel = 9 tiles** (`dashboard/health_view.py`): Game logs (boxscores + validate + local DB),
Rosters, Injuries (+ card STALE → red), DK (ESPN), Kalshi, PropLine/Sleeper, Grading (catch-up lag),
Calibration (missing → red) and Daily run (exit 0 / 3 / other). Each shows its last success; problems are
spelled out under the grid. Worker job data is cached 5 min.

**D22. Player Lookup reads the local `data/nba_edge.db`** (refreshed by the daily run; the as-of date is
shown) for the season log, plus today's card JSON for props, ladders and injury status. The old 2024-25 view
sits behind the "2024-25 test set" toggle.

## Edge v2, Phase 0: back to green (2026-12-01)

**D23. The nightly re-downloads last night's box scores before validate (`box_refresh`).** Nightly run 46533563021
(2026-11-30) went red: validate on 11-29 found Mike Conley ast ESPN 1 vs PropLine 0 and Mohamed Diawara blk ESPN 0 vs
PropLine 1. It wasn't a code crash. Our ESPN rows were the first copy, stored soon after each game. ESPN's own box
score, checked on 11-30, already showed 0 and 1, the same as PropLine. So ESPN had posted stat corrections that
we never picked up. The recheck queue (D-validate, migration 010) only fixes a sampled mismatch a night later, after
the red has already fired. It also never touches the players outside the 10-player sample. The fix is a new
nightly-only job `box_refresh` (`worker/prop_worker/jobs/boxscores.py` `refresh_run`), ordered after `boxscores` and
before `validate`. It re-downloads every one of last night's ESPN finals (the same date validate checks, about 10
requests), writes every value that changed and regrades the bets that depend on it (`bets.regrade`). Each
correction is a warning naming the player, the change and any bet that flipped. Open validate rechecks for a
corrected cell are settled so they aren't reported twice. Rows from nba_edge_db are never overwritten. A game that
fails the points-sum check is left as it was and goes red. Ingest is unchanged. Rejected: re-fetching only the
sampled mismatches inside validate, because stale stats for every other player would still feed hit rates and grading.
Tests: `worker/tests/test_box_refresh.py`.
Data loss: in that run `pick_snapshots` (3,911 rows) ran before `prune`, and the runner carries on after a red
job, so nothing was lost in it. The check for every slate since 11-25 is in the Phase 0 report.

**D24. Worker CI installs `requirements-dev.txt`.** Since `ed54a2f`, two tests in `worker/tests/test_calibration_apply.py`
import `src.models.calibration`, which imports numpy **and** pandas at the top. CI installed only
`worker/requirements.txt`, so they failed with ModuleNotFoundError. numpy and pandas are added to
`worker/requirements-dev.txt` (same lower bounds as the root requirements), not to `requirements.txt`, whose hash keys
the ingest and nightly venv caches. `.github/workflows/tests.yml` installs the dev file, its pip cache keys on both
files, and it also triggers on `src/models/calibration.py` and `config/**`, which those tests depend on. pgserver
comes along with the dev file. It's unused in CI, because conftest prefers TEST_DATABASE_URL. Proof: a fresh Python 3.12
venv with only `requirements-dev.txt` passes all 451 worker tests.

**D23 update (checkpoint A, 2026-12-01).** `box_refresh` does not replace the 798caa8 recheck queue; the two cover
different time windows. `box_refresh` re-downloads one night (last night) for every player, before validate. The
recheck queue re-downloads, one night later, only the cells validate still found in dispute *after* the refresh.
That is ESPN's slower corrections, the Rupert 11-28 stl 2→1 kind. Both write through the same game_logs update and
`bets.regrade`. When `box_refresh` corrects a cell that already has an open recheck, it closes the recheck, so a
correction isn't reported twice. No dead code. The two 11-29 rechecks (Conley ast, Diawara blk) are still open and
will be corrected by the 12-01 nightly's recheck. Data loss since 11-25, checked read-only in Supabase: every slate
with games has pick-time snapshots (11-22 1,456 · 11-23 2,259 · 11-24 704 · 11-25 2,001 · 11-27 2,779 · 11-28 1,072
· 11-29 2,299 · 11-30 1,612). `pick_snapshots` ran before `prune` on every day. 11-26 (Thanksgiving) has no games
in `games` and none on ESPN's scoreboard, so it isn't lost data. Slates 11-11 → 11-21 only have opening prices. They
were compacted before the archive existed (known, D15).

## Edge v2, Phase 1: the scoreboard (2026-12-01)

**D25. The scoreboard scores the card region, walk-forward.** `src/evaluation/scoreboard.py`. Rows are every
(strike, side) where the card's raw p is above the side's ask: every side the card could ever pick, and the rows
`card_cal` is fit on. Every source is scored on the same rows: `market` (side mid), `card_raw`, `hist_only` and
`card_cal`. `hist_only` is the Kalshi card's own history term, (h10+0.5)/(n10+1). It isn't `p_hist`, which is the
Sleeper formula (L10+L15+season). The shipped calibration map is fit on every slate, so scoring it on those slates is
in-sample. `card_cal` is therefore walk-forward: each slate is scored by a logit2 map (`calibration.fit_kalshi`) fit
only on earlier slates, starting once 7 slates exist. With history starting 11-11, scoring starts 11-18. Every
verdict uses only those held-out rows. The shipped map is shown separately, labelled IN-SAMPLE. Log loss clips p at
1e-4, the same as the calibration report.

**D26. Empty-book Kalshi quotes are excluded from the scoreboard.** 791 of 29,959 replayed strikes (2.6%, on every
slate) have yes_ask 0 and no_ask 1. That means nothing was for sale, so it isn't a price. Their "mid" of 0 cost the
market ~9 nats of log loss whenever the strike hit, and that made `card_raw` look better than the market on log
loss while it was worse on Brier. The scoreboard drops strikes unless both asks are strictly between 0 and 1, and it
prints the count. None of them was ever selected: with a mid of 0 the card's p is at most the history weight, below
0.68. **Not changed (Omed's call):** they still enter the calibration fit's card region (`src/models/calibration.py`
`card_region`), and the live card doesn't reject them explicitly.

**D27. Bootstrap and CLV.** The bootstrap resamples whole player-games (slate date, player), 2,000 draws, seed
20261201, and reports a percentile 90% interval. Each draw is (sum of cluster sums) / (sum of cluster sizes), so a
duplicated row inside its own player-game adds nothing (tested). A source "beats market" only when the whole 90%
interval of Δ log loss AND of Δ Brier is below 0. Closing price = the last Kalshi price stored at or before that
game's tip, from live `kalshi_quotes` or else `quote_history` with `closed_at <= tip`. Prune's close falls back to an
in-game row when a line had no pre-tip price, so that filter is required. It's exported only by
`prop_worker.replay --close-out` into `data/calibration/kalshi_close.csv` and joined only to selected legs for CLV.
A test poisons every close and checks that no score moves. CLV is reported ask vs ask (what we'd pay at close minus
what we paid) and mid vs mid, in cents.

**D28. Ledger in the scoreboard.** Graded card legs (Supabase, read-only, cached by `--fetch` to
`data/calibration/card_ledger.csv`), clustered by (slate date, player). Market = the side mid in the bet note.
Only legs logged after calibration carry one, so n is reported, and the Sleeper offset is in-sample for these legs.
There's no Sleeper replay and no timestamped Sleeper no-vig history, so Sleeper can't be scored on held-out rows
yet (Phase 2's archive is what fixes that).

**D21 update.** Health panel = 10 tiles. The 10th, **Scoreboard**, shows the newest scoreboard's `card_cal` Δ log
loss vs market with its interval. That's information, not a colour: yellow only if the scoreboard is over 8 days
old, unknown if there's none. It also shows the Supabase database size from prune's `job_runs.meta.db_mb`, with a
least-squares growth rate over 14 days and the dates the trend reaches 400 and 500 MB. The tile is yellow from 400 MB
and red at 500. Note that prune itself goes red above 400 MB, so the nightly turns red at the same moment.

**D29. Database growth (2026-12-01).** 301 MB (prune, MB = 1e6 bytes) on 11-30. Growth is 2.2 MB/day for 11-21 →
11-29, 3.7 MB/day for 11-21 → 11-30 and 5.5 MB/day over 14 days. At those rates the database reaches 400 MB between
12-18 and 01-27, and 500 MB between 01-05 and 03-14. Every rate fills it before the regular season ends in mid-April.
The biggest tables are kalshi_quotes 95 MB, book_quotes 87 MB, game_logs 50 MB and quote_history 23 MB. Not acted on
yet; deciding what to trim is Omed's call.

**D30. Empty-book quotes are dropped from the calibration fit too (Omed, 2026-12-01).** `src/models/calibration.py`
`tradeable()` (the scoreboard uses the same function) filters the replay before `sides()`. The refit prints
"dropped N empty-book quotes" and stores `kalshi.empty_book_dropped` in the artifact. On the 12-01 replay: 791
dropped, card-region rows 16,396 → 16,312, and the pooled logit2 goes from b0 −0.085, b_mid 0.953, **b_dev +0.655**
to b0 −0.004, b_mid 1.010, **b_dev −0.006**. With those rows gone, the hit-rate history gets no weight and the
calibrated p is the market mid. The history's apparent signal came from quotes with nothing for sale.
The card still shows 0 Kalshi legs. The scoreboard already excluded these rows (D26), so its numbers don't change.

## Edge v2, Phase 1.5: database space (2026-12-01)

**D31. PrizePicks: archive and verify first, then the flag.** `NBA_DROP_PRIZEPICKS=1` (repo variable, passed by
`ingest.yml`; unset = off) makes propline stop requesting and storing PrizePicks. It's **refused** (PrizePicks
still stored, with a run warning) until a green `job_runs` marker with job `db_archive`, target `prizepicks` exists.
Only `prop_worker.archive delete --confirm` writes that marker, after the local and iCloud copies check out. Prune
never deletes markers. The flag itself deletes nothing: PrizePicks stays in `BOOK_QUOTE_BOOKS` for prune, so rows
stored before the flag took effect are compacted into quote_history as usual and archived later by the weekly
`quote_history` run. Nothing in worker/, src/ or dashboard/ reads PrizePicks rows. (`scripts/generate_todays_picks.py`
scrapes PrizePicks' own API.)

**D32. Archive, then delete, with two verified copies.** `worker/prop_worker/archive.py`.
- **export** is read-only: one REPEATABLE READ snapshot written to `data/archive/<target>/<stamp>/<table>.parquet`
  (gitignored) plus `manifest.json`. The manifest records the SQL count, the Parquet count read back, a primary-key
  hash, a content hash of every row, the date range, the row-data MB and the sha256. Only after that check passes is
  the run copied to iCloud Drive (`~/Library/Mobile Documents/com~apple~CloudDocs/nba-edge-archive/`) and the copy's
  sha256, row count and key hash checked.
- **delete** is a dry run by default (table, rows, date range, MB). It refuses unless both copies check out and
  Supabase still has exactly the archived rows (count and content hash). `--confirm` deletes exactly the archived
  keys in one transaction, rolled back unless the deleted count equals the archived count, then writes the marker.
- **Targets:** `prizepicks` = quote_history PrizePicks rows closed more than 3 days ago. `quote_history` and
  `snapshots` = older than 21 days (weekly). `game_logs` = seasons before last season (before 2025-10-01): the card
  (`slate.py` h2h_since) and the replay read only from last season on, and training reads `data/nba_edge.db`.
- **History stays readable:** the replay reads opening prices, pick-time snapshots and closing prices back from the
  archive (Supabase wins while both exist). A test archives and deletes every quote row and gets identical replay
  rows.
- **Preview on 12-01 (read-only):** prizepicks 12,033 rows (2.5 MB of row data); game_logs 111,960 rows from
  2019-10-22 to 2025-06-22 (14.3 MB of row data, ~39 MB with indexes); quote_history and snapshots 0 rows (the
  oldest Kalshi history is 11-11, so the 21-day windows start filling from 12-02).

**D33. VACUUM FULL as a guarded script.** `prop_worker.archive vacuum`, through the project connection. It's a dry
run by default. It refuses outside 04:00–10:00 ET, while any worker job has been `running` in the last hour, and for
any table whose rewrite (a full new copy before the old one is dropped) wouldn't fit in the quota's free space with a
20 MB margin. Only the five big tables are allowed. Each table gets a 30 s lock timeout and a 15 min statement
timeout.

## Edge v2, Phase 2: Sleeper vs Kalshi gaps (2026-12-01)

**D34. Breakeven = each Sleeper pick's own price.** PropLine lists every Sleeper main line with an American price per
side (e.g. 11.5 pts over −145 / under −114), not fixed card multipliers. Each leg's breakeven is therefore that
price's implied probability. That's the only Sleeper price we store with timestamps, and it needs no invented numbers.
Omed asked for my recommendation; this is it. The plan's card-payout table is kept as an optional comparison:
`config/model.yaml` `sleeper_gap.payouts` (Omed's entries, empty by default) with `payouts_as_of`, per-leg breakeven
`payout ** (-1/legs)`, flagged after 30 days. **Unverified assumption:** that PropLine's Sleeper price is what Sleeper
pays for that pick. Check one line against the app.
- **Mapping:** Sleeper `X.5` = the Kalshi strike `X+1`+, stored with the same line X.5 on the same
  game/player/stat. Whole-number Sleeper lines (a push is possible), stats Kalshi doesn't list, and lines with no
  strike are listed as unmapped with the reason.
- **Fair p:** the Kalshi mid for the side, only with both asks strictly between 0 and 1, a spread
  (yes_ask + no_ask − 1) ≤ `max_spread`, and quotes ≤ 45 min old.
- **Gap:** fair − breakeven, shown when ≥ `min_gap`.
- **Settings:** `max_spread` 0.06 and `min_gap` 0.02 are hand-set and never fit. The 2¢ comes from the plan. 6¢ keeps
  roughly the 85% of quotes up to the 85th percentile of the backtest's spreads (median 2¢, 90th percentile 8¢).
- **Card rules:** the card's injury exclusion runs first (stricter-of-two OUT/D/Q/GTD), then one prop per player (best
  gap) and at most 2 legs per game.
- **Where it shows:** a "Sleeper gaps" block on the text card, in the card JSON (`sleeper_gaps`) and on the Today page.

**D35. Sleeper history: backtest now on opening prices, archive pick-time lines going forward.** What exists with
timestamps: `book_quotes` has every Sleeper price change only for the last ~2 days (prune compacts after that), and
`quote_history` has each Sleeper line's opening and closing price and time for 11-11 → 11-28. Nothing records the
price at pick time.
- **Backtest** (`prop_worker.sleeper_gap --backtest`, read-only, `data/calibration/sleeper_gap_replay.csv`). Sleeper
  price at pick, best source first:
  1. intraday: newest row at/before pick, seen within 45 min;
  2. archived snapshot;
  3. opening: the line posted before pick and still quoted at pick, `opened_at <= pick <= closed_at`, at its opening
     price, which is a stand-in labelled lower confidence.
  The Kalshi price at pick is `replay.pick_quotes` (the calibration replay's exact rule, factored out). Closing
  prices are never read.
- **Going forward:** the nightly job `sleeper_snapshots` (before prune) archives Sleeper's line and price at pick for
  every player/stat/side into `sleeper_pick_snapshots`. Migration `worker/migrations/012_sleeper_pick_snapshots.sql`
  is applied by Omed; no workflow runs migrations. The job is OFF until the repo variable `NBA_SLEEPER_SNAPSHOTS=1`;
  on with the table missing, it's red and names the migration.
- **Weekly:** the archive target `sleeper_snapshots` moves rows older than 21 days to Parquet, and the backtest reads
  them back (tested). `sql/012_model_artifacts.sql` (an unapplied proposal) would take 013+ if ever applied.

**D36. Gap legs in the ledger.** With `--log`, every shown gap leg is logged as `source=card`, `platform=sleeper`,
with `p_at_placement` = the Kalshi fair p and the note `sleeper gap, gap=…, breakeven=…, slp_price=…, kalshi=…,
spread=…, mid=…`. The ledger's unique key (slate, platform, player, stat, side, line) means a gap leg and a regular
card Sleeper leg on the same pick share one row. The gap version is logged, with the card's own p as `card_p=`.
Gap legs never enter the Sleeper calibration offset fit (`calibration.is_gap_leg`), because their p isn't the card
formula's. The scoreboard reports them as a separate "sleeper gap legs" platform.

**Backtest result (2026-12-01, 11-12 → 11-29, 17 slates).**
- **Sides:** 13,170 Sleeper sides (11,710 priced by opening stand-in, 1,460 intraday). 5,326 are usable; the rest have
  no Kalshi strike at the line (7,028), a wide spread (788) or an empty Kalshi book (28).
- **Who prices better:** Kalshi's fair p predicts outcomes slightly better than Sleeper's own no-vig price,
  Δ log loss −0.0017 [−0.0033, −0.0000]: borderline.
- **The card rule** selected 41 legs (41 player-games): hit 65.8% vs mean breakeven 51.8%, hit − breakeven +0.141
  [+0.016, +0.262], single-pick ROI +26% [+2%, +50%]. **All 41 rely on the opening-price stand-in.** The real
  pick-time price may have moved, most likely toward Kalshi, which would shrink the gap. And 41 legs is small.
- **Status:** promising, not proven. The forward archive (D35) is what can confirm it at real pick-time prices.

**D35 update (review, 2026-12-01): the opening-price backtest is retracted.** The reviewer pointed out that the 41
card legs paired Sleeper's *opening* price with Kalshi's *pick-time* price, so Kalshi had hours more news. Checked
read-only:
- **Time-matching:** no Kalshi quote at or before the Sleeper timestamp survives for 34 of the 41 legs, because the
  Sleeper prices were a median 17.7 h old and Kalshi listed later. 7 have only an approximate match (Kalshi's
  opening price, repriced later), and 0 match exactly.
- **Re-selected with the time-matched Kalshi price** (exact + approximate): 20 legs, hit .550 vs breakeven .562,
  hit − breakeven −0.012 [−0.215, +0.186]. Only 6 overlap with the original 41. The log-loss edge shrinks to
  −0.0006 [−0.0029, +0.0019].
- **Sleeper repriced all 41 legs before tip** (median 23 price changes) and none ended at its opening price. On 38
  of the 41 the price moved against us: mean breakeven .518 → .593. At Sleeper's last pre-tip price the mean gap is
  −3.4¢, and only 8 of 41 still clear 2¢.
- **Conclusion:** the +14-point result came from a price that couldn't be bet at pick time. It's an artifact.

**Fix:** the backtest uses an opening Sleeper price only when Sleeper provably never repriced that line before tip
(both sides close == open, ≤ 2 rows). Otherwise the side is kept as `opening_repriced` with "pick-time price
unknown" and is never scored (test: `test_backtest_never_scores_an_opening_price_sleeper_repriced_before_tip`).

**Re-run:** all 11,710 opening sides were repriced, so only the 1,460 intraday sides remain (both prices at pick,
2 slates). Of those, 642 are usable, and **0 legs** reach a gap of 2¢ (mean gap −6.3¢). Kalshi vs Sleeper's own
no-vig price: Δ log loss −0.0013 [−0.0030, +0.0004], not significant.

**What this means:** there's no evidence for the gap rule yet. It stays display-only, and its ledger legs, logged at
real current prices, plus the forward `sleeper_snapshots` archive are the only valid tests. Robustness at the
retracted 1/2/3/4¢ cut-offs is recorded in the review answer for reference only.

## Edge v2, Phase 3: projection engine v2 (2026-12-01)

**D37. Data audit: what the projection may use.** Read-only. Every input is used only where it can be proven knowable
at pick time (first tip − 60 min):
- **Box scores:** `data/nba_edge.db` game_logs (NBA.com), 2019-10-22 → 2026-11-29. There's no per-row "known at" time.
  A game is knowable once it has ended, so only games before D are used (shift-based features). NBA.com stat
  corrections that land later are a residual risk of ±1 on a few rows. The Supabase copy of 2019-25 is in the Parquet
  archive and identical.
- **Absences:** nba_edge.db has no rows for missed games, so games missed and games since return come from the
  team's schedule before D.
- **Rest and back-to-backs** come from game dates. **Opponent and team strength and pace** are computed as of D from
  earlier box scores, shrunk toward the previous season (`config/model.yaml` projection_v2, never fit). The in-season
  `team_stats` aggregates are not used.
- **Left out:**
  - Game spread/total. Opening lines exist for 2019 → 2026-06, but the `game_odds` "pick_time" snapshots for the
    scored slates were captured before pick for only 86 of 143 games, and 5 slates have none.
  - The starter flag (ESPN rows only, from 2026-11-09).
  - Teammate absences in the main model: timestamped injury rows exist only from 2026-11-10 (Supabase `injuries`,
    append-only, `fetched_at`).
- **Kalshi prices:** the calibration replay (pick_quotes; rows never overwritten).

**D38. Projection v2 model (§3a–3c).** All selection used train 2019-20..2024-25 and validation 2025-26. The final
fit is through 2025-26, and 2026-27 is never used to choose or fit anything. Artifact:
`data/processed/models/projection_v2.json` (+ .pkl).
- **Minutes:** HistGradientBoosting with absolute-error loss on as-of features. MAE 4.80 vs L10 average 5.21 on
  2025-26, and **4.64 vs 5.36 on held-out 2026-27** (L5 is 5.20), so Phase 3 continues. Minutes are drawn from
  the selection fit's out-of-sample 2025-26 residuals by predicted-minutes bucket.
- **Rates:** three-level empirical-Bayes shrinkage (career → previous season → this season), with strengths fit
  per stat on 2025-26 Poisson log-likelihood: pts (200, 800, 200), reb (100, 1600, 200), ast (50, 800, 100),
  fg3m (100, 800, 200). The opponent-allowed × pace adjustment improved validation log-likelihood for all four
  stats, so it is kept.
- **Distributions:**
  - pts: discretized normal with variance 2.6·μ (validation log-likelihood −2.802 vs NB −2.849);
  - reb/ast/fg3m: negative binomial with dispersion 48 / 29 / 26.
  P(stat > line) comes from a seeded Monte Carlo (4,000 draws) in which minutes are drawn once per simulated game
  and shared by every stat (pra = pts + reb + ast).

**D39. Every variant evaluated** (pre-registered; the verdict uses only `main`):
- `main`: HGB minutes, drawn; opponent/pace on; pts discretized normal; no teammate absences.
- `fixed_minutes`: minutes not drawn.
- `l10_minutes`: L10 average minutes with its own residuals.
- `no_opp`: no opponent/pace adjustment.
- `nb_pts`: pts as negative binomial.
- `absence` (A1): trained on realized teammate absences, served only from Out rows fetched before pick.
- Exploratory checks added after the first results: a market re-calibration baseline (the anchor without the
  projection term), the DNP-inclusive "unconditional" population, and an availability-vs-projection attribution
  (D40).
- All variants score within ~0.002 of each other. Every anchored variant has c between 0.40 and 0.47 with the
  interval above 0.

**D40. Results, and Kalshi settles a DNP as NO.** *(The DNP = NO premise is wrong; see D41. The DNP-inclusive results below are invalid. The played-only results stand.)*
- **Why DNPs matter:** Kalshi's rule text is "If [player] records N+ … resolves to Yes", so a DNP resolves **NO**.
  The played-only replay used since Phase 1 drops 4.5% of tradeable strikes (1,379 from 78 player-games, priced
  like everyone else at a mean YES of 0.433). That flatters any p that assumes the player plays.
  `prop_worker.replay --keep-dnp` (default off) keeps them with outcome NO.
- **Unconditional p:** P(YES) = P(plays) × P(stat > line | plays). P(plays) is the walk-forward play rate of the
  injury-status class known at pick time.
- **Held out 11-18 → 11-29 (11 slates)**, with player-game [pg] and slate bootstraps:
  - **Scoreboard rows (card region):** proj +0.0067 [+0.0022, +0.0111] and proj_mkt +0.0006 [−0.0016, +0.0028].
    Neither beats the market.
  - **All strikes, played only:** proj_mkt −0.0029 [−0.0048, −0.0010], but [−0.0081, +0.0008] by slate.
    Re-calibration alone gives +0.0002, so the gain is the projection term.
  - **All strikes, DNP included:** p_uncond_mkt −0.0067 [pg −0.0099, −0.0038; slate −0.0124, −0.0021], c = 0.57
    [0.47, 0.66].
  - **Attribution:** availability alone (anchored market × P(plays)) −0.0045 [−0.0077, −0.0014]. The projection alone
    assuming play −0.0038 [−0.0060, −0.0017]. The projection beyond availability −0.0022 [−0.0046, +0.0003] is
    **not** significant.
  - **Card region, DNP included:** nothing beats the market (p_uncond_mkt −0.0016 [−0.0051, +0.0020]).
- **Gate (3e):** the card switches only if proj_mkt beats the market AND card_cal on the scoreboard rows → **refused**.
  The projection is display-only: `python -m src.models.projection_v2 --slate D` → `data/projections/D.json`
  (conditional on playing, labelled). The Today board's Projection column falls back to it.
- **Follow-up, not built:** the Phase 1 scoreboard and the card calibration replay are played-only, which is biased
  given NO-on-DNP. They should move to the DNP-inclusive replay. Log-loss gains are not profit either: spreads
  (median 2¢) and fees were not modelled here.

**D41. Kalshi settles a DNP at a fair price, not NO. D40's DNP-inclusive results are INVALID (2026-12-02).**
- **Evidence (read-only GETs, Kalshi public API):** every player-prop market's `rules_secondary` says "If a player is
  inactive, or active but never takes the court, the market settles to a fair price. Once a player enters the game
  the market settles based on the player's [stat] recorded." The `rules_primary` text ("records N+ … resolves to
  Yes") that D40 relied on is not the whole rule. `kalshi_markets` stores only `rules_primary`, which is how D40
  missed it.
- **Settled results:** all 78 DNP player-games in the replay were found: 1,421 markets, all `finalized`, `result`
  = `scalar`, 1,359 with `expiration_value` "Confirmed DNP". The settlement value was never $0 (min $0.01, mean
  $0.46). On the 560 replay YES rows they track the pick-time mid (mean mid 0.720 vs mean settle 0.763, corr 0.88,
  mean |diff| 4.9¢).
- **Consequences:**
  - The "unconditional" population (DNP strikes scored as NO) is wrong, and so is everything built on it in D40:
    p_uncond_mkt −0.0067, c = 0.57, the attribution numbers, and the card-region DNP line. The checkpoint D
    report's availability result (§5) is invalid.
  - The played-only results in D37-D40 stand. A fair-price settlement carries no outcome information, so dropping
    DNP strikes (the Phase 1 replay) is the right population. The scoreboard, the card calibration replay and
    `replay --keep-dnp` (default off) stay as they are. The D40 follow-up ("move to the DNP-inclusive replay") is
    cancelled.
  - **Grading is unchanged.** Kalshi DNP legs grade `void` (P&L 0), and the true P&L is settle − price. The one
    ledger case, bet 186 (Maxey AST 4+ YES at 77¢, 11-18, card leg, not placed), settled at 78¢: +1¢ before fee,
    so void is within a cent. Nothing to regrade.
- **Exploratory (display-only), the availability-only idea with real settlements:** buy NO at the pick-time ask
  when 1 − mid × P(plays) − no_ask − fee > 0, on the 11 held-out slates (11-18..11-29), two-sided books only, fee
  0.07·P·(1−P). Result: 3,053 trades, 442 player-games, ROI −4.9%, slate bootstrap [−11.4%, +2.4%]. Under D40's
  wrong DNP = NO it would have shown +19.0% [+8.1%, +34.1%], so the whole apparent edge was the settlement
  assumption. Edge thresholds 2¢ and 5¢: −4.6% and −3.9%, both intervals cover 0. Nothing is wired to it.
- **Code:** only comments and the report label changed (`src/evaluation/projection_v2.py`, `worker/prop_worker/replay.py`,
  `src/models/projection_v2.py`).

**D42. The nightly gets a second trigger (cron-job.org) and a once-a-day guard on dispatched runs (2026-12-02).**
- **Why:** GitHub's nightly cron is best effort. In late November the 10:00 UTC run started ~13 h late (11-30:
  23:06 UTC). On 12-01 neither cron line fired at all, so Omed started one by hand at 21:17 ET. The 16-second green
  run on 11-30 (23:58 UTC) was the 11:00 UTC cron line exiting "nightly already ran since 06:00 ET": the guard
  working, not a missing run.
- **Change:** `.github/workflows/nightly.yml` now passes `--from-et-hour 6` to every run unless the run was started
  by hand with a job list or with the new `force` input. That covers the schedule and blank workflow_dispatch from
  cron-job.org (06:05 and 07:05 ET; setup in docs/SCHEDULING.md step 4). The first run at or after 6am ET does the
  work. Every later run that day exits 0 without touching PropLine. The cron lines are unchanged, as a third
  trigger.
- **Known limit:** like ingest, a run whose jobs all crash before writing `job_runs` doesn't count, so the 07:05
  retry runs. A run that recorded any nightly-only job (even red) counts as done. Rerun with force.
- Test: `worker/tests/test_schedule_window.py::test_nightly_workflow_guards_every_untargeted_run` runs the
  workflow's own shell snippet for each trigger.

**D43. The daily Refresh writes a stamped pick-time projection (forward evidence) (2026-12-02).**
- `scripts/run_daily.py` runs `python -m src.models.projection_v2 --slate <day>` after the card (not in dry runs).
  It is non-fatal: a failure prints "Projection v2 skipped … card unaffected" and the exit code is unchanged.
- `data/projections/<day>.json` (gitignored) now carries `created_at`, `pick_time` (first tip on the card's Kalshi
  ladders − 60 min) and `created_before_pick`. A file made before pick time is never overwritten by a later run,
  so the evidence stays pick-time. Only files with `created_before_pick: true` may be scored later.
- Limit: player mapping uses the cached `data/calibration/xref_nba.csv`. Players added since the last
  `src.evaluation.projection_v2 --fetch` are listed under `unmatched_players` and not projected.
