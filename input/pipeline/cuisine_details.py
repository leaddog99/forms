"""cuisine_details.py - a cuisine's details, in OUR OWN WORDS, drafted from its Wikipedia article.

Curator 2026-12-03: "expand the list to include some details that we can use directly in
our 'cookbook' descriptions at both the top and regional levels.. the wiki has lots of
useful info we should capture".

ONE grounded call per cuisine: the article's plain text (MediaWiki API, the revision id
kept) plus where the cuisine sits (its main parent, its sub-cuisines), returned through a
forced tool call as the DETAIL_FIELDS of input/pipeline/cuisines.py. Wikipedia text is
CC BY-SA: the prompt asks for our own sentences, never copied ones, and the editor shows
the article as the source.

Same rule as dish_story: fill what is blank, never overwrite what a curator wrote,
stamp the source. `draft()` saves nothing (the editor's Draft button fills the form; a
Save makes it the curator's). `fill()` writes with source 'enrich' unless a curator has
written the details. Spend is journaled under operation "cuisine_details".

    python -m input.pipeline.cuisine_details --keys greek,cretan          # dry run: show the draft
    python -m input.pipeline.cuisine_details --keys greek,cretan --apply
    python -m input.pipeline.cuisine_details --with-dishes --apply        # every cuisine some dish links to,
                                                                           # with its parents and sub-cuisines
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse
import urllib.request
from typing import Optional

from input.pipeline import cuisines as C

OPERATION = "cuisine_details"
DEFAULT_MODEL = "claude-sonnet-5"
API = "https://en.wikipedia.org/w/api.php"
UA = "BCC-cuisine-details/1.0 (cookbook research)"
ARTICLE_CAP = 40000           # characters of article text sent to the model


def _model() -> str:
    try:
        from input.pipeline import system_config as cfg
        return str(cfg.get_setting("cuisine_writer_model", DEFAULT_MODEL) or DEFAULT_MODEL)
    except Exception:
        return DEFAULT_MODEL


def fetch_article(title: str) -> Optional[dict]:
    """{title, revid, text, url} for a Wikipedia article (redirects followed; a '#Section'
    title fetches the whole page), or None when there is no such article."""
    page = (title or "").split("#")[0].strip()
    if not page:
        return None
    q = urllib.parse.urlencode({"action": "query", "prop": "extracts|revisions", "explaintext": 1,
                                "rvprop": "ids", "redirects": 1, "titles": page,
                                "format": "json", "formatversion": 2})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    pages = (d.get("query") or {}).get("pages") or []
    if not pages or pages[0].get("missing"):
        return None
    p = pages[0]
    text = p.get("extract") or ""
    # Drop the reference-ish tail sections: they carry no cooking.
    text = re.split(r"\n==+\s*(See also|References|Notes|Further reading|External links|Bibliography)\s*==+",
                    text)[0]
    revid = ((p.get("revisions") or [{}])[0]).get("revid")
    return {"title": p.get("title"), "revid": revid, "text": text.strip(),
            "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(p.get("title", "").replace(" ", "_"))}


_PROSE = lambda words, what: {"type": "string", "description": f"{what} {words}. Connected sentences, "  # noqa: E731
                              "no bullets, no headings, no line breaks except a blank line between paragraphs."}
_LIST = lambda what: {"type": "string", "description": f"{what} One item per line, short (1-5 words each), "  # noqa: E731
                      "most characteristic first. No numbering, no commentary."}
_TOOL = {
    "name": "submit_cuisine_details",
    "description": "Submit the cuisine's details, in your own words.",
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": list(C.DETAIL_FIELDS),
        "properties": {
            "summary": _PROSE("30-50 words", "Two sentences a reader sees first: what this cuisine is and its most "
                                             "interesting true characteristic."),
            "overview": _PROSE("170-260 words in two or three paragraphs",
                               "The introduction to this cuisine's chapter of a cookbook."),
            "sets_apart": _PROSE("50-100 words", "What distinguishes it. For a regional or diaspora cuisine: how it "
                                                 "differs from its parent cuisine. For a group: what its members share. "
                                                 "Otherwise: how it differs from its neighbours."),
            "history": _PROSE("80-160 words", "How it came to be: the periods, peoples, trade and events that shaped it."),
            "how_people_eat": _PROSE("50-110 words", "Meals, courses, sharing customs, festival and religious-calendar "
                                                     "food, where people eat. Empty string if the article says nothing."),
            "key_ingredients": _LIST("8-15 defining ingredients."),
            "techniques": _LIST("3-8 characteristic techniques or methods. Empty if the article names none."),
            "signature_dishes": _LIST("6-15 signature dishes, by their usual English-language names "
                                      "(the original name in brackets only if the English is not standard)."),
            "influences": _LIST("The cuisines or cultures that shaped it, as cuisine names ('Ottoman', 'Venetian')."),
        },
    },
}


def build_prompt(cuisine: dict, article: dict, parent: Optional[dict], subs: list[str]) -> str:
    where = []
    if cuisine.get("kind") == "group":
        where.append(f"{cuisine['name']} is a GROUP of cuisines, not a single one"
                     + (f": {', '.join(subs[:25])}." if subs else "."))
    elif parent:
        where.append(f"{cuisine['name']} is a regional or diaspora cuisine within {parent['name']} cuisine; "
                     f"write it as such, and say how it differs from {parent['name']} cooking as a whole.")
    if subs and cuisine.get("kind") != "group":
        where.append(f"Its own regional or related cuisines include: {', '.join(subs[:25])}.")
    return f"""You are writing reference details about {cuisine['name']} cuisine for a cookbook publisher. Readers
