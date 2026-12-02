# Edge v2 plan: beat the price, not the coin flip

Owner: Omed. Builder: Claude Code. Written 2026-11-30, after the Phases 0–4 merge (`f2dd18e`).
Read this whole file, `DECISIONS.md` and `FIX_REPORT_2026-11-24.md` before touching code.

## Why this exists (plain version)

The card's probability today is **35% smoothed hit rate + 65% market price** (`worker/prop_worker/card.py`
`p_hist`, `p_blend`, `p_kalshi`). The ML models in `src/models/player_props.py` only reach the fair board, and
that board is blank most days because the DK-via-ESPN feed is dead (D20).

The 11-24 calibration work showed:
- On the held-out split, Kalshi's market price alone (Brier .2144) beat the card's calibrated p (.2170).
- Once the card's p is calibrated it selects **0 Kalshi legs**. The hit-rate history adds nothing over the price (D10).
- On the held-out 2026-27 backtest, all six ML stat models are 2–3 points overconfident (D18).

So the job is not "a higher hit rate". The job is: **find places where we know something the price doesn't, and
prove it with numbers before betting on it.** Every phase below serves that goal.

## The one scoreboard rule

A probability source earns a place on the card only if, on **held-out** data, it beats the market price on
**log loss** (and Brier), with a 90% bootstrap interval that excludes zero. The bootstrap resamples whole
**player-games**, not rows, because one player-game produces many correlated strikes. Hit rate and ROI are
reported, but they never decide anything on their own.

## Ground rules for Claude Code (non-negotiable)

1. **Edit files only.** Omed runs every git, gh and Supabase command himself. At each checkpoint, stop and print:
   a plain-English summary (what changed, why, what it means for betting), the exact `git add` list (it must match
   `git status --porcelain`), a commit message with **no** Co-Authored-By trailer, and the commands to run.
2. **Run both test suites before every checkpoint:** root `./venv/bin/python -m pytest -q` and worker
   `cd worker && ../venv/bin/python -m pytest -q tests`. Report the counts (baseline: root 725 passed / 2 skipped,
   worker 444 passed).
