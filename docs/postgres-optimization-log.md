# Postgres optimization log

Started 2026-12-07, two days after the cut-over. The purpose: before the SQLite
code is deleted (target ~2026-12-21, "Phase B"), find the statements that were
written the way SQLite made cheap and that Postgres can do better, so the
hand-port to native SQL fixes them rather than translating them literally.

## How the evidence is gathered

- `pg_stat_statements` (installed in `bcc`) counts every statement: calls,
  time, rows, cache hits. Collecting since 2026-12-05 11:24 (just before the
  cut-over), so the first numbers include the migration and backups; the
  snapshot filters those out (COPY, DDL, transaction control).
- Scheduled job `pg_statement_snapshot` (daily) copies the app's counters into
  `pg_statement_snapshots`, so history survives a Postgres restart.
- Report: `python -m input.pipeline.pg_statements report --days 14 --by time`
  (or `--by calls`, `--by mean`). The bracketed number is the queryid; cite it
  in a finding so it can be re-measured after the fix.
- Slow-statement log is already on: `log_min_duration_statement = 500ms`.

## Patterns to look for

| SQLite habit | Postgres-native alternative |
|---|---|
| One round trip per row in a Python loop (cheap in-process in SQLite) | One set-based statement: `UPDATE ... FROM (VALUES ...)`, `INSERT ... SELECT`, `= ANY(%s)` |
| Load `data` JSON for every row into Python, filter or compute there | jsonb operators / `jsonb_path_query` in the WHERE / SELECT; expression or GIN index |
| Rewrite the whole `data` document to change one field | `jsonb_set` / `data || jsonb_build_object(...)` |
| Recompute a derived column over the whole table | Generated column, or trigger that recomputes the changed row only |
| "Ensure" schema checks (`PRAGMA table_info`, `CREATE IF NOT EXISTS`) on every connect | Run migrations once at startup / deploy |
| KNN per item in a loop | One statement with `LATERAL (... ORDER BY embedding <-> x LIMIT k)` |
| `lower(x) LIKE lower(y)` scans | `pg_trgm` GIN index on the expression, or full-text `tsvector` |
| Counting with `SELECT COUNT(*)` to page | Keyset pagination; `reltuples` estimate where exact isn't needed |

## Findings

Status: **open** (seen, not yet worked) · **planned** · **fixed** (with date and
re-measured numbers).

Window for the first batch: 2026-12-05 11:24 to 2026-12-07 10:37 (~47 h).

