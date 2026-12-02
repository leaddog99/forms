"""Our review of each recipe under a dish: what it is, what sets it apart, who it
suits, and a hint. Written in OUR words; never a reprint.

Why (curator, 2026-11-28): "we are a search engine... and also a review site". The
end product is a cookbook of the best published versions of each dish that does not
reprint them: "we could summarize the recipe in our own language and not tease the
ingredients/methods". The reader gets our description and judgement and clicks
through to the cook's own page for the recipe itself.

Two kinds of advice, kept apart (curator, 2026-11-29): the per-recipe `hint` is
THE COOK'S OWN TIP, passed on only when the recipe gives one and never with a
reason added by us; OUR cooking advice is the dish's `cook_notes`, shown once per
dish, so nothing we wrote is pinned to a named cook's recipe.

How one dish is reviewed:

  1. WRITE. One model call sees the dish's REFERENCE (what it traditionally is, its
     story, OUR cooking notes: `dish_reference`) and all of its recipes together.
     Each entry says what the version is, how it sits against tradition and what
     was changed, our guess at why (worded as a guess), how it measures against
     our notes for the dish, and what it does that the others do not. Rules in the prompt: own
     words; no quantities, temperatures or times; no order of work; nothing the
     recipe text does not support.
  2. GUARDS (code). An entry containing a number or a counted amount ("two eggs",
     "a cup of"), one over its word limit, or one claiming to be "the only" version
     fails without asking a model. Such a fault sits in ONE field, so that field
     alone is sent to be mended (`repair_entries`: no recipes, a few hundred
     tokens) before the check, instead of costing a full rewrite.
  3. CHECK. A SEPARATE model call reads each entry against its recipe and looks for
     five faults: a statement the recipe does not support; a summary that follows
     the method in order; a "sets it apart" claim that is untrue, widely shared or
     repeated by another entry; a "best for" that contradicts the recipe; a hint
     whose advice or reasoning the recipe does not itself give. A second opinion, like the video method check.
  4. REWRITE the entries that failed, with the checker's notes and the earlier
     entry; a fault named for one field takes only that field from the rewrite
     (`_merge_rewrite`). Checked again, up to `_REWRITES` rounds. An entry that
     still fails is stored as `needs_review` and is not shown.

Cost (2026-12-02): the dish, reference and every recipe (~23k tokens) open every
write and check prompt, marked for the prompt cache; calls get a 5-minute limit
and one retry. Moussaka, 9 entries: $1.11 for 2 passes before, $0.78 for 9 after.

Stored in `recipe_reviews`, keyed by dish + the recipe's normalised address, NOT on
the recipe row: a dish refresh deletes and re-creates its recipe rows, and a review
must survive that. The row keeps the method id, the model and a hash of the recipe
text it was written from, so a changed recipe can be found and re-reviewed.

    python -m intake.book_reviews --chapter "Appetizers & Starters" --ethnicity Greek
    python -m intake.book_reviews --dish "Fava" --force
    python -m intake.book_reviews --chapter "Appetizers & Starters" --ethnicity Greek --export docs/book/greek-appetizers.md
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Optional

METHOD_ID = "book_review_v6"
WRITE_MODEL = "claude-sonnet-4-6"
CHECK_MODEL = "claude-sonnet-4-6"
FIELDS = ("summary", "tradition", "why_changed", "our_notes", "wobbles", "analytics", "sets_apart", "best_for", "hint")
NUMBERS_OK = ("analytics",)        # the one field that quotes figures; the amount guard skips it
OPTIONAL = ("why_changed", "our_notes", "wobbles", "analytics", "hint")   # may be empty: nothing changed / no notes / sound / no tip
STORED = FIELDS + ("key_tools",)   # key_tools = JSON list of {name, product_class, family, from_recipe, why}
_MAX_TOOLS = 3                     # "what you may need": equipment AND gourmet, the things a cook likely lacks
NEED_FAMILIES = ("equipment", "gourmet", "alcohol")   # catalog families a single recipe can call for
_REWRITES = 2                      # rounds of rewrite-and-recheck for entries that fail
_MAX_RECIPES = 20                 # per call; a dish keeps at most 20
_MAX_STEP_CHARS = 500
_MAX_STEPS = 30
_MAX_INGREDIENTS = 45
_CHUNK = 5                        # entries asked for per call; every recipe is still SHOWN to every call.
#                                   One call for all 15 ran past the request timeout once entries grew.


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS recipe_reviews (
            dish_name      TEXT NOT NULL,
            url_normalized TEXT NOT NULL,
            recipe_title   TEXT,
            summary        TEXT,
            sets_apart     TEXT,
            best_for       TEXT,
            hint           TEXT,
            status         TEXT NOT NULL,        -- ok | needs_review
            check_json     TEXT,                 -- the checker's answers and notes
            method         TEXT NOT NULL,
            model          TEXT,
            source_hash    TEXT,                 -- hash of the recipe text it was written from
            siblings       INTEGER,              -- how many recipes of the dish were compared
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            PRIMARY KEY (dish_name, url_normalized)
        )
        """)
    have = {r[1] for r in conn.execute("PRAGMA table_info(recipe_reviews)")}
    for col in ("tradition", "why_changed", "our_notes", "wobbles", "key_tools", "analytics"):
        if col not in have:
            conn.execute(f"ALTER TABLE recipe_reviews ADD COLUMN {col} TEXT")


# ----------------------------------------------------------------- the recipes

def _author(d: dict) -> str:
    a = d.get("author")
    if isinstance(a, list):
        a = a[0] if a else None
    name = a.get("name") if isinstance(a, dict) else a
    name = str(name or "").strip()
    if not name:
        name = str(((d.get("_source") or {}).get("author")) or "").strip()
    if name.lower().startswith(("http://", "https://", "www.")):
        return ""                                  # some sites store a Facebook link here
    return name


def _site(d: dict) -> str:
    src = d.get("_source") or {}
    if str(src.get("siteName") or "").strip():
        return str(src["siteName"]).strip()
    return _host(d)


def _host(d: dict) -> str:
    try:
        return ((d.get("_source") or {}).get("originalUrl") or "").split("/")[2].removeprefix("www.")
    except Exception:
        return ""


def _steps(d: dict) -> list[str]:
    out = []
    for s in d.get("recipeInstructions") or []:
        t = s.get("text") if isinstance(s, dict) else s
        if str(t or "").strip():
            out.append(str(t).strip())
    return out


def _numbers(d: dict, kept: int) -> list[str]:
    """The figures we hold on one recipe, each in plain words, for The Analytics.
    Only what is really there: an unrated page says so; nothing is shown as zero."""
    m, sc = d.get("_master") or {}, d.get("_scoring") or {}
    out = []
    a = d.get("aggregateRating") or {}
    try:
        value, count = float(a.get("ratingValue") or 0), int(a.get("reviewCount") or 0)
    except (TypeError, ValueError):
        value, count = 0.0, 0
    if value > 0:
        out.append(f"Readers' rating published on the page: {value:.1f} out of 5"
                   + (f" from {count:,} ratings" if count else " (number of ratings not given)"))
    else:
        out.append("Readers' rating: none captured for this page (the site may show none, or we have not read it yet)")
    stars = []
    for x in d.get("review") or []:
        try:
            stars.append(int(round(float((x.get("reviewRating") or {}).get("ratingValue")))))
        except (TypeError, ValueError, AttributeError):
            continue
    if stars:
        split = ", ".join(f"{s}-star: {stars.count(s)}" for s in (5, 4, 3, 2, 1) if stars.count(s))
        out.append(f"Reader comments we captured (a SAMPLE of {len(stars)}, not the full set): {split}")
    ex = m.get("exceptionalism") or {}
    if ex.get("grade"):
        out.append(f"Our grade: {ex['grade']}" + (f" (score {ex['score']:.0f} of 100)" if isinstance(ex.get("score"), (int, float)) else "")
                   + ". The grade measures how far the page out-performs what its site's standing predicts")
    if m.get("rank"):
        out.append(f"Our rank for this dish: {m['rank']} of the {kept} versions we keep")
    pa, da = sc.get("pageAuthority"), sc.get("domainAuthority")
    if isinstance(pa, (int, float)) and isinstance(da, (int, float)):
        out.append(f"Link strength, on a 0 to 100 scale: this page {pa:.0f}, its whole site {da:.0f}")
    if isinstance(sc.get("ouScore"), (int, float)):
        out.append(f"Over or under: the page sits {abs(sc['ouScore']):.1f} points "
                   f"{'above' if sc['ouScore'] >= 0 else 'below'} what a site of that strength usually earns a page"
                   + (f"; better than {sc['ouPercentile']:.0f}% of the pages we weighed for this dish"
                      if isinstance(sc.get("ouPercentile"), (int, float)) else ""))
    if isinstance(sc.get("traffic"), (int, float)) and sc["traffic"] > 0:
        out.append(f"Estimated search visits a month to this page: {sc['traffic']:,.0f}")
    return out


