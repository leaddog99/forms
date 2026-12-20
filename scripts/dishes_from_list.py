"""Turn a list article ("the 100 best recipes") into dishes: check, decide, apply.

First used 2026-12-20 for Food Network's "Best Recipes" gallery (104 slides;
log in docs/foodnetwork-best-recipes-log.md). Curator: "keep this code handy ..
we will have other articles that list".

THE PROCESS (curator's rules, memory project_dish_create_defaults):
  1. Titles: drop "The Best" / "Best"; rename to the dish's usual name.
  2. CHECK each title against the catalogue: exact name/alias, near names, and
     the recipes' own vectors (dish_match.coverage_evidence). A duplicate under
     another name becomes an ALIAS on the existing dish.
  3. NEW dish: lines "<name>" n=40 and "<name> Recipe" n=40, 15 saved, TTL from
     System -> Limits (180); a foreign dish also gets a native-language line
     (25 results, 5 keeps). Optional parent / parent_of.
  4. EXISTING dish (mapped or aliased): brought to the standard - 15 saved,
     search raised to 40 if lower, "<name>" / "<name> Recipe" added when it has
     fewer than two lines; anything MORE is left alone. A foreign dish without a
     native line gets one (plan field "native").
  5. A refresh is queued for every dish (once), then one dish check (rematch).
     Run the queue with workers (four at a time: see `workers` below).

USAGE
  python scripts/dishes_from_list.py check "Pot Roast" "Eggs Benedict" ...
      -> one line per title: exact / near / vectors. Read it, then write the plan.
  python scripts/dishes_from_list.py apply plan.json [--source "Food Network slide {n}"]
      -> applies the plan, prints one tab-separated line per item (paste into the
         article's log), queues the jobs.
  python scripts/dishes_from_list.py workers [N]
      -> runs N job workers (default 4) until the queue stays empty. A job another
         worker claimed is skipped by the jobs library, never run twice.

PLAN FILE (JSON list; one object per article item):
  {"n": 22, "title": "Eggs Benedict", "action": "create", "dish": "Eggs Benedict"}
  {"n": 28, "title": "Shrimp Pad Thai", "action": "alias", "dish": "Pad Thai",
   "aliases": ["Shrimp Pad Thai"]}
  {"n": 21, "title": "Pot Roast", "action": "map", "dish": "Pot Roast"}
  optional on any: "native": {"q": "pierogi ruskie przepis", "hl": "pl", "gl": "pl"}
  optional on create: "aliases": [...], "parent": "Hamburger", "parent_of": "Braised Brisket"
  optional on any: "refresh": false   (skip queuing its refresh)
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from input.pipeline.db import connect  # noqa: E402

SAVED, SEARCHED, NATIVE_N, NATIVE_KEEP = 15, 40, 25, 5


def _fold(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower().replace("-", " ")).strip()


def _rows_of(c, name: str) -> list:
    q = c.execute("SELECT queries FROM dishes WHERE name = ?", (name,)).fetchone()[0]
    return json.loads(q) if isinstance(q, str) else (q or [])


# ----------------------------------------------------------------------- check
def check(titles: list[str]) -> None:
    from input.pipeline import dish_match
    c = connect()
    rows = c.execute("SELECT name, display_name, aliases, parent, top_n_serpapi, "
                     "top_n_final, queries::text FROM dishes").fetchall()
    for cand in titles:
        cand = re.sub(r"^(the\s+)?best\s+", "", cand.strip(), flags=re.I)
        w = _fold(cand)
        ws = w.rstrip("s")
        exact, near = [], []
        for n, dn, al, par, s, fi, q in rows:
            als = json.loads(al) if isinstance(al, str) and al else (al or [])
            names = [n, dn or ""] + [a if isinstance(a, str) else a.get("name", "") for a in als]
            folded = [_fold(x) for x in names if x]
            if any(f in (w, ws) or f.rstrip("s") == ws for f in folded):
                exact.append(f"{n} ({s}/{fi}, {len(json.loads(q))} lines"
                             f"{', parent ' + par if par else ''})")
            elif any(ws in f or (len(f) > 5 and f in w) for f in folded):
                near.append(n)
        try:
            ev = dish_match.coverage_evidence(c, cand)
        except Exception:  # noqa: BLE001
            ev = None
        vec = f"{ev.get('tier')}:{ev.get('dish')} {ev.get('share')}/{ev.get('n')}" if ev else "-"
        print(f"{cand} | exact={exact} | near={near[:5]} | vec={vec}", flush=True)


# ----------------------------------------------------------------------- apply
def apply(plan_path: str, source: str) -> None:
    from input.pipeline import dishes as D, dish_parents as P, jobs as jobs_lib
    c = connect()
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))

    def add_aliases(name, new):
        cur = list(D.get_dish(c, name).get("aliases") or [])
        D.update_dish(c, name, {"aliases": cur + [a for a in new if a not in cur]})
        c.commit()

    def add_native(name, nat) -> str:
        rows = _rows_of(c, name)
        if any(r.get("hl") and r["hl"] != "en" for r in rows):
            return "native line already there"
        D.update_dish(c, name, {"queries": rows + [{"q": nat["q"], "n": NATIVE_N,
                                                     "keep": NATIVE_KEEP, "hl": nat["hl"],
                                                     "gl": nat.get("gl")}]})
        c.commit()
        return f"native line {nat['hl']}"

    def standardize(name) -> str:
        d = D.get_dish(c, name)
        rows = _rows_of(c, name)
        patch, notes = {"top_n_final": SAVED}, []
        if d["top_n_final"] != SAVED:
            notes.append(f"saved {d['top_n_final']}->{SAVED}")
        if (d["top_n_serpapi"] or 0) < SEARCHED:
            patch["top_n_serpapi"] = SEARCHED
            notes.append(f"searched {d['top_n_serpapi']}->{SEARCHED}")
        if len(rows) < 2:
            have = {r["q"].strip().lower() for r in rows}
            add = [q for q in (name, f"{name} Recipe") if q.lower() not in have]
            patch["queries"] = rows + [{"q": q} for q in add]
            notes.append("added " + ", ".join(f'"{q}"' for q in add))
        D.update_dish(c, name, patch)
        c.commit()
        return "; ".join(notes) or "already standard"

    busy = set()
    for (p,) in c.execute("SELECT params FROM jobs WHERE type='dish_refresh' "
                          "AND status IN ('queued','running')").fetchall():
        busy.add((json.loads(p) if isinstance(p, str) else p).get("dish_name"))

    to_refresh = []
    for item in plan:
        n, title, action, dish = item.get("n", ""), item["title"], item["action"], item["dish"]
        nat = item.get("native")
        try:
            if action == "create" and not D.get_dish(c, dish):
                rows = [{"q": dish, "n": SEARCHED}, {"q": f"{dish} Recipe", "n": SEARCHED}]
                if nat:
                    rows.append({"q": nat["q"], "n": NATIVE_N, "keep": NATIVE_KEEP,
                                 "hl": nat["hl"], "gl": nat.get("gl")})
                D.create_dish(c, name=dish, queries=rows, top_n_serpapi=SEARCHED,
                              top_n_final=SAVED, notes=source.format(n=n, title=title))
                c.commit()
                bits = []
                if item.get("aliases"):
                    add_aliases(dish, item["aliases"])
                    bits.append("aliases " + ", ".join(item["aliases"]))
                if item.get("parent"):
                    P.decide(c, dish, item["parent"], True, note=source.format(n=n, title=title))
                    bits.append(f"under {item['parent']}")
                if item.get("parent_of"):
                    P.decide(c, item["parent_of"], dish, True, note=source.format(n=n, title=title))
                    bits.append(f"parent of {item['parent_of']}")
                if nat:
                    bits.append(f"native line {nat['hl']}")
                bits.append(f"chapter {D.get_dish(c, dish).get('chapter')}")
                out = "CREATED (" + "; ".join(bits) + ")"
            else:
                if not D.get_dish(c, dish):
                    raise ValueError(f"no dish {dish!r} to {action}")
                pre = ""
                if action == "alias":
                    add_aliases(dish, item.get("aliases") or [title])
                    pre = "alias " + ", ".join(item.get("aliases") or [title]) + "; "
                out = pre + standardize(dish)
                if nat:
                    out += "; " + add_native(dish, nat)
            if item.get("refresh", True):
                to_refresh.append(dish)
            print(f"{n}\t{title}\t{dish}\t{out}", flush=True)
        except Exception as e:  # noqa: BLE001 - report and go on
            print(f"{n}\t{title}\t{dish}\tFAILED: {type(e).__name__}: {e}", flush=True)

    ids, seen = [], set()
    for dish in to_refresh:
        if dish in busy or dish in seen:
            continue
        seen.add(dish)
        ids.append(jobs_lib.enqueue_job(c, type="dish_refresh", params={"dish_name": dish},
                                        entity_ref=f"dish:{dish}"))
    ids.append(jobs_lib.enqueue_job(c, type="dish_rematch", params={"notify": False},
                                    entity_ref="dish-rematch:all"))
    c.commit()
    print(f"QUEUED {len(ids)} jobs: {ids[0]}..{ids[-1]} (last is the dish check)")


# --------------------------------------------------------------------- workers
def _worker(name: str) -> None:
    def queued() -> int:
        c = connect()
        try:
            return c.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0]
        finally:
            c.close()
    idle = 0
    while idle < 3:
        if queued():
            idle = 0
            subprocess.call([sys.executable, "-m", "jobs", "next"], cwd=str(REPO))
        else:
            idle += 1
            time.sleep(60)
    print(f"[{name}] queue empty; stopping", flush=True)


def workers(n: int) -> None:
    procs = [subprocess.Popen([sys.executable, __file__, "_worker", f"w{i + 1}"], cwd=str(REPO))
             for i in range(n)]
    for p in procs:
        p.wait()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("check")
    a.add_argument("titles", nargs="+")
    b = sub.add_parser("apply")
    b.add_argument("plan")
    b.add_argument("--source", default="list article item {n}: {title}")
    w = sub.add_parser("workers")
    w.add_argument("n", nargs="?", type=int, default=4)
    x = sub.add_parser("_worker")
    x.add_argument("name")
    args = ap.parse_args(argv)
    if args.cmd == "check":
        check(args.titles)
    elif args.cmd == "apply":
        apply(args.plan, args.source)
    elif args.cmd == "workers":
        workers(args.n)
    else:
        _worker(args.name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
