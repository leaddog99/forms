"""Census of the Postgres port: which SQL in the code pg_compat cannot translate.

Walks every tracked .py file (tests, experiments and pgmigrate excluded), pulls each
string literal that looks like SQL (f-strings with their {expressions} stood in by a
placeholder name), runs it through pg_compat.translate, and reports what is refused,
grouped by reason, with file:line. This is the hand-port worklist of the hybrid port
(docs/bcc-to-bailey-migration-plan.md §6 step 4). Static: SQL assembled across several
statements is seen in pieces, so the runtime refusals in DB_BACKEND=postgres remain
the final word.

Ported, so not checked: db.sql(sqlite_text, pg_text) pairs and Native(...) SQL;
the else side of `if pg:` / `if db.is_pg():`; whatever follows a top-level
`if <is_pg test>: ... return` guard in a function (init_db, vector_store); and
helpers named *_sqlite.

Usage:  python scripts/pg_census.py [--files] [--reason SUBSTRING] [--paths PREFIX ...]
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from input.pipeline.pg_compat import UnportedSQL, _pragma, translate  # noqa: E402

SQL_HEAD = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|PRAGMA|WITH|REPLACE)\b", re.I)
QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*")
NAMED_PARAM = re.compile(r"(?<![:\w]):[A-Za-z_]\w*")
# input/pipeline/pg_compat.py: the translator itself (its rule table and error texts
# match its own rules). enrich/: the Enrichment API, which keeps its own enrich.db.
EXCLUDE = re.compile(r"^(tests?/|experiments/|pgmigrate/|intake/tests/|test_|scripts/pg_census\.py"
                     r"|input/pipeline/pg_compat\.py|enrich/)")


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                out.append(str(v.value))
            else:
                out.append("x_")
        return "".join(out)
    return None


def _is_dual_call(node: ast.AST) -> bool:
    """db.sql(sqlite_text, pg_text) / db_lib.sql(...): a site already ported."""
    if not isinstance(node, ast.Call) or len(node.args) != 2:
        return False
    f = node.func
    return (isinstance(f, ast.Attribute) and f.attr == "sql") or (isinstance(f, ast.Name) and f.id == "sql")


def _is_pg_test(t: ast.AST) -> bool:
    """`pg`, `db.is_pg()`, `is_pg()`, `_is_pg(conn)`, `conn.is_postgres`,
    `getattr(conn, "is_postgres", ...)`: a test that means Postgres."""
    if isinstance(t, ast.Name):
        return t.id == "pg"
    if isinstance(t, ast.Attribute):
        return t.attr == "is_postgres"
    if (isinstance(t, ast.Call) and isinstance(t.func, ast.Name) and t.func.id == "getattr"
            and len(t.args) >= 2 and isinstance(t.args[1], ast.Constant) and t.args[1].value == "is_postgres"):
        return True
    if isinstance(t, ast.Call):
        f = t.func
        return ((isinstance(f, ast.Attribute) and f.attr in ("is_pg", "_is_pg"))
                or (isinstance(f, ast.Name) and f.id in ("is_pg", "_is_pg")))
    return False


def _sqlite_tail(fn: ast.AST) -> list:
    """The statements of a function that run only on SQLite: everything after a
    top-level `if <postgres test>: ... return` guard (init_db, the vector_store
    helpers), or the whole body of a helper named *_sqlite."""
    body = list(getattr(fn, "body", []))
    if getattr(fn, "name", "").endswith("_sqlite"):
        return body
    for i, st in enumerate(body):
        if (isinstance(st, ast.If) and _is_pg_test(st.test) and st.body
                and isinstance(st.body[-1], ast.Return) and not st.orelse):
            return body[i + 1:]
    return []


def _is_native_call(node: ast.AST) -> bool:
    """pg_compat.Native(...): SQL already written for Postgres."""
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id == "Native") or (isinstance(f, ast.Attribute) and f.attr == "Native")


def sql_strings(path: Path):
    """Yields (line, sql, kind): kind is 'open' (still runs through translate),
    'ported' (the SQLite half of a db.sql pair, or SQLite-only code) or 'native'."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return
    seen_inner = set()
    kind_of: dict[int, str] = {}
    for node in ast.walk(tree):         # docstrings are prose, even one starting "Create ..."
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                seen_inner.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for v in node.values:
                seen_inner.add(id(v))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for st in _sqlite_tail(node):
                for sub in ast.walk(st):
                    kind_of.setdefault(id(sub), "ported")
            # db.sql(a, b) where a / b are local names: the literals assigned to them
            pair_names: dict[str, str] = {}
            for sub in ast.walk(node):
                if _is_dual_call(sub):
                    for arg, k in zip(sub.args, ("ported", "native")):
                        if isinstance(arg, ast.Name):
                            pair_names[arg.id] = k
            for sub in ast.walk(node):
                if (pair_names and isinstance(sub, ast.Assign) and len(sub.targets) == 1
                        and isinstance(sub.targets[0], ast.Name) and sub.targets[0].id in pair_names):
                    for v in ast.walk(sub.value):
                        kind_of.setdefault(id(v), pair_names[sub.targets[0].id])
        # `if pg:` / `if db.is_pg():` ... `else:` - the else side is SQLite-only
        if isinstance(node, ast.If) and node.orelse and _is_pg_test(node.test):
            for stmt in node.orelse:
                for sub in ast.walk(stmt):
                    kind_of.setdefault(id(sub), "ported")
        if _is_dual_call(node):
            for arg, k in zip(node.args, ("ported", "native")):
                for v in ast.walk(arg):
                    kind_of[id(v)] = k
        if _is_native_call(node):
            for arg in node.args:
                for v in ast.walk(arg):
                    kind_of[id(v)] = "native"
    for node in ast.walk(tree):
        if id(node) in seen_inner:
            continue
        s = _text(node)
        if s and SQL_HEAD.match(s):
            yield node.lineno, s, kind_of.get(id(node), "open")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", action="store_true", help="list file:line under each reason")
    ap.add_argument("--reason", help="only reasons containing this text")
    ap.add_argument("--paths", nargs="*", help="only files under these prefixes")
    a = ap.parse_args()

    files = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    files = [f for f in files if not EXCLUDE.match(f)]
    if a.paths:
        files = [f for f in files if any(f.startswith(p) for p in a.paths)]

    by_reason: dict[str, list[str]] = defaultdict(list)
    total = refused = ported = native = 0
    per_file: dict[str, int] = defaultdict(int)
    for f in files:
        for line, sql, kind in sql_strings(ROOT / f):
            total += 1
            if kind != "open":
                ported += kind == "ported"
                native += kind == "native"
                continue
            try:
                if NAMED_PARAM.search(QUOTED.sub("''", sql)):
                    raise UnportedSQL("named parameters (:name): pg_compat refuses them; "
                                      "write the Postgres side with %(name)s  [named]")
                if _pragma(sql) is None:
                    translate(sql, "?" in sql)
            except UnportedSQL as e:
                reason = str(e).split("  [", 1)[0]
                if a.reason and a.reason.lower() not in reason.lower():
                    continue
                refused += 1
                per_file[f] += 1
                by_reason[reason].append(f"{f}:{line}")
            except Exception as e:      # the translator itself choked: report, do not hide
                refused += 1
                per_file[f] += 1
                by_reason[f"translator error: {type(e).__name__}"].append(f"{f}:{line}")

    print(f"SQL strings: {total}   refused: {refused}   files with refusals: {len(per_file)}")
    print(f"ported: {ported} SQLite-side strings paired with {native} native Postgres ones; "
          f"everything else runs through pg_compat.translate (the Phase B worklist)\n")
    for reason, sites in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        print(f"{len(sites):5}  {reason}")
        if a.files:
            for s in sites:
                print(f"         {s}")
    print("\nby file:")
    for f, n in sorted(per_file.items(), key=lambda kv: -kv[1]):
        print(f"{n:5}  {f}")


if __name__ == "__main__":
    main()
