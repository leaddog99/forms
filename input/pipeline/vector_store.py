"""sqlite-vec virtual-table backing for cohort matching + recommender.

Why sqlite-vec: the naive in-Python numpy cosine scan (input.pipeline.
embeddings.find_best_dish_match) works fine at our current scale
(11 dishes, ~300 recipes), but loads every embedding BLOB and scores
every one in Python. That's ~6 MB of bytes round-tripped per query at
the recipe scale we're heading to (10K+ rows). sqlite-vec moves the
KNN search into the database engine: queries like
`WHERE embedding MATCH ? ORDER BY distance LIMIT 5` use a brute-force
scan implemented in C with SIMD, and a `vec0` index when populated
beyond ~1k rows.

This module is the single point that:
  - loads the sqlite-vec extension on a connection
  - creates the vec0 virtual tables (idempotent migrations)
  - upserts vectors as the recipe / dish save paths run
  - provides find_similar_* helpers that JOIN vec0 distances against
    the regular tables (dishes.chapter, master_recipes.classification.chapter,
    last_ou_fit, etc.)

Vec0 quirks worth knowing:
  - Cannot use ON CONFLICT — upsert is DELETE + INSERT.
  - distance is L2 (Euclidean) by default. For L2-normalized inputs
    (which OpenAI text-embedding-3-small returns) L2 is monotonic
    with cosine — sort order matches. We use L2 throughout to avoid
    explicit `vec_distance_cosine(...)` calls in every query.
  - The extension must be loaded on EVERY connection that touches
    vec0 tables. db_lib.Connection.enable_load_extension(True) is
    required before sqlite_vec.load().

POSTGRES (DB_BACKEND=postgres, a pg_compat connection: `conn.is_postgres`).
The vec0 tables dissolve: each vector lives in its base row's `embedding
vector(1536)` column, written by the caller through embeddings.vec_to_bytes,
with the HNSW (cosine) index pgmigrate builds on dishes, master_recipes and
products. So upsert / delete / rebuild / prune / ensure have nothing to do (the
row IS the index entry; deleting the row deletes it), and the find_* helpers
query the base tables:
  - distance is still L2 (`<->`), what every caller's thresholds were tuned on;
  - dishes (883) and products (396) are searched EXACTLY, ordered by L2, as vec0
    did (dish matching gates on these distances; a few hundred rows is ~1 ms);
  - master_recipes (20k) orders by cosine (`<=>`) so the HNSW index serves it.
    The vectors are unit length (norms within 0.0006 of 1), where cosine and L2
    rank alike. Measured 2026-12-04 on 60 random queries: recall@10 1.000 against
    the exact scan, ~1 ms against ~120 ms, with hnsw.ef_search = 100 and
    hnsw.iterative_scan = strict_order (set per database by pgmigrate) so a
    filtered search still returns k rows, in true order.
"""
from __future__ import annotations

from input.pipeline import db as db_lib
from typing import Optional

import numpy as np
import sqlite_vec


EMBED_DIM = 1536  # text-embedding-3-small


def _is_pg(conn) -> bool:
    return bool(getattr(conn, "is_postgres", False))


def _pg_count(conn, table: str) -> int:
    """Postgres: what a rebuild would have written — every row with a vector,
    all of which the HNSW index already covers."""
    from input.pipeline.pg_compat import Native
    return conn.execute(Native(f"SELECT count(*) FROM {table} WHERE embedding IS NOT NULL")).fetchone()[0]


