"""book_page.py — the data behind one dish page of the book (forms/book-dish.html).

ONE TEMPLATE, ANY DISH. The page is a static file; this module builds its JSON
from what we already hold: the dish row (description, story, cook notes), the
ranked recipes (the same ledger order /dishes/{name}/top-recipes uses), our
reviews (`recipe_reviews`), the cooks (`chefs`) and the sites (`domains`).

TWO READERS, DECIDED HERE AND NOT IN THE BROWSER. A subscriber gets the whole
page. Everyone else gets the TEASER: enough to know what the page holds and why
it is worth having, none of the reviews themselves. The cut is made on the
server, field by field, because a teaser enforced in the browser still ships the
locked text to anyone who opens the network tab (docs/public-recipe-pages.md
§13). What the teaser holds is `TEASER_*` below; change the cut there.

What is ALWAYS public, because it is what a search engine with benefits gives
away (curator, 2026-11-28: "we are a search engine with benefits"): the dish,
its description, the opening of its story, what the dish turns on, and the
ranked list itself — rank, title, cook, site, the readers' rating,
the page image and the link out. Sending readers to the publisher is the
relationship, never a locked feature.

What is for subscribers: the rest of the story, our tips and where the dish
goes wrong, every review section, the cook's biography, tools worth having.
One line of each review (`sets_apart`) stays public as the hook: it says what
this version does differently, which is the question a searcher came with.

Not built here: server-rendered HTML and markup for search engines. The site is
no-indexed on purpose until the public-pages plan's P3; see the doc.
"""
from __future__ import annotations

import json
import re
from input.pipeline import db as db_lib
from typing import Optional
from urllib.parse import urlparse

from input.pipeline import chefs as chefs_lib
from input.pipeline import tbotb_rating
from input.pipeline.book_media import local_url
from input.pipeline.chapters import load_score_cuts
from intake.capture_sources import is_video_page

# Tiers that read the whole book. `users.subscription_tier` holds 'Free' |
# 'Premium' | 'Admin' | NULL today (see _AUTO_ENRICH_TIERS in save_recipe_api.py
# for the same column). Staff always read everything.
FULL_TIERS: frozenset[str] = frozenset({"premium", "admin"})

# How many sentences of the dish story a visitor sees.
TEASER_STORY_SENTENCES = 2

# How many of the ranked versions a visitor sees (curator 2026-12-02: "the
# public are getting way too much"). The rest are counted, never listed.
TEASER_RECIPES = 2
# ...and the next few are SHOWN UNDER THE HAZE (curator 2026-12-02: the haze
# should cover the real recipes 3 and 4, not placeholders). Card face only -
# title, cook, site, rating, page image - with no link out and nothing
# of the review. A reader of the page source can read these few; that is the
# trade the curator chose. The rest stay counted, never listed.
TEASER_HAZED = 2
HAZED_FIELDS = ("rank", "title", "author", "site", "site_icon", "rating", "page_image", "photo", "scores",
                "snippet", "snippet_from")

# Review fields, in reading order. Our reviews are for members only (curator
# 2026-12-02), so no review text is in the teaser, not even the one-line hook.
REVIEW_FIELDS = ("summary", "tradition", "why_changed", "our_notes", "wobbles",
                 "best_for", "hint", "analytics", "key_tools")
TEASER_REVIEW_FIELDS: tuple = ()
# ...except ONE sample (curator 2026-12-02): the first reviewed version a visitor
# can see opens a representative review - the opening sentences of our summary,
# then the rest hazed. The hazed part is drawn from placeholders in the browser;
# its text is never sent.
TEASER_PREVIEW_SENTENCES = 2
# For now the sample is the WHOLE review, cook's bio included (curator
# 2026-12-02, "for now"). False goes back to the opening-plus-haze sample.
TEASER_SAMPLE_FULL = True
# The list shows the opening of our summary under each version a reader can open
# the review of (clamped to two lines in the browser, ending "more...").
SNIPPET_SENTENCES = 3
# Every card carries a two-line opening (curator 2026-12-02: "it should be for
# all of them"). Where the review is members-only, a visitor gets just its
# first SNIPPET_LOCKED_SENTENCES; where we have no review, the publisher's own
# description stands in (snippet_from = "publisher").
SNIPPET_LOCKED_SENTENCES = 2
_PUBLISHER_JUNK = re.compile(r"(recipe video above|jump to recipe|print recipe|scroll down)[^.!?]*[.!?]?\s*", re.I)


