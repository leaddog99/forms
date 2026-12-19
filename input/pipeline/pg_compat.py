"""pg_compat — a PostgreSQL connection that the app can use as if it were sqlite3.

The port to Postgres is HYBRID (curator, 2026-12-04): this module absorbs the
MECHANICAL differences so ~1,300 call sites need no edit, and every SEMANTIC
difference is refused with `UnportedSQL` so it gets a hand-written Postgres version
(json_extract, INSERT OR REPLACE, fts5 MATCH, date functions, sqlite-vec, most
PRAGMAs). The refusal is the census: in DB_BACKEND=postgres every unported statement
fails loudly at its call site instead of running with different meaning.

Mechanical, handled here:
  * placeholders `?` -> `%s` (and a literal `%` doubled), never inside strings,
    quoted identifiers or comments
  * rows: tuples, or `Row` (sqlite3.Row's interface: index, case-insensitive key,
    keys(), dict(row)) when conn.row_factory is sqlite3.Row or Row; other factories
    are called as factory(cursor, tuple) like sqlite3
  * jsonb/json columns come back as TEXT (the app json.loads them, as on SQLite)
  * ints and bools go to the server UNTYPED, so it infers the type the way SQLite
    coerces: text_col = 5 works, True lands in a bigint as 1
  * sqlite3's legacy transactions: BEGIN is implicit before INSERT/UPDATE/DELETE,
    commit()/rollback()/`with conn:` as in sqlite3; isolation_level=None = autocommit.
    Inside a transaction each statement runs under a SAVEPOINT, so a failed
    statement does not poison the transaction (SQLite's statement-level semantics)
  * cursor.lastrowid: an INSERT into a table with an identity key gets
    `RETURNING <key>` appended
  * errors raised as sqlite3 exception subclasses with SQLite-style message heads
    ("UNIQUE constraint failed", "no such column"...), so `except sqlite3.X` holds
  * INSERT OR IGNORE -> ON CONFLICT DO NOTHING; ifnull -> coalesce; LIKE -> ILIKE
    (SQLite LIKE ignores ASCII case); IS ? -> IS NOT DISTINCT FROM; instr -> strpos;
    group_concat -> string_agg; two-argument max/min -> greatest/least;
    CAST AS INTEGER/REAL -> bigint/double precision; sqlite_master -> a catalog view;
    DDL types INTEGER/REAL/BLOB/AUTOINCREMENT
  * PRAGMA table_info / table_xinfo emulated from the catalog; busy_timeout,
    journal_mode, foreign_keys, synchronous, optimize, query_only... are no-ops

CONNECTIONS ARE POOLED (psycopg_pool) and HELD ONLY WHILE NEEDED: outside a
transaction a statement borrows a pooled connection and returns it as soon as its
result is read (psycopg cursors are client-side: the rows are already in memory).
So a request that opens a connection and then spends seconds on a fetch or an LLM
call holds no server connection meanwhile. Inside a transaction the connection is
held until commit/rollback. Pool size per process: BCC_PG_POOL_MAX (default 10),
BCC_PG_POOL_MIN (default 1); a borrower waits up to BCC_PG_POOL_TIMEOUT seconds
(default 30, the same as SQLite's busy_timeout) before an OperationalError.
Every BCC process (the server and each job) has its own pool: the sum of their
maxima must stay under the server's max_connections (shared with f2n, mbg, DPI).
"""
from __future__ import annotations

import functools
import os
import atexit
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Optional, Sequence

import psycopg
from psycopg import errors as pgerr
from psycopg.adapt import Dumper, Loader
from psycopg.pq import Format
from psycopg.types.string import TextLoader

# --------------------------------------------------------------------------- errors


class Native(str):
    """SQL already written for Postgres (the native-SQL end state, plan §6). The
    connection sends it exactly as written: no translation, `%s` / `%(name)s`
    placeholders (a dict of named params is fine), no RETURNING appended (write it
    where the id is wanted). It still shares the connection's transaction and Row
    handling, so it mixes safely with translated statements on one connection.
    Callers pick it with `db.sql(sqlite_text, native_pg_text)`."""
    __slots__ = ()


class UnportedSQL(sqlite3.NotSupportedError):
    """A SQLite construct whose meaning differs in Postgres; the call site needs a port."""


class IntegrityError(sqlite3.IntegrityError):
    pass


class OperationalError(sqlite3.OperationalError):
    pass


class ProgrammingError(sqlite3.ProgrammingError):
    pass


class DataError(sqlite3.DataError):
    pass


class DatabaseError(sqlite3.DatabaseError):
    pass


def _first_line(e: BaseException) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0]


