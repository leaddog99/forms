"""Token usage journal — one row per LLM call.

Written by the model gateway (`llm.py`, which calls through llmkit): one row
per call, failures included, often before the user saves (or even decides to
save) the recipe. Source of truth for future billing/quota work; the planned
"general ledger" can aggregate from here.

Schema (`bcc_token_journal` table):

    id            INTEGER PRIMARY KEY AUTOINCREMENT  sequential PK (cheap append)
    user_id       INTEGER NOT NULL                   placeholder 1 until identity wired
    recipe_id     TEXT                               app-minted UUID; known at extract time
    operation     TEXT NOT NULL                      e.g. 'markdown_to_recipe'
    model         TEXT                               e.g. 'claude-haiku-4-5'
    input_tokens  INTEGER NOT NULL DEFAULT 0         tokens in, as the provider reported them
    output_tokens INTEGER NOT NULL DEFAULT 0         tokens out
    created_at    TEXT NOT NULL                      ISO-8601 UTC
    meta          TEXT                               JSON: usage, ok, provider; images/size/quality or inputs

Hyphenated original concept name is `bcc-token-journal`; underscored here
so the table name doesn't need quoting everywhere it's used.

The integer PK is sequential so inserts always land at the right edge of
the B-tree (cheap append). `recipe_id` is the app-minted UUID that ties
the journal row back to the eventual recipe — present *before* the
recipe is saved, so we can log token cost even for extractions the user
abandons.
"""
import json
from input.pipeline import db as db_lib
from datetime import datetime, timezone
from typing import Optional


def ensure_bcc_token_journal_table(conn: db_lib.Connection) -> None:
    # Create-if-missing ONLY. Never drop: a type check that dropped this table
    # when its id was not "INTEGER" (a one-off SQLite clean-up) read Postgres's
    # "BIGINT" as wrong and emptied the journal on EVERY write from the 12-05
    # cut-over to 12-19 - all cost rows of those two weeks were lost.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bcc_token_journal (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            recipe_id     TEXT,
            operation     TEXT NOT NULL,
            model         TEXT,
            input_tokens  INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            created_at    TEXT NOT NULL,
            meta          TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bcc_token_journal_user ON bcc_token_journal(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bcc_token_journal_recipe ON bcc_token_journal(recipe_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bcc_token_journal_created ON bcc_token_journal(created_at)")
    conn.commit()


def write_usage_entries(
    conn: db_lib.Connection,
    *,
    user_id: int,
    recipe_id: Optional[str],
    entries: list[dict],
) -> int:
    """Insert one row per entry. The integer PK auto-assigns at write time;
    callers don't pre-mint it. Never raises — logs and continues so journal
    failures don't break extraction flow. Returns rows written."""
    if not entries:
        return 0
    ensure_bcc_token_journal_table(conn)
    now = datetime.now(timezone.utc).isoformat()
    written = 0
    for entry in entries:
        try:
            conn.execute(
                """
                INSERT INTO bcc_token_journal
                    (user_id, recipe_id, operation, model, input_tokens, output_tokens, created_at, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    recipe_id,
                    entry.get("operation", ""),
                    entry.get("model"),
                    int(entry.get("input_tokens") or 0),
                    int(entry.get("output_tokens") or 0),
                    now,
                    json.dumps(entry.get("meta") or {}),
                ),
            )
            written += 1
        except Exception as e:
            print(f"[WARN] bcc_token_journal write failed: {e}")
    conn.commit()
    return written