def recipes_for_dish(conn: sqlite3.Connection, dish: str) -> list[dict]:
    """The dish's kept web recipes, best first, as the review reads them."""
    rows = conn.execute(
        "SELECT url_normalized, data FROM master_recipes "
        "WHERE json_extract(data, '$._master.dish') = ? AND json_extract(data, '$._master.kind') = 'top' "
        "ORDER BY CAST(json_extract(data, '$._master.rank') AS INTEGER)", (dish,)).fetchall()
    out = []
    kept = len(rows)
    for url, data in rows:
        try:
            d = json.loads(data)
        except Exception:
            continue
        ings = [str(i).strip() for i in (d.get("recipeIngredient") or []) if str(i).strip()]
        steps = _steps(d)
        if not ings or not steps:
            continue
        src = d.get("_source") or {}
        text = "\n".join(ings) + "\n" + "\n".join(steps)
        out.append({
            "url": url, "source_url": src.get("originalUrl") or url, "title": d.get("name") or "",
            "author": _author(d), "site": _site(d), "host": _host(d), "total_time": d.get("totalTime") or "",
            "yield": d.get("recipeYield") or "", "ingredients": ings[:_MAX_INGREDIENTS],
            "steps": [s[:_MAX_STEP_CHARS] for s in steps[:_MAX_STEPS]],
            "equipment": [{"name": str(q.get("name")).strip(), "product_class": q.get("product_class") or ""}
                          for q in (d.get("equipment") or []) if isinstance(q, dict) and str(q.get("name") or "").strip()],
            "numbers": _numbers(d, kept),
            "grade": ((d.get("_master") or {}).get("exceptionalism") or {}).get("grade"),
            "rank": (d.get("_master") or {}).get("rank"),
            "hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        })
    return out[:_MAX_RECIPES]


def dish_reference(conn: sqlite3.Connection, dish: str) -> str:
    """What we hold about the dish itself, as the yardstick a recipe is read against:
    its description, the traditional make-up and technique (identity card), its story,
    and OUR cooking notes (tips, what it turns on, where it goes wrong)."""
    row = conn.execute("SELECT description, identity_card, story, cook_notes, origin_region FROM dishes WHERE name = ?",
                       (dish,)).fetchone()
    if not row:
        return ""
    desc, card, story, notes, region = row
    out = []
    if desc:
        out.append(f"WHAT IT IS: {desc}")
    if region:
        out.append(f"WHERE IT IS FROM: {region}")
    try:
        c = json.loads(card or "{}")
    except Exception:
        c = {}
    if c.get("ingredientRoles"):
        out.append("TRADITIONAL MAKE-UP: " + ", ".join(
            f"{i.get('text')} ({str(i.get('role') or '').replace('_', ' ')})" for i in c["ingredientRoles"] if i.get("text")))
    if c.get("technique"):
        out.append(f"TRADITIONAL TECHNIQUE: {c['technique']}")
    if c.get("servingForm"):
        out.append(f"HOW IT IS SERVED: {c['servingForm']}")
    if story:
        out.append(f"ITS STORY: {story[:1800]}")
    try:
        n = json.loads(notes or "{}")
    except Exception:
        n = {}
    for key, label in (("techniques", "OUR NOTES, what the dish turns on"), ("tips", "OUR NOTES, tips"),
                       ("landmines", "OUR NOTES, where it goes wrong")):
        text = " ".join(str(x).strip() for x in (n.get(key) or []) if str(x).strip())
        if text:
            out.append(f"{label}: {text}")
    picks = dish_picks(conn, dish)
    if picks:
        out.append("WHAT COOKS OF THIS DISH NEED, as our catalog has it: " + "; ".join(picks))
    cat = catalog_classes(conn)
    if cat:
        by = {}
        for name, family in cat.values():
            by.setdefault(family, []).append(name)
        out.append("OUR CATALOG (the only things 'key_tools' may name, by exact class name):\n" + "\n".join(
            f"  {family}: {', '.join(sorted(names))}" for family, names in sorted(by.items())))
    return "\n".join(out)


def catalog_classes(conn: sqlite3.Connection) -> dict:
    """{class name, casefolded: (name, family)} for the product classes a recipe can
    call for. The catalog is the grounding for "what you may need": only something
    we rank and can point a reader to is ever suggested (docs/dish-product-matching.md:
    classes are sellable things, and the money join is never free text)."""
    try:
        rows = conn.execute(f"SELECT name, family FROM product_classes WHERE family IN ({', '.join('?' * len(NEED_FAMILIES))})",
                            NEED_FAMILIES).fetchall()
    except sqlite3.Error:
        return {}
    return {str(n).casefold(): (n, f) for n, f in rows if n}


def dish_picks(conn: sqlite3.Connection, dish: str) -> list[str]:
    """The curator-reviewed product classes for this dish (dish_product_classes), as
    hints: 'class (why)'. Approved ones first; rejected ones never."""
    try:
        rows = conn.execute("SELECT class_name, route, status, rationale FROM dish_product_classes WHERE dish_name = ? "
                            "AND status IN ('approved', 'proposed') ORDER BY status = 'approved' DESC, tier, sort", (dish,)).fetchall()
    except sqlite3.Error:
        return []
    return [f"{c} ({'approved' if s == 'approved' else 'proposed'}; {str(r or '').strip()[:160]})" for c, _, s, r in rows[:12]]


def _recipe_block(n: int, r: dict) -> str:
    return (f"RECIPE {n}: {r['title']}\nBy: {r['author'] or 'not stated'} ({r['site']})\n"
            f"Total time as published: {r['total_time'] or 'not stated'}   Yield: {r['yield'] or 'not stated'}\n"
            f"EQUIPMENT IT USES: {', '.join(q['name'] for q in r.get('equipment') or []) or 'none listed'}\n"
            + "THE NUMBERS WE HOLD:\n- " + "\n- ".join(r.get("numbers") or ["none"]) + "\n"
            "INGREDIENTS:\n- " + "\n- ".join(r["ingredients"]) + "\nMETHOD:\n"
            + "\n".join(f"{i}. {s}" for i, s in enumerate(r["steps"], 1)))


# ------------------------------------------------------------------ leak guard

_NUM_WORDS = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half|quarter|couple|dozen)"
_UNITS = (r"(?:cups?|tablespoons?|tbsps?|teaspoons?|tsps?|grams?|kilos?|kilograms?|kg|ml|millilit(?:er|re)s?|"
          r"lit(?:er|re)s?|ounces?|oz|pounds?|lbs?|pinch(?:es)?|sticks?|cans?|tins?|jars?|sheets?|packets?|"
          r"degrees?|minutes?|mins?|hours?|hrs?|seconds?|days?|inch(?:es)?|cm|centimet(?:er|re)s?)")
_COUNTED = (r"(?:eggs?|yolks?|whites?|cloves?|onions?|shallots?|tomato(?:es)?|lemons?|limes?|potato(?:es)?|"
            r"eggplants?|aubergines?|zucchinis?|courgettes?|peppers?|carrots?|leaves|sprigs?|slices?|pieces?|"
            r"batch(?:es)?|layers?|thirds?|halves)")
_LEAKS = (
    (re.compile(r"\d"), "a number"),
    (re.compile(rf"\b{_NUM_WORDS}(?:\s+(?:whole|full|large|small|medium|big|generous|heaped))?[\s-]+(?:of\s+)?{_UNITS}\b", re.I), "an amount"),
    (re.compile(rf"\b(?:a|an)\s+(?:whole|full|generous|heaped)?\s*{_UNITS}\b(?:\s+of\b)?", re.I), "an amount"),
    (re.compile(rf"\b{_NUM_WORDS}(?:\s+(?:whole|large|small|medium|extra))?\s+{_COUNTED}\b", re.I), "a count"),
)
# "a pinch of", "a day ahead" and the like are ways of speaking, not amounts to cook from.
_LEAK_OK = re.compile(r"\b(?:a|an)\s+(?:pinch|day|couple|can|second|jar|tin|sheet)\b|\bday(?:s)?\s+(?:ahead|before)\b|\btwo\s+(?:halves|layers?)\b|\bone\s+(?:layer|piece|slice)\b", re.I)


def leak(text: str, names: tuple = ()) -> Optional[str]:
    """Why this text gives away an amount, or None. Numbers are refused outright:
    an entry has no need for one, and a rule with no exceptions cannot be argued with.
    `names` = the cook, site and title, which may hold a number of their own
    ("30 days of Greek food") and are taken out before looking."""
    t = text or ""
    for nm in sorted((n for n in names if n and len(n) > 2), key=len, reverse=True):
        t = re.sub(re.escape(nm), " ", t, flags=re.I)
    for rx, what in _LEAKS:
        for m in rx.finditer(t):
            if what != "a number" and _LEAK_OK.search(t[max(0, m.start() - 2): m.end() + 8]):
                continue
            return f"{what}: {m.group(0)!r}"
    return None


# ----------------------------------------------------------------- style guard

WORD_LIMITS = {"summary": 110, "tradition": 110, "why_changed": 70, "our_notes": 120, "wobbles": 100, "analytics": 120,
               "sets_apart": 70, "best_for": 30, "hint": 60}        # ceilings against runaway text, not targets


def style_fault(entry: dict) -> Optional[str]:
    """Why an entry is out of proportion, or None. Only length is judged here, and
    generously: the form is guidance, the facts are the gate (curator, 2026-11-29:
    "it should be right-sized not tight-sized")."""
    for f, limit in WORD_LIMITS.items():
        n = len((entry.get(f) or "").split())
        if n > limit:
            return f"'{f.replace('_', ' ')}' runs to {n} words; say it in about half that"
    return None


def _style_field(entry: dict) -> Optional[str]:
    for f, limit in WORD_LIMITS.items():
        if len((entry.get(f) or "").split()) > limit:
            return f
    return None


def guard_fault(entry: dict, recipe: dict) -> Optional[tuple]:
    """The first fault the CODE guards find -> (field, kind, note), or None.
    kind is 'leak' (a number or amount) or 'style' (over a word ceiling)."""
    names = (recipe.get("author"), recipe.get("site"), recipe.get("title"), recipe.get("host"))
    for f in FIELDS:
        if f not in NUMBERS_OK:
            why = leak(entry.get(f) or "", names)
            if why:
                return f, "leak", f"it states {why}; entries carry no numbers or amounts"
    for k in _tools(entry):
        why = leak(k.get("why") or "", names)
        if why:
            return "key_tools", "leak", f"it states {why}; entries carry no numbers or amounts"
    why = style_fault(entry)
    if why:
        return _style_field(entry), "style", why
    return None


# ------------------------------------------------------------- guard repairs
# A number or an over-long field is a fault in ONE sentence, found by code. It used
# to cost a full rewrite (every recipe re-sent, ~23k tokens) and a recheck, and the
# rewrite often broke something else (2026-12-02 Moussaka: four of four entries
# failed again). Now the one field is sent, alone, to be mended; the code guard then
# judges the result. Nothing about the recipe is needed to drop a figure or to cut
# a paragraph down.

_REPAIR_TOOL = {"name": "report_repairs", "description": "The mended fields.",
                "input_schema": {"type": "object", "properties": {"repairs": {"type": "array", "items": {
                    "type": "object", "properties": {
                        "number": {"type": "integer"},
                        "text": {"type": "string", "description": "The field rewritten."}},
                    "required": ["number", "text"]}}}, "required": ["repairs"]}}
_REPAIR_SYSTEM = (
    "You mend single fields of cookbook review entries. Each comes with the fault code found in it. Rewrite "
    "ONLY that field, keeping its meaning, its facts and its voice, and change as little as you can.\n"
    "- A number or amount fault: the entry may not give any count, quantity, time, temperature or size, "
    "written in digits or in words ('three eggplants', 'two hours', 'a cup of'). Replace each with a loose "
    "word ('several eggplants', 'a long simmer', 'some') or drop it. Do not add any other figure.\n"
    "- A length fault: say the same thing in about half the words. Keep the facts; drop repetition and "
    "padding.\n"
    "Never add a claim the field did not make.")
_REPAIR_ROUNDS = 2


def repair_entries(entries: dict, recipes: list[dict], *, create: Callable[..., Any],
                   log: Callable[[str], None] = print) -> dict:
    """Mend in place the entries whose only trouble is a code-guard fault. -> the
    {number: (field, kind)} faults met, for the log. A leaking 'what you may need'
    reason drops that item instead (the list is optional)."""
    met = {}
    for _ in range(_REPAIR_ROUNDS):
        todo = {}
        for n, e in entries.items():
            g = guard_fault(e, recipes[n - 1])
            if not g:
                continue
            met.setdefault(n, (g[0], g[1]))
            if g[0] == "key_tools":
                names = tuple(recipes[n - 1].get(k) for k in ("author", "site", "title", "host"))
                e["key_tools"] = json.dumps([k for k in _tools(e) if not leak(k.get("why") or "", names)],
                                            ensure_ascii=False)
                continue
            todo[n] = g
        if not todo:
            break
        user = "\n\n".join(f"ENTRY {n}, FIELD '{f}', FAULT: {note}\nTEXT: {entries[n][f]}"
                           for n, (f, _, note) in sorted(todo.items()))
        try:
            data = _call(create, operation="book_review_repair", model=WRITE_MODEL, max_tokens=4000,
                         system=_REPAIR_SYSTEM, tools=[_REPAIR_TOOL],
                         tool_choice={"type": "tool", "name": "report_repairs"},
                         messages=[{"role": "user", "content": user}])
        except Exception as e:                   # noqa: BLE001 - unmended entries go on to fail the guard
            log(f"[BOOK-REVIEW] repair call failed: {type(e).__name__}: {str(e)[:160]}")
            break
        for r in data.get("repairs") or []:
            try:
                n = int(r.get("number"))
            except Exception:
                continue
            text = str(r.get("text") or "").strip()
            if n in todo and text:
                entries[n][todo[n][0]] = text
    return met


# --------------------------------------------------------------------- writing

_ENTRY = {"type": "object", "properties": {
    "number": {"type": "integer"},
    "summary": {"type": "string", "description": "One or two sentences (about 30 to 50 words): what kind of version this is and the choices that define it. Not the method."},
    "tradition": {"type": "string", "description": "One or two sentences: how this version sits against the traditional dish as described in the reference. What it keeps, and what it changes, adds or leaves out."},
    "why_changed": {"type": "string", "description": "One sentence, OUR GUESS at why the cook made the main change, worded as a guess (probably, likely, we suspect). Empty string if the version is traditional throughout."},
    "our_notes": {"type": "string", "description": "One or two sentences: which of OUR NOTES for this dish (tips, what it turns on, where it goes wrong) this recipe follows, and which it skips or risks. Empty string if the reference holds no notes."},
    "wobbles": {"type": "string", "description": "WHERE IT WOBBLES. One or two sentences: the weak point or risk in this version as written, judged from the recipe and from where our notes say the dish goes wrong. Empty string if it is sound."},
    "analytics": {"type": "string", "description": "THE ANALYTICS. Two or three sentences reading THE NUMBERS WE HOLD for this recipe: what they say, what they do not, and anything odd. Quote figures exactly as given."},
    "key_tools": {"type": "array", "maxItems": 3, "description": "WHAT YOU MAY NEED. Up to three things this recipe calls for that a home cook most likely does NOT already have: equipment or a speciality ingredient. Fewer is fine; empty if nothing qualifies.", "items": {
        "type": "object", "properties": {
            "class_name": {"type": "string", "description": "Copied exactly from OUR CATALOG in the reference."},
            "from_recipe": {"type": "string", "description": "The ingredient or equipment item in THIS recipe that calls for it, copied from the recipe."},
            "why": {"type": "string", "description": "One short sentence: what it does for this recipe, and why a cook may not have it."}},
        "required": ["class_name", "from_recipe", "why"]}},
    "sets_apart": {"type": "string", "description": "One sentence: one thing this version does that most of the others given do not."},
    "best_for": {"type": "string", "description": "A short phrase: the cook or the occasion it suits."},
    "hint": {"type": "string", "description": "The cook's own tip: one sentence passing on advice the recipe itself gives. Empty string if it gives none."}},
    "required": ["number", "summary", "tradition", "why_changed", "our_notes", "wobbles", "analytics", "key_tools",
                 "sets_apart", "best_for", "hint"]}
_WRITE_TOOL = {"name": "report_entries", "description": "The review entries for these recipes.",
               "input_schema": {"type": "object", "properties": {"entries": {"type": "array", "items": _ENTRY}},
                                "required": ["entries"]}}

_WRITE_SYSTEM = (
    "You write review entries for a cookbook that NEVER reprints a recipe. It describes and compares the best "
    "published versions of a dish and sends the reader to the cook's own page for the recipe. You are given a "
    "REFERENCE for the dish (what it traditionally is, its story, and our own cooking notes for it) and several "
    "recipes for that ONE dish. Write one entry for each recipe, in your own words.\n\n"
    "WHAT AN ENTRY IS FOR. A reader choosing between these versions should learn what kind of version each is, "
    "where it stands against the traditional dish, how it measures up to what we know makes the dish work, and "
    "what makes it different from the others. It is a review by someone who knows the dish.\n\n"
    "THE FACTS ARE THE GATE. These are hard rules:\n"
    "1. Our own words. Never lift a phrase from the recipe.\n"
    "2. No numbers and no amounts from the recipe: no quantities, counts, temperatures, times, pan sizes or "
    "yields. That includes numbers written as WORDS: not 'three eggplants', 'two hours', 'four layers', 'a cup "
    "of'. Code checks every field for these and rejects the entry. A loose word ('several', 'a little', "
    "'generous', 'long', 'slow') is fine. (The analytics field quotes OUR figures; that is the only place a "
    "number appears.)\n"
    "3. Not the method. Do not follow the cooking from stage to stage; a reader must not be able to cook from "
    "the entry. Describe the version through its choices.\n"
    "4. Every statement about the recipe must be borne out by its text: which ingredient goes into which "
    "component, what is in the dish and what is served beside it, what is optional. If unsure, leave it out.\n"
    "5. Every statement about tradition must come from the REFERENCE. Do not bring in history or custom the "
    "reference does not state.\n\n"
    "THE FIELDS.\n"
    "- summary: the kind of version and its defining choices. Name the cook when one is stated, otherwise the "
    "site, once.\n"
    "- tradition: set the recipe beside the traditional make-up and technique in the reference. Say what it "
    "keeps and name what it changes: an ingredient added, swapped or left out, a technique replaced, a different "
    "way of serving. If it is traditional throughout, say so plainly.\n"
    "- why_changed: our guess at why, for the main change. It IS a guess and must read as one (probably, likely, "
    "we suspect, it looks like). Reasonable guesses: speed, an ingredient that is hard to find abroad, a lighter "
    "result, the cook's regional or family practice, a restaurant habit, a home-kitchen shortcut, a diet. Never "
    "state the cook's motive as fact unless the recipe states it. Empty if nothing was changed.\n"
    "- our_notes: measure the recipe against OUR NOTES in the reference: which of our tips and techniques it "
    "follows, and which it leaves out. Check each one against the method before you say it: 'skims the foam' is "
    "true only if a step says so. Be specific and fair; leaving out a tip is an observation.\n"
    "- wobbles: where this version is weak or could let a cook down: a step our notes say the dish suffers "
    "without, a landmine it walks into, an instruction that is vague where it matters, a shortcut that costs "
    "something. Say it straight and say what it costs. This is a critic's judgement, so it may reason from our "
    "notes and from ordinary cooking sense, but the fact it rests on must be in the recipe. Do not repeat "
    "our_notes. Empty if the recipe is sound.\n"
    "- analytics: dissect THE NUMBERS WE HOLD for this recipe, as an analyst would for a reader. This is the "
    "ONE field where figures belong; quote them exactly as given and never invent or round into a different "
    "number. Say what the readers' rating is worth: a high score from thousands of ratings is strong evidence, "
    "the same score from a handful is not, and a perfect score from hundreds deserves a raised eyebrow. If "
    "captured comments are given, they are a small SAMPLE: mention a striking pattern (many low stars against a "
    "high average, say) but never present the sample as the site's full distribution. Read our own figures in "
    "plain words: a page far stronger than its site would predict earned its links on its own merit; a middling "
    "page on a giant site is being carried by the masthead. Compare with the other recipes' numbers where it "
    "tells the reader something. Say plainly when there is no readers' rating; do not treat missing as bad. Do "
    "not name any data supplier. Empty only if no numbers are held at all.\n"
    "- key_tools: WHAT YOU MAY NEED. The up to three things this recipe calls for that a home cook is most likely "
    "NOT to have in the kitchen already, most-likely-missing first. It may be equipment (a food mill, a "
    "mandoline, a deep casserole of the right size) or a speciality ingredient (a particular spice, cheese, "
    "vinegar, paste or spirit). Rules: (a) name ONLY a class from OUR CATALOG in the reference, by its exact "
    "name; if the thing the recipe needs is not in the catalog, leave it out. (b) It must be called for by "
    "THIS recipe: give the ingredient or equipment line it comes from. (c) Skip what every kitchen has: salt, "
    "pepper, everyday oil, flour, sugar, bowls, spoons, knives, ordinary pots and pans, paper towels. (d) The "
    "catalog's own notes on what cooks of this dish need are a guide, not a list to copy: a recipe that does "
    "not use the item does not get it. (e) Never name a brand. An empty list is right when the recipe needs "
    "nothing unusual.\n"
    "- sets_apart: look through ALL the other recipes first. It must be true of this recipe and of few of the "
    "others, and no two recipes should get the same point. Avoid 'the only' unless you have checked every other "
    "recipe; 'unusually here' is safer. If nothing sets it apart, say it is a straightforward, dependable version.\n"
    "- best_for: must fit the recipe as written.\n"
    "- hint: the cook's own tip, a warning or note the recipe itself gives, passed on in our words. A short "
    "reason is fine when it is plain good cooking sense or the recipe gives it. Empty if the recipe gives no tip.\n\n"
    "FORM IS GUIDANCE. Write full sentences in plain, specific, confident prose, at the natural length for what "
    "there is to say; do not pad a plain recipe or cram a rich one. Hard ceilings, checked in code: no field "
    "over 100 words, best_for under 30, sets_apart and why_changed under 60. No hype (best, ultimate, perfect, "
    "delicious). No exclamation marks.")


# A write for five entries runs well over a minute; the gateway's 2-minute default
# timed one out on 2026-12-02 and its five entries were lost (Moussaka). Calls get a
# longer limit and ONE retry on a timeout, a dropped connection, a 429 or a 5xx.
_TIMEOUT = 300.0
_RETRYABLE = ("APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError", "OverloadedError")


def _retryable(e: Exception) -> bool:
    code = getattr(e, "status_code", None)
    return type(e).__name__ in _RETRYABLE or (isinstance(code, int) and (code == 429 or code >= 500))


def _call(create, **kw):
    for attempt in (1, 2):
        try:
            resp = create(timeout=_TIMEOUT, **kw)
            break
        except Exception as e:                   # noqa: BLE001
            if attempt == 2 or not _retryable(e):
                raise
    return next((b.input for b in resp.content if getattr(b, "type", None) == "tool_use"), None) or {}


def _content(shared: str, rest: str) -> list[dict]:
    """The user turn as two blocks: the SHARED part (dish, reference, every recipe:
    identical in every call of one kind for one dish) marked for the prompt cache,
    then the part that changes per call. Cached input bills at a tenth after the
    first call writes it (2026-12-02: every call re-sent ~23k identical tokens)."""
    return [{"type": "text", "text": shared, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": rest}]


def _own_tools(recipe: dict, picked, catalog: Optional[dict] = None) -> list[dict]:
    """The picks that stand up: the class is in OUR catalog, and the recipe line it
    is said to come from is really in this recipe (an equipment item or an
    ingredient). Anything else is dropped: the book suggests only what we rank and
    only what this cook actually used. With no catalog given (older callers), a pick
    must be one of the recipe's own equipment items."""
    equipment = {q["name"].casefold(): q for q in recipe.get("equipment") or []}
    lines = [s.casefold() for s in (recipe.get("ingredients") or [])] + list(equipment)
    out = []
    for k in picked if isinstance(picked, list) else []:
        if not isinstance(k, dict):
            continue
        why = str(k.get("why") or "").strip()
        src = str(k.get("from_recipe") or k.get("name") or "").strip()
        if not why or not src:
            continue
        if catalog is None:
            q = equipment.get(src.casefold())
            row = {"name": q["name"], "product_class": q["product_class"], "family": "equipment"} if q else None
        else:
            hit = catalog.get(str(k.get("class_name") or "").strip().casefold())
            s = src.casefold()
            in_recipe = any(s in line or line in s for line in lines if len(line) > 2)
            row = {"name": hit[0], "product_class": hit[0], "family": hit[1]} if hit and in_recipe else None
        if row and all(row["name"] != o["name"] for o in out):
            out.append(dict(row, from_recipe=src, why=why))
    return out[:_MAX_TOOLS]


def _tools(entry: dict) -> list[dict]:
    try:
        return json.loads(entry.get("key_tools") or "[]") or []
    except Exception:
        return []


def write_entries(dish_label: str, about: str, recipes: list[dict], *, create: Callable[..., Any],
                  redo: Optional[dict] = None, log: Callable[[str], None] = print,
                  catalog: Optional[dict] = None, earlier: Optional[dict] = None) -> dict:
    """-> {number: {summary, sets_apart, best_for, hint}}. `redo` = {number: note}
    asks for only those entries again, with why each failed. `earlier` = {number:
    entry}: the failed entry itself, shown so a rewrite EDITS it (fix the named
    fault, keep the rest) instead of writing a fresh one that fails somewhere new
    (2026-12-02: every Moussaka entry went two full rewrite rounds)."""
    shared = (f"DISH: {dish_label}\n\nREFERENCE FOR THE DISH\n{about or '(nothing held)'}\n\nTHE RECIPES\n\n"
              + "\n\n".join(_recipe_block(i, r) for i, r in enumerate(recipes, 1)))
    kw = dict(model=WRITE_MODEL, system=_WRITE_SYSTEM, tools=[_WRITE_TOOL],
              tool_choice={"type": "tool", "name": "report_entries"})
    rest = "Write one entry for every recipe."
    if redo:
        rest = ("WRITE ENTRIES ONLY FOR THESE RECIPES (the others are shown so you can compare). The note "
                "beside each says why it is asked for; where it names a fault, fix exactly that and keep every "
                "rule:\n"
                + "\n".join(f"- RECIPE {n}: {why}" for n, why in sorted(redo.items())))
        shown = {n: e for n, e in (earlier or {}).items() if n in redo}
        if shown:
            rest += ("\n\nYOUR EARLIER ENTRIES for those recipes. Change ONLY what the note faults; copy every "
                     "other field back word for word:\n\n"
                     + "\n\n".join(f"EARLIER ENTRY FOR RECIPE {n}\n"
                                   + "\n".join(f"{f}: {e.get(f) or ''}" for f in FIELDS)
                                   + f"\nkey_tools: {e.get('key_tools') or '[]'}" for n, e in sorted(shown.items())))
    try:
        data = _call(create, operation="book_review_write", max_tokens=14000,
                     messages=[{"role": "user", "content": _content(shared, rest)}], **kw)
    except Exception as e:                       # noqa: BLE001 - a failed call writes nothing
        log(f"[BOOK-REVIEW] write call failed for {dish_label!r}: {type(e).__name__}: {str(e)[:160]}")
        return {}
    out = {}
    for e in data.get("entries") or []:
        try:
            n = int(e.get("number"))
        except Exception:
            continue
        if 1 <= n <= len(recipes) and all(str(e.get(f) or "").strip() for f in FIELDS if f not in OPTIONAL):
            out[n] = {f: str(e.get(f) or "").strip() for f in FIELDS}
            out[n]["key_tools"] = json.dumps(_own_tools(recipes[n - 1], e.get("key_tools"), catalog), ensure_ascii=False)
    return out


# -------------------------------------------------------------------- checking

_CHECK_TOOL = {"name": "report_checks", "description": "The check of each review entry against its recipe.",
               "input_schema": {"type": "object", "properties": {"checks": {"type": "array", "items": {
                   "type": "object", "properties": {
                       "number": {"type": "integer"},
                       "reasoning": {"type": "string", "description": "Work through the entry's statements against the recipe and the reference, briefly, BEFORE answering."},
                       "wrong_statement": {"type": "boolean", "description": "FAULT: the entry states something about the recipe that its text contradicts or does not support."},
                       "reads_as_method": {"type": "boolean", "description": "FAULT: the entry follows the cooking through its stages in order, so that someone could cook from it."},
                       "tradition_wrong": {"type": "boolean", "description": "FAULT: the tradition sentence misstates the reference, or says the recipe keeps or changes something when the recipe shows otherwise."},
                       "guess_stated_as_fact": {"type": "boolean", "description": "FAULT: why-changed asserts the cook's motive as fact when the recipe does not state it, or the guess is far-fetched."},
                       "notes_wrong": {"type": "boolean", "description": "FAULT: the our-notes sentence says the recipe follows or skips one of our notes when the recipe shows the opposite, or cites a note the reference does not hold."},
                       "wobble_wrong": {"type": "boolean", "description": "FAULT: where-it-wobbles rests on something the recipe does not do or say, or blames it for a step it actually takes."},
                       "analytics_wrong": {"type": "boolean", "description": "FAULT: the analytics misquotes a figure, uses one not in THE NUMBERS WE HOLD, or draws a conclusion the figures contradict."},
                       "tool_wrong": {"type": "boolean", "description": "FAULT: something under what-you-may-need is not called for by this recipe, or its reason describes a use the recipe does not make of it."},
                       "apart_claim_false": {"type": "boolean", "description": "FAULT: the sets-apart claim is untrue of this recipe, is shared by several other recipes, or repeats another entry's claim."},
                       "best_for_wrong": {"type": "boolean", "description": "FAULT: the best-for phrase contradicts the recipe as written."},
                       "hint_wrong": {"type": "boolean", "description": "FAULT: the hint's advice is not in this recipe, contradicts it, or carries a reason that is wrong."},
                       "note": {"type": "string", "description": "When any fault is true: quote the statement at fault and state the fact, in one or two sentences. Empty when there is no fault."}},
                   "required": ["number", "reasoning", "wrong_statement", "reads_as_method", "tradition_wrong",
                                "guess_stated_as_fact", "notes_wrong", "wobble_wrong", "analytics_wrong",
                                "tool_wrong", "apart_claim_false", "best_for_wrong", "hint_wrong", "note"]}}},
                   "required": ["checks"]}}

_CHECK_SYSTEM = (
    "You are the second reader for a cookbook that reviews published recipes and never reprints them. Another "
    "writer produced a review entry for each of several recipes for one dish, reading each against a REFERENCE "
    "for the dish (what it traditionally is, and our own cooking notes). Check each entry against the recipe it "
    "describes and against the reference.\n\n"
    "JUDGE FACTS, NOT FORM. This book's standing rests on being accurate about other cooks' work, so a false "
    "statement about a named cook's recipe must be caught. But you are not an editor: length, wording and style "
    "are not your concern, and an entry that is accurate has NO fault. Fault only what would mislead a reader. "
    "Expect most entries to pass.\n\n"
    "FAIR PARAPHRASE IS NOT A FAULT. Entries may not give amounts or times, so a loose word standing for a "
    "figure ('several hours' for two hours, 'generous' for a large amount) is correct. A sensible inference a "
    "cook would draw from the recipe is not a fault either.\n\n"
    "Each flag is a FAULT; true means something is wrong. Reason first, then answer.\n"
    "- wrong_statement: a statement of fact about the recipe (an ingredient, a technique, which component "
    "something goes into, what is or is not included, what is optional) that the recipe contradicts or does not "
    "contain.\n"
    "- reads_as_method: the entry walks through the cooking in order across its stages, so that it works as a "
    "condensed recipe. Naming choices and techniques is what a review does and is not a fault.\n"
    "- tradition_wrong: the tradition sentence misstates what the reference says is traditional, invents custom "
    "or history the reference does not hold, or misreports what the recipe keeps or changes.\n"
    "- guess_stated_as_fact: why-changed presents the cook's motive as known fact though the recipe does not "
    "state it, or the guess is implausible for this recipe. A reasonable guess worded as a guess is NOT a fault, "
    "even though it cannot be proved. An empty why-changed is fine when tradition reports no change.\n"
    "- notes_wrong: the our-notes sentence gets it backwards (says the recipe follows a note it does not, or "
    "skips one it follows) or cites advice not in OUR NOTES in the reference.\n"
    "- wobble_wrong: where-it-wobbles is a critic's judgement and may reason from our notes and cooking sense, "
    "so do not fault the opinion. Fault it only when the FACT it rests on is wrong: it says the recipe omits a "
    "step it includes, or does something it does not.\n"
    "- analytics_wrong: a figure in the analytics differs from THE NUMBERS WE HOLD for that recipe, or is not "
    "there at all; or the captured comment sample is presented as the site's full ratings; or a conclusion is "
    "contradicted by the figures (calls a rating well supported on a handful of votes, says it out-performs its "
    "site when the figure is below). Interpretation that fits the figures is not a fault.\n"
    "- tool_wrong: an item under what-you-may-need is not called for by this recipe at all, or its reason "
    "describes a use the recipe does not make of it. Do not fault the choice among things the recipe does use, "
    "nor the judgement that a cook may lack it.\n"
    "- apart_claim_false: the sets-apart sentence is untrue of this recipe; or three or more of the other "
    "recipes do the same; or another entry in ALL SETS-APART CLAIMS makes essentially the same claim; or it says "
    "'only' and another recipe does it too.\n"
    "- best_for_wrong: it calls a long or involved recipe quick, or otherwise contradicts the recipe.\n"
    "- hint_wrong: the advice is not in this recipe or contradicts it, or the reason attached is wrong. A reason "
    "that is ordinary good cooking sense is fine. An empty hint is never a fault.\n"
    "In 'note', quote the statement at fault and state the fact.")

CHECKS = ("wrong_statement", "reads_as_method", "tradition_wrong", "guess_stated_as_fact", "notes_wrong",
          "wobble_wrong", "analytics_wrong", "tool_wrong", "apart_claim_false", "best_for_wrong", "hint_wrong")


def check_entries(dish_label: str, recipes: list[dict], entries: dict, *, create: Callable[..., Any],
                  log: Callable[[str], None] = print, all_claims: Optional[dict] = None,
                  reference: str = "") -> dict:
    """-> {number: {ok, failed: [...], note}} for each entry given. The leak guard
    runs first, in code; an entry that leaks is failed without asking the model.
    A check that could not be run fails the entry: an unchecked review is not shown.
    Every recipe stays in the prompt (a sets-apart claim is judged against all of
    them); it is the cached part, so it costs a tenth after the first call."""
    shared = (f"DISH: {dish_label}\n\nREFERENCE FOR THE DISH\n{reference or '(nothing held)'}\n\nTHE RECIPES:\n\n"
              + "\n\n".join(_recipe_block(i, r) for i, r in enumerate(recipes, 1)))
    kw = dict(model=CHECK_MODEL, system=_CHECK_SYSTEM, tools=[_CHECK_TOOL],
              tool_choice={"type": "tool", "name": "report_checks"})
    out = {}
    for n, e in entries.items():
        g = guard_fault(e, recipes[n - 1])
        if g:
            out[n] = {"ok": False, "failed": [g[1]], "note": g[2]}
    ask = [n for n in entries if n not in out]
    if not ask:
        return out
    user = ("ALL SETS-APART CLAIMS (every entry for this dish, for spotting repeats):\n"
            + "\n".join(f"- recipe {n}: {c}" for n, c in sorted((all_claims or {k: v["sets_apart"] for k, v in entries.items()}).items()))
            + "\n\nTHE ENTRIES TO CHECK:\n\n"
            + "\n\n".join(
                f"ENTRY FOR RECIPE {n}\nsummary: {entries[n]['summary']}\ntradition: {entries[n]['tradition']}\n"
                f"why changed (our guess): {entries[n]['why_changed'] or '(none)'}\n"
                f"our notes: {entries[n]['our_notes'] or '(none)'}\n"
                f"where it wobbles: {entries[n]['wobbles'] or '(nothing)'}\n"
                f"the analytics: {entries[n]['analytics'] or '(none)'}\n"
                f"what you may need: {'; '.join(k['name'] + ' (for: ' + str(k.get('from_recipe') or '') + '): ' + k['why'] for k in _tools(entries[n])) or '(none)'}\n"
                f"sets apart: {entries[n]['sets_apart']}\n"
                f"best for: {entries[n]['best_for']}\nhint: {entries[n]['hint'] or '(none)'}" for n in sorted(ask)))
    try:
        data = _call(create, operation="book_review_check", max_tokens=16000,
                     messages=[{"role": "user", "content": _content(shared, user)}], **kw)
    except Exception as e:                       # noqa: BLE001
        log(f"[BOOK-REVIEW] check call failed for {dish_label!r}: {type(e).__name__}: {str(e)[:160]}")
        data = {}
    seen = {}
    for c in data.get("checks") or []:
        try:
            seen[int(c.get("number"))] = c
        except Exception:
            continue
    for n in ask:
        c = seen.get(n)
        if not c:
            out[n] = {"ok": False, "failed": ["unchecked"], "note": "the check gave no answer for this entry"}
            continue
        failed = [k for k in CHECKS if bool(c.get(k))]
        out[n] = {"ok": not failed, "failed": failed, "note": str(c.get("note") or "").strip()[:400]}
    return out


# -------------------------------------------------------------------- one dish

# The check flags that name ONE field. A rewrite for one of these takes only that
# field from the new entry; every other field keeps its checked wording, so a fix
# cannot break what already passed. A fault not listed here (a wrong statement, a
# method walk-through, a code-guard fault) may sit anywhere: the whole entry is taken.
FAULT_FIELDS = {"tradition_wrong": ("tradition",), "guess_stated_as_fact": ("why_changed",),
                "notes_wrong": ("our_notes",), "wobble_wrong": ("wobbles",), "analytics_wrong": ("analytics",),
                "tool_wrong": ("key_tools",), "apart_claim_false": ("sets_apart",),
                "best_for_wrong": ("best_for",), "hint_wrong": ("hint",)}


def _merge_rewrite(old: dict, new: dict, failed: list) -> dict:
    if not failed or any(k not in FAULT_FIELDS for k in failed):
        return new
    take = {f for k in failed for f in FAULT_FIELDS[k]}
    return {f: (new.get(f) if f in take else old.get(f)) for f in STORED}


def _in_chunks(numbers, fn) -> dict:
    """Run `fn(chunk_of_numbers) -> dict` over the numbers a few at a time, in
    parallel, and merge the results. Parallel calls each write the prompt cache
    (a warm-up call cannot help: the API refuses max_tokens=0 with a forced tool,
    and the tool choice is part of the cached prefix); every later call reads it."""
    import concurrent.futures as cf
    nums = sorted(numbers)
    chunks = [nums[i:i + _CHUNK] for i in range(0, len(nums), _CHUNK)]
    if len(chunks) <= 1:
        return fn(nums) if nums else {}
    out = {}
    with cf.ThreadPoolExecutor(len(chunks)) as ex:
        for part in ex.map(fn, chunks):
            out.update(part or {})
    return out



def review_dish(conn: sqlite3.Connection, dish: str, *, force: bool = False, only: Optional[set] = None,
                create: Optional[Callable[..., Any]] = None, log: Callable[[str], None] = print) -> dict:
    """Write, check and store the reviews for one dish. Recipes whose stored review
    was written from the same recipe text are left alone unless `force`.
    -> {dish, recipes, written, ok, needs_review, skipped}"""
    ensure_table(conn)
    if create is None:
        import llm
        create = llm.create
    row = conn.execute("SELECT name, COALESCE(display_name, name), description FROM dishes WHERE name = ?",
                       (dish,)).fetchone()
    if not row:
        raise ValueError(f"no dish named {dish!r}")
    dish, label, about = row
    recipes = recipes_for_dish(conn, dish)
    out = {"dish": dish, "recipes": len(recipes), "written": 0, "ok": 0, "needs_review": 0, "skipped": 0}
    if not recipes:
        return out
    have = {u: (h, s) for u, h, s in conn.execute(
        "SELECT url_normalized, source_hash, status FROM recipe_reviews WHERE dish_name = ? AND method = ?",
        (dish, METHOD_ID))}
    todo = [i for i, r in enumerate(recipes, 1)
            if force or have.get(r["url"], (None, None))[0] != r["hash"] or have[r["url"]][1] != "ok"]
    if only:                       # a trial on a few recipes: positions in our ranking, 1 = top
        todo = [i for i in todo if i in only]
    out["skipped"] = len(recipes) - len(todo)
    if not todo:
        return out
    # Every recipe is always SHOWN to both calls (the comparison needs them); only
    # the entries in `todo` are written.
    about = dish_reference(conn, dish) or (about or "")
    catalog = catalog_classes(conn) or None
    def _write(nums, notes=None, earlier=None):
        if len(nums) == len(recipes) and not notes:
            got = write_entries(label, about, recipes, create=create, log=log, catalog=catalog)
        else:
            got = write_entries(label, about, recipes, create=create, log=log, catalog=catalog,
                                redo={n: (notes or {}).get(n, "to be written") for n in nums}, earlier=earlier)
        return {n: e for n, e in got.items() if n in nums}

    def _faults(what, got):
        kinds = {}
        for c in got.values():
            for k in c["failed"]:
                kinds[k] = kinds.get(k, 0) + 1
        log(f"[BOOK-REVIEW] {label} {what}: {sum(1 for c in got.values() if c['ok'])}/{len(got)} passed"
            + (f"; faults {kinds}" if kinds else ""))

    entries = _in_chunks(todo, _write)
    lost = [n for n in todo if n not in entries]
    if lost:                                     # a whole chunk can still fail after its retry: one more go
        log(f"[BOOK-REVIEW] {label}: no entry came back for {lost}; asking again")
        entries.update(_in_chunks(lost, _write))
    met = repair_entries(entries, recipes, create=create, log=log)
    if met:
        log(f"[BOOK-REVIEW] {label}: mended in code-guard repair {met}")
    by_url = {r["url"]: i for i, r in enumerate(recipes, 1)}
    claims = {by_url[u]: a for u, a in conn.execute(
        "SELECT url_normalized, sets_apart FROM recipe_reviews WHERE dish_name = ? AND method = ? AND status = 'ok'",
        (dish, METHOD_ID)) if u in by_url}
    claims.update({n: e["sets_apart"] for n, e in entries.items()})
    def _check(batch):
        return lambda nums: check_entries(label, recipes, {n: batch[n] for n in nums}, create=create, log=log,
                                          all_claims=claims, reference=about)

    checks = _in_chunks(entries, _check(entries))
    _faults("first check", checks)
    for round_no in range(1, _REWRITES + 1):
        bad = {n: (c["note"] or ", ".join(c["failed"])) for n, c in checks.items() if not c["ok"]}
        if not bad:
            break
        again = _in_chunks(bad, lambda nums: _write(nums, bad, entries))
        if not again:
            break
        for n, e in again.items():               # a fault named for one field changes only that field
            again[n] = _merge_rewrite(entries[n], e, checks[n]["failed"])
        repair_entries(again, recipes, create=create, log=log)
        claims.update({n: e["sets_apart"] for n, e in again.items()})
        rechecks = _in_chunks(again, _check(again))
        _faults(f"recheck {round_no}", rechecks)
        for n, e in again.items():
            entries[n] = e
            checks[n] = dict(rechecks.get(n) or {"ok": False, "failed": ["unchecked"], "note": ""}, rewritten=round_no)
    now = _now()
    for n, e in entries.items():
        r = recipes[n - 1]
        c = checks.get(n) or {"ok": False, "failed": ["unchecked"], "note": ""}
        status = "ok" if c["ok"] else "needs_review"
        cols = ("dish_name", "url_normalized", "recipe_title") + STORED + (
            "status", "check_json", "method", "model", "source_hash", "siblings", "created_at", "updated_at")
        vals = (dish, r["url"], r["title"]) + tuple(e[f] for f in STORED) + (
            status, json.dumps(c, ensure_ascii=False), METHOD_ID, WRITE_MODEL, r["hash"], len(recipes), now, now)
        conn.execute(
            f"INSERT INTO recipe_reviews ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(dish_name, url_normalized) DO UPDATE SET "
            + ", ".join(f"{k} = excluded.{k}" for k in cols if k not in ("dish_name", "url_normalized", "created_at")),
            vals)
        out["written"] += 1
        out["ok" if status == "ok" else "needs_review"] += 1
    conn.commit()
    log(f"[BOOK-REVIEW] {label}: {out['recipes']} recipes, {out['written']} written "
        f"({out['ok']} passed, {out['needs_review']} held back), {out['skipped']} already done")
    return out


def reviews_for_dish(conn: sqlite3.Connection, dish: str, *, shown_only: bool = True) -> dict:
    """{url_normalized: review row} for a dish. `shown_only` leaves out held-back ones."""
    ensure_table(conn)
    cols = ("url_normalized", "recipe_title") + STORED + ("status", "check_json", "method")
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM recipe_reviews WHERE dish_name = ?"
                        + (" AND status = 'ok'" if shown_only else ""), (dish,)).fetchall()
    return {r[0]: dict(zip(cols, r)) for r in rows}


# ------------------------------------------------------------------------- CLI

def _dishes(conn, chapter: Optional[str], ethnicity: Optional[str], dish: Optional[str]) -> list[str]:
    if dish:
        return [dish]
    q, p = "SELECT name FROM dishes WHERE 1=1", []
    if chapter:
        q += " AND chapter = ?"
        p.append(chapter)
    eths = [e.strip().lower() for e in (ethnicity or "").split(",") if e.strip()]
    if eths:
        q += " AND (" + " OR ".join("lower(ethnicity) LIKE ?" for _ in eths) + ")"
        p += [f"%{e}%" for e in eths]
    return [r[0] for r in conn.execute(q + " ORDER BY COALESCE(display_name, name) COLLATE NOCASE", p)]


def _our_pick(conn: sqlite3.Connection, product_class: Optional[str]) -> str:
    """' Our pick: <brand> <name>.' for the top-ranked product we hold in the tool's
    class, or '' when we have ranked none. Only OUR catalog is ever named."""
    if not product_class:
        return ""
    try:
        row = conn.execute("SELECT brand, name FROM products WHERE product_class = ? AND COALESCE(rank_score, realrank_score) IS NOT NULL "
                           "ORDER BY COALESCE(rank_score, realrank_score) DESC LIMIT 1", (product_class,)).fetchone()
    except Exception:
        row = None
    if not row:
        return ""
    brand, name = (row[0] or "").strip(), (row[1] or "").strip()
    label = name if not brand or name.lower().startswith(brand.lower()) else f"{brand} {name}"
    return f" Our pick: {label[:90]}."


_NOTE_LABELS = (("techniques", "What the dish turns on"), ("tips", "Tips"), ("landmines", "Where it goes wrong"))


def _dish_notes(conn: sqlite3.Connection, name: str) -> list[tuple[str, str]]:
    """OUR advice, held once for the dish (dishes.cook_notes), not pinned to any
    one cook's recipe: [(label, text)]."""
    try:
        raw = conn.execute("SELECT cook_notes FROM dishes WHERE name = ?", (name,)).fetchone()
        notes = json.loads((raw or [None])[0] or "{}")
    except Exception:
        return []
    out = []
    for key, label in _NOTE_LABELS:
        text = " ".join(str(x).strip() for x in (notes.get(key) or []) if str(x).strip())
        if text:
            out.append((label, text))
    return out


def export_markdown(conn: sqlite3.Connection, names: list[str], title: str) -> str:
    """The chapter as a reader would meet it: each dish, then our reviews of its
    recipes in rank order, each linking to the cook's page. Held-back reviews are
    left out and counted at the end."""
    out = [f"# {title}", "",
           "Our reviews of the best published versions of each dish. We describe and compare; for the recipe "
           "itself, follow the link to the cook's own page.", ""]
    shown = held = missing = 0
    for name in names:
        row = conn.execute("SELECT COALESCE(display_name, name), description, story FROM dishes WHERE name = ?",
                           (name,)).fetchone()
        if not row:
            continue
        label, desc, story = row
        recipes = recipes_for_dish(conn, name)
        rev = reviews_for_dish(conn, name, shown_only=False)
        out += [f"## {label}", ""]
        if desc:
            d = desc.split(": ", 1)[1] if ": " in desc[:80] else desc
            out += [d[0].upper() + d[1:], ""]
        notes = _dish_notes(conn, name)
        if notes:
            out += ["**Our cooking notes for this dish**", ""] + [f"- **{k}.** {v}" for k, v in notes] + [""]
        for r in recipes:
            v = rev.get(r["url"])
            if not v:
                missing += 1
                continue
            if v["status"] != "ok":
                held += 1
                continue
            shown += 1
            who = r["author"] or r["site"]
            where = f", {r['site']}" if r["author"] and r["site"] else ""
            out += [f"### [{r['title']}]({r['source_url']})", "",
                    f"*{who}{where}*" + (f" · our grade {r['grade']}" if r["grade"] else ""), "",
                    v["summary"], ""]
            if (v.get("tradition") or "").strip():
                out += [f"**Against tradition.** {v['tradition']}"
                        + (f" *Our guess:* {v['why_changed']}" if (v.get("why_changed") or "").strip() else ""), ""]
            if (v.get("our_notes") or "").strip():
                out += [f"**Against our notes.** {v['our_notes']}", ""]
            if (v.get("wobbles") or "").strip():
                out += [f"**Where it wobbles.** {v['wobbles']}", ""]
            if (v.get("analytics") or "").strip():
                out += [f"**The analytics.** {v['analytics']}", ""]
            tools = _tools(v)
            if tools:
                out += ["**What you may need.** " + " ".join(
                    f"*{k['name']}:* {k['why']}" + _our_pick(conn, k.get("product_class")) for k in tools), ""]
            out += [f"**What sets it apart.** {v['sets_apart']}", "",
                    f"**Best for.** {v['best_for']}", ""]
            if (v["hint"] or "").strip():
                out += [f"**The cook's tip.** {v['hint']}", ""]
    out += ["---", "",
            f"{shown} reviews shown. {held} written but held back because they did not pass the check; "
            f"{missing} recipes not yet reviewed."]
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    import concurrent.futures as cf
    import os
    ap = argparse.ArgumentParser(description="Write and check our reviews of a dish's recipes.")
    ap.add_argument("--chapter")
    ap.add_argument("--ethnicity")
    ap.add_argument("--dish")
    ap.add_argument("--force", action="store_true", help="rewrite reviews that already passed")
    ap.add_argument("--ranks", help="review only these positions in our ranking, e.g. 1,3,5 (a trial on a few recipes)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--export", help="write the chapter to this markdown file and review nothing")
    ap.add_argument("--title", default=None)
    a = ap.parse_args(argv)
    from input.pipeline import acquisition
    from input.pipeline.db import connect
    conn = connect(acquisition.DB_PATH)
    ensure_table(conn)
    conn.commit()
    names = _dishes(conn, a.chapter, a.ethnicity, a.dish)
    if not names:
        print("no dish matches")
        return 1
    if a.export:
        text = export_markdown(conn, names, a.title or " ".join(x for x in (a.ethnicity, a.chapter or a.dish) if x))
        os.makedirs(os.path.dirname(os.path.abspath(a.export)), exist_ok=True)
        open(a.export, "w", encoding="utf-8").write(text)
        print(f"wrote {a.export}")
        return 0

    def one(name):
        c = connect(acquisition.DB_PATH)
        try:
            return review_dish(c, name, force=a.force,
                               only={int(x) for x in a.ranks.split(",") if x.strip()} if a.ranks else None)
        except Exception as e:                    # noqa: BLE001 - one dish must not stop the chapter
            print(f"[BOOK-REVIEW] {name!r} failed: {type(e).__name__}: {e}")
            return {"dish": name, "recipes": 0, "written": 0, "ok": 0, "needs_review": 0, "skipped": 0, "error": str(e)}
        finally:
            c.close()

    with cf.ThreadPoolExecutor(max(1, a.workers)) as ex:
        results = list(ex.map(one, names))
    tot = {k: sum(r.get(k, 0) for r in results) for k in ("recipes", "written", "ok", "needs_review", "skipped")}
    print(f"[BOOK-REVIEW] DONE {len(names)} dishes: {tot['recipes']} recipes, {tot['written']} written, "
          f"{tot['ok']} passed, {tot['needs_review']} held back, {tot['skipped']} already done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
