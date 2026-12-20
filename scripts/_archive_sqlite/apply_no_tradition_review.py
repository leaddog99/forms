"""Apply the 2026-12-04 dish cuisine review: the ~199 dishes whose cuisine was missing,
broad ("American", "Mediterranean", "European") or split across their recipes, each
judged by a model as a cooking tradition or NO SINGLE TRADITION and reviewed by Claude,
under the curator's delegation ("feel free to call a llm model to help you make the
call on the 199"). docs/place-model-plan.md, "A dish's cuisine has three states".

Each verdict becomes the dish's confirmed cuisine_links: `main` (+ `also`), or the
reserved cuisines.NO_TRADITION entry. basis 'model', confirmed 1, the model's reason as
evidence, NOTE below on every row so the set can be found or reverted. The dish's
other links (old 'field' proposals) are removed and kept in the new link's evidence.
The full before-state is written next to the verdicts (--report).

    python scripts/apply_no_tradition_review.py VERDICTS.json --report OUT.json [--db PATH] [--dry-run]
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from input.pipeline import cuisines  # noqa: E402

NOTE = "decided under curator delegation 2026-12-04 (model verdict, reviewed by Claude)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("verdicts")
    ap.add_argument("--report", required=True)
    ap.add_argument("--db", default=os.path.join(ROOT, "recipes.db"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    v = json.load(open(a.verdicts, encoding="utf-8"))
    model, verdicts = v["model"], v["verdicts"]
    conn = sqlite3.connect(a.db, timeout=60)
    cuisines.ensure_tables(conn)
    before, n_none, n_cui, n_also = {}, 0, 0, 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        cuisines.ensure_no_tradition(conn, commit=False)
        for x in verdicts:
            dish = x["dish"]
            prior = [dict(zip(("cuisine_key", "role", "basis", "evidence", "confirmed", "note"), r)) for r in conn.execute(
                "SELECT cuisine_key, role, basis, evidence, confirmed, note FROM cuisine_links "
                "WHERE entity_type = 'dish' AND entity_key = ?", (dish,))]
            before[dish] = prior
            if x["verdict"] == "none":
                want = [(cuisines.NO_TRADITION, "main")]
                n_none += 1
            else:
                assert x.get("main_key"), dish
                want = [(x["main_key"], "main")] + [(k, "also") for k in x.get("also_keys") or [] if k and k != x["main_key"]]
                n_cui += 1
                n_also += len(want) - 1
            evidence = json.dumps({"verdict": x["verdict"], "reason": x["reason"], "confidence": x["confidence"],
                                   "model": model, "why_listed": x["evidence_in"]["why_listed"],
                                   "replaced": [{k: p[k] for k in ("cuisine_key", "role", "basis", "confirmed")}
                                                for p in prior]}, ensure_ascii=False)
            keep = {k for k, _ in want}
            for p in prior:
                if p["cuisine_key"] not in keep:
                    # not cuisines.unlink: it commits, and this runs in one transaction
                    conn.execute("DELETE FROM cuisine_links WHERE entity_type = 'dish' AND entity_key = ? "
                                 "AND cuisine_key = ?", (dish, p["cuisine_key"]))
            for key, role in want:
                cuisines.link(conn, "dish", dish, key, role=role, basis="model", evidence=evidence,
                              confirmed=True, note=NOTE, commit=False)
        if a.dry_run:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    json.dump({"note": NOTE, "model": model, "before": before}, open(a.report, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"{'DRY RUN: ' if a.dry_run else ''}{n_cui} dishes -> a cuisine ({n_also} also-links), "
          f"{n_none} -> {cuisines.NO_TRADITION_NAME}; before-state in {a.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
