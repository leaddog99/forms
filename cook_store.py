"""cook_store.py — the cook rework (`recipe._cook`) kept by the recipe's ADDRESS,
so it outlives the recipe row.

Why a table and not just the row (2026-12-03): a dish or publisher refresh
deletes its web recipes and saves the winners afresh from the extract cache, and
the extract cache does not carry `_cook` (it is written at extract time, before
any rework). A rework is the expensive Opus pass, so a returning winner lost it
on every refresh, and a recipe that dropped out lost it for good.

A rework is only true for the text it was built from, so each row keeps a hash
of exactly the fields the rework reads (cook_rework.py: name, yield, description,
notes, ingredients, steps). It is put back on a saved master recipe only when
that text is unchanged; a recipe whose text changed must be reworked again.

Master recipes (user_id=0) only: a personal copy is the user's own row and is
never deleted by a refresh.
"""
from __future__ import annotations

import hashlib
import json
from input.pipeline import db as db_lib
from datetime import datetime, timezone
from typing import Optional

# The fields cook_rework.rework_recipe reads. `_measurements` is left out: it
# is re-derived from the ingredients on every save.
TEXT_FIELDS = ("name", "recipeYield", "description", "notes",
               "recipeIngredient", "recipeInstructions")


def ensure_table(conn: db_lib.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS recipe_cooks (
            url_normalized        TEXT PRIMARY KEY,
            cook_json             TEXT NOT NULL,   -- the _cook block as persisted
            text_hash             TEXT NOT NULL,   -- hash of TEXT_FIELDS it was built from
            rework_prompt_version TEXT,
            reworked_at           TEXT,
            recipe_name           TEXT,
            updated_at            TEXT NOT NULL
        )
        """)


def _words(v) -> list:
    """The words a field holds, in order, with layout dropped: whitespace
    collapsed, and a step reduced to its `text` (or sections to their steps).
    Measured 2026-12-03: 13 of 24 kept reworks differed from their cached extract
    only by a trailing space or a step `name` that repeats the step's own text;
    neither changes what a cook reads, so neither may cost the rework."""
    if v is None:
        return []
    if isinstance(v, str):
        s = " ".join(v.split())
        return [s] if s else []
    if isinstance(v, (int, float)):
        return [str(v)]
    if isinstance(v, list):
        out = []
        for x in v:
            out.extend(_words(x))
        return out
    if isinstance(v, dict):
        if v.get("itemListElement") is not None:
            return _words(v.get("itemListElement"))
        if v.get("text") is not None:
            return _words(v.get("text"))
        return _words(v.get("name"))
    return [" ".join(str(v).split())]


def text_hash(recipe: dict) -> str:
    body = {k: _words((recipe or {}).get(k)) for k in TEXT_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()[:32]


def remember(conn: db_lib.Connection, url_normalized: str, cook: dict,
             built_from: dict) -> bool:
    """Keep `cook` for this address, stamped with the hash of `built_from` (the
    recipe text the rework read). Returns True when stored."""
    if not url_normalized or not isinstance(cook, dict) or not cook.get("steps"):
        return False
    ensure_table(conn)
    conn.execute(
        """
        INSERT INTO recipe_cooks (url_normalized, cook_json, text_hash,
                                  rework_prompt_version, reworked_at, recipe_name, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url_normalized) DO UPDATE SET
            cook_json = excluded.cook_json, text_hash = excluded.text_hash,
            rework_prompt_version = excluded.rework_prompt_version,
            reworked_at = excluded.reworked_at, recipe_name = excluded.recipe_name,
            updated_at = excluded.updated_at
        """,
        (url_normalized, json.dumps(cook, ensure_ascii=False), text_hash(built_from),
         cook.get("rework_prompt_version"), cook.get("reworked_at"),
         (built_from or {}).get("name"), datetime.now(timezone.utc).isoformat()))
    return True


def recall(conn: db_lib.Connection, url_normalized: str, recipe: dict) -> Optional[dict]:
    """The kept rework for this address when it was built from the SAME text as
    `recipe`, else None (none kept, or the recipe has changed since)."""
    if not url_normalized:
        return None
    ensure_table(conn)
    row = conn.execute(
        "SELECT cook_json, text_hash FROM recipe_cooks WHERE url_normalized = ?",
        (url_normalized,)).fetchone()
    if not row or row[1] != text_hash(recipe):
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return None
