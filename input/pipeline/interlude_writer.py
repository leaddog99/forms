"""interlude_writer.py - draft an INTERLUDE (input/pipeline/interludes.py) from its subject.

Curator 2026-12-03: "we can have ai gen interludes based on a schema and they could be
reused or even swapped in and out."

ONE grounded call through llm.py, a forced tool call shaped like the interlude itself:
title, subtitle, intro, sidebar title + sidebar, and 4-8 dishes each with a one-line
reason. Grounded in what we already hold, never the open web:

    cuisine   the cuisine's details (our own words, drafted from Wikipedia: cuisine_details.py),
              its places, and the dishes linked to it and the cuisines beneath it
    place     the place and its path, the cuisines tied to it (their details), its dishes
    occasion  the occasion's name and, when given, its cuisine's details and dishes
    theme     same as occasion

Dishes are chosen ONLY from the candidate list (exact names; anything else is dropped),
so an interlude never points at a dish we do not have. `draft()` saves nothing: the
editor fills its form, the curator saves. Spend is journaled under "interlude_draft".
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Optional

from input.pipeline import interludes as I

OPERATION = "interlude_draft"
DEFAULT_MODEL = "claude-sonnet-5"
MAX_CANDIDATES = 150


def _model() -> str:
    try:
        from input.pipeline import system_config as cfg
        return str(cfg.get_setting("interlude_writer_model", DEFAULT_MODEL) or DEFAULT_MODEL)
    except Exception:
        return DEFAULT_MODEL


_TOOL = {
    "name": "submit_interlude",
    "description": "Submit the drafted interlude.",
    "input_schema": {
        "type": "object",
        "required": ["title", "subtitle", "intro", "sidebar_title", "sidebar", "dishes"],
        "properties": {
            "title": {"type": "string", "description": "Short and evocative, 2-6 words ('A Taste of Crete', "
                                                       "'The Mountain Kitchens of Epirus'). No colon."},
            "subtitle": {"type": "string", "description": "One line under the title, under 15 words."},
            "intro": {"type": "string", "description": "2-4 paragraphs, 180-320 words, separated by blank lines: "
                                                       "the place or tradition, what its cooks do differently, "
                                                       "and what the reader will find in the dishes that follow."},
            "sidebar_title": {"type": "string", "description": "2-5 words: the subject of the boxed aside."},
            "sidebar": {"type": "string", "description": "60-120 words on ONE concrete thing: a custom, an "
                                                         "ingredient, a technique or a festival."},
            "dishes": {"type": "array", "minItems": 0, "maxItems": 8,
                       "description": "4-8 dishes from the CANDIDATE DISHES list, best first. Use the exact "
                                      "name before the '|' . Prefer dishes that belong to the subject itself.",
                       "items": {"type": "object", "required": ["dish", "blurb"],
                                 "properties": {"dish": {"type": "string"},
                                                "blurb": {"type": "string",
                                                          "description": "One sentence, under 25 words: why "
                                                                         "this dish belongs here."}}}},
        },
    },
}


def _cuisine_block(conn, key: str) -> str:
    from input.pipeline import cuisines as C
    c = C.get(conn, key)
    if not c:
        return ""
    path = " > ".join(p["name"] for p in reversed(C.primary_path(conn, key)))
    parts = [f"CUISINE: {c['name']} ({path})"]
    for f, label in (("summary", "Summary"), ("overview", "Overview"), ("sets_apart", "What sets it apart"),
                     ("history", "History"), ("how_people_eat", "How people eat")):
        if c.get(f):
            parts.append(f"{label}: {c[f]}")
    for f, label in (("key_ingredients", "Key ingredients"), ("techniques", "Techniques"),
                     ("signature_dishes", "Signature dishes")):
        if c.get(f):
            parts.append(f"{label}: {', '.join(c[f])}")
    pl = [p["name"] for p in C.places_for(conn, key)]
    if pl:
        parts.append(f"Places: {', '.join(pl)}")
    subs = [k["name"] for k in C.children(conn, key)]
    if subs:
        parts.append(f"Cuisines within it: {', '.join(subs)}")
    return "\n".join(parts)


def _material(conn, d: dict) -> tuple[str, list[dict]]:
    """(the grounding text, the candidate dishes) for an interlude's subject."""
    blocks = []
    if d["subject_kind"] == "cuisine":
        blocks.append(_cuisine_block(conn, d["cuisine_key"]))
    elif d["subject_kind"] == "place":
        from input.pipeline import places as P
        p = P.get_place(conn, d["place_key"]) or {}
        path = P.path_name(conn, d["place_key"]) if p else d["place_key"]
        blocks.append(f"PLACE: {p.get('name') or d['place_key']} ({path})")
        for (ck,) in conn.execute("SELECT cuisine_key FROM cuisine_places WHERE place_key = ?", (d["place_key"],)):
            blocks.append(_cuisine_block(conn, ck))
    else:
        blocks.append(f"{d['subject_kind'].upper()}: {d['subject_text']}")
        if d.get("cuisine_key"):
            blocks.append(_cuisine_block(conn, d["cuisine_key"]))
    cands = I.candidates(conn, subject_kind=d["subject_kind"], cuisine_key=d.get("cuisine_key"),
                         place_key=d.get("place_key"))[:MAX_CANDIDATES]
    if cands:
        names = [c["dish"] for c in cands]
        marks = ",".join("?" * len(names))
        story = {r[0].lower(): (r[1] or "") for r in conn.execute(
            f"SELECT name, coalesce(story, description) FROM dishes WHERE name IN ({marks})", names)}
        for c in cands:
            s = re.sub(r"\s+", " ", story.get(c["dish"].lower(), "")).strip()
            c["about"] = (s[:220] + "...") if len(s) > 220 else s
    return "\n\n".join(b for b in blocks if b), cands