def enable_vec(conn: db_lib.Connection) -> None:
    """Load sqlite-vec onto a connection. Idempotent — safe to call
    multiple times (sqlite3 short-circuits double-loads of the same
    extension). Postgres: nothing to load (pgvector is in the database)."""
    if _is_pg(conn):
        return
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def ensure_vec_tables(conn: db_lib.Connection) -> None:
    """Create the vec0 virtual tables if absent. One per logical
    entity that needs KNN — currently dishes + master_recipes.
    Personal recipes (`recipes` table) get added later when the
    recommender expands to them.

    rowid mapping:
      dishes_vec.rowid     ↔ a hash of dishes.name (case-insensitive,
                              stable across renames-of-different-case)
      recipes_master_vec.rowid ↔ master_recipes.id (integer PK)

    For dishes we keep an explicit `name TEXT` aux column to make
    JOINs against dishes obvious — vec0 supports text columns
    alongside the embedding for filter + projection.
    """
    if _is_pg(conn):
        return                   # HNSW indexes on the base tables (pgmigrate)
    enable_vec(conn)
    # dishes_vec: keyed by dish name (lowercase-canonical for stable
    # lookups). embedding float[1536] is the OpenAI vector.
    conn.execute(f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS dishes_vec USING vec0(
            name TEXT PRIMARY KEY,
            embedding float[{EMBED_DIM}]
        )
    """)
    # recipes_master_vec: one row per master recipe with an embedding.
    # Keyed by recipes.id so JOINs are integer-fast. Chapter is
    # stored as an auxiliary column so chapter-filtered KNN runs
    # in one query instead of needing a separate JOIN. Personal
    # recipes will get their own vec0 table when the recommender
    # extends to them.
    conn.execute(f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS recipes_master_vec USING vec0(
            id INTEGER PRIMARY KEY,
            embedding float[{EMBED_DIM}],
            +chapter TEXT,
            +dish TEXT
        )
    """)
    conn.commit()
    ensure_vec_triggers(conn)


def ensure_vec_triggers(conn: db_lib.Connection) -> None:
    """Create the AFTER DELETE triggers that keep the vec0 index tables
    in lockstep with their base tables — recipes_master_vec↔master_recipes
    (keyed by id) and dishes_vec↔dishes (keyed by name). Without them,
    deleting a base row orphans its vector: there's no FK between a base
    table and a vec0 virtual table (and vec0 can't be an FK target), so
    SQLite has nothing to cascade.

    IMPORTANT: the trigger bodies delete from vec0 tables, so ANY
    connection that deletes from master_recipes / dishes must have
    sqlite-vec loaded (enable_vec) or the DELETE fails. That's
    intentional — a loud failure beats silently accumulating orphans.
    All app delete paths load the extension; ensure_vec_tables runs at
    startup with it loaded.
    """
    if _is_pg(conn):
        return                   # a deleted row takes its vector with it
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_master_vec_cleanup
        AFTER DELETE ON master_recipes
        BEGIN
            DELETE FROM recipes_master_vec WHERE id = OLD.id;
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_dish_vec_cleanup
        AFTER DELETE ON dishes
        BEGIN
            DELETE FROM dishes_vec WHERE name = OLD.name;
        END
        """
    )
    conn.commit()


def prune_orphaned_master_vectors(conn: db_lib.Connection) -> int:
    """Delete any recipes_master_vec rows whose id no longer exists in
    master_recipes. The AFTER DELETE trigger prevents NEW orphans; this
    is the one-shot / safety-net sweep that cleans pre-trigger debris.
    Returns the number of vectors pruned."""
    if _is_pg(conn):
        return 0                 # no separate index table to orphan
    enable_vec(conn)
    cur = conn.execute(
        "DELETE FROM recipes_master_vec "
        "WHERE id NOT IN (SELECT id FROM master_recipes)"
    )
    conn.commit()
    return cur.rowcount


def rebuild_master_vec_from_blobs(conn: db_lib.Connection) -> int:
    """Rebuild recipes_master_vec entirely from the source-of-truth
    `master_recipes.embedding` BLOB column — the free, offline,
    API-less regeneration path (mirrors how dishes_vec rebuilds from
    dishes.embedding). Clears the vec table first, so this also drops
    any orphans as a side effect. Returns the number of vectors written.

    chapter/dish aux columns are derived from the row JSON so the
    chapter-filtered KNN + same-dish-exclusion still work after a
    rebuild. Rows with a NULL embedding BLOB are skipped (no vector to
    index yet)."""
    import json as _json
    if _is_pg(conn):
        return _pg_count(conn, "master_recipes")
    enable_vec(conn)
    conn.execute("DELETE FROM recipes_master_vec")
    rows = conn.execute(
        "SELECT id, data, embedding FROM master_recipes "
        "WHERE embedding IS NOT NULL"
    ).fetchall()
    written = 0
    for rid, data_json, blob in rows:
        # Decode inline with numpy (vector_store already imports np);
        # embeddings.bytes_to_vec lives in a module that imports THIS one,
        # so importing it here would be circular.
        vec = np.frombuffer(blob, dtype="float32") if blob else None
        if vec is None or vec.size != EMBED_DIM:
            continue
        try:
            d = _json.loads(data_json) if data_json else {}
        except Exception:
            d = {}
        chapter = ((d.get("classification") or {}).get("chapter") or None)
        dish = ((d.get("_master") or {}).get("dish") or None)
        upsert_recipe_vector(conn, rid, vec, chapter=chapter, dish=dish)
        written += 1
    return written


# === Dish vec0 helpers ======================================================


def upsert_dish_vector(conn: db_lib.Connection, name: str,
                       embedding: np.ndarray) -> None:
    """Replace the vec0 row for a dish. Uses DELETE + INSERT because
    vec0 doesn't support ON CONFLICT. Idempotent. Postgres: the caller has
    written dishes.embedding, which is the index entry."""
    arr = np.asarray(embedding, dtype="float32")
    if arr.size != EMBED_DIM:
        raise ValueError(f"embedding wrong dim: {arr.size} != {EMBED_DIM}")
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM dishes_vec WHERE name = ?", (name,))
    conn.execute("INSERT INTO dishes_vec(name, embedding) VALUES (?, ?)",
                 (name, arr.tobytes()))
    conn.commit()


def delete_dish_vector(conn: db_lib.Connection, name: str) -> None:
    """Drop a dish's vec0 row when the dish itself is deleted."""
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM dishes_vec WHERE name = ?", (name,))
    conn.commit()


