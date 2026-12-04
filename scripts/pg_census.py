"""Census of the Postgres port: which SQL in the code pg_compat cannot translate.

Walks every tracked .py file (tests, experiments and pgmigrate excluded), pulls each
string literal that looks like SQL (f-strings with their {expressions} stood in by a
placeholder name), runs it through pg_compat.translate, and reports what is refused,
grouped by reason, with file:line. This is the hand-port worklist of the hybrid port
(docs/bcc-to-bailey-migration-plan.md §6 step 4). Static: SQL assembled across several
statements is seen in pieces, so the runtime refusals in DB_BACKEND=postgres remain
the final word.

Sites written as db.sql(sqlite_text, pg_text), and functions that start with
`if db.is_pg(): return ...` (SQLite-only code such as init_db), count as ported.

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
EXCLUDE = re.compile(r"^(tests?/|experiments/|pgmigrate/|intake/tests/|test_|scripts/pg_census\.py)")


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


def _sqlite_only(fn: ast.AST) -> bool:
    """A function whose first statement (after a docstring) is
    `if <x>.is_pg(): return ...` runs only on SQLite (e.g. init_db)."""
    body = list(getattr(fn, "body", []))
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
        body = body[1:]
    if not body or not isinstance(body[0], ast.If):
        return False
    t = body[0].test
    return (isinstance(t, ast.Call) and isinstance(t.func, ast.Attribute) and t.func.attr == "is_pg"
            and bool(body[0].body) and isinstance(body[0].body[0], ast.Return))


def sql_strings(path: Path):
    """Yields (line, sql, kind): kind is 'open' (still runs through translate),
    'ported' (the SQLite half of a db.sql pair, or SQLite-only code) or 'native'."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return
    seen_inner = set()
    kind_of: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for v in node.values:
                seen_inner.add(id(v))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _sqlite_only(node):
                for sub in ast.walk(node):
                    kind_of.setdefault(id(sub), "ported")
                continue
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
        if isinstance(node, ast.If) and node.orelse and (
                (isinstance(node.test, ast.Name) and node.test.id == "pg")
                or (isinstance(node.test, ast.Call) and isinstance(node.test.func, ast.Attribute)
                    and node.test.func.attr == "is_pg")):
            for stmt in node.orelse:
                for sub in ast.walk(stmt):
                    kind_of.setdefault(id(sub), "ported")
        if _is_dual_call(node):
            for arg, k in zip(node.args, ("ported", "native")):
                for v in ast.walk(arg):
                    kind_of[id(v)] = k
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
