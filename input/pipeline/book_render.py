"""book_render.py — the book's dish page as server-rendered HTML (GET /book/<slug>).

WHY ON THE SERVER. Two readers cannot run our JavaScript: search engines (Google
renders JS late and sparingly) and AI assistants' fetch tools (they never do —
docs/public-recipe-pages.md §13). The teaser is what we want them to read, so it
must be in the HTML itself. It is also the fastest first paint: the dish photo
is discoverable in the first bytes, and nothing waits on a data request.

ONE RENDERER. This module is the only place the page's structure is drawn —
hero, notes, ranked cards, neighbours. forms/book.js only adds behaviour:
opening a review in place, "show the others", the staff preview bar, and, for a
signed-in member, swapping the teaser's story and notes for the full ones from
GET /book/dishes/<name>. Everyone receives the same HTML (the visitor cut from
book_page.build); auth travels in request headers, not cookies, so the server
cannot tell who is reading at render time, and does not need to.

No Recipe markup (the 2026-08-10 ruling: the recipe is the publisher's). The
page carries an ItemList of the ranked versions, which describes exactly what is
visible. Indexing stays off site-wide (X-Robots-Tag) until the public-pages
plan's P3; nothing here changes that.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from html import escape
from typing import Optional

from input.pipeline import tbotb_rating

SHOWN_FIRST = 5          # cards drawn open to view before "Show the other N"
_FORMS = Path(__file__).resolve().parents[2] / "forms"


def asset_v(name: str) -> str:
    """Cache-bust for book.css / book.js from the file itself (its mtime), so an
    edit reaches readers - and gets past Cloudflare's cached copy - without a
    hand-bumped constant or a service restart."""
    try:
        return format(int((_FORMS / name).stat().st_mtime), "x")
    except OSError:
        return "0"

_LAUNCH = ('<svg class="launch" aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
           'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5H3v9.5h9.5V9.5"/>'
           '<path d="M9.5 2.5h4v4"/><path d="M13.5 2.5L7.5 8.5"/></svg>')

# User-facing strings in one place (no catalog runtime yet; see forms/book.js STR).
STR = {
    "book": lambda eth: f"The {eth} Cookbook" if eth else "The Cookbook",
    "title": lambda dish, book: f"{dish}: the best recipes, ranked and reviewed · {book}",
    "meta": lambda n, dish, cooks: (f"{n} {dish} recipes" + (f" from {cooks}" if cooks else "")
                                    + ", ranked and reviewed against the tradition. "),
    "from": lambda p: f"From {p}",
    "versions": lambda n: f"{n} versions ranked",
    "reviewed": lambda n: f"{n} reviewed",
    "photo_from": lambda who: f"From {who}",
    "read_story": "Read the whole story",
    "notes_title": "Our cooking notes for this dish",
    "turns_on": "What it turns on",
    "notes_locked": "Our tips, and where this dish goes wrong, are for members.",
    "join": "Join Best Cooks Club",
    "rec_title": "The best versions, reviewed",
    "rec_sub": "In our order. We describe and compare; the recipe itself is on the cook’s own page.",
    "ratings": lambda n: f"{n:,} ratings" if n else "readers’ rating",
    "read_review": "Read our review",
    "look": "A closer look",
    "members_review": "Review for members",
    "more": "more…",
    "show_more": lambda n: f"Show the other {n} versions",
    "more_title": lambda n: f"{n} more versions, ranked and reviewed",
    "more_body": "The whole ranking, and our review of every version, are for members.",
    "rank_aria": lambda r: f"Number {r} in our ranking",
    "prev": "Previous dish",
    "next": "Next dish",
    "list_name": lambda dish: f"The best {dish} recipes, ranked",
    "the_recipe": "The recipe",
    "back_to": lambda dish: f"Back to {dish}",
    "recipes_btn": "Recipes",
    "sc_score": "score",
    "member_view": "Member view",
}
JOIN_URL = "/"           # no subscribe flow yet; the front door is the nearest real place


def _e(s) -> str:
    return escape(str(s or ""), quote=True)


def _link_out(url: str, inner_html: str, cls: str = "") -> str:
    if not url:
        return inner_html
    c = f' class="{cls}"' if cls else ""
    return f'<a href="{_e(url)}" target="_blank" rel="noopener"{c}>{inner_html}{_LAUNCH}</a>'


def _json_for_script(obj) -> str:
    """JSON safe inside a <script> element: no '</' can close it early."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _rating_dot() -> str:
    """The info icon that explains the ratings (library-shell.js serves it)."""
    return (f'<button type="button" class="info-dot" aria-label="{_e(tbotb_rating.ABOUT_TITLE)}" '
            f'data-info-title="{_e(tbotb_rating.ABOUT_TITLE)}" data-info="{_e(tbotb_rating.ABOUT_HTML)}">i</button>')