def find_similar_dishes(conn: db_lib.Connection, query_vec: np.ndarray,
                        *, k: int = 5,
                        chapter: Optional[str] = None) -> list[dict]:
    """KNN search over dishes_vec, optionally filtered to a chapter.
    Returns a list of {name, distance, ou_fit} dicts in
    distance-ascending order.

    Vec0 v0.1.9 disallows aux-column equality inside KNN, BUT
    `<pk> IN (<subselect>)` IS honored as a pre-filter — vec0 scans
    only the PKs returned by the subselect rather than the whole
    table. So chapter filtering uses a subselect on the regular
    dishes table (where chapter is a normal column), and the KNN
    scan only considers those PKs. No over-fetch, no post-filter
    waste. K stays the requested K.

    Distance is L2 on raw float32 bytes. OpenAI
    text-embedding-3-small returns L2-normalized vectors, so L2
    order matches cosine order — smaller distance = more similar.
    """
    if _is_pg(conn):
        from input.pipeline.db import EmbeddingBytes
        from input.pipeline.pg_compat import Native
        # Exact L2 (no index): 883 rows, and dish matching gates on the distance.
        rows = conn.execute(Native(
            "SELECT name, embedding <-> %(q)s::vector AS distance, last_ou_fit FROM dishes "
            "WHERE embedding IS NOT NULL" + (" AND chapter = %(ch)s" if chapter else "") +
            " ORDER BY distance LIMIT %(k)s"),
            {"q": EmbeddingBytes(np.asarray(query_vec, dtype="float32").tobytes()),
             "ch": chapter, "k": int(k)}).fetchall()
    else:
        rows = _find_similar_dishes_sqlite(conn, query_vec, k=k, chapter=chapter)

    import json as _json
    out: list[dict] = []
    for name, dist, ou_json in rows:
        try:
            fit = _json.loads(ou_json) if ou_json else None
        except Exception:
            fit = None
        out.append({
            "name": name,
            "distance": float(dist),
            "ou_fit": fit,
        })
    return out


def _find_similar_dishes_sqlite(conn, query_vec, *, k: int, chapter: Optional[str]) -> list:
    arr = np.asarray(query_vec, dtype="float32").tobytes()

    if chapter:
        sql = """
            SELECT v.name, v.distance, d.last_ou_fit
            FROM dishes_vec v
            JOIN dishes d ON d.name = v.name
            WHERE v.embedding MATCH ? AND k = ?
              AND v.name IN (SELECT name FROM dishes WHERE chapter = ?)
            ORDER BY v.distance
        """
        params = (arr, k, chapter)
    else:
        sql = """
            SELECT v.name, v.distance, d.last_ou_fit
            FROM dishes_vec v
            JOIN dishes d ON d.name = v.name
            WHERE v.embedding MATCH ? AND k = ?
            ORDER BY v.distance
        """
        params = (arr, k)

    return conn.execute(sql, params).fetchall()