def _map_error(e: psycopg.Error) -> sqlite3.Error:
    """psycopg error -> the sqlite3 class the app already catches, with a message head
    in SQLite's words (code matches on 'UNIQUE constraint failed', 'no such column'...)."""
    msg = _first_line(e)
    if isinstance(e, pgerr.UniqueViolation):
        return IntegrityError(f"UNIQUE constraint failed: {msg}")
    if isinstance(e, pgerr.NotNullViolation):
        return IntegrityError(f"NOT NULL constraint failed: {msg}")
    if isinstance(e, pgerr.ForeignKeyViolation):
        return IntegrityError(f"FOREIGN KEY constraint failed: {msg}")
    if isinstance(e, pgerr.CheckViolation):
        return IntegrityError(f"CHECK constraint failed: {msg}")
    if isinstance(e, psycopg.IntegrityError):
        return IntegrityError(msg)
    if isinstance(e, pgerr.UndefinedColumn):
        return OperationalError(f"no such column: {msg}")
    if isinstance(e, pgerr.UndefinedTable):
        return OperationalError(f"no such table: {msg}")
    if isinstance(e, pgerr.DuplicateColumn):
        return OperationalError(f"duplicate column name: {msg}")
    if isinstance(e, (pgerr.DuplicateTable, pgerr.DuplicateObject)):
        return OperationalError(f"already exists: {msg}")
    if isinstance(e, (pgerr.UndefinedFunction, pgerr.SyntaxError)):
        return OperationalError(msg)
    if isinstance(e, (pgerr.LockNotAvailable, pgerr.DeadlockDetected,
                      pgerr.SerializationFailure, pgerr.QueryCanceled)):
        return OperationalError(f"database is locked: {msg}")
    if isinstance(e, psycopg.DataError):
        return DataError(msg)
    if isinstance(e, psycopg.OperationalError):
        return OperationalError(msg)
    if isinstance(e, psycopg.ProgrammingError):
        return ProgrammingError(msg)
    return DatabaseError(msg)


# --------------------------------------------------------------------------- error record

# Every error this connection raises is also written to logs/db_errors/<date>.jsonl,
# with the app line that ran the statement, BEFORE the caller sees it. A caller
# that catches the error and carries on leaves no trace otherwise: from 12-05 to
# 12-19 the token journal's setup dropped the table on every write, the write
# failed, a try/except printed one line in a log nobody read, and two weeks of
# rows were lost. health_check.py reads these files every morning.
_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ERROR_DIR = os.path.join(_APP_ROOT, "logs", "db_errors")
_OWN_FILES = ("pg_compat.py", os.path.join("pipeline", "db.py"), "contextlib.py")


def _call_site() -> str:
    """The first frame outside this module, db.py and contextlib: the app line."""
    import sys
    f = sys._getframe(2)
    while f is not None:
        fn = f.f_code.co_filename
        if not fn.endswith(_OWN_FILES):
            rel = os.path.relpath(fn, _APP_ROOT) if fn.startswith(_APP_ROOT) else fn
            return f"{rel.replace(os.sep, '/')}:{f.f_lineno} {f.f_code.co_name}"
        f = f.f_back
    return "?"