are home cooks; the text will introduce this cuisine's chapters and be read by people deciding
what to cook.

{' '.join(where)}

GROUND EVERY CLAIM in the Wikipedia article below. Do not add facts it does not contain. If the
article is thin on a field, write less, or leave that field an empty string: an empty field is
better than an invented one.

NEVER MENTION THE SOURCE: no "the article", "Wikipedia", "the account", "sources say", no hedges
about what the text does or does not cover, and never describe how the article is organised. Write
as a reference that simply knows.

WRITE IN YOUR OWN WORDS. Never copy a sentence or a distinctive phrase from the article; restate
the facts freshly. (The article is licensed CC BY-SA; our text must be our own.)

VOICE. Informed, specific and warm, like a well-travelled cook explaining a cuisine to a friend.
Lead with the most interesting true thing, not a definition. Every sentence must carry a fact
specific to THIS cuisine; if a sentence could describe another cuisine, cut it.

NOT ALLOWED: "rich tapestry", "melting pot", "vibrant", "beloved", "humble", "a testament to",
"elevate", "bursting with flavor", "something for everyone", "whether you're ... or ...",
rhetorical questions, exclamation marks, telling the reader how they will feel, an opening that
defines the cuisine by its name, a closing that sums up or invites the reader to try it, lists of
three adjectives.