def rebuild_dishes_vec_from_blobs(conn: db_lib.Connection) -> int:
    """Rebuild dishes_vec from the source-of-truth `dishes.embedding` BLOB — the
    free, API-less regeneration path (mirrors rebuild_master_vec_from_blobs and
    rebuild_products_vec_from_blobs). Clears first, so orphans go too. Returns
    vectors written.

    Written 2026-08-06: this was the one vec0 table with no rebuild path, which
    only bites on a restore — `backup_db.py` EXCLUDES the vec0 virtual tables
    from recipes.sql (they are derived), so a restored DB came back with dish
    vectors gone and the only way to repopulate them was re-embedding all 150
    through the API. The BLOBs were in the dump the whole time.
    rebuild_master_vec_from_blobs' docstring had claimed to mirror this
    function, which did not exist.

    dishes_vec carries no aux columns (name + embedding only), so unlike the
    master/product rebuilds there is no row JSON to decode.
    """
    if _is_pg(conn):
        return _pg_count(conn, "dishes")
    enable_vec(conn)
    conn.execute("DELETE FROM dishes_vec")
    rows = conn.execute(
        "SELECT name, embedding FROM dishes WHERE embedding IS NOT NULL"
    ).fetchall()
    written = 0
    for name, blob in rows:
        if not name:
            continue
        vec = np.frombuffer(blob, dtype="float32") if blob else None
        if vec is None or vec.size != EMBED_DIM:
            continue
        upsert_dish_vector(conn, name, vec)
        written += 1
    return written


# === Master-recipe vec0 helpers =============================================


def upsert_recipe_vector(conn: db_lib.Connection, recipe_id: int,
                         embedding: np.ndarray, *,
                         chapter: Optional[str] = None,
                         dish: Optional[str] = None) -> None:
    """Replace the vec0 row for a master recipe. recipe_id is the
    integer PK from master_recipes.id. chapter + dish are aux columns
    used to pre-filter KNN queries (sidebar-style "more like this"
    recommender, scope = same chapter, exclude same dish).
    Postgres: the caller has written master_recipes.embedding, and chapter and
    dish are read from the row itself, so there is nothing to store.
    """
    arr = np.asarray(embedding, dtype="float32")
    if arr.size != EMBED_DIM:
        raise ValueError(f"embedding wrong dim: {arr.size} != {EMBED_DIM}")
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM recipes_master_vec WHERE id = ?", (recipe_id,))
    conn.execute(
        "INSERT INTO recipes_master_vec(id, embedding, chapter, dish) "
        "VALUES (?, ?, ?, ?)",
        (recipe_id, arr.tobytes(), chapter, dish),
    )
    conn.commit()


def delete_recipe_vector(conn: db_lib.Connection, recipe_id: int) -> None:
    """Drop a master recipe's vec0 row when the row is deleted."""
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM recipes_master_vec WHERE id = ?", (recipe_id,))
    conn.commit()


