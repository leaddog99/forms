"""Our review of each recipe under a dish: what it is, what sets it apart, who it
suits, and a hint. Written in OUR words; never a reprint.

Why (curator, 2026-11-28): "we are a search engine... and also a review site". The
end product is a cookbook of the best published versions of each dish that does not
reprint them: "we could summarize the recipe in our own language and not tease the
ingredients/methods". The reader gets our description and judgement and clicks
through to the cook's own page for the recipe itself.

How one dish is reviewed:

  1. WRITE. One model call sees all of the dish's recipes together, so each entry
     can say what that version does that the others do not. Rules in the prompt: own
     words; no quantities, temperatures or times; no order of work; nothing the
     recipe text does not support.
  2. GUARDS (code). An entry containing a number or a counted amount ("two eggs",
     "a cup of"), one over its word limit, or one claiming to be "the only" version
     fails without asking a model.
  3. CHECK. A SEPARATE model call reads each entry against its recipe and looks for
     five faults: a statement the recipe does not support; a summary that follows
     the method in order; a "sets it apart" claim that is untrue, widely shared or
     repeated by another entry; a "best for" that contradicts the recipe; a hint
     whose advice or reasoning the recipe does not itself give. A second opinion, like the video method check.
  4. One REWRITE of the entries that failed, with the checker's notes; then checked
     again. An entry that still fails is stored as `needs_review` and is not shown.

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

METHOD_ID = "book_review_v2"
WRITE_MODEL = "claude-sonnet-4-6"
CHECK_MODEL = "claude-sonnet-4-6"
FIELDS = ("summary", "sets_apart", "best_for", "hint")
_MAX_RECIPES = 20                 # per call; a dish keeps at most 20
_MAX_STEP_CHARS = 500
_MAX_STEPS = 30
_MAX_INGREDIENTS = 45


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


def recipes_for_dish(conn: sqlite3.Connection, dish: str) -> list[dict]:
    """The dish's kept web recipes, best first, as the review reads them."""
    rows = conn.execute(
        "SELECT url_normalized, data FROM master_recipes "
        "WHERE json_extract(data, '$._master.dish') = ? AND json_extract(data, '$._master.kind') = 'top' "
        "ORDER BY CAST(json_extract(data, '$._master.rank') AS INTEGER)", (dish,)).fetchall()
    out = []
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
            "grade": ((d.get("_master") or {}).get("exceptionalism") or {}).get("grade"),
            "rank": (d.get("_master") or {}).get("rank"),
            "hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        })
    return out[:_MAX_RECIPES]