def _card(r: dict, i: int, teaser: bool = False, hazed: bool = False, panes: bool = False,
          tbotb: bool = False) -> str:
    rating = r.get("rating") or {}
    stats = ""
    score = (r.get("scores") or {}).get("score")
    if tbotb and score is not None:
        stats += f'<div class="stat"><b>{score}</b><span>{_e(tbotb_rating.SHORT_LABEL)}</span></div>'
    if rating.get("value"):
        stats += (f'<div class="stat"><b class="ink">{rating["value"]:.1f}</b>'
                  f'<span>{_e(STR["ratings"](rating.get("count")))}</span></div>')
    icon = (f'<img class="icon" src="{_e(r["site_icon"])}" alt="" width="20" height="20" '
            f'loading="lazy" decoding="async" referrerpolicy="no-referrer">' if r.get("site_icon") else "")
    who = []
    if r.get("author"):
        who.append(f"<span>{_e(r['author'])}</span>")
    who.append(_link_out(r.get("source_url"), icon + _e(r.get("site"))))
    who_html = '<span class="sep"> &nbsp;·&nbsp; </span>'.join(who)
    thumb = ""
    if panes:
        # PANES: our copy of the recipe's own photo, not their page. The card is
        # the control here (it opens the recipe panel), so the photo is no link.
        img = r.get("photo") or r.get("page_image")
        if img:
            thumb = (f'<span class="thumb-link"><img class="thumb photo" src="{_e(img)}" alt="" '
                     f'width="400" height="300" loading="lazy" decoding="async"></span>')
    elif r.get("page_image") and hazed:   # under the haze: a picture, not a link
        thumb = (f'<span class="thumb-link"><img class="thumb" src="{_e(r["page_image"])}" alt="" '
                 f'width="800" height="427" loading="lazy" decoding="async"></span>')
    elif r.get("page_image"):
        thumb = (f'<a class="thumb-link" href="{_e(r.get("source_url"))}" target="_blank" rel="noopener" '
                 f'tabindex="-1" aria-hidden="true"><img class="thumb" src="{_e(r["page_image"])}" alt="" '
                 f'width="800" height="427" loading="lazy" decoding="async"></a>')
    hook = f'<div class="hook">{_e(r["sets_apart"])}</div>' if r.get("sets_apart") else ""
    btn = STR["read_review"] if r.get("has_review") else STR["look"]
    # A visitor opens ONE sample review (book_page.TEASER_PREVIEW_SENTENCES);
    # every other card points at membership instead.
    if hazed:
        control = ""
    elif teaser and not (r.get("review_preview") or r.get("review")):
        control = (f'<a class="btn members" href="{JOIN_URL}">{_e(STR["members_review"])}</a>'
                   if r.get("has_review") else "")   # never promise a review we have not written
    else:
        control = (f'<button type="button" class="btn" data-toggle="{i}" aria-expanded="false">'
                   f'{_e(btn)}</button>')
    extra = ' extra" hidden' if i >= SHOWN_FIRST and not panes else '"'
    # The opening of our summary, wherever this reader can open the review.
    # "more..." goes wherever this card leads: our review if it opens here, Join
    # if the review is members-only, else the publisher's own page.
    snip = ""
    if r.get("snippet"):
        if hazed:
            more = f'<span class="snip-more">{_e(STR["more"])}</span>'
        elif "data-toggle" in control:
            more = f'<button type="button" class="snip-more" data-open>{_e(STR["more"])}</button>'
        elif r.get("has_review"):
            more = f'<a class="snip-more" href="{JOIN_URL}">{_e(STR["more"])}</a>'
        else:
            more = (f'<a class="snip-more" href="{_e(r.get("source_url"))}" target="_blank" '
                    f'rel="noopener">{_e(STR["more"])}</a>')
        snip = f'<div class="snip"><p>{_e(r["snippet"])}</p>{more}</div>'
    if hazed:
        extra = ' hazed"'
    ident = "" if hazed else f' data-i="{i}" id="v{r["rank"]}"'
    # PANES layout: the whole card opens the recipe in the next panel, so the
    # title is a real link to that state (#v<rank>: shareable, middle-clickable).
    title = _e(r.get("title"))
    if panes and not hazed:
        title = f'<a class="pane-open" href="#v{r["rank"]}">{title}</a>'
    tail = f'<div class="stats">{stats}{control}</div>'
    if panes:
        # PANES (curator 12-03): the ranking's blend score as a slim 0-100 bar
        # under the photo, the number at its right. Not computed = no bar
        # (absent is not zero).
        tail = ""
        if score is not None:
            v = max(0.0, min(100.0, float(score)))
            shown = str(score) if tbotb else f"{v:.1f}"
            name = tbotb_rating.LABEL if tbotb else STR["sc_score"]
            tail = (f'<div class="score-bar" role="meter" aria-valuemin="0" aria-valuemax="100" '
                    f'aria-valuenow="{v:.1f}" aria-label="{_e(name)}" style="--v:{v:.1f}%">'
                    f'<span class="track"><span class="fill"></span></span><b>{shown}</b></div>')
    return (f'<article class="card{extra}{ident}>'
            f'<div class="row"><div class="rank" aria-label="{_e(STR["rank_aria"](r["rank"]))}">{r["rank"]}</div>'
            f'{thumb}<div class="who-block"><h3>{title}</h3><div class="who">{who_html}</div>{hook}{snip}</div>'
            f'{tail}</div></article>')


