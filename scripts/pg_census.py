"""Census of the Postgres port: which SQL in the code pg_compat cannot translate.

Walks every tracked .py file (tests, experiments and pgmigrate excluded), pulls each
string literal that looks like SQL (f-strings with their {expressions} stood in by a
placeholder name), runs it through pg_compat.translate, and reports what is refused,
grouped by reason, with file:line. This is the hand-port worklist of the hybrid port
(docs/bcc-to-bailey-migration-plan.md §6 step 4). Static: SQL assembled across several
statements is seen in pieces, so the runtime refusals in DB_BACKEND=postgres remain
the final word.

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


def sql_strings(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return
    seen_inner = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for v in node.values:
                seen_inner.add(id(v))
    for node in ast.walk(tree):
        if id(node) in seen_inner:
            continue
        s = _text(node)
        if s and SQL_HEAD.match(s):
            yield node.lineno, s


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
    total = refused = 0
    per_file: dict[str, int] = defaultdict(int)
    for f in files:
        for line, sql in sql_strings(ROOT / f):
            total += 1
            try:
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

    print(f"SQL strings: {total}   refused: {refused}   files with refusals: {len(per_file)}\n")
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