def build_prompt(d: dict, material: str, cands: list[dict]) -> str:
    subject = d.get("subject_name") or d.get("subject_text") or ""
    lines = "\n".join(f"- {c['dish']} | {c['display_name']} | {c.get('chapter') or ''} | {c.get('about') or ''}"
                      for c in cands) or "(none: return an empty dishes list)"
    occasion_rule = ""
    if d["subject_kind"] in ("occasion", "theme"):
        occasion_rule = ("\nFor an occasion or theme you may also use widely known facts about how it is kept; "
                         "no dates, names or numbers you are not certain of.")
    return f"""You are writing an INTERLUDE for a cookbook: a short feature that sits between two chapters
and takes the reader somewhere specific. Its subject: {subject} ({d['subject_kind']}).
Readers are home cooks, many Greek-American, who will cook from the book.

GROUND EVERY CLAIM in the MATERIAL below; do not invent facts, people, villages, dates or
numbers.{occasion_rule} Never mention where the material came from.

VOICE. Informed, specific and warm, like a well-travelled cook taking a friend through a place.
Lead with the most interesting true thing. Every sentence must carry a fact specific to this
subject; if it could describe somewhere else, cut it.

NOT ALLOWED: "rich tapestry", "melting pot", "vibrant", "beloved", "humble", "a testament to",
"elevate", "bursting with flavor", "nestled", "hidden gem", "something for everyone", "whether
you're ... or ...", rhetorical questions, exclamation marks, telling the reader how they will
feel, a closing that sums up or invites the reader to try it, lists of three adjectives.

DISHES: choose 4-8 from CANDIDATE DISHES only, using the exact name before the first '|'.
Each line is: name | shown name | chapter | about it.

=== MATERIAL ===
{material}
=== END ===

=== CANDIDATE DISHES ===
{lines}
=== END ==="""


