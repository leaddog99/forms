"""recipe_carry.py — what a web recipe's ROW holds that its extract cache does not,
parked by address when the row is deleted and merged back when that address is
saved again.

Why (2026-12-03, curator: option B). A dish or publisher refresh deletes its web
recipes (dishes.retire_master_membership) and saves the winners afresh from
llm_extract_cache, which is written only at extract time. Measured that day:
`classification.story` was on 77 web recipes and in 0 cache entries, `editorial`
on 79 and in 2, and 29 rows held wording that differed from their cache entry
(hand edits, added notes). Every refresh threw those away.

What is carried:
  * classification.story and editorial: put back when the new save lacks them.
  * the WORDING (cook_store.TEXT_FIELDS: name, yield, description, notes,
    ingredients, steps): put back only when the publisher's recipe is unchanged,
    i.e. the new save's words match the cache entry the old row was compared
    against when it was parked. When the publisher changed the recipe, the new
    words win and the old edits are not laid over them (logged).
The cook rework has its own store (cook_store.py).

A parked entry is used once: it is removed in the same transaction that
re-creates the row, so a later editor save never sees stale edits.
"""
from __future__ import annotations

import json
from input.pipeline import db as db_lib
from datetime import datetime, timezone
from cook_store import TEXT_FIELDS, _words, text_hash


def ensure_table(conn: db_lib.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS recipe_carry (
            url_normalized TEXT PRIMARY KEY,
            story          TEXT,     -- classification.story
            editorial_json TEXT,     -- editorial block
            wording_json   TEXT,     -- TEXT_FIELDS from the row, when they differ from the source
            source_hash    TEXT,     -- text_hash of the cache entry the wording was compared with
            recipe_name    TEXT,
            parked_at      TEXT NOT NULL
        )
        """)


def _cached(conn: db_lib.Connection, url: str):
    """(recipe, created_at) of the cache entry for `url`, or (None, None)."""
    try:
        row = conn.execute("SELECT recipe_json, created_at FROM llm_extract_cache WHERE url_normalized = ?",
                           (url,)).fetchone()
        return (json.loads(row[0]), row[1] or "") if row and row[0] else (None, None)
    except (db_lib.Error, TypeError, ValueError):
        return None, None


def park(conn: db_lib.Connection, url: str, data: dict, row_updated_at: str = "") -> bool:
    """Park what this row holds beyond its cache entry, on the caller's connection,
    just before the row is deleted or overwritten. Returns True when anything was parked.

    The wording is parked only when the row was saved AFTER its cache entry was
    written (`row_updated_at` later than the entry's created_at): then the row's
    wording is the curator's version of that same source text. A cache entry newer
    than the row means the publisher's page was read again since; the difference
    is then the publisher's, not an edit, and the new wording must win."""
    if not url or not isinstance(data, dict):
        return False
    story = ((data.get("classification") or {}).get("story") or "").strip()
    editorial = data.get("editorial") if isinstance(data.get("editorial"), dict) and data.get("editorial") else None
    wording = source_hash = None
    cached, cached_at = _cached(conn, url)
    if cached is not None and row_updated_at and row_updated_at > cached_at:
        h = text_hash(cached)
        if text_hash(data) != h:
            wording = {k: data.get(k) for k in TEXT_FIELDS}
            source_hash = h
    if not (story or editorial or wording):
        return False
    ensure_table(conn)
    conn.execute(
        """
        INSERT INTO recipe_carry (url_normalized, story, editorial_json, wording_json,
                                  source_hash, recipe_name, parked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url_normalized) DO UPDATE SET
            story = excluded.story, editorial_json = excluded.editorial_json,
            wording_json = excluded.wording_json, source_hash = excluded.source_hash,
            recipe_name = excluded.recipe_name, parked_at = excluded.parked_at
        """,
        (url, story or None, json.dumps(editorial, ensure_ascii=False) if editorial else None,
         json.dumps(wording, ensure_ascii=False) if wording else None, source_hash,
         data.get("name"), datetime.now(timezone.utc).isoformat()))
    return True


def merge(conn: db_lib.Connection, url: str, recipe: dict) -> list:
    """Lay the parked content for `url` onto `recipe` (in place). Returns a list of
    plain-language notes on what was put back or deliberately not. Does NOT remove
    the parked entry: call forget() once the row is written."""
    if not url:
        return []
    ensure_table(conn)
    row = conn.execute(
        "SELECT story, editorial_json, wording_json, source_hash FROM recipe_carry WHERE url_normalized = ?",
        (url,)).fetchone()
    if not row:
        return []
    story, editorial_json, wording_json, source_hash = row
    notes = []
    if wording_json:
        if text_hash(recipe) == source_hash:
            wording = json.loads(wording_json)
            changed = [k for k in TEXT_FIELDS if _words(wording.get(k)) != _words(recipe.get(k))]
            for k in TEXT_FIELDS:
                recipe[k] = wording.get(k)
            notes.append(f"the edited wording is back ({', '.join(changed)})")
        else:
            notes.append("the publisher changed the recipe since it was edited, "
                         "so the earlier edits were NOT laid over the new wording")
    if story and not ((recipe.get("classification") or {}).get("story") or "").strip():
        cls = dict(recipe.get("classification") or {})
        cls["story"] = story
        recipe["classification"] = cls
        notes.append("the story is back")
    if editorial_json and not recipe.get("editorial"):
        recipe["editorial"] = json.loads(editorial_json)
        notes.append("the editorial is back")
    return notes


def forget(conn: db_lib.Connection, url: str) -> None:
    if url:
        ensure_table(conn)
        conn.execute("DELETE FROM recipe_carry WHERE url_normalized = ?", (url,))
