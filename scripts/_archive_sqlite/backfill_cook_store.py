"""backfill_cook_store.py — keep every master recipe's existing cook rework by
address (recipe_cooks, see cook_store.py), so the next refresh puts it back.

The text hash is taken from the row as it stands: a rework already on a row is
taken to belong to that row's current text. Idempotent.

  python -m scripts.backfill_cook_store
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cook_store  # noqa: E402

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recipes.db")


def main() -> int:
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT url_normalized, data FROM master_recipes "
        "WHERE json_extract(data, '$._cook.steps[0]') IS NOT NULL").fetchall()
    kept = skipped = 0
    for url, data in rows:
        recipe = json.loads(data)
        if cook_store.remember(conn, url or "", recipe.get("_cook") or {}, recipe):
            kept += 1
            print(f"  kept   {recipe.get('name')!r}  {url}")
        else:
            skipped += 1
            print(f"  no url {recipe.get('name')!r} (row owns no address; nothing to key on)")
    conn.commit()
    print(f"{kept} cook reworks kept by address, {skipped} skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