def draft(conn: sqlite3.Connection, key: Optional[str] = None, *, subject: Optional[dict] = None) -> dict:
    """Draft an interlude -> {interlude: {...fields, dishes:[{dish, display_name, blurb}]}, model,
    candidates: n}. `key` drafts a stored interlude; `subject` ({subject_kind, cuisine_key,
    place_key, subject_text}) drafts one not yet saved. Saves nothing. Raises LookupError
    / ValueError on a bad subject, RuntimeError on an unusable reply."""
    import llm
    if key:
        d = I.get(conn, key)
        if d is None:
            raise LookupError(f"no interlude {key!r}")
    else:
        s = subject or {}
        ck, pk, st = I._check_subject(conn, s.get("subject_kind") or "", s.get("cuisine_key"),
                                      s.get("place_key"), s.get("subject_text"))
        d = {"key": None, "subject_kind": s.get("subject_kind"), "cuisine_key": ck, "place_key": pk,
             "subject_text": st}
        d["subject_name"] = I._subject_name(conn, d)
    material, cands = _material(conn, d)
    if d["subject_kind"] == "cuisine" and "Overview:" not in material and "Summary:" not in material:
        raise LookupError(f"{d.get('subject_name')} has no details yet: draft them in Cuisines first")
    model = _model()
    llm.enter(recipe_id=f"interlude:{d.get('key') or d.get('subject_name')}", user_id=0)
    msg = llm.create(operation=OPERATION, model=model, max_tokens=3000,
                     messages=[{"role": "user", "content": build_prompt(d, material, cands)}],
                     tools=[_TOOL], tool_choice={"type": "tool", "name": _TOOL["name"]})
    llm.flush()
    out = next((b.input for b in msg.content
                if getattr(b, "type", None) == "tool_use" and b.name == _TOOL["name"]), None)
    if not isinstance(out, dict) or not str(out.get("intro") or "").strip():
        raise RuntimeError("model reply unusable (no interlude); run again")
    by_name = {c["dish"].lower(): c for c in cands}
    picked, seen = [], set()
    raw = out.get("dishes") or []
    if isinstance(raw, str):         # the model now and then sends the array as JSON text
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [ln for ln in raw.splitlines() if ln.strip()]
    if isinstance(raw, dict):        # ... or wraps it again: {"dishes": [...]}
        raw = raw.get("dishes") or []
    for it in raw if isinstance(raw, list) else []:
        if isinstance(it, str):      # a bare name: keep the dish, no blurb
            it = {"dish": it, "blurb": ""}
        name = str((it or {}).get("dish") or "").split("|")[0].strip().lstrip("-• ").lower()
        c = by_name.get(name)
        if c and name not in seen:
            seen.add(name)
            picked.append({"dish": c["dish"], "display_name": c["display_name"], "chapter": c.get("chapter"),
                           "blurb": str(it.get("blurb") or "").strip()})
    strip = lambda v: re.sub(r"</?\w+[^>]*>", "", str(v or "")).strip()  # noqa: E731
    return {"interlude": {"title": strip(out.get("title")), "subtitle": strip(out.get("subtitle")),
                          "intro": strip(out.get("intro")), "sidebar_title": strip(out.get("sidebar_title")),
                          "sidebar": strip(out.get("sidebar")), "dishes": picked},
            "model": model, "candidates": len(cands)}


def main():
    import argparse
    import os
    ap = argparse.ArgumentParser(description="Draft an interlude (prints it; saves only with --save-as)")
    ap.add_argument("--cuisine")
    ap.add_argument("--place")
    ap.add_argument("--occasion")
    ap.add_argument("--within", help="cuisine key for an occasion")
    ap.add_argument("--save", action="store_true", help="store it as a new interlude (source 'enrich')")
    ap.add_argument("--db", default=os.environ.get("BCC_DB", "recipes.db"))
    a = ap.parse_args()
    from input.pipeline import db as dbm
    conn = dbm.connect(a.db)
    if a.cuisine:
        subj = {"subject_kind": "cuisine", "cuisine_key": a.cuisine}
    elif a.place:
        subj = {"subject_kind": "place", "place_key": a.place}
    else:
        subj = {"subject_kind": "occasion", "subject_text": a.occasion, "cuisine_key": a.within}
    out = draft(conn, subject=subj)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    if a.save:
        it = out["interlude"]
        saved = I.upsert(conn, key=None, title=it["title"], subtitle=it["subtitle"], intro=it["intro"],
                         sidebar_title=it["sidebar_title"], sidebar=it["sidebar"], source="enrich",
                         model=out["model"], dishes_list=it["dishes"], **subj)
        print("saved as", saved["key"])


if __name__ == "__main__":
    main()