def _recipe_block(n: int, r: dict) -> str:
    return (f"RECIPE {n}: {r['title']}\nBy: {r['author'] or 'not stated'} ({r['site']})\n"
            f"Total time as published: {r['total_time'] or 'not stated'}   Yield: {r['yield'] or 'not stated'}\n"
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

WORD_LIMITS = {"summary": 40, "sets_apart": 32, "best_for": 14, "hint": 30}
_ABSOLUTE = re.compile(r"\b(?:the only|only (?:version|recipe|one)|no other|none of the other|unique|uniquely|"
                       r"unlike any|alone among|nowhere else)\b", re.I)


def style_fault(entry: dict) -> Optional[str]:
    """Why an entry breaks the house form, or None: too long, or an absolute claim
    ("the only version") that one overlooked recipe would make false."""
    for f, limit in WORD_LIMITS.items():
        n = len((entry.get(f) or "").split())
        if n > limit:
            return f"'{f.replace('_', ' ')}' is {n} words; the limit is {limit}. Cut it, do not cram"
    for f in FIELDS:
        m = _ABSOLUTE.search(entry.get(f) or "")
        if m:
            return (f"it says {m.group(0)!r}; never claim a version is the only one. "
                    "Say 'unusually here' or 'unlike most versions here'")
    return None


# --------------------------------------------------------------------- writing

_ENTRY = {"type": "object", "properties": {
    "number": {"type": "integer"},
    "summary": {"type": "string", "description": "ONE sentence, at most 35 words: what kind of version this is and the two or three choices that define it. Not the method."},
    "sets_apart": {"type": "string", "description": "ONE sentence, at most 28 words: one thing this version does that most of the others given do not."},
    "best_for": {"type": "string", "description": "A phrase of at most 12 words: the cook or the occasion it suits."},
    "hint": {"type": "string", "description": "ONE sentence, at most 25 words: a piece of advice the recipe itself gives, in our words."}},
    "required": ["number", "summary", "sets_apart", "best_for", "hint"]}
_WRITE_TOOL = {"name": "report_entries", "description": "The review entries for these recipes.",
               "input_schema": {"type": "object", "properties": {"entries": {"type": "array", "items": _ENTRY}},
                                "required": ["entries"]}}

_WRITE_SYSTEM = (
    "You write review entries for a cookbook that NEVER reprints a recipe. It describes and compares the best "
    "published versions of a dish and sends the reader to the cook's own page for the recipe. You are given "
    "several recipes for ONE dish and write one entry for each, in your own words.\n\n"
    "WHAT AN ENTRY IS FOR. A reader choosing between these versions should learn, at a glance, what kind of "
    "version each is and the choice that makes it different. An entry is a short review, not instructions and "
    "not a précis of the method. Short is the point: a reader will scan several of these under one dish.\n\n"
    "HARD RULES.\n"
    "1. Our own words. Never lift a phrase from the recipe.\n"
    "2. No numbers and no amounts of any kind: no quantities, counts, temperatures, times or durations, pan "
    "sizes or yields.\n"
    "3. No order of work. The summary must NOT follow the cooking from one stage to the next. Do not use "
    "'before', 'then', 'after', 'once', 'until', 'finally' to chain stages. State the kind of version and its "
    "defining choices as facts about the dish: 'A spare version with no garlic or lemon in the purée, rich in "
    "olive oil' is right; 'oil goes in during cooking, then more at blending, and the peas are simmered until "
    "thick before being processed' is a method and is wrong.\n"
    "4. Only what the recipe text supports. Get each detail exactly right: which ingredient goes into which "
    "component, whether something is in the dish or served beside it, whether it is optional. If you are not "
    "sure of a detail, leave it out.\n"
    "5. 'sets_apart': first look through ALL the other recipes for the same thing. It must be true of this "
    "recipe and of few of the others. Never write 'the only', 'no other', 'unique' or the like; write 'unusually "
    "here' or 'unlike most versions here'. Do not give two recipes the same sets-apart point. If nothing sets a "
    "version apart, say it is a straightforward version and what makes it dependable.\n"
    "6. 'best_for' must fit the recipe as written: never call a long or involved recipe quick or weeknight.\n"
    "7. 'hint' passes on advice THE RECIPE ITSELF GIVES (a warning, a tip, a note), in our words. Do not add "
    "advice of your own, and do not add a reason or explanation the recipe does not state. If the recipe gives "
    "no advice, point to the choice in it that most needs care, without inventing why.\n"
    "8. Plain, specific, confident prose. No hype (best, ultimate, perfect, delicious, amazing). Name the cook "
    "when one is stated, otherwise the site, once, in the summary. No exclamation marks.\n"
    "9. Keep to the length given for each field. One sentence each.")


def _call(create, **kw):
    resp = create(**kw)
    return next((b.input for b in resp.content if getattr(b, "type", None) == "tool_use"), None) or {}


def write_entries(dish_label: str, about: str, recipes: list[dict], *, create: Callable[..., Any],
                  redo: Optional[dict] = None, log: Callable[[str], None] = print) -> dict:
    """-> {number: {summary, sets_apart, best_for, hint}}. `redo` = {number: note}
    asks for only those entries again, with why each failed."""
    user = (f"DISH: {dish_label}\nABOUT THE DISH: {about or '(no description)'}\n\n"
            + "\n\n".join(_recipe_block(i, r) for i, r in enumerate(recipes, 1)))
    if redo:
        user += ("\n\nWRITE ENTRIES ONLY FOR THESE RECIPES. Each was written before and rejected; the reason is "
                 "given. Fix exactly that and keep every rule:\n"
                 + "\n".join(f"- RECIPE {n}: {why}" for n, why in sorted(redo.items())))
    try:
        data = _call(create, operation="book_review_write", model=WRITE_MODEL, max_tokens=9000,
                     system=_WRITE_SYSTEM, tools=[_WRITE_TOOL],
                     tool_choice={"type": "tool", "name": "report_entries"},
                     messages=[{"role": "user", "content": user}])
    except Exception as e:                       # noqa: BLE001 - a failed call writes nothing
        log(f"[BOOK-REVIEW] write call failed for {dish_label!r}: {type(e).__name__}: {str(e)[:160]}")
        return {}
    out = {}
    for e in data.get("entries") or []:
        try:
            n = int(e.get("number"))
        except Exception:
            continue
        if 1 <= n <= len(recipes) and all(str(e.get(f) or "").strip() for f in FIELDS):
            out[n] = {f: str(e[f]).strip() for f in FIELDS}
    return out


# -------------------------------------------------------------------- checking

_CHECK_TOOL = {"name": "report_checks", "description": "The check of each review entry against its recipe.",
               "input_schema": {"type": "object", "properties": {"checks": {"type": "array", "items": {
                   "type": "object", "properties": {
                       "number": {"type": "integer"},
                       "reasoning": {"type": "string", "description": "Work through the entry's statements against the recipe, briefly, BEFORE answering."},
                       "wrong_statement": {"type": "boolean", "description": "FAULT: the summary or sets-apart states something this recipe's text contradicts or does not support."},
                       "reads_as_method": {"type": "boolean", "description": "FAULT: the summary follows the cooking through two or more stages in order."},
                       "apart_claim_false": {"type": "boolean", "description": "FAULT: the sets-apart claim is untrue of this recipe, is shared by several other recipes, or repeats another entry's claim."},
                       "best_for_wrong": {"type": "boolean", "description": "FAULT: the best-for phrase contradicts the recipe as written."},
                       "hint_not_from_recipe": {"type": "boolean", "description": "FAULT: the hint gives advice, or a reason for it, that this recipe does not itself state."},
                       "note": {"type": "string", "description": "When any fault is true: quote the statement at fault and say what the recipe actually does, in one or two sentences. Empty when there is no fault."}},
                   "required": ["number", "reasoning", "wrong_statement", "reads_as_method", "apart_claim_false",
                                "best_for_wrong", "hint_not_from_recipe", "note"]}}},
                   "required": ["checks"]}}

_CHECK_SYSTEM = (
    "You are the second reader for a cookbook that reviews published recipes and never reprints them. Another "
    "writer produced a short review entry for each of several recipes for one dish. Check each entry against the "
    "recipe it describes. This book's standing rests on being accurate about other cooks' work: a wrong claim "
    "about a named cook's recipe is worse than a dull entry. But do not invent faults: an entry that is accurate "
    "and reads as a review has NO fault, and every flag is then false.\n\n"
    "Each flag is a FAULT; true means something is wrong. Reason first, then answer.\n"
    "- wrong_statement: true if any statement of fact in the summary or sets-apart (an ingredient named, a "
    "technique, which component something goes into, what is or is not included, what is optional) is "
    "contradicted by or absent from that recipe. A fair paraphrase is not a fault.\n"
    "- reads_as_method: true if the summary walks through the cooking in order across two or more stages (this "
    "is cooked, then that is added, then it is blended), so that it works as a condensed method. Naming the "
    "cook's choices, ingredients and techniques as facts about the version is what a review does and is NOT a "
    "fault.\n"
    "- apart_claim_false: true if the sets-apart sentence is untrue of this recipe; or if three or more of the "
    "other recipes shown do the same thing; or if another entry in the list of ALL SETS-APART CLAIMS makes "
    "essentially the same claim (then neither is distinctive: fault both).\n"
    "- best_for_wrong: true if it calls a long or involved recipe quick, or otherwise contradicts the recipe.\n"
    "- hint_not_from_recipe: true if the hint's advice is not something this recipe says (in its method, notes "
    "or ingredient remarks), or if it attaches a reason or explanation the recipe does not give. Advice that "
    "restates the recipe's own instruction or warning is fine.\n"
    "In 'note', quote the statement at fault and state the fact.")

CHECKS = ("wrong_statement", "reads_as_method", "apart_claim_false", "best_for_wrong", "hint_not_from_recipe")


def check_entries(dish_label: str, recipes: list[dict], entries: dict, *, create: Callable[..., Any],
                  log: Callable[[str], None] = print, all_claims: Optional[dict] = None) -> dict:
    """-> {number: {ok, failed: [...], note}} for each entry given. The leak guard
    runs first, in code; an entry that leaks is failed without asking the model.
    A check that could not be run fails the entry: an unchecked review is not shown."""
    out = {}
    for n, e in entries.items():
        r = recipes[n - 1]
        names = (r.get("author"), r.get("site"), r.get("title"), r.get("host"))
        why = next((w for w in (leak(e[f], names) for f in FIELDS) if w), None)
        if why:
            out[n] = {"ok": False, "failed": ["leak"], "note": f"it states {why}; entries carry no numbers or amounts"}
            continue
        why = style_fault(e)
        if why:
            out[n] = {"ok": False, "failed": ["style"], "note": why}
    ask = [n for n in entries if n not in out]
    if not ask:
        return out
    user = (f"DISH: {dish_label}\n\nTHE RECIPES:\n\n"
            + "\n\n".join(_recipe_block(i, r) for i, r in enumerate(recipes, 1))
            + "\n\nALL SETS-APART CLAIMS (every entry for this dish, for spotting repeats):\n"
            + "\n".join(f"- recipe {n}: {c}" for n, c in sorted((all_claims or {k: v["sets_apart"] for k, v in entries.items()}).items()))
            + "\n\nTHE ENTRIES TO CHECK:\n\n"
            + "\n\n".join(f"ENTRY FOR RECIPE {n}\nsummary: {entries[n]['summary']}\nsets apart: {entries[n]['sets_apart']}\n"
                          f"best for: {entries[n]['best_for']}\nhint: {entries[n]['hint']}" for n in sorted(ask)))
    try:
        data = _call(create, operation="book_review_check", model=CHECK_MODEL, max_tokens=12000,
                     system=_CHECK_SYSTEM, tools=[_CHECK_TOOL],
                     tool_choice={"type": "tool", "name": "report_checks"},
                     messages=[{"role": "user", "content": user}])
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

def review_dish(conn: sqlite3.Connection, dish: str, *, force: bool = False,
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
    out["skipped"] = len(recipes) - len(todo)
    if not todo:
        return out
    # Every recipe is always SHOWN to both calls (the comparison needs them); only
    # the entries in `todo` are written.
    first = None if len(todo) == len(recipes) else {n: "not yet written, or its recipe changed" for n in todo}
    entries = write_entries(label, about or "", recipes, create=create, redo=first, log=log)
    entries = {n: e for n, e in entries.items() if n in todo}
    by_url = {r["url"]: i for i, r in enumerate(recipes, 1)}
    claims = {by_url[u]: a for u, a in conn.execute(
        "SELECT url_normalized, sets_apart FROM recipe_reviews WHERE dish_name = ? AND method = ? AND status = 'ok'",
        (dish, METHOD_ID)) if u in by_url}
    claims.update({n: e["sets_apart"] for n, e in entries.items()})
    checks = check_entries(label, recipes, entries, create=create, log=log, all_claims=claims) if entries else {}
    bad = {n: (c["note"] or ", ".join(c["failed"])) for n, c in checks.items() if not c["ok"]}
    if bad:
        again = write_entries(label, about or "", recipes, create=create, redo=bad, log=log)
        again = {n: e for n, e in again.items() if n in bad}
        if again:
            claims.update({n: e["sets_apart"] for n, e in again.items()})
            rechecks = check_entries(label, recipes, again, create=create, log=log, all_claims=claims)
            for n, e in again.items():
                entries[n] = e
                checks[n] = dict(rechecks.get(n) or {"ok": False, "failed": ["unchecked"], "note": ""}, rewritten=True)
    now = _now()
    for n, e in entries.items():
        r = recipes[n - 1]
        c = checks.get(n) or {"ok": False, "failed": ["unchecked"], "note": ""}
        status = "ok" if c["ok"] else "needs_review"
        conn.execute(
            "INSERT INTO recipe_reviews (dish_name, url_normalized, recipe_title, summary, sets_apart, best_for, hint, "
            "status, check_json, method, model, source_hash, siblings, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(dish_name, url_normalized) DO UPDATE SET recipe_title=excluded.recipe_title, "
            "summary=excluded.summary, sets_apart=excluded.sets_apart, best_for=excluded.best_for, hint=excluded.hint, "
            "status=excluded.status, check_json=excluded.check_json, method=excluded.method, model=excluded.model, "
            "source_hash=excluded.source_hash, siblings=excluded.siblings, updated_at=excluded.updated_at",
            (dish, r["url"], r["title"], e["summary"], e["sets_apart"], e["best_for"], e["hint"], status,
             json.dumps(c, ensure_ascii=False), METHOD_ID, WRITE_MODEL, r["hash"], len(recipes), now, now))
        out["written"] += 1
        out["ok" if status == "ok" else "needs_review"] += 1
    conn.commit()
    log(f"[BOOK-REVIEW] {label}: {out['recipes']} recipes, {out['written']} written "
        f"({out['ok']} passed, {out['needs_review']} held back), {out['skipped']} already done")
    return out


def reviews_for_dish(conn: sqlite3.Connection, dish: str, *, shown_only: bool = True) -> dict:
    """{url_normalized: review row} for a dish. `shown_only` leaves out held-back ones."""
    ensure_table(conn)
    cols = ("url_normalized", "recipe_title", "summary", "sets_apart", "best_for", "hint", "status", "check_json")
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
                    v["summary"], "",
                    f"**What sets it apart.** {v['sets_apart']}", "",
                    f"**Best for.** {v['best_for']}", "",
                    f"**Our hint.** {v['hint']}", ""]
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
            return review_dish(c, name, force=a.force)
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
