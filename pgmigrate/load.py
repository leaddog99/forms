"""Build the Postgres schema and COPY every base table across.

Idempotent by construction: --drop empties the target schema first; without it
the run fails on the first CREATE TABLE that already exists, which is the honest
behaviour for a system of record (no half-merged states).
"""
from __future__ import annotations

import sqlite3
import struct
import time
from typing import Callable

import psycopg

from .sqlite_schema import Schema, Table, introspect
from .translate import EMBED_DIM, FTS_TABLES, FTS_SETUP_SQL, Plan, build_plan, functions_sql, is_embedding, q

Log = Callable[[str], None]


def open_sqlite(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = None
    return conn


def try_vector(pg: psycopg.Connection) -> bool:
    try:
        pg.execute("CREATE EXTENSION IF NOT EXISTS vector")
        return True
    except psycopg.Error:
        return False


def reset_schema(pg: psycopg.Connection) -> None:
    pg.execute("DROP SCHEMA public CASCADE")
    pg.execute("CREATE SCHEMA public")


def extension_schema(pg: psycopg.Connection, name: str) -> str:
    """The schema an installed extension lives in (bootstrap_pg.py: `extensions`)."""
    row = pg.execute("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                     "WHERE e.extname = %s", (name,)).fetchone()
    if row is None:
        raise RuntimeError(f"extension {name} is not installed")
    return row[0]


def database_locale(pg: psycopg.Connection) -> str:
    """'builtin C.UTF-8' is the one that sorts text like SQLite (see bootstrap_pg.WANT_LOCALE)."""
    prov, loc, coll = pg.execute("SELECT datlocprovider::text, datlocale, datcollate FROM pg_database "
                                 "WHERE datname = current_database()").fetchone()
    return f"{ {'b': 'builtin', 'c': 'libc', 'i': 'icu'}.get(prov, prov) } {loc or coll}"


def ensure_extensions(pg: psycopg.Connection) -> bool:
    pg.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
    pg.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    return try_vector(pg)


# --------------------------------------------------------------------------- preflight

def preflight(src: sqlite3.Connection, schema: Schema, log: Log) -> list[str]:
    """Facts that would make the copy lie. Returned as warnings; the caller decides."""
    warns = []
    for t in schema.base_tables:
        for c in t.generated_columns:
            if c.base_type in ("REAL", "INTEGER"):
                n = src.execute(f'SELECT count(*) FROM "{t.name}" WHERE typeof("{c.name}") = \'text\'').fetchone()[0]
                if n:
                    warns.append(f"{t.name}.{c.name}: {n} rows hold TEXT in a numeric generated column (become NULL)")
        for c in t.plain_columns:
            if is_embedding(c):
                bad = src.execute(
                    f'SELECT count(*) FROM "{t.name}" WHERE "{c.name}" IS NOT NULL AND length("{c.name}") != ?',
                    (EMBED_DIM * 4,),
                ).fetchone()[0]
                if bad:
                    warns.append(f"{t.name}.{c.name}: {bad} embeddings are not {EMBED_DIM} float32 (load will FAIL)")
            if c.base_type == "TEXT" and c.name not in t.json_columns:
                n = src.execute(f'SELECT count(*) FROM "{t.name}" WHERE instr("{c.name}", char(0)) > 0').fetchone()[0]
                if n:
                    warns.append(f"{t.name}.{c.name}: {n} values contain NUL (Postgres text rejects it)")
    for w in warns:
        log("PREFLIGHT " + w)
    return warns


# --------------------------------------------------------------------------- copy

def _vector_literal(blob: bytes, *, array: bool) -> str:
    n = len(blob) // 4
    if n != EMBED_DIM or len(blob) % 4:
        raise ValueError(f"embedding of {len(blob)} bytes is not {EMBED_DIM} float32")
    vals = struct.unpack(f"<{n}f", blob)
    body = ",".join(repr(v) for v in vals)
    return "{" + body + "}" if array else "[" + body + "]"


def copy_table(src: sqlite3.Connection, pg: psycopg.Connection, t: Table, *, vector_ok: bool, log: Log) -> int:
    cols = t.plain_columns
    names = [c.name for c in cols]
    emb = [i for i, c in enumerate(cols) if is_embedding(c)]
    sel = "SELECT " + ", ".join(f'"{n}"' for n in names) + f' FROM "{t.name}"'
    order = t.integer_pk
    if order:
        sel += f' ORDER BY "{order}"'
    cur = src.execute(sel)
    cur.arraysize = 2000
    n = nul = 0
    t0 = time.perf_counter()
    stmt = f'COPY {q(t.name)} ({", ".join(q(c) for c in names)}) FROM STDIN'
    with pg.cursor() as pcur, pcur.copy(stmt) as cp:
        while True:
            rows = cur.fetchmany()
            if not rows:
                break
            for row in rows:
                if emb or any(isinstance(v, str) and "\x00" in v for v in row):
                    row = list(row)
                    for i in emb:
                        if row[i] is not None:
                            row[i] = _vector_literal(row[i], array=not vector_ok)
                    # Postgres text cannot hold NUL; it only ever arrives as scrape junk
                    # (training.db: 128 of 140k page texts, 2026-12-04). Dropped, counted.
                    for i, v in enumerate(row):
                        if isinstance(v, str) and "\x00" in v:
                            row[i] = v.replace("\x00", "")
                            nul += 1
                cp.write_row(row)
                n += 1
    dt = time.perf_counter() - t0
    log(f"  {t.name}: {n} rows in {dt:.1f}s" + (f" ({nul} text values had NUL characters removed)" if nul else ""))
    return n


def reset_sequences(pg: psycopg.Connection, schema: Schema) -> None:
    for t in schema.base_tables:
        pk = t.integer_pk
        if pk:
            pg.execute(
                f"SELECT setval(pg_get_serial_sequence(%s, %s), COALESCE((SELECT max({q(pk)}) FROM {q(t.name)}), 0) + 1, false)",
                (q(t.name), pk),
            )


# --------------------------------------------------------------------------- orchestration

# The other SQLite files whose tables live in the same Postgres database (db.py
# PG_FILES). No FTS; training.db's `embedding` becomes vector(1536) like the rest.
# page_cache.db: paid page fetches, YouTube transcripts. training.db: the
# is-recipe corpus. media.db: page screenshots, cook-voice audio.
EXTRA_SOURCES = ("page_cache.db", "training.db", "media.db")


def load_extra(sqlite_path: str, pg: psycopg.Connection, *, vector_ok: bool, log: Log = print) -> dict[str, int]:
    """Create one extra file's tables in `pg` and copy them. Refuses when any of
    them already exists (as `run` without --drop does): no half-merged states."""
    src = open_sqlite(sqlite_path)
    schema = introspect(src)
    plan = build_plan(schema, vector_ok=vector_ok)
    names = [t.name for t in schema.base_tables]
    have = {r[0] for r in pg.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)", (names,))}
    if have:
        raise RuntimeError(f"{sqlite_path}: tables already in the target: {sorted(have)}")
    log(f"{sqlite_path}: creating {len(names)} tables ...")
    for ddl in plan.create_tables:
        pg.execute(ddl)
    counts = {t.name: copy_table(src, pg, t, vector_ok=vector_ok, log=log) for t in schema.base_tables}
    reset_sequences(pg, schema)
    for ddl in plan.create_indexes:
        pg.execute(ddl)
    from .translate import PG_EXTRA_INDEX_SQL
    pg.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for t in names:
        for ddl in PG_EXTRA_INDEX_SQL.get(t, ()):
            t0 = time.perf_counter()
            pg.execute(ddl)
            log(f"  {ddl.split(' ON ')[0].replace('CREATE INDEX IF NOT EXISTS ', '')}: {time.perf_counter() - t0:.0f}s")
        pg.execute(f"VACUUM (ANALYZE) {q(t)}")       # visibility map too, so index-only scans work at once
    return counts


def run(sqlite_path: str, dsn: str, *, drop: bool, only: set[str] | None, log: Log = print,
        also: tuple[str, ...] = ()) -> tuple[Plan, dict[str, int]]:
    src = open_sqlite(sqlite_path)
    log(f"introspecting {sqlite_path} ...")
    schema = introspect(src)
    counts: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True) as pg:
        if drop:
            log("dropping target schema public ...")
            reset_schema(pg)
        vector_ok = ensure_extensions(pg)
        plan = build_plan(schema, vector_ok=vector_ok)
        log(f"vector extension: {'available' if vector_ok else 'MISSING - real[] fallback'}")
        locale = database_locale(pg)
        log(f"database locale: {locale}" + ("" if locale == "builtin C.UTF-8" else
            "  WARNING: text will not sort like SQLite (byte order); recreate the database with "
            "scripts/bootstrap_pg.py --recreate-wrong-locale"))
        preflight(src, schema, log)

        log("creating functions + tables ...")
        pg.execute(functions_sql(extension_schema(pg, "unaccent")))
        for ddl in plan.create_tables:
            pg.execute(ddl)

        log("copying ...")
        for t in schema.base_tables:
            if only and t.name not in only:
                continue
            counts[t.name] = copy_table(src, pg, t, vector_ok=vector_ok, log=log)
        reset_sequences(pg, schema)

        log(f"creating {len(plan.create_indexes)} indexes ...")
        for ddl in plan.create_indexes:
            pg.execute(ddl)

        log("full-text columns, triggers, vector indexes ...")
        pg.execute(FTS_SETUP_SQL)
        for stmt in plan.post_load:
            t0 = time.perf_counter()
            pg.execute(stmt)
            if time.perf_counter() - t0 > 2:
                log(f"  {stmt[:70]}... {time.perf_counter() - t0:.1f}s")

        log("analyze ...")
        pg.execute("ANALYZE")

        import os
        for extra in also:
            if not os.path.exists(extra):
                log(f"{extra}: not found, skipped")
                continue
            counts.update(load_extra(extra, pg, vector_ok=vector_ok, log=log))
    return plan, counts