def find_similar_master_recipes(conn: db_lib.Connection,
                                 query_vec: np.ndarray, *,
                                 k: int = 5,
                                 chapter: Optional[str] = None,
                                 exclude_id: Optional[int] = None,
                                 exclude_dish: Optional[str] = None
                                 ) -> list[dict]:
    """KNN search over master recipe vectors. Used by the
    "We Think You'd Like" recommender — pass the current recipe's
    embedding, get the K most similar OTHER master recipes.

    Vec0 v0.1.9 disallows aux-column equality inside KNN, BUT
    `id IN (<subselect>)` IS honored as a pre-filter. We compose a
    single subselect on `recipes_master_vec` itself (its `+chapter`
    and `+dish` aux columns are queryable in a non-KNN context) so
    vec0 scans ONLY the matching PKs — no over-fetch, K stays the
    requested K. Significantly tighter than the previous over-fetch
    + Python post-filter approach.

    Returns [{id, distance, chapter, dish}] in distance-ascending
    order.

    Postgres: the base table, through its HNSW (cosine) index; distance is L2.
    `dish` is the row's identity dish (assigned or confidently matched, from the
    generated dish_effective columns). The vec0 aux column it replaces held
    whichever of _master.dish / _match.dish its last writer stored (the rematch
    and dish-delete paths wrote _match.dish, the rebuild and the identity
    backfill _master.dish), so it could disagree with the row.
    """
    if _is_pg(conn):
        from input.pipeline.db import EmbeddingBytes
        from input.pipeline.pg_compat import Native
        dish_sql = ("CASE WHEN dish_effective_source IN ('assigned','matched') "
                    "THEN dish_effective END")
        where = ["embedding IS NOT NULL"]
        if chapter is not None:
            where.append("chapter = %(ch)s")
        if exclude_dish is not None:
            where.append(f"({dish_sql}) IS DISTINCT FROM %(xd)s")
        if exclude_id is not None:
            where.append("id <> %(xid)s")
        rows = conn.execute(Native(
            f"SELECT id, embedding <-> %(q)s::vector, chapter, {dish_sql} FROM master_recipes "
            f"WHERE {' AND '.join(where)} ORDER BY embedding <=> %(q)s::vector LIMIT %(k)s"),
            {"q": EmbeddingBytes(np.asarray(query_vec, dtype="float32").tobytes()),
             "ch": chapter, "xd": exclude_dish, "xid": exclude_id, "k": int(k)}).fetchall()
        return [{"id": r[0], "distance": float(r[1]), "chapter": r[2], "dish": r[3]}
                for r in rows]

    arr = np.asarray(query_vec, dtype="float32").tobytes()

    # Build the pre-filter subselect on the same table so we can
    # consult the aux columns (chapter, dish). Always exclude
    # exclude_id (typically the current recipe so it doesn't recommend
    # itself). When no filter applies, the subselect is just "all rows
    # not the excluded one" — still pushes the constraint into vec0's
    # pre-filter rather than fetching everything.
    sub_clauses: list[str] = []
    sub_params: list = []
    if chapter is not None:
        sub_clauses.append("chapter = ?")
        sub_params.append(chapter)
    if exclude_dish is not None:
        sub_clauses.append("(dish IS NULL OR dish != ?)")
        sub_params.append(exclude_dish)
    if exclude_id is not None:
        sub_clauses.append("id != ?")
        sub_params.append(exclude_id)

    if sub_clauses:
        subselect = "SELECT id FROM recipes_master_vec WHERE " + " AND ".join(sub_clauses)
        sql = (
            "SELECT id, distance, chapter, dish FROM recipes_master_vec "
            "WHERE embedding MATCH ? AND k = ? AND id IN (" + subselect + ") "
            "ORDER BY distance"
        )
        rows = conn.execute(sql, [arr, k, *sub_params]).fetchall()
    else:
        sql = (
            "SELECT id, distance, chapter, dish FROM recipes_master_vec "
            "WHERE embedding MATCH ? AND k = ? "
            "ORDER BY distance"
        )
        rows = conn.execute(sql, (arr, k)).fetchall()

    return [
        {"id": r[0], "distance": float(r[1]),
         "chapter": r[2], "dish": r[3]}
        for r in rows
    ]


# === Product vec0 helpers ===================================================
#
# products_vec.rowid ↔ products.product_id (the uuid TEXT). Aux columns
# product_class + category pre-filter KNN (same-class cross-sell, or exclude
# self). Mirrors dishes_vec exactly; the products table + its embedding BLOB
# (source of truth) live in intake/products/catalog_store.py.


def ensure_product_vec_tables(conn: db_lib.Connection) -> None:
    """Create products_vec + its AFTER DELETE trigger (idempotent). Call AFTER the
    `products` table exists (catalog_store.ensure_product_tables). The trigger body
    deletes from products_vec, so any connection deleting from `products` must have
    sqlite-vec loaded (enable_vec) — same contract as dishes/master (project_vec_delete_triggers)."""
    if _is_pg(conn):
        return
    enable_vec(conn)
    conn.execute(f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS products_vec USING vec0(
            product_id TEXT PRIMARY KEY,
            embedding float[{EMBED_DIM}],
            +product_class TEXT,
            +category TEXT
        )
    """)
    conn.commit()
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_product_vec_cleanup
        AFTER DELETE ON products
        BEGIN
            DELETE FROM products_vec WHERE product_id = OLD.product_id;
        END
        """
    )
    conn.commit()


def upsert_product_vector(conn: db_lib.Connection, product_id: str,
                          embedding: np.ndarray, *,
                          product_class: Optional[str] = None,
                          category: Optional[str] = None) -> None:
    """Replace the vec0 row for a product (DELETE + INSERT; vec0 has no upsert).
    Postgres: the caller has written products.embedding."""
    arr = np.asarray(embedding, dtype="float32")
    if arr.size != EMBED_DIM:
        raise ValueError(f"embedding wrong dim: {arr.size} != {EMBED_DIM}")
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM products_vec WHERE product_id = ?", (product_id,))
    conn.execute(
        "INSERT INTO products_vec(product_id, embedding, product_class, category) "
        "VALUES (?, ?, ?, ?)",
        (product_id, arr.tobytes(), product_class, category),
    )
    conn.commit()