def list_html(recipes: list, teaser: bool = False, panes: bool = False, tbotb: bool = False) -> str:
    """The ranked cards plus "Show the other N". Also sent to a member by
    GET /book/dishes/{name} (as `list_html`) to replace the visitor's short list.
    In the PANES layout the list has its own scrolling panel, so every version
    is drawn at once (no "Show the other N")."""
    if panes:
        return f'<div class="recs">{"".join(_card(r, i, teaser, panes=True, tbotb=tbotb) for i, r in enumerate(recipes))}</div>'
    rest = max(0, len(recipes) - SHOWN_FIRST)
    more = (f'<button type="button" class="btn more" id="showMore">{_e(STR["show_more"](rest))}</button>'
            if rest else "")
    return f'<div class="recs">{"".join(_card(r, i, teaser, tbotb=tbotb) for i, r in enumerate(recipes))}</div>{more}'


def _haze(n: int, shown: int, hazed: list | None = None, panes: bool = False, tbotb: bool = False) -> str:
    """What a visitor sees past the free versions: placeholder cards under a haze
    and the way in. The placeholders hold NO data (a blur over real text would
    still ship the text), only the next rank numbers."""
    if n <= 0:
        return ""
    if hazed:   # the real next versions, card face only (book_page.TEASER_HAZED)
        cards = "".join(_card(r, -1, teaser=True, hazed=True, panes=panes, tbotb=tbotb) for r in hazed)
        return (f'<div class="haze" id="bk-haze"><div class="haze-cards" aria-hidden="true" inert>{cards}</div>'
                f'<div class="haze-cta"><strong>{_e(STR["more_title"](n))}</strong>'
                f'<span>{_e(STR["more_body"])}</span>'
                f'<a class="cta" href="{JOIN_URL}">{_e(STR["join"])}</a></div></div>')
    ghosts = "".join(
        f'<div class="card ghost"><div class="row"><div class="rank">{shown + k + 1}</div>'
        f'<div class="thumb"></div><div class="who-block"><i></i><i></i><i></i></div></div></div>'
        for k in range(min(n, 2)))
    return (f'<div class="haze" id="bk-haze"><div class="haze-cards" aria-hidden="true">{ghosts}</div>'
            f'<div class="haze-cta"><strong>{_e(STR["more_title"](n))}</strong>'
            f'<span>{_e(STR["more_body"])}</span>'
            f'<a class="cta" href="{JOIN_URL}">{_e(STR["join"])}</a></div></div>')