=== WIKIPEDIA: {article['title']} (revision {article.get('revid')}) ===
{article['text'][:ARTICLE_CAP]}
=== END ==="""


def _lines(v) -> list[str]:
    if isinstance(v, list):
        items = v
    else:
        items = re.split(r"\n|;", str(v or ""))
    out = []
    for i in items:
        s = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", str(i)).strip().strip(",")
        if s and s.lower() not in {x.lower() for x in out}:
            out.append(s)
    return out


def draft(conn: sqlite3.Connection, key: str) -> dict:
    """Run the call; -> {details: {...}, source: {title, revid, url}, model}. Saves nothing.
    Raises LookupError (no cuisine / no article) or RuntimeError (unusable reply)."""
    import llm
    c = C.get(conn, key)
    if c is None:
        raise LookupError(f"no cuisine {key!r}")
    title = c.get("wikipedia_title") or f"{c['name']} cuisine"
    article = fetch_article(title)
    if article is None or len(article["text"]) < 400:
        raise LookupError(f"no usable Wikipedia article for {c['name']!r} (looked for {title!r}); "
                          f"set its Wikipedia title in the editor")
    path = C.primary_path(conn, key)
    parent = C.get(conn, path[1]["key"]) if len(path) > 1 else None
    subs = [k["name"] for k in C.children(conn, key)]
    model = _model()
    llm.enter(recipe_id=f"cuisine:{key}", user_id=0)
    msg = llm.create(operation=OPERATION, model=model, max_tokens=4000,
                     messages=[{"role": "user", "content": build_prompt(c, article, parent, subs)}],
                     tools=[_TOOL], tool_choice={"type": "tool", "name": _TOOL["name"]})
    llm.flush()          # journal the spend now: a CLI run has no request exit to flush it
    out = next((b.input for b in msg.content
                if getattr(b, "type", None) == "tool_use" and b.name == _TOOL["name"]), None)
    if not isinstance(out, dict):
        raise RuntimeError("model reply unusable (no submit_cuisine_details call); run again")
    details = {}
    for f in C.DETAIL_PROSE:
        details[f] = re.sub(r"</?\w+[^>]*>", "", str(out.get(f) or "")).strip()
    for f in C.DETAIL_LISTS:
        details[f] = _lines(out.get(f))
    if not details.get("overview") and not details.get("summary"):
        raise RuntimeError("model returned no overview or summary; run again")
    return {"details": details, "model": model,
            "source": {"title": article["title"], "revid": article["revid"], "url": article["url"]}}


def fill(conn: sqlite3.Connection, key: str, *, force: bool = False) -> str:
    """Draft and store with source 'enrich'. Never replaces details a curator saved.
    `force` redrafts details this module wrote. -> 'written' | 'kept-curator' | 'kept'."""
    c = C.get(conn, key)
    if c is None:
        raise LookupError(f"no cuisine {key!r}")
    if c.get("details_source") == C.SOURCE_CURATOR:
        return "kept-curator"
    if (c.get("overview") or c.get("summary")) and not force:
        return "kept"
    d = draft(conn, key)
    C.write_details(conn, key, d["details"], source=C.SOURCE_ENRICH, model=d["model"], revid=d["source"]["revid"])
    if d["source"]["title"] and d["source"]["title"] != c.get("wikipedia_title"):
        conn.execute("UPDATE cuisines SET wikipedia_title = ? WHERE key = ?", (d["source"]["title"], key))
        conn.commit()
    return "written"


def with_dishes(conn: sqlite3.Connection) -> list[str]:
    """Every cuisine some dish is linked to, plus its primary ancestors and its sub-cuisines:
    the ones a cookbook can use today."""
    C.ensure_tables(conn)
    keys = {r[0] for r in conn.execute("SELECT DISTINCT cuisine_key FROM cuisine_links WHERE entity_type = 'dish'")}
    out = set()
    for k in keys:
        out.update(p["key"] for p in C.primary_path(conn, k))
        c = C.get(conn, k)
        if c and c["kind"] == "cuisine":
            out.update(x["key"] for x in C.children(conn, k))
    return sorted(out)


def main():
    import argparse
    import os
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keys", default="", help="comma-separated cuisine keys")
    ap.add_argument("--with-dishes", action="store_true", help="every cuisine a dish links to, its parents and subs")
    ap.add_argument("--apply", action="store_true", help="store the drafts (otherwise print them)")
    ap.add_argument("--force", action="store_true", help="redraft details this module wrote before")
    ap.add_argument("--db", default=os.environ.get("BCC_DB", "recipes.db"))
    args = ap.parse_args()
    from input.pipeline.db import connect as _db_connect
    conn = _db_connect(args.db, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    if args.with_dishes:
        keys = sorted(set(keys) | set(with_dishes(conn)))
    print(f"{len(keys)} cuisine(s)")
    tally: dict = {}
    for i, k in enumerate(keys, 1):
        try:
            if args.apply:
                r = fill(conn, k, force=args.force)
            else:
                d = draft(conn, k)
                print(json.dumps(d, ensure_ascii=False, indent=2))
                r = "drafted"
        except Exception as e:  # noqa: BLE001 - one bad article must not stop the batch
            r = f"failed: {str(e)[:120]}"
        tally[r.split(":")[0]] = tally.get(r.split(":")[0], 0) + 1
        print(f"[{i}/{len(keys)}] {k}: {r}", flush=True)
    print(tally)


if __name__ == "__main__":
    main()