def can_read_full(user: Optional[dict], is_staff) -> bool:
    """Staff, or a user whose tier is in FULL_TIERS. Anonymous = teaser."""
    if not user:
        return False
    if is_staff(user):
        return True
    return (user.get("subscription_tier") or "").strip().lower() in FULL_TIERS


# ------------------------------------------------------------------ helpers

def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _domain_row(conn: db_lib.Connection, host: str, cache: dict) -> dict:
    """The `domains` row for a host: the full host first (that is the table's
    grain), then each parent (cooking.nytimes.com -> nytimes.com)."""
    if host in cache:
        return cache[host]
    found: dict = {}
    parts = host.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        row = conn.execute(
            "SELECT display_name, logo_url FROM domains WHERE domain = ?", (cand,)
        ).fetchone()
        if row:
            found = {"display_name": row[0] or "", "logo_url": row[1] or ""}
            break
    cache[host] = found
    return found


def _author(d: dict) -> str:
    a = d.get("author")
    if isinstance(a, list):
        a = a[0] if a else None
    name = a.get("name") if isinstance(a, dict) else a
    name = str(name or "").strip()
    if not name:
        name = str(((d.get("_source") or {}).get("author")) or "").strip()
    if name.lower().startswith(("http://", "https://", "www.")):
        return ""                      # some sites store a profile link here
    return name


def _rating(d: dict) -> dict:
    r = d.get("aggregateRating")
    if not isinstance(r, dict):
        return {}
    try:
        value = float(r.get("ratingValue"))
    except (TypeError, ValueError):
        return {}
    if value <= 0:                     # absent is not zero: an unrated page says nothing
        return {}
    count = r.get("ratingCount") or r.get("reviewCount")
    try:
        count = int(count) if count is not None else None
    except (TypeError, ValueError):
        count = None
    return {"value": round(value, 1), "count": count}


def _sentences(text: str, n: int) -> tuple[str, bool]:
    """The first n sentences, and whether anything was cut."""
    text = (text or "").strip()
    parts = re.split(r"(?<=[.!?])\s+", text)
    head = " ".join(parts[:n]).strip()
    return head, len(parts) > n


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]


def _description(dish: dict) -> str:
    """The dish description without the "Moussaka: " label some rows carry."""
    desc = (dish.get("description") or "").strip()
    for label in (dish.get("display_name"), dish.get("name")):
        if label and desc.lower().startswith(label.lower() + ":"):
            return desc[len(label) + 1:].strip()
    return desc


def _cook_notes(raw) -> dict:
    try:
        notes = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}
    out = {}
    for key in ("techniques", "tips", "landmines"):
        val = notes.get(key) or []
        if isinstance(val, str):
            val = [val]
        out[key] = [str(v).strip() for v in val if str(v).strip()]
    return out


def _key_tools(raw) -> list[dict]:
    try:
        tools = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:
        return []
    return [{"name": t.get("name") or t.get("product_class") or "",
             "product_class": t.get("product_class") or "",
             "why": t.get("why") or ""}
            for t in tools if isinstance(t, dict) and (t.get("name") or t.get("product_class"))]


def _neighbours(conn: db_lib.Connection, dish: dict) -> dict:
    """Previous and next dish in the same chapter of the same book (ethnicity).
    The book has no stored running order yet, so this is alphabetical by the
    name a reader sees."""
    chapter, ethnicity = dish.get("chapter"), dish.get("ethnicity")
    if not chapter:
        return {}
    rows = conn.execute(
        "SELECT name, COALESCE(NULLIF(display_name, ''), name) FROM dishes "
        "WHERE chapter = ? AND COALESCE(ethnicity, '') = COALESCE(?, '')",
        (chapter, ethnicity),
    ).fetchall()
    rows.sort(key=lambda r: r[1].casefold())
    names = [r[0] for r in rows]
    if dish["name"] not in names:
        return {}
    i = names.index(dish["name"])
    pick = lambda j: {"name": rows[j][0], "display_name": rows[j][1]}  # noqa: E731
    return {"prev": pick(i - 1) if i > 0 else None,
            "next": pick(i + 1) if i + 1 < len(rows) else None,
            "position": i + 1, "of": len(rows)}