### F1 — Dish nearest-neighbour search called ~97k times · measured, not worth it (2026-12-07)
`SELECT name, embedding <-> $1::vector AS distance, last_ou_fit FROM dishes
WHERE embedding IS NOT NULL ORDER BY distance LIMIT $2` — 79,811 + 17,728
calls, 355 s total, 3.6 ms each (plus 24k more with a `chapter = $2` filter,
0.4 ms). Seq scan of 902 rows; no vector index on `dishes`. The per-call cost
is fine; the volume is the problem: one query per recipe being matched. Fix:
batch the caller (one statement with `unnest` + `LATERAL` KNN for all recipes
in a run), and only then consider an HNSW index (902 rows doesn't need one).
Find the caller first (dish_match / sibling hand-off).

Caller: `dish_match.rematch_unclaimed` (job `dish_rematch`, nightly + after dish
changes) → `build_match` per recipe, ~8.4k recipes a run. MEASURED 2026-12-07 on
500 recipes: per-row 2.8 s; one `unnest` + `LATERAL` KNN statement 5.1 s (4.2 s
with the dish vectors in a MATERIALIZED CTE); identical results 500/500. The
per-call cost is the distance math over 902 TOASTed 1536-d vectors, which the
batch does not avoid; the round trips were not the cost. Left as is. Revisit
only if the catalog grows enough for an HNSW index to pay (and then the
distances change slightly, so `same_verdict` would rewrite rows once).

### F2 — `SELECT data FROM master_recipes` whole-table loads · fixed (2026-12-07)
23 calls × 3.2 s, ~20k rows each (74 s). Variants: `SELECT id, recipe_id,
url_normalized, data FROM master_recipes` (5 calls, 5.3 s), `SELECT id, data,
embedding ... WHERE data #>> $1 IS NULL` (11 calls, 2.4–3.5 s), `SELECT id, data
FROM master_recipes WHERE page_authority IS NOT NULL ...` (3.9 s). Every one
ships the whole JSON corpus to Python to compute or filter there. Fix: push
the computation into SQL with jsonb operators, or select only the fields
needed (`data->'x'`) — see [[project_json_vs_columns_tiers]] for which fields
should become columns.

FIXED 2026-12-07, the 23-call one: `dish_signals` (two corpus scans per
signals stamp: the fold vocabulary and the baseline doc frequencies) and
`chef_bios.credited_authors` now fetch only the fields they read
(`data->'recipeIngredient'`, `data->'equipment'`; author/_source/_master).
Full scan + parse 7.8 s → 1.9 s; a signals stamp 13.5 s → 5.8 s (Italian
Sausage), 6.8 → 2.9 (Cacio e Uova), 7.0 → 3.3 (Pizza); credited_authors
5.5 → 2.8 s. Output identical to the old code on all four.

FIXED 2026-12-07, the rest (each verified against the previous code on the
live data):
- `dish_gaps.build_report` (nightly gap report): anchored rows skipped in SQL,
  four fields fetched. 6.8 s → 2.6 s; report identical.
- `dish_match.rematch_unclaimed` (job `dish_rematch`): a slim object of the
  five fields it reads; the write sets `_match` with `jsonb_set` (also F6).
  Dry-run counts, moves and flags identical; no time change (48 → 49 s) —
  the run is dominated by the per-recipe KNN (F1), not the load.
- `paywall_calibration.restamp_recipes`: `_scoring` + the URL only; the write
  is `jsonb_set(data, '{_scoring}', ...)`. Inputs identical on all 19,799
  rows; jsonb_set result equal to the old full rewrite.
- `screenshot_refresh`: the scan reads `data->'_source'`; the full document is
  loaded only for the rows actually recaptured. `_source` identical on all
  20,358 rows.

### F3 — Per-row `UPDATE collection_members` · fixed (2026-12-07)
41,214 calls (`SET adjusted_pa, rank_score, ou, rank WHERE collection_type,
collection_key, url_normalized`). Domain scoring rescoring members one row at
a time. Fix: one `UPDATE ... FROM (VALUES ...)` per collection (or
`executemany` with psycopg's pipeline mode).

FIXED 2026-12-07. Measured first: psycopg already pipelines `executemany`, so
the whole job was ~5 s — the cost was not time but writes: every run rewrote
all ~41k rows changed or not (a new row version + index entries + WAL each, so
~41k dead tuples a week). Now one `UPDATE ... FROM unnest(...)` that writes
only rows whose values are `IS DISTINCT FROM` the new ones (job summary gains
`members_changed`). Found while verifying: ties were ranked in the order rows
came back, which SQLite kept fixed and Postgres does not (heap order moves after
updates), so ~560 tied members swapped ranks every run. Ties now broken by
traffic, highest first (curator's call: selection runs on traffic), then URL so
the order is total; one-time re-rank of ~36k tied ranks (mostly unscored
members, which all tie), then back-to-back runs change 0 rows. Scores, and
`selected`, unchanged.

### F4 — Lookups repeated per row: `SELECT chapter FROM dishes WHERE name = $1` · fixed (2026-12-07)
56k calls (45,760 + 10,246); `SELECT paywall FROM domains WHERE domain = $1`
15.5k; dish editorial fields `SELECT story, ... FROM dishes WHERE name = $1`
9.9k. Each is microseconds, but tens of thousands of round trips. Fix: fetch
once per run (dict) or join in the statement that needs it.

FIXED 2026-12-07, the three high-volume callers:
- Dish chapter (`dish_match.build_match`, once per recipe in the nightly
  `dish_rematch`): the sweep already loads every dish's chapter (`dish_info`)
  for the held-move check; `build_match` now takes it (`dinfo=`) and looks
  the chapter up there. The save path, one recipe, still queries.
- Dish editorial (`dish_story.fill_where_blank`, end of each rematch): the
  dish list query now returns the editorial columns too; `blank_fields` is a
  row check (`_blanks_in_row`) on what came back. ~900 lookups → 0.
- Paywall (`domains_lib.refresh_poor_publisher_flags`): one
  `SELECT domain, paywall` map before the per-host loop.
Left as is: `chapters.py` score fallback (one lookup per dish scored, a
handful per refresh).

### F5 — Compat-layer overhead: `pg_proc` probe and `PRAGMA table_info` emulation · fixed for now (2026-12-07); migrations in Phase B
`SELECT $2 FROM pg_proc WHERE proname = $1` 6,507 calls; the catalog query that
emulates `PRAGMA table_info` 3,593 calls. These are the SQLite-era "ensure the
column exists" checks running on every connection. Fix (Phase B): migrations
run once; cache the probe per process meanwhile.

FIXED (the interim half) 2026-12-07, in `pg_compat`: `create_function`
remembers which SQL functions exist (functions are never dropped at runtime);
`PRAGMA table_info` answers are cached per process for 5 minutes and dropped
whenever the process runs DDL. So a stale "column absent" answer (another
process added it) can't break the ensure code, `ADD COLUMN` is translated to
`ADD COLUMN IF NOT EXISTS`. Absent tables are not cached. Measured: 100
`create_function` calls → 1 probe; repeat `table_info` → 1 catalog query.
Phase B still removes the per-connect ensure calls themselves.

### F6 — Whole-document rewrites `UPDATE master_recipes SET data = $1 WHERE id = $2` · fixed (2026-12-07)
420 calls, 26–29 ms each, ~12–16 % from disk. Each rewrites the full JSON
(and re-toasts it) to change a few fields. Fix: `jsonb_set` / `||` on the
fields that changed.

FIXED 2026-12-07. With F2's `dish_match` (`_match`) and `paywall_calibration`
(`_scoring`) already on `jsonb_set`, the remaining master_recipes writers:
- `dishes.retire_master_membership` (every dish refresh, rows a publisher
  also claims) and `orphan_master_rows_for_dish` (dish delete): set `_master`
  only, or `data - '_master'` when the block goes.
- `screenshot_refresh`: reads `data->'_source'` for the row it recaptures
  (it no longer loads the whole document at all) and writes `_source` only.
Verified on 600 random rows: each one-key write yields exactly the document
the old full rewrite did (jsonb equality), for all four cases. Not touched:
`UPDATE recipes SET data` (personal rows, 4 calls) and the `products`
writers (2 calls), too rare to matter.

### F7 — Full-table FTS recompute · not a runtime cost; one gap closed (2026-12-07)
`UPDATE master_recipes t SET fts = bcc_recipe_fts(...)` — one call, 85 s
(20k rows), plus `recipes` 4 s. If this runs on any schedule or after edits,
replace it with a trigger that recomputes only the changed row (or a stored
generated column if `bcc_recipe_fts` can be made IMMUTABLE without the
`domains` lookup).

CORRECTION 2026-12-07: the per-row trigger already exists (`*_fts_biu`,
BEFORE INSERT OR UPDATE OF data on both tables). The one 85 s UPDATE was the
migration's backfill (`pgmigrate/translate.fts_table_sql`, post-load); nothing
at runtime runs it. The real gap: the vector includes the domain's display
name, read when the recipe is written, so renaming a domain left its recipes
indexed under the old name (SQLite's fts5 triggers had the same gap). New
trigger `domains_fts_aiu` (AFTER INSERT OR UPDATE OF display_name, domain;
`pgmigrate.translate.DOMAIN_FTS_SQL`, also applied by `python -m pgmigrate
columns`) re-indexes just that host's rows in both tables. Tested in a
rolled-back transaction: renaming cooking.nytimes.com (482 recipes, the
largest) made all 482 findable by the new name, 6.9 s; restoring the name gave
back identical vectors; other domain column updates cost 1 ms. Installed live;
0 stale vectors in master_recipes at install.

### F8 — `is_recipe_samples` LIKE search · fixed (2026-12-07)
`SELECT COUNT(*) FROM is_recipe_samples WHERE content_chars > $4 AND (lower(url)
LIKE lower($1) OR lower(title) LIKE lower($2) OR lower(content) LIKE
lower($3))` — 5 calls, 9.2 s each. A trigram index exists on
`lower(content)` only; the OR with url/title defeats it. Fix: trigram
indexes on all three expressions (Postgres can BitmapOr them), or a single
`tsvector`.

CORRECTION + FIX 2026-12-07: the premise above was wrong. All three trigram
indexes exist and the plan BitmapOrs them; a rare term counts in 0.1 s. The 9 s
was an EXACT COUNT of a common term: "chicken" matches 80k of 142k rows, so the
recheck de-toasts and lowercases ~1 GB of page text (14 s, 94k blocks from
disk). No index removes that. And the training page (`forms/training.html`)
re-ran the count on every scroll page, though nothing shows the number before
the end of the list. Fix: the count is capped at 1000 (`total_capped` flags
more); the page ends on a short page and prints its offset, which is the exact
count by then. "chicken" 14 s → 0.4 s per page; "bolognese" 0.9 → 0.4.

### F9 — `system_config` rewritten on startup · fixed (2026-12-07)
`UPDATE system_config SET type, category, label, description WHERE key` —
2,448 calls: the seed re-stamps every setting's metadata on each process start
(every job run). Fix: `INSERT ... ON CONFLICT DO UPDATE ... WHERE (columns)
IS DISTINCT FROM (excluded...)`, one statement.

FIXED 2026-12-07: one read of every row's metadata, then an UPDATE only for
rows that differ from the seed (portable to both backends until Phase B, so
not the ON CONFLICT form). Measured: 126 rows, 0 updates on a repeat start
(was 126); a stale label is still restored; values untouched.
