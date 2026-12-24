"""db.py — the single SQLite connection factory for the whole app.

WAL journal mode is set ON THE FILE once (save_recipe_api.init_db), so every
connection inherits it. The per-connection knob that does NOT persist is the
busy_timeout: without it a writer that can't immediately get the lock fails with
"database is locked" instead of waiting. The out-of-process harvest/cook jobs and
the server write concurrently (one WAL writer at a time), so a healthy default
busy-wait is essential — a publisher refresh saves a recipe every ~7s, and a
server-side save (add a domain, edit a recipe) that overlapped it used to die on
Python's stingy 5s default.

Route ALL connections through `connect()` so the timeout lives in ONE place
(was 120+ call sites each carrying their own `timeout=`). Same signature as
`sqlite3.connect` — a drop-in replacement.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

# The database names the app uses: type hints (Connection, Cursor), the row
# factory (Row) and the errors it catches. App code names these and never
# sqlite3, so leaving SQLite (curator 2026-12-24, Phase B of the Postgres move)
# changes this block only. Today they are sqlite3's own classes: pg_compat
# raises subclasses of these errors, and it recognises `row_factory = Row`,
# so catching and row access behave the same on either backend.
Connection = sqlite3.Connection
Cursor = sqlite3.Cursor
Row = sqlite3.Row
Error = sqlite3.Error
DatabaseError = sqlite3.DatabaseError
OperationalError = sqlite3.OperationalError
IntegrityError = sqlite3.IntegrityError
ProgrammingError = sqlite3.ProgrammingError
DataError = sqlite3.DataError
NotSupportedError = sqlite3.NotSupportedError

DEFAULT_DB = "recipes.db"
# 30s: comfortably longer than any single write transaction (the slow part of a
# save — fetch + LLM — happens OUTSIDE the transaction), so concurrent writers
# wait-and-succeed rather than erroring. Bump here, everywhere, if contention grows.
BUSY_TIMEOUT_S = 30.0


def backend() -> str:
    """'sqlite' (default) or 'postgres', from DB_BACKEND. Read at every connect, so
    flipping .env and restarting is the whole switch (and the whole rollback)."""
    return (os.getenv("DB_BACKEND", "sqlite").strip().lower() or "sqlite")


class EmbeddingBytes(bytes):
    """An embedding as packed little-endian float32: what embeddings.vec_to_bytes
    makes and what an embedding column holds in SQLite (a BLOB). It is plain bytes
    to sqlite3. To Postgres (pg_compat) it is a pgvector `vector`: written as
    '[x,y,...]', and a `vector` column read back comes as EmbeddingBytes, so every
    np.frombuffer reader works on either backend."""
    __slots__ = ()


def is_pg() -> bool:
    return backend() == "postgres"


def conn_path(conn) -> Optional[str]:
    """The file a SQLite connection has open (its `main` database), or None for a
    Postgres one. Code that reads a setting "from the connection's own database"
    passes this as get_setting's db_path: None means the app database, which on
    Postgres is the one connect() opens anyway."""
    if getattr(conn, "is_postgres", False):
        return None
    return next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), None)


def sql(sqlite_text: str, pg_text: str) -> str:
    """One statement in both dialects at the call site; returns the one this backend
    runs. The Postgres text is native (`%s` / `%(name)s`, jsonb operators, real
    dates) and is marked pg_compat.Native, so the compat layer sends it untouched.
    Only for statements on recipes.db (the database that moves). When SQLite is
    retired the first argument goes and the Postgres text stays (plan §6, Phase B)."""
    if is_pg():
        from input.pipeline.pg_compat import Native
        return Native(pg_text)
    return sqlite_text


# Postgres twins of SQLite's datetime('now', '-N day') for the TEXT timestamp
# columns. They keep the SQLite text format ('YYYY-MM-DD HH:MM:SS', UTC) so the
# comparison is the same string comparison as before and an index on the column
# still serves it.
def pg_utc_text_ago(interval_sql: str) -> str:
    return (f"to_char((now() AT TIME ZONE 'UTC') - interval '{interval_sql}', "
            f"'YYYY-MM-DD HH24:MI:SS')")


# The SQLite files whose tables live in the Postgres database: every database
# the app uses (curator 2026-12-04: "all postgres with no sqlite db"). recipes.db,
# page_cache.db (paid page fetches, YouTube transcripts), training.db (the
# is-recipe corpus) and media.db (page screenshots, cook-voice audio). pgmigrate
# loads the last three beside recipes.db (load.EXTRA_SOURCES).
PG_FILES = (DEFAULT_DB, "page_cache.db", "training.db", "media.db")


def _moves_to_pg(db_path) -> bool:
    p = str(db_path)
    if p.startswith("file:"):
        p = p[5:].split("?", 1)[0]
    return Path(p).name in PG_FILES


def connect(db_path: str = DEFAULT_DB, *, timeout: float = BUSY_TIMEOUT_S,
            **kwargs) -> sqlite3.Connection:
    """`sqlite3.connect` with our standard busy_timeout. Python's `timeout` arg sets
    the SQLite busy handler (≡ `PRAGMA busy_timeout`), so a blocked writer waits up
    to `timeout` seconds for the lock instead of failing immediately. Extra kwargs
    pass straight through.

    With DB_BACKEND=postgres, recipes.db is served by PostgreSQL instead
    (BCC_PG_DSN), through input/pipeline/pg_compat: same interface, pooled."""
    if backend() == "postgres" and _moves_to_pg(db_path):
        from input.pipeline import pg_compat
        dsn = os.getenv("BCC_PG_DSN", "").strip()
        if not dsn:
            raise RuntimeError("DB_BACKEND=postgres but BCC_PG_DSN is not set")
        return pg_compat.connect(dsn, isolation_level=kwargs.get("isolation_level", ""))
    return sqlite3.connect(db_path, timeout=timeout, **kwargs)