def render(payload: dict, *, canonical_url: str, brand: str, dish_url,
           book_url=None, chapter_url=None, layout: str = "classic") -> str:
    """The whole page. `payload` is book_page.build(..., full=False) — the visitor
    cut, never the member one, because this HTML goes to everybody. `dish_url`
    maps a dish name to its page path (for previous/next).

    `layout`: "classic" (one column, reviews open in place) or "panes" (curator
    trial 2026-12-03, desktop first, ?layout=panes): the page is a strip of
    panels, two in view - the dish | the recipes, then the recipes | the recipe
    chosen - sliding one panel per step with a back arrow on the seam. Same
    content and the same parts; only <main> is arranged differently. The strip
    is built to take more panels later (chapter, cookbook, what you may need).

    `book_url(ethnicity)` / `chapter_url(ethnicity, chapter)` make the crumb's
    two parts links. TODO (curator, 2026-12-03): no public cookbook or chapter
    page exists yet, so the caller passes neither and the crumb is plain text;
    pass them from the /book/{key} route once those pages are built."""
    if payload.get("full"):
        raise ValueError("book_render.render takes the visitor cut only")
    d = payload["dish"]
    recipes = payload["recipes"]
    book = STR["book"](d.get("ethnicity"))
    name = d.get("display_name") or d["name"]

    def _crumb_part(text, href):
        return f'<a href="{_e(href)}">{_e(text)}</a>' if href else _e(text)
    crumb_html = _crumb_part(book, book_url(d.get("ethnicity")) if book_url else None)
    if d.get("chapter"):
        crumb_html += " › " + _crumb_part(
            d["chapter"], chapter_url(d.get("ethnicity"), d["chapter"]) if chapter_url else None)

    cooks = []
    for r in recipes:
        if r.get("author") and r["author"] not in cooks:
            cooks.append(r["author"])
    cook_list = ", ".join(cooks[:3])
    total = payload.get("total") or len(recipes)
    meta_desc = (STR["meta"](total, name, cook_list) + (d.get("description") or ""))[:300]

    chips = "".join(f'<span class="chip">{_e(c)}</span>' for c in (
        d.get("origin_region") and STR["from"](d["origin_region"]),
        STR["versions"](total),
        payload.get("reviewed") and STR["reviewed"](payload["reviewed"]),
    ) if c)
    story = _e(d.get("story_lead"))
    if d.get("story_locked"):
        story += f' <a href="{JOIN_URL}" data-more-story>{_e(STR["read_story"])}</a>'
    turns_on = "".join(f"<div>{_e(t)}</div>" for t in d.get("turns_on") or [])
    notes_cols = (f'<div><div class="label">{_e(STR["turns_on"])}</div>{turns_on}</div>' if turns_on else "")
    if d.get("notes_locked"):
        notes_cols += (f'<div class="locked" data-locked-notes><strong>{_e(STR["notes_locked"])}</strong>'
                       f'<a class="cta" href="{JOIN_URL}">{_e(STR["join"])}</a></div>')
    notes = (f'<div class="notes"><h2>{_e(STR["notes_title"])}</h2>'
             f'<div class="notes-grid" id="bk-notes">{notes_cols}</div></div>') if notes_cols else ""
    image = (f'<img class="hero-img" src="{_e(d["image"])}" alt="{_e(name)}" width="800" height="600" '
             f'fetchpriority="high" decoding="async">' if d.get("image") else "")
    credit = d.get("image_credit")
    if image and credit:
        image = (f'<div class="hero-fig">{image}'
                 f'{_link_out(credit["url"], _e(STR["photo_from"](credit["name"])), "photo-credit")}</div>')

    nb = payload.get("neighbours") or {}
    nb_html = ""
    for key, label in (("prev", STR["prev"]), ("next", STR["next"])):
        x = nb.get(key)
        if x:
            nb_html += f'<a href="{_e(dish_url(x["name"]))}"><span>{_e(label)}</span>{_e(x["display_name"])}</a>'

    item_list = {
        "@context": "https://schema.org", "@type": "ItemList",
        "name": STR["list_name"](name), "numberOfItems": len(recipes),
        "itemListElement": [
            {"@type": "ListItem", "position": r["rank"], "name": r.get("title") or "",
             "url": r.get("source_url") or ""} for r in recipes if r.get("source_url")],
    }
    # og:image must be absolute; the photo is normally ours (/book/media/...,
    # input/pipeline/book_media.py), so it is made absolute on the page's origin.
    origin = re.match(r"https?://[^/]+", canonical_url)
    img_abs = d.get("image") or ""
    if img_abs.startswith("/") and origin:
        img_abs = origin.group(0) + img_abs
    og_image = f'<meta property="og:image" content="{_e(img_abs)}">' if img_abs else ""
    # Should the photo still live on another host, open that connection while
    # the HTML is still arriving. (Ours needs none: it rides the page's own.)
    m = re.match(r"https?://[^/]+", d.get("image") or "")
    if m:
        og_image = f'<link rel="preconnect" href="{_e(m.group(0))}">\n' + og_image

    panes = layout == "panes"
    dish_html = f"""<section aria-label="The dish" class="dish">
    <div class="crumb">{crumb_html}</div>
    <div class="hero">
      <div class="hero-text">
        <h1>{_e(name)}</h1>
        {f'<div class="desc">{_e(d["description"])}</div>' if d.get("description") else ""}
        <div class="chips">{chips}</div>
        <div id="bk-story"><p>{story}</p></div>
      </div>
      {image}
    </div>
    {notes}
  </section>"""
    tbotb = bool(payload.get("tbotb"))
    rated_by = f'<div class="rated-by">{_e(tbotb_rating.LIST_NOTE)}{_rating_dot()}</div>' if tbotb else ""
    recipes_html = f"""<section aria-label="The recipes" class="recipes">
    <div class="rec-head"><h2>{_e(STR["rec_title"])}</h2><div>{_e(STR["rec_sub"])}</div>{rated_by}</div>
    <div id="bk-list">{list_html(recipes, teaser=True, panes=panes, tbotb=tbotb)}</div>
    {_haze(payload.get("more_locked") or 0, len(recipes), payload.get("hazed"), panes=panes, tbotb=tbotb)}
  </section>"""
    next_html = f'<nav class="next" aria-label="More dishes">{nb_html}</nav>' if nb_html else ""
    # The control bar IS the header row (curator 12-03): brand, then the page's
    # own controls (back, "Recipes" when one panel fits, staff's member-view
    # box), then the shared menus. book.js shows each control when it applies.
    controls = ""
    if panes:
        controls = (f'<div class="bk-controls" id="bk-controls">'
                    f'<button type="button" class="bar-btn" id="bk-back" hidden aria-label="{_e(STR["back_to"](name))}">'
                    f'<svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 3L5 8l5 5"/></svg><span>{_e(name)}</span></button>'
                    f'<button type="button" class="bar-btn" id="bk-fwd" hidden><span>{_e(STR["recipes_btn"])}</span>'
                    f'<svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3l5 5-5 5"/></svg></button>'
                    f'<label class="bar-check" id="bk-member" hidden><input type="checkbox"> {_e(STR["member_view"])}</label>'
                    f'</div>')
    if panes:
        main = f"""<main class="bk panes" id="bk">
  <div id="bk-staff"></div>
  <div class="stage">
    <div class="strip" id="bk-strip">
      <div class="pane" id="pane-dish">{dish_html}{next_html}</div>
      <div class="pane" id="pane-recs">{recipes_html}</div>
      <div class="pane" id="pane-recipe" inert><section aria-label="{_e(STR["the_recipe"])}" class="recipe-detail" id="bk-detail"></section></div>
    </div>
  </div>
</main>"""
    else:
        main = f"""<main class="bk" id="bk">
  <div id="bk-staff"></div>
  {dish_html}
  {recipes_html}
  {next_html}
</main>"""
    panes_css = (f'\n<link rel="stylesheet" href="/forms/book-panes.css?v={asset_v("book-panes.css")}">'
                 if panes else "")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(STR["title"](name, book))}</title>