def delete_product_vector(conn: db_lib.Connection, product_id: str) -> None:
    """Drop a product's vec0 row (the trigger covers base-table deletes; this is the
    explicit path)."""
    if _is_pg(conn):
        return
    conn.execute("DELETE FROM products_vec WHERE product_id = ?", (product_id,))
    conn.commit()


def find_similar_products(conn: db_lib.Connection, query_vec: np.ndarray, *,
                          k: int = 5,
                          product_class: Optional[str] = None,
                          category: Optional[str] = None,
                          exclude_id: Optional[str] = None) -> list[dict]:
    """KNN over products_vec. Returns [{product_id, distance, product_class, category}]
    distance-ascending. Optional pre-filters (class/category/exclude self) push into
    vec0 via an `product_id IN (subselect)` clause — same trick as find_similar_dishes.
    Postgres: exact L2 over the products table (396 rows)."""
    if _is_pg(conn):
        from input.pipeline.db import EmbeddingBytes
        from input.pipeline.pg_compat import Native
        where = ["embedding IS NOT NULL"]
        if product_class is not None:
            where.append("product_class = %(pc)s")
        if category is not None:
            where.append("category = %(cat)s")
        if exclude_id is not None:
            where.append("product_id <> %(xid)s")
        rows = conn.execute(Native(
            f"SELECT product_id, embedding <-> %(q)s::vector AS distance, product_class, category "
            f"FROM products WHERE {' AND '.join(where)} ORDER BY distance LIMIT %(k)s"),
            {"q": EmbeddingBytes(np.asarray(query_vec, dtype="float32").tobytes()),
             "pc": product_class, "cat": category, "xid": exclude_id, "k": int(k)}).fetchall()
        return [{"product_id": r[0], "distance": float(r[1]),
                 "product_class": r[2], "category": r[3]} for r in rows]
    arr = np.asarray(query_vec, dtype="float32").tobytes()
    sub_clauses: list[str] = []
    sub_params: list = []
    if product_class is not None:
        sub_clauses.append("product_class = ?")
        sub_params.append(product_class)
    if category is not None:
        sub_clauses.append("category = ?")
        sub_params.append(category)
    if exclude_id is not None:
        sub_clauses.append("product_id != ?")
        sub_params.append(exclude_id)

    if sub_clauses:
        subselect = "SELECT product_id FROM products_vec WHERE " + " AND ".join(sub_clauses)
        sql = (
            "SELECT product_id, distance, product_class, category FROM products_vec "
            "WHERE embedding MATCH ? AND k = ? AND product_id IN (" + subselect + ") "
            "ORDER BY distance"
        )
        rows = conn.execute(sql, [arr, k, *sub_params]).fetchall()
    else:
        sql = (
            "SELECT product_id, distance, product_class, category FROM products_vec "
            "WHERE embedding MATCH ? AND k = ? ORDER BY distance"
        )
        rows = conn.execute(sql, (arr, k)).fetchall()

    return [
        {"product_id": r[0], "distance": float(r[1]),
         "product_class": r[2], "category": r[3]}
        for r in rows
    ]


def rebuild_products_vec_from_blobs(conn: db_lib.Connection) -> int:
    """Rebuild products_vec from the source-of-truth `products.embedding` BLOB — the
    free, API-less regeneration path (mirrors rebuild_master_vec_from_blobs). Clears
    first (drops orphans too). Returns vectors written."""
    import json as _json
    if _is_pg(conn):
        return _pg_count(conn, "products")
    enable_vec(conn)
    conn.execute("DELETE FROM products_vec")
    rows = conn.execute(
        "SELECT product_id, data, embedding FROM products WHERE embedding IS NOT NULL"
    ).fetchall()
    written = 0
    for pid, data_json, blob in rows:
        vec = np.frombuffer(blob, dtype="float32") if blob else None
        if vec is None or vec.size != EMBED_DIM:
            continue
        try:
            d = _json.loads(data_json) if data_json else {}
        except Exception:
            d = {}
        upsert_product_vector(conn, pid, vec,
                              product_class=(d.get("product_class") or None),
                              category=(d.get("category") or None))
        written += 1
    return written
