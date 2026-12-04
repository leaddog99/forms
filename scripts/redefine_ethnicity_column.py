"""Move the `ethnicity` facet column on recipes / master_recipes from the identity
card's reading (_identity.ethnicity) to the resolved value (provenance.ethnicity,
ETHNICITY_FACET_PATH in save_recipe_api.py), on an existing database.

Why: the form edits provenance.ethnicity and the save path resolves it (page, then
dish, then card), but the column behind the search dropdowns and the book grid read
the card, so a curator's correction never reached either (2026-12-04).

SQLite: a generated column cannot be redefined in place, so: drop its index, drop
it, add it back, rebuild the index - with sqlite-vec loaded (the ALTER re-validates
the vec cleanup trigger; see add_source_class_column.py). Postgres: the same, with
the column STORED as pgmigrate builds it. Idempotent: a table already reading
provenance.ethnicity is left alone.

    python scripts/redefine_ethnicity_column.py                 # recipes.db
    python scripts/redefine_ethnicity_column.py --db PATH
    python scripts/redefine_ethnicity_column.py --pg-dsn DSN    # a Postgres copy
    add --check to report without changing anything
"""
import argparse
import os
import re
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PATH = "$.provenance.ethnicity"          # = save_recipe_api.ETHNICITY_FACET_PATH (asserted below)
SQLITE_EXPR = f"NULLIF(TRIM(COALESCE(json_extract(data,'{PATH}'),'')),'')"
PG_EXPR = "NULLIF(TRIM(COALESCE(data #>> '{provenance,ethnicity}', '')), '')"
TABLES = ("master_recipes", "recipes")


def _same_path_as_app() -> None:
    text = open(os.path.join(ROOT, "save_recipe_api.py"), encoding="utf-8").read()
    m = re.search(r'^ETHNICITY_FACET_PATH = "([^"]+)"', text, re.M)
    assert m and m.group(1) == PATH, f"save_recipe_api.ETHNICITY_FACET_PATH is {m and m.group(1)!r}, not {PATH!r}"


def _counts(conn, tbl):
    return conn.execute(f"SELECT COUNT(ethnicity), COUNT(DISTINCT ethnicity) FROM {tbl}").fetchone()


def run_sqlite(db: str, check: bool) -> int:
    from input.pipeline import vector_store
    conn = sqlite3.connect(db, timeout=60)
    vector_store.enable_vec(conn)
    for tbl in TABLES:
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone()[0]
        m = re.search(r"\bethnicity\s+TEXT\s+GENERATED ALWAYS AS \((.*?)\)\s+VIRTUAL", ddl, re.S | re.I)
        cur = m.group(1) if m else None
        if cur and "provenance.ethnicity" in cur:
            print(f"{tbl}: already reads provenance.ethnicity {tuple(_counts(conn, tbl))}")
            continue
        print(f"{tbl}: reads {cur!r}  (filled, distinct) = {tuple(_counts(conn, tbl))}")
        if check:
            continue
        t0 = time.perf_counter()
        conn.execute(f"DROP INDEX IF EXISTS idx_{tbl}_ethnicity")
        if cur is not None:
            conn.execute(f"ALTER TABLE {tbl} DROP COLUMN ethnicity")
        conn.execute(f"ALTER TABLE {tbl} ADD COLUMN ethnicity TEXT GENERATED ALWAYS AS ({SQLITE_EXPR}) VIRTUAL")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ethnicity ON {tbl}(user_id, ethnicity)")
        conn.commit()
        print(f"{tbl}: now provenance.ethnicity {tuple(_counts(conn, tbl))} in {time.perf_counter() - t0:.1f}s")
    conn.close()
    return 0


def run_pg(dsn: str, check: bool) -> int:
    import psycopg
    with psycopg.connect(dsn) as conn:
        for tbl in TABLES:
            cur = conn.execute("SELECT generation_expression FROM information_schema.columns "
                               "WHERE table_name = %s AND column_name = 'ethnicity'", (tbl,)).fetchone()
            cur = cur[0] if cur else None
            if cur and "provenance" in cur:
                print(f"{tbl}: already reads provenance.ethnicity {tuple(_counts(conn, tbl))}")
                continue
            print(f"{tbl}: reads {cur!r}  (filled, distinct) = {tuple(_counts(conn, tbl))}")
            if check:
                continue
            t0 = time.perf_counter()
            conn.execute(f"DROP INDEX IF EXISTS idx_{tbl}_ethnicity")
            if cur is not None:
                conn.execute(f"ALTER TABLE {tbl} DROP COLUMN ethnicity")
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN ethnicity text GENERATED ALWAYS AS ({PG_EXPR}) STORED")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ethnicity ON {tbl} (user_id, ethnicity)")
            conn.commit()
            conn.execute(f"ANALYZE {tbl}")
            print(f"{tbl}: now provenance.ethnicity {tuple(_counts(conn, tbl))} in {time.perf_counter() - t0:.1f}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "recipes.db"))
    ap.add_argument("--pg-dsn")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    _same_path_as_app()
    return run_pg(a.pg_dsn, a.check) if a.pg_dsn else run_sqlite(a.db, a.check)


if __name__ == "__main__":
    sys.exit(main())