def _photo_credit(conn: db_lib.Connection, dish: dict, cache: dict) -> Optional[dict]:
    """Where the dish's photo came from: {"name", "url"} of the recipe it belongs
    to (dishes.preview_image is that recipe's card_image)."""
    img = dish.get("preview_image") or ""
    if not img:
        return None
    row = conn.execute(
        "SELECT data FROM master_recipes WHERE dish_key = ? AND card_image = ? "
        "ORDER BY COALESCE(master_rank, 9999), id LIMIT 1", (dish["name"], img)).fetchone()
    if not row:
        return None
    src = json.loads(row[0]).get("_source") or {}
    url = src.get("originalUrl") or ""
    if not url.startswith(("http://", "https://")):
        return None
    host = _host(url)
    capture = src.get("capture") or {}
    name = (capture.get("channel") or capture.get("handle")
            or _domain_row(conn, host, cache).get("display_name") or src.get("siteName") or host)
    return {"name": name, "url": url}


# --------------------------------------------------------------------- build

def build(conn: db_lib.Connection, dish: dict, ranked: list[dict], *, full: bool) -> dict:
    """The page's JSON. `dish` is the dishes row (dict), `ranked` the list
    /dishes/{name}/top-recipes returns. `full` False = the teaser cut."""
    name = dish["name"]
    domain_cache: dict = {}

    # ---- the dish
    story_paras = _paragraphs(dish.get("story") or "")
    lead, story_cut = _sentences(story_paras[0] if story_paras else "", TEASER_STORY_SENTENCES)
    notes = _cook_notes(dish.get("cook_notes"))
    out_dish = {
        "name": name,
        "display_name": dish.get("display_name") or name,
        "chapter": dish.get("chapter") or "",
        "ethnicity": dish.get("ethnicity") or "",
        "origin_region": dish.get("origin_region") or "",
        "description": _description(dish),
        "image": local_url(dish.get("preview_image") or ""),
        "image_credit": _photo_credit(conn, dish, domain_cache),
        "story_lead": lead,
        "story": story_paras if full else [],
        "story_locked": (not full) and (story_cut or len(story_paras) > 1),
        "turns_on": notes.get("techniques") or [],
        "tips": (notes.get("tips") or []) if full else [],
        "goes_wrong": (notes.get("landmines") or []) if full else [],
        "notes_locked": (not full) and bool(notes.get("tips") or notes.get("landmines")),
    }

    # ---- the recipes: content rows, reviews, cooks, sites
    ids = [r["id"] for r in ranked]
    rows = {}
    if ids:
        q = ",".join("?" * len(ids))
        for rid, url_norm, dj in conn.execute(
                f"SELECT id, url_normalized, data FROM master_recipes WHERE id IN ({q})", ids):
            try:
                rows[rid] = (url_norm, json.loads(dj))
            except Exception:
                continue

    reviews = {}
    cols = [c[1] for c in conn.execute("PRAGMA table_info(recipe_reviews)")]
    for rec in conn.execute(
            "SELECT * FROM recipe_reviews WHERE dish_name = ? AND status = 'ok'", (name,)):
        rv = dict(zip(cols, rec))
        reviews[rv["url_normalized"]] = rv

    index = chefs_lib.author_index(conn)
    rated = tbotb_rating.applies(name)
    cuts = load_score_cuts(conn, dish.get("chapter") or None) if rated else None
    rated = rated and bool((cuts or {}).get("final"))
    recipes = []
    sample_given = False
    for r in ranked:
        url_norm, d = rows.get(r["id"], (None, {}))
        src = d.get("_source") or {}
        source_url = r.get("source_url") or src.get("originalUrl") or ""
        host = _host(source_url)
        dom = _domain_row(conn, host, domain_cache) if host else {}
        author = _author(d)
        rv = reviews.get(url_norm) if url_norm else None
        entry = {
            "rank": r["rank"],
            "title": r.get("name") or d.get("name") or "",
            "author": author,
            "site": dom.get("display_name") or r.get("site_name") or host,
            "site_icon": dom.get("logo_url") or "",
            "source_url": source_url,
            "rating": _rating(d),
            # A video page's screenshot is its player (capture_sources.
            # is_video_page): not shown; the recipe's photo stands in.
            "page_image": ("" if is_video_page(source_url)
                           else local_url(src.get("pageScreenshot") or "")),
            # OUR stored copy of the recipe's own photo (og-thumbs in our store), for
            # the panes list (curator 12-03: the dish, not their page, in the list).
            "photo": local_url(src.get("previewImage") or ""),
            # The score this page shows, and only that: the figures behind it
            # are ours, and this JSON is in every visitor's page source
            # (curator 2026-12-25). None = not computed: nothing is shown, never 0.
            "scores": {"score": (tbotb_rating.rating(cuts, r.get("rank_score")) if rated
                                 else r.get("rank_score"))},
            "has_review": bool(rv),
        }
        if rv:
            for f in TEASER_REVIEW_FIELDS:
                entry[f] = rv.get(f) or ""
            sample = (not full and not sample_given and len(recipes) < TEASER_RECIPES
                      and bool(rv.get("summary")))
            if full or (sample and TEASER_SAMPLE_FULL):
                review = {f: rv.get(f) or "" for f in REVIEW_FIELDS if f != "key_tools"}
                review["key_tools"] = _key_tools(rv.get("key_tools"))
                entry["review"] = review
                entry["snippet"], _ = _sentences(rv.get("summary") or "", SNIPPET_SENTENCES)
                if sample:
                    sample_given = True
            else:
                # Say WHAT is locked (which sections exist), never what they say.
                entry["review_locked"] = [f for f in REVIEW_FIELDS if rv.get(f)]
                if not sample_given and len(recipes) < TEASER_RECIPES:
                    lead, _ = _sentences(rv.get("summary") or "", TEASER_PREVIEW_SENTENCES)
                    if lead:
                        entry["review_preview"] = {"lead": lead}
                        sample_given = True
        if not entry.get("snippet"):
            if rv and rv.get("summary"):
                entry["snippet"], _ = _sentences(rv["summary"], SNIPPET_LOCKED_SENTENCES)
            else:
                desc = _PUBLISHER_JUNK.sub("", (d.get("description") or "").replace(" ", " ")).strip()
                if desc:
                    entry["snippet"], _ = _sentences(desc, SNIPPET_SENTENCES)
                    entry["snippet_from"] = "publisher"
        chef = chefs_lib.chef_for_author(conn, author, index) if author else None
        if chef:
            bio = chefs_lib.shown_bio(chef)
            entry["cook"] = ({"name": bio.get("name"), "bio_short": bio.get("bio_short"),
                              "photo_url": local_url(bio.get("photo_url") or "")}
                             if (full or entry.get("review")) else {"name": bio.get("name"),
                                           "bio_locked": bool(bio.get("bio_short"))})
        recipes.append(entry)

    total = len(recipes)
    reviewed = sum(1 for x in recipes if x["has_review"])
    hazed = []
    if not full:
        hazed = [{k: x.get(k) for k in HAZED_FIELDS}
                 for x in recipes[TEASER_RECIPES:TEASER_RECIPES + TEASER_HAZED]]
        recipes = recipes[:TEASER_RECIPES]
    return {
        "hazed": hazed,
        "dish": out_dish,
        "recipes": recipes,
        "total": total,
        "more_locked": total - len(recipes),
        "reviewed": reviewed,
        "neighbours": _neighbours(conn, dish),
        "full": full,
        "tbotb": rated,         # the scores are TBOTB ratings (tbotb_rating.py)
    }