3. **Supabase is read-only.** Schema changes go in a new numbered migration in `worker/migrations/` (next: `012_…`,
   check that `sql/012_model_artifacts.sql` doesn't clash). Omed applies them. New jobs that need a new table
   ship OFF behind an env flag, the same way `NBA_PICK_SNAPSHOTS` did (D15).
4. **No lookahead, anywhere.** Every feature and price must be knowable at pick time (first tip − 60 min, D12).
   Injuries only enter through timestamped evidence (`src/models/role_context.py` rules). Any closing price is
   for CLV measurement only, never for features or fitting.
5. **No invented numbers.** Hand-set weights go in `config/model.yaml` with a comment saying they were never fit.
   Fitted values go in artifacts that record their fit date, n and date range. `tests/test_model_config.py`
   must keep passing.
6. **The repo is public.** Never commit secrets, the replay CSV, ledger rows, calibration artifacts or
   anything else that embeds betting data. Add new artifacts to `.gitignore`.
7. **Log every design choice** in `DECISIONS.md` as D23, D24, … in the existing style.
8. **`web/` is off-limits.** Dashboard work goes in `dashboard/` (Streamlit) only.
9. **Don't delete files.** List dead-code candidates in the report, as in the 11-24 fix report.
10. **Update the Status section** at the bottom of this file at every checkpoint, so a fresh session can resume.

---

## Phase 0: get back to all-green (blocking; checkpoint A)

**0a. Nightly failure on main.** Run `46533563021` (nightly, `f2dd18e`, 2026-11-30 23:09 UTC) failed after 2m14s
with one annotation. Omed will paste the output of `gh run view 46533563021 --log-failed`. Find the root cause,
fix it, add a regression test, and say whether any data was lost (for example, whether `pick_snapshots`
ran before `prune` for every slate since 11-25). If data was lost, say exactly which slates and whether it can be
recovered.

**0b. Worker CI has been red since `ed54a2f`.** Reproduced: in a clean venv with only `worker/requirements.txt`,
`tests/test_calibration_apply.py::test_main_package_and_worker_agree` and `::test_ledger_note_keeps_raw_p_and_mid`
fail with `ModuleNotFoundError: No module named 'numpy'`, because they import `src.models.calibration` from the
main package. All 266 other worker tests pass. Fix: add the main-package test needs (at least `numpy`) to
`worker/requirements-dev.txt` and make `.github/workflows/tests.yml` install `requirements-dev.txt`. **Do not**
add numpy to `worker/requirements.txt`, because the ingest and nightly venv caches key on that file. Prove the fix by
running the exact CI steps in a fresh venv.

**0c. Calibration refit.** Last fit is from 11-25. Print the refit command for Omed
(`./venv/bin/python -m src.models.calibration --refit`), and after he runs it, read the artifact and report the
new n, slates covered and whether the health tile is still yellow.

**Checkpoint A:** both CI workflows would pass, nightly root cause fixed, refit done.

---

## Phase 1: the scoreboard (checkpoint B)

Build the measuring stick before building anything to measure.

**Module:** `src/evaluation/scoreboard.py` (+ CLI `python -m src.evaluation.scoreboard`), reading the no-lookahead
replay (`worker/prop_worker/replay.py`, which already prefers `kalshi_pick_snapshots`) and the graded bet ledger.

**Score these sources on the same rows:**
- `market`: Kalshi mid for the side (Sleeper: no-vig consensus where available).
- `card_raw`: today's `p_kalshi` / `p_blend`.
- `card_cal`: today's calibrated p.
- `hist_only`: smoothed hit rate alone (`p_hist`), to show directly what history adds.
- Slots for Phase 3 sources (`proj`, `proj_mkt`) that are empty until they exist.

**Report, overall and split by stat, venue, week and edge bucket:**
- log loss, Brier, and each source's difference vs `market` with a 90% player-game cluster bootstrap interval
- calibration table (10 bins of predicted p vs actual hit rate, with n)
- for legs the card would select: count, hit rate, average price paid, ROI after Kalshi fees
- **CLV** (closing line value): pick-time price vs closing price for every leg the card selected. Positive CLV
  means the price moved toward our side after we picked. It's the earliest reliable sign of real edge, long
  before win/loss results mean anything.
- effective sample size: distinct player-games and slates, printed at the top

**Outputs:** `data/scoreboard/<date>.md` (gitignored), a "Scoreboard" section on the dashboard's Calibration
page, and one health tile showing the latest log-loss difference vs market with its interval.

**Tests:** a fixed toy dataset with hand-computed log loss, Brier and bootstrap determinism (seeded);
a check that the bootstrap resamples player-games, not rows; a check that no future price can enter.

**Checkpoint B:** scoreboard runs on all slates since 11-11 and prints the current honest picture.

---

## Phase 1.5: database space (built 2026-12-01: D31-D33; finish before 400 MB, ~Dec 18)

Measured 2026-12-01, read-only. The database is **307.6 MB** (MB = 1e6 bytes, the same unit as prune).

| table | total MB | heap | indexes | live rows | what it is |
|---|---|---|---|---|---|
| kalshi_quotes | 99.8 | 51.7 | 48.1 | 175k (~28 MB of data) | rolling: prune compacts after 2 days |
| book_quotes | 90.8 | 42.6 | 48.2 | 106k (~21 MB of data) | rolling: prune compacts after 2 days |
| game_logs | 51.9 | 19.9 | 31.9 | 148k | 112k of them are 2019-20 → 2024-25 copies of `nba_edge.db` |
| quote_history | 24.5 | 20.7 | 3.8 | 96k | permanent, ~5.1k rows/day ≈ 1.3 MB/day |
| kalshi_pick_snapshots | 3.7 | 2.1 | 1.5 | 14k | permanent, ~1.8k rows/day ≈ 0.45 MB/day |

**Where the growth comes from:** permanent tables grow ~1.8 MB/day (quote_history 1.3, snapshots 0.45, current-season
game_logs 0.06). The rest of the measured 2.2–5.5 MB/day is the two rolling tables. They reach a new high on a big
night (11-30 compacted 13 games) and keep that space, because plain VACUUM marks space reusable but never gives it
back. They hold ~49 MB of data in 190 MB.

**a. Sportsbook rows by book.** Ingest already keeps only six books (`config.BOOK_QUOTE_BOOKS`): the consensus four
plus Sleeper and PrizePicks. The only one outside your list is **PrizePicks**: 5.3% of book_quotes rows (~4.8 MB
incl. its share of the indexes), 12.2k quote_history rows (~3 MB), and ~0.15 MB/day of growth. Nothing in
worker/, src/ or dashboard/ reads PrizePicks rows. `scripts/generate_todays_picks.py` scrapes PrizePicks' own API.
Saving: **~8 MB now, ~0.15 MB/day**. Ship: `NBA_BOOK_QUOTE_BOOKS` env override, default unchanged (OFF). Caution:
prune deletes book_quotes rows from any book not in the list, at any age. Turning the flag on therefore deletes stored
PrizePicks rows on the next nightly, so archive them (b) first.

**b. Archive script** `scripts/db_archive.py` (Mac, read-only). It exports rows older than a cutoff to
`data/archive/<table>/<cutoff>.parquet` (gitignored), plus a manifest with the SQL row count, the Parquet row count
read back from disk, the primary-key set hash, the min/max dates and the file's sha256. It exits non-zero unless all
the counts and the key hash match. Tables and cutoffs:
- game_logs for seasons before 2025-26. The card and replay read only from the start of last season (`slate.py`
  `h2h_since`), and training reads `nba_edge.db`.
- quote_history and kalshi_pick_snapshots older than 21 days.
- PrizePicks book rows.
Needs `pyarrow` in the root requirements (it's already in the venv, 23.0.1).

**c. Delete script** `scripts/db_archive_delete.py` (you run it; dry run by default, `--yes` to act). It refuses
unless: the manifest and Parquet exist, the sha256 matches, a fresh SQL count with the same filter still equals the
manifest count, and the key hash matches. It then deletes with exactly that filter in one transaction and prints the
counts. It refuses outright if the archive check failed or is missing. Reclaiming the space afterwards needs
`VACUUM FULL` on the touched tables. That takes a brief exclusive lock, so run it in a quiet window (4–10 am ET,
no ingest). It's a Supabase command, so you run it.

**d. History stays readable.** The replay's opening quotes, archived snapshots and CLV closes fall back to
`data/archive/` Parquet when the rows are no longer in Supabase (Mac only; the cloud never runs the replay). The card
and hit rates are unaffected by the game_logs cutoff. Training already reads `nba_edge.db`. Proof test: archive →
delete in the test Postgres → the replay and scoreboard give identical rows.

**Projected result**

| step | now | growth |
|---|---|---|
| start | 307.6 MB | ~2.2–5.5 MB/day |
| a. PrizePicks out | −8 MB | −0.15 MB/day |
| b+c. game_logs before 2025-26 | −39 MB | — |
| b+c. quote_history + snapshots > 21 days, weekly | −0 now (all < 21 days old) | −1.75 MB/day (both capped at ~3 weeks) |
| one-time VACUUM FULL + REINDEX of the rolling tables | −40 to −60 MB (est.; partly refills on big nights) | — |
| **total** | **~190–220 MB** | **~0.1–0.3 MB/day + rolling peaks** |

Target met (under 300 MB, growth under 2 MB/day) with ~80–110 MB to spare. Without the VACUUM FULL it's still
~260 MB. The bloat estimate is the least certain number. I'd measure it by reindexing one book_quotes index first.

---

## Phase 2: Sleeper vs Kalshi disagreement (checkpoint C)

**Idea:** Sleeper's main lines are set by the app and move slowly. Kalshi prices are set by traders and move
fast. When Kalshi's price says a Sleeper leg is better than its breakeven, that's a candidate. This needs no
new model, only data we already collect.

1. **Mapping.** A Sleeper line `X.5` on stat `s` ↔ the Kalshi strike `s ≥ X+1`. Only stats Kalshi actually
   lists. Never guess a mapping. Unmapped legs are listed with the reason.
2. **Fair probability** = Kalshi mid for the side, used only when the quote is fresh (≤ 45 min old at pick time,
   D12 rules) and the spread is tight (`yes_ask + no_ask − 1 ≤ sleeper_gap.max_spread`, config). Wide spreads
   make the mid unreliable; skip and name them.
3. **Breakeven.** Sleeper pays fixed multipliers per card size and these change. Store them in
   `config/model.yaml` under `sleeper_gap.payouts` as Omed's own entries (never hard-coded), and derive the per-leg
   breakeven as `payout ** (-1/legs)` for each card size. Flag when the table is older than 30 days.
4. **Gap** = fair p − breakeven. Show candidates with gap ≥ `sleeper_gap.min_gap` (config; start at 0.02,
   marked never-fit).
5. **History check first.** Find out whether Sleeper main lines are stored with timestamps (quote history).
   - If yes: run a no-lookahead backtest of the gap rule through the Phase 1 scoreboard.
   - If no: add an archive job (pattern: `pick_snapshots`, OFF behind a flag until its migration is applied)
     that stores Sleeper's line at pick time, so the rule can be graded going forward.
6. **Card + ledger.** Add a "Sleeper gaps" block to the research card and dashboard board. Every shown leg is
   auto-logged to the ledger with `p_at_placement` = Kalshi fair p and the gap in `note`, so it gets graded.
   Keep the existing card rules: no Q/D/GTD/OUT players (stricter-of-two), max 2 legs per game, one prop per
   player.

**Tests:** mapping table cases (including stats Kalshi doesn't list), stale/wide quotes rejected,
breakeven maths, gap ordering, the ledger note format.

**Checkpoint C:** gap block live on the card; backtest results or the archive job, whichever applies.

---

## Phase 3: projection engine v2 (checkpoint D, the big one)

Replace "hit rate vs a line" with a real projection for **every slate player and every threshold**, independent of
sportsbook feeds. This also closes D20.

**3a. Minutes model** (`src/models/minutes.py`). Target: minutes played. Features, all as of pick time:
L5/L10/season minutes, starter flag, games since returning from absence, back-to-back/rest days, game spread and
total (blowout risk), and **teammate absences** from timestamped evidence (`role_context.eligible_absences`).
Train on `data/nba_edge.db` 2019-20 → 2025-26 and hold out 2026-27. Report MAE vs "L10 average minutes" as the
baseline. It must beat that baseline or Phase 3 stops and reports why.

**3b. Per-minute rates.** For pts, reb, ast, fg3m: per-minute rate, shrunk toward the player's season and career
rates (empirical Bayes, with the shrinkage strength fit, not hand-set). Adjust for opponent and pace only if that
improves held-out log loss. Otherwise leave it out and say so.

**3c. Full distributions.** Mean = projected minutes × rate. Turn that into P(stat ≥ k) for every k:
- reb, ast, fg3m: negative binomial with the overdispersion fit per stat
- pts: pick negative binomial or another family by held-out log loss, and show the comparison
- combos (pra, ra, and any others the venues list): Monte Carlo that draws minutes **once** per simulated game
  and shares them across stats (that's what makes pts/reb/ast move together). Seeded.
- Account for minutes uncertainty (draw minutes from the minutes model's error distribution, not a fixed
  number). This is what fixes the overconfidence seen in D18.

**3d. Start from the market.** The final probability is a market-anchored fit on the replay:
`logit(p) = a + b·logit(mid) + c·(logit(p_proj) − logit(mid))`, the same idea as `logit2` (D10). If `c` comes
out near 0 with an interval covering 0, the projection adds nothing: report that plainly and don't ship it to
the card. With no market price available, show `p_proj` labelled UNANCHORED.

**3e. Wire-up, gated.** Fill the board's Projection column and the Player Lookup page from v2 for every slate
player. The card switches from `p_hist` to the v2 probability **only** if the Phase 1 scoreboard shows
`proj_mkt` beats both `market` and `card_cal` on held-out log loss with the interval excluding zero. Until then
it's display-only. Keep the old path selectable in config for comparison.

**Tests:** the minutes model can't see same-game data; every k probability is monotonic and sums correctly;
combo simulation is reproducible with a seed; the gate refuses to switch when the interval covers zero.

**Checkpoint D:** v2 projections on the board for every slate player, the scoreboard comparing all sources,
and a written verdict.

---

## Phase 4: let the data talk (no code)

- Weekly: calibration refit + scoreboard. Omed brings the scoreboard to the review chat.
- Weekly (from ~12-08): archive and delete quote rows older than 21 days, two targets in turn (D32):
  `PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive export quote_history`, then `delete` (dry run), then
  `delete --confirm` on the newest `data/archive/quote_history/*/`; the same three steps for `snapshots`.
- Monthly, between 04:00 and 10:00 ET: `PYTHONPATH=worker ./venv/bin/python -m prop_worker.archive vacuum`
  (dry run), then `vacuum --confirm` (D33). Prune's daily compaction deletes intraday quotes, and plain VACUUM
  only marks that space reusable; it never returns it to the 500 MB quota. On 12-01, VACUUM FULL took kalshi_quotes
  from 99.8 to 47 MB and the database from 307.6 to ~155 MB. The Scoreboard health tile shows the size and growth.
- Every ~90 days: rotate the cron-job.org GitHub token (next ~2027-02-09). Paste it into **both** jobs, `nba ingest` and
  `nba nightly` (docs/SCHEDULING.md).
- Daily, automatic: Refresh writes `data/projections/<day>.json`. Only files with `created_before_pick: true` are
  forward evidence (D43). Score them at the decision point.
- Decision point at **≥ 30 slates of Kalshi history** (about mid-December): keep, change or drop each source,
  based only on the scoreboard rule above and CLV.
- Until a source passes the gate, the model is a research tool. Bet sizes don't go up on the strength of hit
  rate alone.

---

## Backlog (not built)

- **Validate "disputed stat" rule (low priority; proposed in the Phase 2 review, 2026-12-01).** Today any headline-stat
  disagreement between ESPN and PropLine turns validate (and the nightly) red. Proposal:
  1. **On the night:** after `box_refresh`, a disagreement is YELLOW, not red, when there are ≤ 2 disagreements, each
     is one stat off by 1, minutes agree, the player is found in both sources, and it can't change a bet. That means
     no ledger bet or card leg on that player/date/affected stat, or one whose graded result is the same under
     either source's number. Everything else stays red as today.
  2. **Next night:** the recheck runs as today. If ESPN changed, save it and regrade (a warning). If not, mark the cell
     *disputed*. On the Mac, `validate --against nba_edge_db` (NBA.com) can break the tie.
  3. **Close or escalate:** a disputed cell closes automatically after 3 nights if no bet depends on it. It turns red
     if a bet later depends on it, or if more than ~5 disputes open in 7 days (a feed problem, not noise).
  4. **Show it:** the Game logs health tile lists open disputes.

---

## Status (Claude Code updates this at every checkpoint)

| Phase | State | Date | Notes |
|---|---|---|---|
| 0 Hygiene | done (checkpoint A) | 2026-12-01 | D23 box_refresh + D23 update (no data lost since 11-25; 11-26 = no games), D24 CI. Refit 12-01: 18 slates (11-11..11-29), n_region 16,396, still yellow (< 20 slates). Merged to main 1e179c4 |
| 1 Scoreboard | done (checkpoint B) | 2026-12-01 | D25-D30. Held out 11-18..11-29 (1,053 player-games, 11 slates): nothing beats market; card_cal Δ log loss +0.0005 [+0.0000, +0.0009]. Raw-rule legs: 386, ROI −2.5%, CLV +0.38¢ [−0.03, +0.77]. Sleeper ledger: 43 legs with a mid, card worse than market (n.s.). Empty-book quotes out of scoreboard and fit (D26, D30) |
| 1.5 DB space | built (checkpoint B.5); Omed runs the archive/delete/vacuum steps | 2026-12-01 | D31-D33. Preview: PrizePicks 12,033 rows, game_logs 2019-25 111,960 rows (~39 MB); quote_history/snapshots age out from 12-02 (weekly). Expected ~205-225 MB after VACUUM FULL. Suites: root 776 passed / 2 skipped (incl. 475 worker), worker 475 |
| 2 Sleeper gaps | built (checkpoint C); first backtest RETRACTED in review | 2026-12-01 | D34-D36 + D35 update. Breakeven = per-pick Sleeper price. The opening-price backtest (41 legs, +0.141) was an artifact: Sleeper repriced all 41 before tip, 38 against us. Valid backtest = 642 sides on 2 slates of real pick-time prices: 0 legs at gap >= 2c; Kalshi vs Sleeper no-vig Δ LL −0.0013 [−0.0030, +0.0004] (n.s.). Evidence must come from the forward archive (`sleeper_snapshots`, OFF until migration 012 + NBA_SLEEPER_SNAPSHOTS=1). Suites: root 798 passed / 2 skipped (incl. 493 worker), worker 493 |
| 3 Projection v2 | built (checkpoint D); display-only, gate refused | 2026-12-01 | D37-D40. Minutes MAE 4.64 vs L10 5.36 (2026-27). Scoreboard rows: proj +0.0067, proj_mkt +0.0006 [−0.0016, +0.0028] (no). The DNP-inclusive results (−0.0067, c 0.57, attribution) are INVALID: Kalshi settles a DNP at a fair price, not NO (D41). Played-only results stand, and the follow-up to move to the DNP replay is cancelled. Suites: root 816 passed / 2 skipped (incl. 494 worker), worker 494 |
| E Audit + DNP rule | done (checkpoint E) | 2026-12-02 | D41-D43. Audit of Omed's 12-01 steps all OK (migrations 001-012, NBA_SLEEPER_SNAPSHOTS=1, NBA_DROP_PRIZEPICKS=1 with no PrizePicks rows since 22:13 UTC). Hand-run nightly 12-01: sleeper_snapshots GREEN 3,344 rows, prune GREEN, DB 211 MB, validate RED (1 off-by-1 assist). Kalshi DNP = fair-price settlement (1,421 of 1,421 markets) → D40 DNP results invalid, nothing switched, no regrade (bet 186 void ≈ 78¢ settle). Availability-only NO trades (exploratory): 3,053, ROI −4.9% [−11.4%, +2.4%]. Nightly: cron-job.org dispatch + once-a-day guard (D42). Refresh writes stamped pick-time projections (D43). Suites: root 824 passed / 2 skipped (incl. 498 worker), worker 498 |
