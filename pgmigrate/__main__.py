"""CLI — see the package docstring."""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import load, verify
from .sqlite_schema import introspect
from .translate import build_plan, plan_text


def _dsn(args) -> str:
    dsn = args.dsn or os.environ.get("BCC_PG_DSN")
    if not dsn:
        sys.exit("no DSN: pass --dsn or set BCC_PG_DSN (e.g. postgresql://bcc@127.0.0.1:5432/bcc)")
    return dsn


def cmd_plan(args) -> int:
    src = load.open_sqlite(args.sqlite)
    schema = introspect(src)
    plan = build_plan(schema, vector_ok=not args.no_vector)
    print(plan_text(plan))
    if args.ddl:
        with open(args.ddl, "w", encoding="utf-8") as f:
            f.write("-- functions\n" + load.functions_sql() + "\n")
            for s in plan.create_tables:
                f.write(s + ";\n\n")
            for s in plan.create_indexes:
                f.write(s + ";\n")
            f.write("\n" + load.FTS_SETUP_SQL + "\n")
            for s in plan.post_load:
                f.write(s + ";\n")
        print(f"DDL written to {args.ddl}")
    return 0


def cmd_run(args) -> int:
    dsn = _dsn(args)
    t0 = time.perf_counter()
    only = set(args.tables.split(",")) if args.tables else None
    also = tuple(x for x in (args.also or "").split(",") if x)
    plan, counts = load.run(args.sqlite, dsn, drop=args.drop, only=only, also=also)
    print(f"loaded {sum(counts.values())} rows into {len(counts)} tables in {time.perf_counter() - t0:.0f}s")
    for w in plan.warnings:
        print("WARNING " + w)
    if args.skip_verify:
        return 0
    rep = verify.run(args.sqlite, dsn)
    ok = rep.ok
    for extra in also:
        if os.path.exists(extra):
            ok &= verify.run_extra(extra, dsn)
    return 0 if ok else 2


def cmd_add(args) -> int:
    """Bring one extra file's tables into an existing database (no reload)."""
    import psycopg
    dsn = _dsn(args)
    with psycopg.connect(dsn, autocommit=True) as pg:
        vector_ok = pg.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone() is not None
        counts = load.load_extra(args.sqlite, pg, vector_ok=vector_ok)
    print(f"loaded {sum(counts.values())} rows into {len(counts)} tables")
    return 0 if verify.run_extra(args.sqlite, dsn) else 2


def cmd_columns(args) -> int:
    """Bring an existing database's Postgres-only generated columns up to date (no
    reload): refresh the helper and FTS functions (bcc_card ...), add each PG_EXTRA_GENERATED
    column the table lacks, index the PG_EXTRA_INDEXED ones, ANALYZE. Idempotent."""
    import time
    import psycopg
    from .translate import DOMAIN_FTS_SQL, FTS_SETUP_SQL, PG_EXTRA_GENERATED, PG_EXTRA_INDEXED, functions_sql, q
    with psycopg.connect(_dsn(args), autocommit=True) as pg:
        pg.execute(functions_sql(load.extension_schema(pg, "unaccent")))
        pg.execute(FTS_SETUP_SQL)   # idempotent: CREATE OR REPLACE + a guarded DO block
        if pg.execute("SELECT to_regclass('public.domains')").fetchone()[0] is not None:
            pg.execute(DOMAIN_FTS_SQL)   # idempotent: CREATE OR REPLACE + DROP/CREATE TRIGGER
        for t, cols in PG_EXTRA_GENERATED.items():
            have = {r[0] for r in pg.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (t,))}
            if not have:
                continue
            new = [(c, typ, expr) for c, typ, expr in cols if c not in have]
            t0 = time.perf_counter()
            if new:
                pg.execute(f"ALTER TABLE {q(t)} " + ", ".join(
                    f"ADD COLUMN {q(c)} {typ} GENERATED ALWAYS AS ({expr}) STORED" for c, typ, expr in new))
            for c, _, _ in cols:
                if c in PG_EXTRA_INDEXED:
                    pg.execute(f"CREATE INDEX IF NOT EXISTS idx_{t}_{c} ON {q(t)} ({q(c)})")
            pg.execute(f"ANALYZE {q(t)}")
            print(f"{t}: added {[c for c, _, _ in new] or 'nothing'} in {time.perf_counter() - t0:.1f}s")
    return 0


def cmd_verify(args) -> int:
    rep = verify.run(args.sqlite, _dsn(args))
    return 0 if rep.ok else 2


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m pgmigrate", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("plan", help="print what would be built; --ddl writes the SQL")
    sp.add_argument("--sqlite", default="recipes.db")
    sp.add_argument("--ddl", help="write the full DDL to this file")
    sp.add_argument("--no-vector", action="store_true", help="plan for a target without pgvector")
    sp.set_defaults(fn=cmd_plan)

    sr = sub.add_parser("run", help="create schema, copy data, index, verify")
    sr.add_argument("--sqlite", default="recipes.db")
    sr.add_argument("--dsn")
    sr.add_argument("--drop", action="store_true", help="DROP SCHEMA public CASCADE on the target first")
    sr.add_argument("--tables", help="comma list: copy only these (schema is still built in full)")
    sr.add_argument("--skip-verify", action="store_true")
    sr.add_argument("--also", default=",".join(load.EXTRA_SOURCES),
                    help="comma list of extra SQLite files loaded into the same database "
                         "(default: %(default)s; missing files are skipped; '' for none)")
    sr.set_defaults(fn=cmd_run)

    sa = sub.add_parser("add", help="load one extra SQLite file's tables into an existing database")
    sa.add_argument("--sqlite", required=True)
    sa.add_argument("--dsn")
    sa.set_defaults(fn=cmd_add)

    sc = sub.add_parser("columns", help="add missing Postgres-only generated columns to an existing database")
    sc.add_argument("--dsn")
    sc.set_defaults(fn=cmd_columns)

    sv = sub.add_parser("verify", help="compare SQLite and Postgres")
    sv.add_argument("--sqlite", default="recipes.db")
    sv.add_argument("--dsn")
    sv.set_defaults(fn=cmd_verify)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
