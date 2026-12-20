# Archived: scripts that open SQLite directly (2026-12-20)

BCC moved to Postgres on 2026-12-05. Every script here opened `recipes.db`
with a bare `sqlite3.connect`, which now reaches the frozen 0-byte stand-in
and fails (most also use SQLite-only SQL such as `json_extract`).

Nearly all of them were one-off backfills and migrations that already ran.
They are kept for their history and reasoning, not to be run as they are.

To bring one back:
1. Move it to `scripts/`.
2. Connect through `input.pipeline.db.connect` (the shared factory).
3. Port its SQL to Postgres: `#>>` / `#>` on `data`, not `json_extract`.
4. Run it with `--dry-run` first.

The commit check (`.githooks/pre-commit`, "no direct sqlite3.connect") skips
this folder.