def _record_error(e: BaseException, sql: Any) -> None:
    """Best effort: recording must never turn into a second failure."""
    try:
        import json
        import sys
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        entry = {"at": now, "pid": os.getpid(),
                 "process": os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else "?"),
                 "site": _call_site(), "kind": type(e).__name__, "error": _first_line(e)[:300],
                 "sql": " ".join(str(sql or "").split())[:200]}
        os.makedirs(_ERROR_DIR, exist_ok=True)
        with open(os.path.join(_ERROR_DIR, now[:10] + ".jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------- adapters


class _UntypedIntDumper(Dumper):
    """int/bool sent with no type (oid 0): the server infers it from context, as SQLite
    coerces. text_col = 5 compares as text; True into a bigint column is 1."""
    oid = 0
    format = Format.TEXT

    def dump(self, obj: Any) -> bytes:
        return str(int(obj)).encode()


class _NumericLoader(Loader):
    """numeric -> int when whole, else float: what SQLite hands back. Postgres
    types SUM(bigint), AVG(...) and numeric literals as numeric, which psycopg
    loads as Decimal, and Decimal / float raises (admin home summary, 2026-12-04)."""

    def load(self, data) -> Any:
        s = bytes(data).decode()
        if s in ("NaN", "Infinity", "-Infinity"):
            return float(s)
        if "." not in s and "e" not in s.lower():
            return int(s)
        return float(s)


class _EmbeddingDumper(Dumper):
    """db.EmbeddingBytes (packed float32) -> pgvector text '[x,y,...]', sent untyped
    so the server reads it as the `vector` the column or operator wants. repr() of
    a float32 widened to float round-trips exactly."""
    oid = 0
    format = Format.TEXT

    def dump(self, obj: Any) -> bytes:
        import numpy as np
        arr = np.frombuffer(bytes(obj), dtype="float32")
        return ("[" + ",".join(repr(float(x)) for x in arr) + "]").encode()


class _VectorLoader(Loader):
    """pgvector `vector` -> db.EmbeddingBytes (packed float32), what a SQLite
    embedding BLOB read returns, so np.frombuffer readers work unchanged."""

    def load(self, data) -> Any:
        import numpy as np
        from input.pipeline.db import EmbeddingBytes
        s = bytes(data).decode()
        arr = np.array(s[1:-1].split(","), dtype="float32") if len(s) > 2 else np.zeros(0, "float32")
        return EmbeddingBytes(arr.tobytes())


_vector_oid: dict[str, Optional[int]] = {}       # dsn -> oid of pgvector's `vector` (None: not installed)


def _configure(conn: psycopg.Connection) -> None:
    from psycopg.types import TypeInfo
    from input.pipeline.db import EmbeddingBytes
    conn.adapters.register_dumper(EmbeddingBytes, _EmbeddingDumper)
    dsn = conn.info.dsn
    if dsn not in _vector_oid:
        info = TypeInfo.fetch(conn, "vector")
        _vector_oid[dsn] = info.oid if info else None
        conn.rollback()                    # TypeInfo.fetch may open a transaction
    if _vector_oid[dsn]:
        conn.adapters.register_loader(_vector_oid[dsn], _VectorLoader)
    conn.adapters.register_loader("numeric", _NumericLoader)
    conn.adapters.register_loader("jsonb", TextLoader)
    conn.adapters.register_loader("json", TextLoader)
    conn.adapters.register_dumper(int, _UntypedIntDumper)
    conn.adapters.register_dumper(bool, _UntypedIntDumper)


# --------------------------------------------------------------------------- pool

_pool_lock = threading.Lock()
_pools: dict[str, Any] = {}
_identity: dict[str, dict[str, str]] = {}     # dsn -> {table: identity column}

# SCHEMA-PROBE CACHES (postgres log F5). The SQLite-era "ensure" code asks
# PRAGMA table_info on nearly every connect (5.7k catalog queries in 47 h) and
# create_function probes pg_proc on every connect (8.4k). Both answers change
# only with DDL, so they are kept per process: table_info for _TABLE_INFO_TTL
# seconds, dropped at once whenever this process runs DDL. A column another
# process adds is seen within the TTL; meanwhile an "absent" answer at worst
# re-runs an ADD COLUMN, which is translated to ADD COLUMN IF NOT EXISTS.
_TABLE_INFO_TTL = 300.0
_table_info: dict[tuple, tuple] = {}          # (dsn, sql, arg) -> (taken_at, keys, rows)
_functions: dict[str, set] = {}               # dsn -> SQL function names known to exist
_ANY_DDL = re.compile(r"^\s*(?:CREATE|ALTER|DROP|TRUNCATE|COMMENT)\b", re.I)


def _schema_changed() -> None:
    _table_info.clear()
    _identity.clear()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _pool(dsn: str):
    pool = _pools.get(dsn)
    if pool is not None:
        return pool
    with _pool_lock:
        pool = _pools.get(dsn)
        if pool is None:
            from psycopg_pool import ConnectionPool
            pool = ConnectionPool(
                dsn,
                min_size=_int_env("BCC_PG_POOL_MIN", 1),
                max_size=_int_env("BCC_PG_POOL_MAX", 10),
                timeout=float(_int_env("BCC_PG_POOL_TIMEOUT", 30)),
                kwargs={"autocommit": True},
                configure=_configure,
                # Test a connection before handing it out (one round trip, ~0.06 ms):
                # after a Postgres restart the pooled connections are dead, and
                # without this each would fail one request before being replaced.
                # The other apps on the server do the same (pool_pre_ping=True).
                check=ConnectionPool.check_connection,
                name="bcc",
                open=True,
            )
            _pools[dsn] = pool
    return pool


def close_pools() -> None:
    """Close every pool in this process (server shutdown, end of a job, tests)."""
    with _pool_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


atexit.register(close_pools)   # stop the pool workers cleanly at process exit


def _identity_columns(dsn: str, pg: psycopg.Connection) -> dict[str, str]:
    m = _identity.get(dsn)
    if m is None:
        rows = pg.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND is_identity = 'YES'").fetchall()
        m = {t.lower(): c for t, c in rows}
        _identity[dsn] = m
    return m


# --------------------------------------------------------------------------- SQL translation

_LITERAL = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|--[^\n]*|/\*.*?\*/""", re.S)
_SLOT = "\x00{}\x00"
_SLOT_RE = re.compile("\x00(\\d+)\x00")

# Constructs whose MEANING differs; each needs a hand-written Postgres version.
_UNPORTED = [
    (re.compile(r"\bjson(?:_\w+)?\s*\(", re.I), "JSON1 function (json_extract & co): use #>> / jsonb functions"),
    (re.compile(r"->", re.I), "SQLite JSON arrow operator: use #>> on jsonb"),
    (re.compile(r"\bINSERT\s+OR\s+(?:REPLACE|ABORT|FAIL|ROLLBACK)\b", re.I), "INSERT OR REPLACE: use ON CONFLICT ... DO UPDATE"),
    (re.compile(r"^\s*REPLACE\s+INTO\b", re.I), "REPLACE INTO: use ON CONFLICT ... DO UPDATE"),
    (re.compile(r"\bMATCH\b", re.I), "fts5/vec0 MATCH: use the fts tsvector / pgvector <=>"),
    (re.compile(r"\bbm25\s*\(", re.I), "fts5 bm25(): use ts_rank on the fts column"),
    (re.compile(r"\b(?:datetime|date|time|strftime|julianday|unixepoch)\s*\(", re.I), "SQLite date function: write the Postgres expression"),
    (re.compile(r"\bCURRENT_(?:TIMESTAMP|DATE|TIME)\b", re.I), "CURRENT_TIMESTAMP: Postgres formats it differently from SQLite's text"),
    (re.compile(r"\bGLOB\b", re.I), "GLOB: use LIKE / ~"),
    (re.compile(r"\b_?rowid_?\b", re.I), "rowid: name the key column"),
    (re.compile(r"\b(?:last_insert_rowid|changes|total_changes)\s*\(", re.I), "SQLite connection function"),
    (re.compile(r"\b(?:printf|typeof|zeroblob|randomblob|total|hex|unhex|likelihood|iif)\s*\(", re.I), "SQLite-only function"),
    (re.compile(r"\btemp\.\w", re.I), "temp. schema: use a CTE or pg_temp"),
    (re.compile(r"\bCREATE\s+VIRTUAL\s+TABLE\b", re.I), "virtual table (fts5/vec0)"),
    (re.compile(r"\b(?:ATTACH|DETACH)\b", re.I), "ATTACH: one database per connection in Postgres"),
]

_DML = re.compile(r"^\s*(?:WITH\b.*?\)\s*)?(INSERT|UPDATE|DELETE)\b", re.I | re.S)
_INSERT_TABLE = re.compile(r"^\s*INSERT\s+(?:OR\s+IGNORE\s+)?INTO\s+(?:\"([^\"]+)\"|(\w+))", re.I)
_TX_VERB = re.compile(r"^\s*(BEGIN|COMMIT|END|ROLLBACK)\b(?!\s+TO\b)(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?"
                      r"(?:\s+TRANSACTION)?\s*;?\s*$", re.I)
_DDL = re.compile(r"^\s*(?:CREATE|ALTER)\s+(?:TEMP(?:ORARY)?\s+)?TABLE\b", re.I)
_SQLITE_MASTER = (
    "(SELECT CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'table' WHEN 'v' THEN 'view' "
    "WHEN 'm' THEN 'view' WHEN 'i' THEN 'index' END AS type, c.relname::text AS name, "
    "coalesce(t.relname, c.relname)::text AS tbl_name, NULL::text AS sql "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "LEFT JOIN pg_index x ON x.indexrelid = c.oid LEFT JOIN pg_class t ON t.oid = x.indrelid "
    "WHERE n.nspname = current_schema() AND c.relkind IN ('r','p','v','m','i'))"
)


def _balanced_end(s: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(s)):
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise UnportedSQL("unbalanced parentheses")


def _top_level_args(s: str) -> list[str]:
    out, depth, start = [], 0, 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(s[start:i])
            start = i + 1
    out.append(s[start:])
    return out


def _rewrite_calls(code: str, name: str, fn) -> str:
    """Replace every name(args) call in `code` (literals already slotted out) with fn(args)."""
    pat = re.compile(r"\b" + name + r"\s*\(", re.I)
    pos = 0
    while True:
        m = pat.search(code, pos)
        if not m:
            return code
        open_idx = m.end() - 1
        close = _balanced_end(code, open_idx)
        args = _top_level_args(code[open_idx + 1:close])
        new = fn(args)
        if new is None:
            pos = m.end()
            continue
        code = code[:m.start()] + new + code[close + 1:]
        pos = m.start() + len(new)


def _group_concat(args: list[str]) -> str:
    x = args[0].strip()
    sep = args[1].strip() if len(args) > 1 else "','"
    distinct = re.match(r"DISTINCT\s+", x, re.I)
    if distinct:
        x = x[distinct.end():]
        return f"string_agg(DISTINCT ({x})::text, {sep})"
    return f"string_agg(({x})::text, {sep})"


@functools.lru_cache(maxsize=4096)
def translate(sql: str, with_params: bool = True) -> str:
    """SQLite-dialect SQL -> Postgres SQL for psycopg. Raises UnportedSQL for constructs
    that need a hand port. Pure and cached: the same text always yields the same result."""
    literals: list[str] = []

    def stash(m: re.Match) -> str:
        tok = m.group(0)
        if tok.startswith("--") or tok.startswith("/*"):
            return " "
        literals.append(tok)
        return _SLOT.format(len(literals) - 1)

    code = _LITERAL.sub(stash, sql)
    if _DDL.match(code):    # table options SQLite has and Postgres does not need
        code = re.sub(r"\)\s*(?:WITHOUT\s+ROWID|STRICT)(?:\s*,\s*(?:WITHOUT\s+ROWID|STRICT))*\s*;?\s*$", ")",
                      code, flags=re.I)

    for pat, why in _UNPORTED:
        if pat.search(code):
            if why.startswith("CURRENT_TIMESTAMP") and _DDL.match(code):
                continue      # a column DEFAULT in DDL: the table already exists in Postgres
            raise UnportedSQL(f"{why}  [{' '.join(sql.split())[:160]}]")

    # INSERT OR IGNORE -> ON CONFLICT DO NOTHING (before RETURNING, if any)
    if re.match(r"^\s*INSERT\s+OR\s+IGNORE\b", code, re.I):
        code = re.sub(r"^(\s*INSERT)\s+OR\s+IGNORE\b", r"\1", code, count=1, flags=re.I)
        if not re.search(r"\bON\s+CONFLICT\b", code, re.I):
            code = code.rstrip().rstrip(";")
            ret = re.search(r"\bRETURNING\b", code, re.I)
            code = (code[:ret.start()] + "ON CONFLICT DO NOTHING " + code[ret.start():]) if ret \
                else code + " ON CONFLICT DO NOTHING"

    code = re.sub(r"\bifnull\s*\(", "coalesce(", code, flags=re.I)
    code = re.sub(r"\binstr\s*\(", "strpos(", code, flags=re.I)
    code = re.sub(r"\b(NOT\s+)?LIKE\b", lambda m: (m.group(1) or "") + "ILIKE", code, flags=re.I)
    code = re.sub(r"\bIS\s+NOT\s+\?", "IS DISTINCT FROM ?", code, flags=re.I)
    code = re.sub(r"\bIS\s+\?", "IS NOT DISTINCT FROM ?", code, flags=re.I)
    code = re.sub(r"\bAS\s+INTEGER\b", "AS bigint", code, flags=re.I)
    code = re.sub(r"\bAS\s+REAL\b", "AS double precision", code, flags=re.I)
    code = re.sub(r"\bsqlite_master\b", _SQLITE_MASTER + " AS sqlite_master", code, flags=re.I)
    code = _rewrite_calls(code, "group_concat", _group_concat)
    code = _rewrite_calls(code, "max", lambda a: f"greatest({','.join(a)})" if len(a) > 1 else None)
    code = _rewrite_calls(code, "min", lambda a: f"least({','.join(a)})" if len(a) > 1 else None)

    if _DDL.match(code):
        code = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY(?:\s+AUTOINCREMENT)?",
                      "bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", code, flags=re.I)
        code = re.sub(r"\bINTEGER\b", "bigint", code, flags=re.I)
        code = re.sub(r"\bREAL\b", "double precision", code, flags=re.I)
        code = re.sub(r"\bBLOB\b", "bytea", code, flags=re.I)
        # Idempotent, so a stale "column absent" answer (see _TABLE_INFO_TTL)
        # cannot fail the ensure code that acts on it.
        code = re.sub(r"\bADD\s+COLUMN\s+(?!IF\s+NOT\s+EXISTS\b)", "ADD COLUMN IF NOT EXISTS ",
                      code, flags=re.I)

    if with_params:
        code = code.replace("%", "%%").replace("?", "%s")

    def unstash(m: re.Match) -> str:
        lit = literals[int(m.group(1))]
        return lit.replace("%", "%%") if with_params else lit

    return _SLOT_RE.sub(unstash, code)


# --------------------------------------------------------------------------- PRAGMA

_PRAGMA = re.compile(r"^\s*PRAGMA\s+(?:\w+\.)?(\w+)\s*(?:\(\s*['\"]?([^'\")]*)['\"]?\s*\)|=\s*(\S+?))?\s*;?\s*$", re.I)
_PRAGMA_NOOP = {"busy_timeout": 30000, "journal_mode": "wal", "foreign_keys": 0, "synchronous": 1,
                "optimize": None, "query_only": 0, "cache_size": -2000, "temp_store": 0,
                "mmap_size": 0, "wal_autocheckpoint": 1000, "wal_checkpoint": None,
                "recursive_triggers": 0, "case_sensitive_like": 0, "analysis_limit": 0}
_TABLE_INFO_SQL = (
    "SELECT (row_number() OVER (ORDER BY a.attnum) - 1)::bigint AS cid, a.attname::text AS name, "
    "upper(format_type(a.atttypid, a.atttypmod)) AS type, a.attnotnull::int AS notnull, "
    "pg_get_expr(d.adbin, d.adrelid) AS dflt_value, "
    "coalesce((SELECT k.ord FROM pg_index i, unnest(i.indkey) WITH ORDINALITY AS k(att, ord) "
    "          WHERE i.indrelid = a.attrelid AND i.indisprimary AND k.att = a.attnum), 0)::int AS pk{hidden} "
    "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
    "WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
)


def _pragma(sql: str) -> Optional[tuple[str, tuple]]:
    """(postgres sql, params) for a PRAGMA we emulate; raises UnportedSQL for the rest.
    None when the statement is not a PRAGMA."""
    if not re.match(r"^\s*PRAGMA\b", sql, re.I):
        return None
    m = _PRAGMA.match(sql)
    if not m:
        raise UnportedSQL(f"PRAGMA form not understood: {sql.strip()[:120]}")
    name, arg = m.group(1).lower(), m.group(2)
    if name in ("table_info", "table_xinfo"):
        hidden = (", CASE WHEN a.attgenerated <> '' THEN 3 ELSE 0 END AS hidden" if name == "table_xinfo" else "")
        return _TABLE_INFO_SQL.format(hidden=hidden), ('"' + (arg or "").replace('"', '""') + '"',)
    if name in _PRAGMA_NOOP:
        value = _PRAGMA_NOOP[name]
        if value is None:
            return "SELECT 1 WHERE false", ()
        lit = str(value) if isinstance(value, int) else "'" + value + "'"
        return f"SELECT {lit} AS {name}", ()
    raise UnportedSQL(f"PRAGMA {name} has no Postgres equivalent here; port the call site")


# --------------------------------------------------------------------------- rows


class Row:
    """sqlite3.Row's interface over a tuple: row[0], row['Name'] (case-insensitive),
    keys(), len, iteration, dict(row), equality."""
    __slots__ = ("_v", "_k")

    def __init__(self, values: tuple, keys: tuple, index: dict):
        self._v = values
        self._k = (keys, index)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return self._v[self._k[1][key.lower()]]
            except KeyError:
                raise IndexError("No item with that key") from None
        return self._v[key]

    def keys(self) -> list[str]:
        return list(self._k[0])

    def __len__(self) -> int:
        return len(self._v)

    def __iter__(self) -> Iterator:
        return iter(self._v)

    def __eq__(self, other) -> bool:
        return isinstance(other, Row) and self._v == other._v and self._k[0] == other._k[0]

    def __hash__(self) -> int:
        return hash((self._k[0], self._v))

    def __repr__(self) -> str:
        return f"<Row {dict(zip(self._k[0], self._v))!r}>"


# --------------------------------------------------------------------------- cursor


class Cursor:
    """sqlite3.Cursor's interface. Results are fetched in full when the statement runs,
    so the pooled connection can go back to the pool straight away."""

    def __init__(self, conn: "Connection"):
        self.connection = conn
        self.row_factory = conn.row_factory
        self.arraysize = 1
        self._rows: list[tuple] = []
        self._pos = 0
        self.description: Optional[tuple] = None
        self.rowcount = -1
        self.lastrowid: Optional[int] = None
        self._keys: tuple = ()
        self._index: dict = {}

    # -- running
    def execute(self, sql: str, params: Sequence | None = None) -> "Cursor":
        self.connection._run(self, sql, params, many=False)
        return self

    def executemany(self, sql: str, seq: Iterable[Sequence]) -> "Cursor":
        self.connection._run(self, sql, list(seq), many=True)
        return self

    def executescript(self, script: str) -> "Cursor":
        self.connection.executescript(script)
        return self

    def _load_cached(self, keys: tuple, rows: list) -> None:
        self.rowcount, self.lastrowid, self._pos = -1, None, 0
        self.description = tuple((k, None, None, None, None, None, None) for k in keys)
        self._keys = keys
        self._index = {}
        for i, k in enumerate(keys):
            self._index.setdefault(k.lower(), i)
        self._rows = list(rows)

    def _load(self, pgcur: Optional[psycopg.Cursor], rowcount: int, lastrowid: Optional[int]) -> None:
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self._pos = 0
        if pgcur is not None and pgcur.description is not None and lastrowid is None:
            self.description = tuple((c.name, None, None, None, None, None, None) for c in pgcur.description)
            self._keys = tuple(c.name for c in pgcur.description)
            self._index = {}
            for i, k in enumerate(self._keys):
                self._index.setdefault(k.lower(), i)
            self._rows = pgcur.fetchall()
        else:
            self.description, self._rows, self._keys, self._index = None, [], (), {}

    # -- reading
    def _make(self, values: tuple):
        rf = self.row_factory
        if rf is None:
            return values
        if rf is sqlite3.Row or rf is Row:
            return Row(values, self._keys, self._index)
        return rf(self, values)

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._make(self._rows[self._pos - 1])

    def fetchmany(self, size: Optional[int] = None) -> list:
        n = self.arraysize if size is None else size
        chunk = self._rows[self._pos:self._pos + n]
        self._pos += len(chunk)
        return [self._make(r) for r in chunk]

    def fetchall(self) -> list:
        chunk = self._rows[self._pos:]
        self._pos = len(self._rows)
        return [self._make(r) for r in chunk]

    def __iter__(self) -> Iterator:
        while True:
            r = self.fetchone()
            if r is None:
                return
            yield r

    def close(self) -> None:
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# --------------------------------------------------------------------------- connection


class Connection:
    """sqlite3.Connection's interface over a pooled Postgres connection."""

    is_postgres = True       # code that must differ per engine checks this on the connection

    def __init__(self, dsn: str, isolation_level: Optional[str] = ""):
        self._dsn = dsn
        self._pool = _pool(dsn)
        self._held: Optional[psycopg.Connection] = None     # held only inside a transaction
        self.row_factory = None
        self.isolation_level = isolation_level
        self.total_changes = 0
        self._closed = False

    # -- the sqlite3 surface
    @property
    def in_transaction(self) -> bool:
        return self._held is not None

    def cursor(self, factory=None) -> Cursor:
        return Cursor(self)

    def execute(self, sql: str, params: Sequence | None = None) -> Cursor:
        return self.cursor().execute(sql, params)

    def executemany(self, sql: str, seq: Iterable[Sequence]) -> Cursor:
        return self.cursor().executemany(sql, seq)

    def executescript(self, script: str) -> Cursor:
        """Commits first, like sqlite3, then runs the script statement by statement."""
        self.commit()
        cur = self.cursor()
        for stmt in _split_script(script):
            cur.execute(stmt)
        self.commit()
        return cur

    def commit(self) -> None:
        self._end("COMMIT")

    def rollback(self) -> None:
        self._end("ROLLBACK")

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.rollback()
        finally:
            self._closed = True

    def create_function(self, name: str, narg: int, func, *, deterministic: bool = False) -> None:
        """Postgres functions are created by the ETL (bcc_sortkey...). Accept one that exists."""
        known = _functions.setdefault(self._dsn, set())
        if name.lower() in known:
            return
        with self._pool.connection() as pg:
            if pg.execute("SELECT 1 FROM pg_proc WHERE proname = %s", (name.lower(),)).fetchone() is None:
                raise UnportedSQL(f"create_function({name!r}): no such SQL function in Postgres; add it to pgmigrate")
        known.add(name.lower())

    def enable_load_extension(self, enabled: bool) -> None:
        raise UnportedSQL("enable_load_extension: sqlite-vec has no place in Postgres (pgvector is server-side)")

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def __del__(self):
        try:
            if self._held is not None:
                self._pool.putconn(self._held)   # the pool rolls an open transaction back
                self._held = None
        except Exception:
            pass

    # -- internals
    def _end(self, verb: str) -> None:
        pg, self._held = self._held, None
        if pg is None:
            return
        try:
            pg.execute(verb)
        except psycopg.Error as e:
            mapped = _map_error(e)
            _record_error(mapped, verb)
            raise mapped from e
        finally:
            self._pool.putconn(pg)

    def _run(self, cur: Cursor, sql: str, params, *, many: bool) -> None:
        try:
            self._run_statement(cur, sql, params, many=many)
        except sqlite3.Error as e:      # UnportedSQL and every mapped server error
            _record_error(e, sql)
            raise

    def _run_statement(self, cur: Cursor, sql: str, params, *, many: bool) -> None:
        if self._closed:
            raise ProgrammingError("Cannot operate on a closed database.")
        if _ANY_DDL.match(str(sql)):
            _schema_changed()
        if isinstance(sql, Native):    # already Postgres: sent as written
            begin = self.isolation_level is not None and _DML.match(sql) is not None
            self._send(cur, str(sql), params if params else None, many=many, begin=begin, returning=None)
            return
        pragma = _pragma(sql)
        if pragma is not None:
            pg_sql, params = pragma
            info = pg_sql is not None and pg_sql.startswith("SELECT (row_number()")
            key = (self._dsn, pg_sql, params)
            hit = _table_info.get(key) if info else None
            if hit is not None and time.monotonic() - hit[0] < _TABLE_INFO_TTL:
                cur._load_cached(hit[1], hit[2])
                return
            self._send(cur, pg_sql, params or None, many=False, begin=False, returning=None)
            if info and cur._rows:     # an absent table is not cached
                _table_info[key] = (time.monotonic(), cur._keys, list(cur._rows))
            return
        verb = _TX_VERB.match(sql)
        if verb:                       # explicit transaction control in app code
            if verb.group(1).upper() == "BEGIN":
                if self._held is None:
                    self._send(cur, "SELECT 1 WHERE false", None, many=False, begin=True, returning=None,
                               force_begin=True)
            elif verb.group(1).upper() in ("COMMIT", "END"):
                self.commit()
            else:
                self.rollback()
            cur._load(None, -1, None)
            return
        if isinstance(params, dict) or (many and params and isinstance(params[0], dict)):
            raise UnportedSQL(f"named parameters (:name) are not translated: {sql.strip()[:120]}")
        has_params = bool(params)
        pg_sql = translate(sql, has_params)
        begin = self.isolation_level is not None and _DML.match(sql) is not None
        returning = None
        if not many:
            m = _INSERT_TABLE.match(sql)
            if m and not re.search(r"\bRETURNING\b", pg_sql, re.I):
                returning = (m.group(1) or m.group(2)).lower()
        self._send(cur, pg_sql, params if has_params else None, many=many, begin=begin, returning=returning)

    def _send(self, cur: Cursor, pg_sql: str, params, *, many: bool, begin: bool, returning: Optional[str],
              force_begin: bool = False) -> None:
        if (begin or force_begin) and self._held is None:
            self._held = self._pool.getconn()
            try:
                self._held.execute("BEGIN")
            except BaseException:
                self._pool.putconn(self._held)
                self._held = None
                raise
        pg = self._held
        borrowed = pg is None
        if borrowed:
            pg = self._pool.getconn()
        try:
            if returning is not None:
                key = _identity_columns(self._dsn, pg).get(returning)
                if key:
                    pg_sql = pg_sql.rstrip().rstrip(";") + f' RETURNING "{key}"'
                else:
                    returning = None
            in_tx = not borrowed
            if in_tx:
                pg.execute("SAVEPOINT bcc_stmt")
            try:
                pgcur = pg.cursor()
                if many:
                    pgcur.executemany(pg_sql, params)
                else:
                    pgcur.execute(pg_sql, params)
            except psycopg.Error as e:
                if in_tx:
                    pg.execute("ROLLBACK TO SAVEPOINT bcc_stmt")
                    pg.execute("RELEASE SAVEPOINT bcc_stmt")
                raise _map_error(e) from e
            if in_tx:
                pg.execute("RELEASE SAVEPOINT bcc_stmt")
            lastrowid = None
            if returning is not None:
                row = pgcur.fetchone()
                lastrowid = row[0] if row else None
            rc = pgcur.rowcount
            cur._load(pgcur, rc, lastrowid)
            if rc and rc > 0:
                self.total_changes += rc
        finally:
            if borrowed:
                self._pool.putconn(pg)


def _split_script(script: str) -> list[str]:
    """Statements of a script, split on semicolons outside literals and comments.
    Trigger bodies (BEGIN ... END) are not supported: they are SQLite-only anyway."""
    out, cur, i, n = [], [], 0, len(script)
    while i < n:
        m = _LITERAL.match(script, i)
        if m:
            if not m.group(0).startswith(("--", "/*")):
                cur.append(m.group(0))
            i = m.end()
            continue
        ch = script[i]
        if ch == ";":
            stmt = "".join(cur).strip()
            if stmt:
                out.append(stmt)
            cur = []
        else:
            cur.append(ch)
        i += 1
    stmt = "".join(cur).strip()
    if stmt:
        out.append(stmt)
    for s in out:
        if re.match(r"^\s*CREATE\s+(?:TEMP\s+)?TRIGGER\b", s, re.I):
            raise UnportedSQL("CREATE TRIGGER in a script: triggers are created by pgmigrate")
    return out


def connect(dsn: str, *, isolation_level: Optional[str] = "") -> Connection:
    return Connection(dsn, isolation_level=isolation_level)