<meta name="description" content="{_e(meta_desc)}">
<link rel="canonical" href="{_e(canonical_url)}">
<meta property="og:type" content="article">
<meta property="og:title" content="{_e(STR["title"](name, book))}">
<meta property="og:description" content="{_e(meta_desc)}">
<meta property="og:url" content="{_e(canonical_url)}">
{og_image}
<link rel="stylesheet" href="/forms/book.css?v={asset_v("book.css")}">{panes_css}
<link rel="stylesheet" href="/forms/library-shell.css?v=20261202a">
<link rel="stylesheet" href="/forms/tokens.css?v=20260826b">
<script src="/forms/library-shell.js?v=20261225a" defer></script>
<script src="/forms/book.js?v={asset_v("book.js")}" defer></script>
<script type="application/ld+json">{_json_for_script(item_list)}</script>
</head>
<body{' class="panes-page"' if panes else ""}>
<header class="app-header"><div class="header-inner"><h1>{_e(brand)}</h1>{controls}</div></header>
{main}
<script type="application/json" id="bk-data">{_json_for_script(payload)}</script>
</body>
</html>"""


def slug(name: str) -> str:
    """The URL form of a dish name: lower case, runs of anything that is not a
    letter or digit become one hyphen. Unicode letters survive (\\w is Unicode)."""
    return re.sub(r"[^\w]+|_", "-", (name or "").lower()).strip("-")


def resolve(conn, key: str) -> Optional[str]:
    """The dish name a URL segment means: an exact name (case-insensitive) or a
    slug. A scan of ~900 names costs about a millisecond; no cache to go stale."""
    row = conn.execute("SELECT name FROM dishes WHERE name = ?", (key,)).fetchone()
    if row:
        return row[0]
    want = slug(key)
    for (name,) in conn.execute("SELECT name FROM dishes"):
        if slug(name) == want:
            return name
    return None

