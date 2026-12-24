"""Batch front-end: query -> SerpAPI -> filter -> is_recipe -> Moz -> rank -> JSON.

One Python program that takes a search query (e.g. "spanakopita") and
produces a flat-shape batch JSON ready for `process_batch.py` to extract
and save into master_recipes.

Pipeline stages (all in-process, no separate uvicorn workers):
  1. SerpAPI Google query -> top N organic results
  2. filter_disallowed     -> drop reddit/youtube/pinterest/etc by domain
  3. is_recipe fetch+score -> fetch page, strip HTML, count recipe phrases,
                             drop URLs scoring below IS_RECIPE_THRESHOLD.
                             Runs BEFORE Moz so we don't burn quota on
                             pages that aren't recipes anyway.
  4. Moz scoring           -> PA / DA / OU per URL via the existing
                             input.pipeline.url_scoring.score_url_via_moz
  5. rank+cull             -> sort by OU descending, keep top N_final.
                             OU = -3.0273 * DA^0.6034 + PA (page beats
                             domain baseline = positive).

Usage:
    # Build the batch JSON and stop (user inspects before saving)
    python -m intake.build_query_batch "spanakopita" \\
      --out intake/context-spanakopita.json --top-serpapi 50 --top-final 20

    # Build AND immediately run extract+save into master_recipes
    python -m intake.build_query_batch "spanakopita" \\
      --out intake/context-spanakopita.json --run

Env requirements:
    SERPAPI_KEY                      (.env, used by SerpAPI step)
    MOZ_ACCESS_ID + MOZ_SECRET_KEY   (.env, used by Moz step)

Memory: per [[batch-single-program]], this lives in forms/intake/ as one
in-process program — no FastAPI workers in pipelineRecipes/. The
is_recipe filter is intentionally NOT applied to the live extract path;
see [[live-is-recipe-warn]] for the open warn-and-continue work.
"""
from __future__ import annotations

import argparse
import contextvars
import html as html_lib
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import urljoin, urlparse

import numpy as np
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# load_dotenv BEFORE importing url_scoring — that module reads
# MOZ_ACCESS_ID/MOZ_SECRET_KEY at import time. Same pattern as
# save_recipe_api.py's preamble.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv()

from input.pipeline.config import (  # noqa: E402
    DEFAULT_TOP_FINAL as _CFG_DEFAULT_TOP_FINAL,
    DEFAULT_TOP_SERPAPI_PER_QUERY as _CFG_DEFAULT_TOP_SERPAPI,
    DISALLOWED_DOMAINS,
    DISALLOWED_URL_PATH_FRAGMENTS,
    IS_RECIPE_THRESHOLD,
    MIN_OU_SCORE,
    POWER_BLEND_WEIGHT,
    SERPAPI_MAX_PAGES as _CFG_SERPAPI_MAX_PAGES,
)
from input.pipeline.blend import rank_by_page_score                         # noqa: E402
from input.pipeline.url_utils import normalize_url, root_domain             # noqa: E402
from input.pipeline.validators import (score_recipe_text,          # noqa: E402
                                       recipe_phrase_lang_available,
                                       score_recipe_bilingual,
                                       normalize_lang, instance_base_language,
                                       has_recipe_structure, dead_recipe_card)


SERPAPI_KEY = os.getenv("SERPAPI_KEY")
FETCH_TIMEOUT_S = 10
# Single-host harvest: stop after this many full-but-recipe-less pages with no
# keep yet — a membership wall (mollybaz.com's CLUB, 2026-09-08), not bad luck.
GATED_ABORT_AFTER = 6
# Step 3's fetch and step 7's extract share ONE fetch ladder
# (to_markdown/fetch.py), so a URL the extract can fetch always passes
# step 3's filter — no silent drops from a UA mismatch. See [[single-path]].
from to_markdown.fetch import fetch_with_full_fallback, unblocker_available, blocked_reason
from to_markdown.html_to_markdown import page_declares_recipe
from intake.translate import (
    detect_language, translate_markdown, translate_title, is_translation_plausible,
    is_non_english,
)

# Defaults now come from bcc_config.json via input.pipeline.config.
# Re-exported under the historical names so existing CLI / callers
# keep working without import churn.
DEFAULT_TOP_SERPAPI = _CFG_DEFAULT_TOP_SERPAPI
DEFAULT_TOP_FINAL = _CFG_DEFAULT_TOP_FINAL


_SERPAPI_PAGE_SIZE = 10        # Google's organic results per page (protocol constant)
_SERPAPI_MAX_PAGES = _CFG_SERPAPI_MAX_PAGES  # safety cap from bcc_config.json


def _serpapi_lookup(query: str, target_n: int,
                    gl: str = "us", hl: str = "en", should_cancel=None) -> list[dict]:
    """SerpAPI Google engine, paginated until we hit target_n or run out
    of organic results. Returns [{url, title, google_rank, domain}].

    `query` is sent to Google VERBATIM — whatever the admin authored on
    the dish (quotes, `|` OR, `-site:` operators) goes straight into `q`.
    We do NOT quote, OR-join, or splice exclusions: Google's NOT/AND/OR
    precedence is unreliable (in testing, parenthesizing a quoted OR
    silently dragged back the off-topic banana-fruit results we were
    trying to exclude), so query construction belongs to the human who
    knows the dish. Domain blacklisting is handled deterministically
    downstream by _filter_disallowed instead.

    Two mechanics we DO own — they're *how we fetch*, not *what we search*:

      - **Pagination via `start`**: Google's first page is heavily
        decorated with featured snippets, People Also Ask, video rows,
        and recipe carousels — typically only 7-9 slots are actual
        organic links. Subsequent pages return more cleanly. Each page
        costs one SerpAPI quota unit; we cap at _SERPAPI_MAX_PAGES. A
        tight query just runs out of pages early — the caller surfaces
        the shortfall; there is NO silent fallback to a looser query
        (that would re-admit exactly the junk a tight query excludes).
      - **Locale + dedup params**: `gl`/`hl` pin WHICH Google index
        answers and in what language (per query row — see
        dishes.normalize_query_rows; defaults us/en), and `filter=0`
        disables Google's automatic similar-page collapsing for more
        candidate variety.
    """
    from input.pipeline.serp_search import has_key, active_provider as _ap
    if not has_key():
        raise RuntimeError(f"No SERP key for active provider '{_ap()}' "
                           f"(set SERPAPI_KEY or SCALESERP_KEY in .env)")

    # Verbatim — with ONE normalization: smart/curly quotes → straight. An
    # editor/OS autocorrect turns "..." into "..." (“ ”), and Google
    # only honors STRAIGHT double-quotes as phrase delimiters — curly ones are
    # ignored, silently demoting a quoted query to a loose one (this is exactly
    # how a `"Banana Bread"` query still let healthline's banana article in).
    # Curly→straight preserves the admin's INTENT; everything else is verbatim.
    # Domain exclusion stays downstream in _filter_disallowed.
    full_query = (query or "").translate(str.maketrans({
        "“": '"', "”": '"', "‘": "'", "’": "'",
    }))

    # Append the domain blocklist as Google `-site:` exclusions so the SERP
    # itself filters known clutter (social/aggregators) — Google fills those
    # slots with usable recipe sites instead, so fewer rejects + more keeps per
    # page. This is the SAFE subset of query construction: `-site:DOMAIN` is a
    # clean, additive, domain-only operator that never touches the verbatim
    # search TERMS (the precedence trap the note above warns about), and
    # _filter_disallowed stays as the downstream safety net. Config-gated +
    # capped (Google's query length is finite). Coexists with a `site:gr` query.
    #
    # SWITCHED OFF in system_config 2026-09-18 (serp_exclude_blocklist=false).
    # Since ~09-17 the provider returns an EMPTY SUCCESS for page 2+ on a query
    # that carries BOTH a locale (gl/hl — every dish query) AND any exclusion
    # operator, intermittently: measured at page 2, x4 each — "-roundup" +
    # locale [10,0,0,10]; 10 sites + locale [0,10,0,0]; 10 sites, NO locale
    # [10,10,10,10]; plain + locale [10,9,10,9]. Every dish line was silently
    # cut from 40 candidates to ~10 (Apple Crumble, Five Spice Powder, Pasta al
    # Forno #2127: 24 candidates for a 20-seat dish). A wasted slot on page 1 is
    # cheap; losing pages 2-4 is not. Before switching it back on, re-run that
    # x4 test — a single good page proves nothing, the fault is intermittent.
    try:
        from input.pipeline import system_config as _cfg
        if _cfg.get_setting("serp_exclude_blocklist", True):
            from input.pipeline.domains_lib import parse_serp_exclusions
            cap = int(_cfg.get_setting("serp_max_exclusions", 18))
            domains, terms = parse_serp_exclusions()
            term_parts = [(f'-"{t}"' if " " in t else f"-{t}") for t in terms]
            parts = ([f"-site:{d}" for d in sorted(domains)] + term_parts)[:cap]
            if parts:
                full_query = (full_query + " " + " ".join(parts)).strip()
                nd = sum(1 for p in parts if p.startswith("-site:"))
                print(f"  [SERPAPI] +{len(parts)} query exclusions appended "
                      f"({nd} domains, {len(parts) - nd} terms)")
    except Exception as e:
        print(f"  [SERPAPI] query-exclusions skipped ({type(e).__name__}: {e})")

    # Fetch via the provider-agnostic chokepoint (SerpApi or Scale SERP, by config).
    # Query CONSTRUCTION (verbatim + curly-quote norm + exclusions, above) stays
    # here; only the HTTP fetch + pagination delegate. gl/hl/filter=0 preserved.
    # Blocked hosts (the same set _filter_disallowed drops) do not spend the
    # line's budget: `target_n` means target_n USABLE results, and the provider
    # pages on until it has them. Blocked rows still come back (flagged) so the
    # downstream filter records them in the ledger as before.
    from input.pipeline.serp_search import serp_search
    _blocked, _aggr = _blocked_root_domains()
    results = serp_search(full_query, pages=_SERPAPI_MAX_PAGES, want=target_n, gl=gl, hl=hl,
                          skip_hosts=_blocked | _aggr, should_cancel=should_cancel)
    out: list[dict] = []
    for r in results:
        url = r.get("link")
        if not (isinstance(url, str) and url.startswith(("http://", "https://"))):
            continue
        out.append({
            "url": url,
            "title": r.get("title") or "",
            "google_rank": r.get("rank"),   # 1-based in returned order (dedup-stable)
            "domain": root_domain(url),
        })
    n_blocked = sum(1 for r in results if r.get("blocked"))
    print(f"     {len(out) - n_blocked} results (asked for {target_n})"
          + (f", plus {n_blocked} from sites we never use" if n_blocked else ""))
    return out


def _line_key(row: dict) -> str:
    from input.pipeline.dishes import line_key
    return line_key(row)


def _multi_query_lookup(query_rows: list[dict], top_n_per_query: int,
                        should_cancel=None) -> list[dict]:
    """Run each query ROW through _serpapi_lookup, union the results, dedup
    by normalized URL. Each surviving entry carries `_queries` (the list
    of query strings that surfaced it — usually 1, but a URL appearing in
    multiple queries' results is a stronger dish signal) and
    `google_rank` (the BEST position across queries that surfaced it).

    A row is `{"q", "n", "gl", "hl"}` (dishes.normalize_query_rows):
    `n` is that row's own select size (None → `top_n_per_query`, the
    dish default), and gl/hl choose the Google index + language — so one
    dish can mix, say, a 120-result Greek-locale query with a 40-result
    US one. Dedup keys stay on the query TEXT for `_queries`.

    Designed for the multi-query dish case (e.g. "spaghetti with meat
    sauce" + "spaghetti and meat sauce" → one dish, broader funnel).
    A single-query call works too: list of one query, behaves
    identically to the prior single-query path.
    """
    # Per-URL accumulator. Key = normalize_url() of the result, so two
    # subtly different URLs (trailing slash, http vs https, query
    # tracking params) that point at the same canonical resource
    # dedupe correctly.
    by_norm: dict[str, dict] = {}
    for q_index, row in enumerate(query_rows):
        if should_cancel and should_cancel():
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled(f"cancelled before query {q_index + 1}/{len(query_rows)}")
        query = row["q"]
        want = row.get("n") or top_n_per_query
        gl = row.get("gl") or "us"
        hl = row.get("hl") or "en"
        size_note = "" if not row.get("n") else f"  (asks for {want} results)"
        _where = "" if (gl, hl) == ("us", "en") else f"  (searched in country {gl}, language {hl})"
        print(f"  search line {q_index+1} of {len(query_rows)}: {query!r}{size_note}{_where}")
        per_query_results = _serpapi_lookup(query, want, gl=gl, hl=hl, should_cancel=should_cancel)
        added, merged = 0, 0
        for entry in per_query_results:
            key = normalize_url(entry["url"]) or entry["url"]
            existing = by_norm.get(key)
            if existing is None:
                # First time we see this URL. Stamp the query list +
                # google_rank as the position from THIS query.
                entry["_queries"] = [query]
                entry["_hls"] = [hl]
                # Line identity = text + locale (dishes.line_key), in DISCOVERY
                # order: _lines[0] is the line that captured this page.
                entry["_lines"] = [_line_key(row)]
                by_norm[key] = entry
                added += 1
            else:
                # URL already came from a previous query. Merge:
                # - append this query to the queries list (a stronger
                #   signal — URL ranked for both phrasings)
                # - keep the better (lower) google_rank
                # - keep the longer title (paraphrased queries sometimes
                #   surface different title fragments; longer is usually
                #   more complete)
                existing.setdefault("_queries", []).append(query)
                existing.setdefault("_hls", []).append(hl)
                if _line_key(row) not in existing.setdefault("_lines", []):
                    existing["_lines"].append(_line_key(row))
                this_rank = entry.get("google_rank")
                if this_rank is not None and (
                    existing.get("google_rank") is None
                    or this_rank < existing["google_rank"]
                ):
                    existing["google_rank"] = this_rank
                new_title = entry.get("title") or ""
                if len(new_title) > len(existing.get("title") or ""):
                    existing["title"] = new_title
                merged += 1
        print(f"     {added} new pages, {merged} already found by an earlier line")

    out = list(by_norm.values())
    print(f"  all {len(query_rows)} line(s) together: {len(out)} different pages")
    return out


_VIDEO_HOSTS = frozenset({"youtube.com", "youtu.be"})
# The watch-page classes the video lane admits (docs/video-recipes-lane.md 4.1).
_VIDEO_ADMITTED = frozenset({"description", "ingredients"})


def foreign_floor_pct() -> float:
    """The share of the views floor a video found by a foreign-language line
    must reach (`video_foreign_floor_pct`, default 50). A Greek cook's audience
    is smaller because fewer people speak Greek, not because the video is
    worse: the web lane excuses foreign lines from its OU floor for the same
    reason."""
    try:
        from input.pipeline.system_config import get_setting as _gs
        return max(0.0, min(100.0, float(_gs("video_foreign_floor_pct", 50) or 0)))
    except Exception:
        return 50.0


def is_foreign_line(hl: str) -> bool:
    """A line (or a video found only by such lines) searched in a language that
    is not this instance's own."""
    base = (normalize_lang(instance_base_language()) or "en")[:2]
    return bool(hl) and (normalize_lang(hl) or hl)[:2] != base


def _video_search(dish: str, entries: list[dict], video: dict, should_cancel=None) -> dict:
    """The video lane's OWN search: YouTube's search box (2026-12-21; replaces
    the 2026-11-27 Google "site:youtube.com" query, which was English only and
    ran only when the web results were short of videos).

    Every refresh searches YouTube with the dish's YouTube lines (its own, set
    on the dish form, or else its web lines without search operators, one per
    language: intake/youtube_search.default_lines), each to its own number of
    results, so the native-language line finds the home cooks an English
    search never shows.
    The results page states each video's views, age and length, so two
    things are set aside before any watch page is read, for free: uploads under
    `video_min_age_days` and videos under the views floor
    (`video_min_views_per_day`). A Short is a video like any other (the curator,
    2026-12-22, lifting the 2026-12-17 "no shorts" rule). Each of those goes to the
    acquisition ledger with its figures and why (gate 'video:search-skipped'):
    the video OU fit learns from them too. The rest join `entries` to be read.

    A line in a foreign language sets aside on `foreign_floor_pct()` of the
    floor (2026-12-23). Each result carries its line's language (`hl`) into
    the ledger, so the curve can one day be fitted per language.

    `video` = the dish's {search, rows, top_n} (save_recipe_api's dish refresh):
    search off or no seats = no YouTube search. -> {ran, lines, found, added, skipped}."""
    out = {"ran": False, "lines": [], "found": 0, "added": 0, "skipped": {}}
    if not video.get("search") or int(video.get("top_n") or 0) <= 0:
        return out
    try:
        from input.pipeline.system_config import get_setting as _gs
        floor = float(_gs("video_min_views_per_day", 10) or 0)
    except Exception:
        floor = 10.0
    foreign_pct = foreign_floor_pct()
    import json as _json
    from intake import youtube_search as _yts
    from videokit.ids import youtube_id
    from videokit.youtube import watch_url
    from input.pipeline import acquisition as _acq
    from input.pipeline.video_score import min_age_days
    lines = video.get("rows") or []
    if not lines:
        return out
    out.update(ran=True, lines=[ln["q"] for ln in lines])
    seen = {youtube_id(e["url"]) for e in entries if (e.get("domain") or "").lower() in _VIDEO_HOSTS}
    min_age = min_age_days()
    for ln in lines:
        if should_cancel and should_cancel():
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled("cancelled during the video search")
        hl = ln.get("hl") or "en"
        line_floor = floor * foreign_pct / 100.0 if is_foreign_line(hl) else floor
        results = _yts.search(ln["q"], hl=hl, gl=ln.get("gl") or "", want=ln.get("n") or 20, log=print)
        print(f"      [video] YouTube search {ln['q']!r}: {len(results)} videos"
              + (f" (a {hl} line: set aside under {line_floor:,.1f} views a day, {foreign_pct:g}% of the "
                 f"floor of {floor:,.0f})" if line_floor != floor else ""))
        for r in results:
            out["found"] += 1
            if r.video_id in seen:
                continue
            seen.add(r.video_id)
            why = (f"under {min_age} days old" if r.age_days is not None and r.age_days < min_age
                   else "under the views floor" if r.views_per_day is None or r.views_per_day < line_floor
                   else None)
            url = watch_url(r.video_id)
            if why:
                out["skipped"][why] = out["skipped"].get(why, 0) + 1
                notes = {"source": _yts.METHOD, "rank": r.rank, "lines": [ln["q"]], "hl": hl, "channel": r.channel,
                         "channel_id": r.channel_id, "views": r.views, "age_days": r.age_days,
                         "views_per_day": r.views_per_day, "length_s": r.length_s, "skipped": why}
                _acq.record_video(url, "search-skipped", admitted=False, notes=_json.dumps(
                    {k: v for k, v in notes.items() if v not in (None, "", [])}, ensure_ascii=False))
                continue
            entries.append({"url": url, "title": r.title, "google_rank": None, "domain": "youtube.com",
                            "_queries": [ln["q"]], "_hls": [hl], "_lines": [ln["q"]],
                            "_video_search": True, "_yt_rank": r.rank})
            out["added"] += 1
    return out


def _read_video_results(entries: list[dict], should_cancel=None) -> dict:
    """The video lane's ADMISSION READ (docs/video-recipes-lane.md 4.1, step 3).

    Video results stay off the web lane (youtube.com is a blocked host and
    _filter_disallowed drops them next, as before). Here each one's WATCH PAGE
    is read - no transcript, nothing paid - and classed by what it holds:
    a written recipe (admitted to the lane), an ingredient list with a spoken
    method (admitted since 2026-11-24: the method is read from the captions
    when the video is seated), a link to a written recipe elsewhere (that page
    goes to the web lane), a transcript only, or nothing. Every result goes to the acquisition ledger with its
    class, admitted or not, plus the page's view count and publish date and
    the views-per-day they give, so the classes can be counted before anyone
    decides seats or rank.

    LEDGER FIRST: this changes no candidate and no winner. A linked page is
    recorded, not yet handed to the web lane. Stamps `_video` on the entry.
    Returns {results, read, classes, links} for the run log."""
    try:
        from input.pipeline.system_config import get_setting as _gs
        cap = int(_gs("video_lane_read_max", 40) or 0)
        # SPOKEN-ONLY (curator 2026-12-17): nothing written, captions exist - the
        # whole recipe is read from the captions at the seat and must pass the
        # method check there. Off = the 2026-11-24 rule (not considered).
        spoken_only = bool(_gs("video_admit_spoken_only", True))
        # Shorts are admitted like any video (the curator, 2026-12-22: the
        # 2026-12-17 "no shorts" rule and its setting video_allow_shorts are gone).
    except Exception:
        cap, spoken_only = 40, True
    admit = _VIDEO_ADMITTED | ({"transcript"} if spoken_only else frozenset())
    videos = [e for e in entries if (e.get("domain") or "").lower() in _VIDEO_HOSTS]
    out = {"results": len(videos), "read": 0, "classes": {}, "links": [], "admitted": [],
           "link_pages": [], "not_considered": []}
    if not videos or cap <= 0:
        return out
    import json as _json
    from intake import youtube_source as _ys
    from input.pipeline import acquisition as _acq
    videos.sort(key=lambda e: (e.get("google_rank") is None, e.get("google_rank") or 0, e.get("_yt_rank") or 0))
    quiet = lambda *_a, **_k: None                                   # noqa: E731
    for e in videos[:cap]:
        if should_cancel and should_cancel():
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled("cancelled while reading video results")
        url = e["url"]
        if not _ys.is_youtube_url(url):
            continue
        try:
            with _acq.timed() as t:
                res = _ys.ladder(url, want_transcript=False, log=quiet)
        except ValueError:
            continue                                   # a channel or playlist page, not a video
        cls = res.watch_class
        e["_video"] = res.figures()
        vpd = e["_video"].get("views_per_day")
        notes = {"rank": e.get("google_rank"), "lines": e.get("_lines") or [],
                 "hl": "/".join(sorted(set(e.get("_hls") or []))) or None,
                 **{k: v for k, v in e["_video"].items() if k not in ("class", "method")},
                 "views_per_day_method": e["_video"].get("method"),
                 "link": res.links[0] if (cls == "link" and res.links) else None}
        admitted = cls in admit
        _acq.record_video(url, cls, admitted=admitted, ms=t.ms,
                          notes=_json.dumps({k: v for k, v in notes.items() if v not in (None, [], "")},
                                            ensure_ascii=False))
        out["read"] += 1
        out["classes"][cls] = out["classes"].get(cls, 0) + 1
        if cls == "link" and res.links:
            out["links"].append(res.links[0])
            # LINK CLASS (2026-11-24): the written recipe is the page the
            # description points to. Carried back so the caller can hand it to
            # the web lane as an ordinary candidate (_hand_linked_pages).
            out["link_pages"].append({
                "url": res.links[0], "title": res.title or e.get("title") or "",
                "google_rank": e.get("google_rank"),
                "_lines": e.get("_lines") or [], "_queries": e.get("_queries") or [],
                "video": _ys.watch_url(res.video_id) if getattr(res, "video_id", "") else url,
                "channel": res.channel or None, "views_per_day": vpd})
        if admitted:
            # ADMITTED to the video lane (step 4, 2026-11-24): `description`
            # carries a whole written recipe; `ingredients` carries the written
            # ingredient list and a spoken method, which the seat reads from
            # the captions (ladder rung 1b). The refresh handler seats these;
            # this function still changes no web candidate. The class rides on
            # `_video.class` so the saved row says which kind it is.
            # The canonical watch address: a result link can carry &t= or a
            # playlist, and the saved row must key on the video alone.
            out["admitted"].append({
                "url": _ys.watch_url(res.video_id) if getattr(res, "video_id", "") else url,
                "title": res.title or e.get("title") or "",
                "google_rank": e.get("google_rank"),
                "_lines": e.get("_lines") or [], "_queries": e.get("_queries") or [],
                "_hls": e.get("_hls") or [], "_video": e["_video"]})
        if not admitted and cls in ("transcript", "none"):
            # NOT CONSIDERED (curator decision 2026-11-24: no transcript-only
            # class). Nothing is written under the video, so there is no
            # ingredient list to anchor a recipe on. Carried back so the dish's
            # reject list can say so, politely, for the videos people watch.
            out["not_considered"].append({
                "url": _ys.watch_url(res.video_id) if getattr(res, "video_id", "") else url,
                "title": res.title or e.get("title") or "", "class": cls,
                "channel": res.channel or None, "views_per_day": vpd,
                "google_rank": e.get("google_rank")})
        vtxt = (f"{vpd:,.0f} views/day" if vpd >= 10 else f"{vpd:.1f} views/day") if vpd is not None else "views not stated"
        # Plain words for what is written under the video (the stored class
        # name is unchanged; this is the log only).
        _found = {"description": "the whole recipe is written under it",
                  "ingredients": "ingredients written under it, method spoken",
                  "link": "links to a recipe on another page",
                  "transcript": "recipe only spoken, nothing written",
                  "none": "nothing written, no captions"}.get(cls, "could not be read")
        _vurl = _ys.watch_url(res.video_id) if getattr(res, "video_id", "") else url
        print(f"      [video] read: \"{(res.title or e.get('title') or '')[:60]}\" "
              f"({(res.channel or 'channel not stated')[:28]}, {vtxt.replace('views/day', 'views a day')}) "
              f"- {_found}  {_vurl}")
    # Lane order (curator decision 2026-11-21): views per day, most first; a video
    # whose page does not state them goes last; Google position breaks ties.
    out["admitted"].sort(key=lambda a: (a["_video"].get("views_per_day") is None,
                                        -(a["_video"].get("views_per_day") or 0.0),
                                        a.get("google_rank") or 10_000))
    return out


def _hand_linked_pages(entries: list[dict], link_pages: list[dict]) -> dict:
    """The video lane's LINK class (docs/video-recipes-lane.md 4.1): a video whose
    description only points to the written recipe hands THAT PAGE to the web lane
    as an ordinary candidate - it is the real recipe. From there it is treated
    like any search result: blocked-host filter, title screen, is-recipe check,
    Moz, the dish's own ranking, the save guards. Nothing is seated here.

    A page the search already returned is not added twice; it is only stamped
    with the video that points to it. A bare home page (no path) is not handed
    over: it is the channel's site, not a recipe. The candidate takes the
    video's search position and search lines, since that is how it was found,
    and the video's title, which is what the title screen will judge.
    Mutates `entries`. -> {handed, added, already, skipped}"""
    out = {"handed": len(link_pages), "added": 0, "already": 0, "skipped": 0, "pages": []}
    if not link_pages:
        return out
    by_norm = {(normalize_url(e["url"]) or e["url"]): e for e in entries if e.get("url")}
    for lp in link_pages:
        url = (lp.get("url") or "").strip()
        path = urlparse(url).path.strip("/")
        # A SHORT LINK (cooks.io/2HKmYIS) is followed once, free, so the candidate
        # is the page it lands on and not the shortener's address.
        if path and "/" not in path and "-" not in path and len(path) <= 12:
            try:
                import requests as _rq
                _r = _rq.head(url, allow_redirects=True, timeout=8,
                              headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                # no query string: a shortener lands with a tracking token on it
                _final = (_r.url or "").split("#")[0].split("?")[0]
                if _final.startswith(("http://", "https://")) and _final != url:
                    print(f"      [video] short link {url} -> {_final[:120]}")
                    url, path = _final, urlparse(_final).path.strip("/")
            except Exception as _se:
                print(f"      [video] short link {url} not followed ({type(_se).__name__})")
        if not url.startswith(("http://", "https://")) or not path:
            out["skipped"] += 1
            print(f"      [video] link not handed on (no page path): {url}")
            continue
        via = {"video": lp.get("video"), "channel": lp.get("channel"),
               "views_per_day": lp.get("views_per_day")}
        key = normalize_url(url) or url
        hit = by_norm.get(key)
        if hit is not None:
            hit.setdefault("_via_video", via)
            out["already"] += 1
            continue
        e = {"url": url, "title": lp.get("title") or "", "google_rank": lp.get("google_rank"),
             "domain": root_domain(url), "_queries": list(lp.get("_queries") or []),
             "_lines": list(lp.get("_lines") or []), "_via_video": via}
        entries.append(e)
        by_norm[key] = e
        out["added"] += 1
        out["pages"].append(url)
        print(f"      [video] linked page -> web lane: {url}  (from {lp.get('channel') or 'a video'})")
    return out


def _blocked_root_domains() -> tuple[set[str], set[str]]:
    """(blocked, aggregator) root-domain sets - the config seed unioned with the
    curator's table list, and the curated aggregator hosts. Shared by the SERP
    budget (skip_hosts) and _filter_disallowed so the two can never disagree."""
    try:
        from input.pipeline.domains_lib import get_blocked_root_domains
        table_block = get_blocked_root_domains()
    except Exception:
        table_block = set()
    blocked = {d.lower() for d in DISALLOWED_DOMAINS} | {d.lower() for d in table_block}
    try:
        from input.pipeline.domains_lib import get_aggregator_root_domains
        aggregator = {d.lower() for d in get_aggregator_root_domains()}
    except Exception:
        aggregator = set()
    return blocked, aggregator


def _filter_disallowed(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Drop entries by root-domain OR by URL-path substring. Both checks
    are zero-cost (set/substring membership), run before any HTTP fetch.

    Path fragments catch roundup/article patterns that survive
    is_recipe scoring (e.g. americastestkitchen.com/articles/24-the-
    best-beef-stew used the same recipe vocabulary as a real recipe
    page but is structurally an article)."""
    kept, dropped = [], []
    # The domains table is the source of truth for blocking; the config list is
    # unioned in as a safety net so nothing is lost if the table hasn't been
    # seeded yet. AGGREGATORS (curated `domains.aggregator`, 2026-09-10 -
    # punchfork): thin wrappers whose directions live on the real publisher's
    # page, dropped under their own reason so the ledger counts them apart from
    # junk hosts. Both sets come from _blocked_root_domains, shared with the
    # SERP budget, root-domain grain matching the entry's root_domain(url).
    domain_block, aggregator_block = _blocked_root_domains()
    # URL-path fragments: the LIVE editable list (system_config), falling back to the
    # config.py seed (imported as DISALLOWED_URL_PATH_FRAGMENTS) if unset/unreadable.
    try:
        from input.pipeline.system_config import get_setting as _gs
        _frags = _gs("disallowed_url_path_fragments", None)
        _frags = _frags if isinstance(_frags, (list, tuple)) and _frags else DISALLOWED_URL_PATH_FRAGMENTS
    except Exception:
        _frags = DISALLOWED_URL_PATH_FRAGMENTS
    path_block = {str(f).lower() for f in _frags}
    for e in entries:
        domain = (e.get("domain") or "").lower()
        if domain in domain_block:
            e["_dropped_reason"] = f"disallowed-domain:{e.get('domain')}"
            dropped.append(e)
            continue
        if domain in aggregator_block:
            e["_dropped_reason"] = f"aggregator-host:{e.get('domain')}"
            dropped.append(e)
            continue
        url_lower = (e.get("url") or "").lower()
        bad_frag = next((f for f in path_block if f in url_lower), None)
        if bad_frag:
            e["_dropped_reason"] = f"disallowed-path:{bad_frag}"
            dropped.append(e)
            continue
        kept.append(e)
    return kept, dropped


class FilterFetch(NamedTuple):
    """The result of fetching one candidate for the is-recipe filter.

    Replaces a bare `Optional[tuple]`, where every failure collapsed to None and
    the caller could only write "fetch-failed" with no reason. That opacity is
    what let a captcha stub (HTTP 202, 213 bytes) be recorded as
    `no-recipe-structure` — a claim about content we never received.

    `ok` False ⇒ `failure` is a short human phrase saying WHY, suitable for both
    the run log and the ledger reason. `ok` True ⇒ the three signals are valid.
    """
    ok: bool
    text: str = ""
    has_recipe_jsonld: bool = False
    lang: str = ""
    source: str = "direct"
    failure: Optional[str] = None
    # The page's own title (og:title, else <title>) and its hreflang alternates
    # {lang: url}. A SEMrush page export carries NO titles, so without the first
    # the collection-title rule never saw a publisher harvest's pages; the second
    # is how the harvest tells a recipe from its translation on the same site.
    page_title: str = ""
    alternates: Optional[dict] = None

    @classmethod
    def failed(cls, why: str) -> "FilterFetch":
        return cls(ok=False, failure=why)


def _fetch_for_filter(url: str, *, unblocker: bool = False,
                      render: bool = False) -> FilterFetch:
    """Fetch a URL and return a `FilterFetch` — either the filter signals or an
    explicit reason we could not get the page.

    A failure is NEVER anonymous: `ok=False` always carries `failure`, a phrase
    the run log and the ledger both print. This is the R7 restructure — the old
    bare-`None` return forced the caller to invent a verdict ("no recipe
    structure") for pages it had never actually received.

    Three signals returned in one round-trip when `ok`:
      - `text` — phrase-scored against RECIPE_PHRASES for the English-
                  language is_recipe check.
      - `has_recipe_jsonld` — True iff the page publishes a
                  schema.org/Recipe block. Language-agnostic, and a
                  STRONG positive signal: any page that declares itself
                  a Recipe via structured data is, by author intent,
                  a recipe. We accept those unconditionally; the phrase
                  check is the fallback for pages without JSON-LD.
      - `lang_code` — ISO 639-1 detected from <html lang>, Content-Language
                  header, or fasttext on body text. Used by
                  `_is_recipe_filter` to decide whether to translate
                  before phrase-scoring; also stamped on the entry as
                  `_lang` for downstream extraction-stage translation.

    The JSON-LD + language signal landed 2026-05-29 after a Spanakorizo
    dish refresh dropped 21 of 23 Greek-language sites — all of which
    publish JSON-LD Recipe but failed the English-only phrase scorer.
    Trusting JSON-LD when present unlocks every non-English recipe site
    that follows the schema.org convention (which is virtually all of
    them); translation handles the rest.

    Uses the canonical fetch_with_full_fallback (UA chain -> Wayback)
    so step 3's filter sees the same response step 7's extract would.
    """
    try:
        # R2: `render` is passed when the DOMAIN is already known to need a real
        # browser (render_required). Without it the filter always fetched static
        # first, got a JS shell, and escalated — paying twice on every page of a
        # domain we had ALREADY learned about. mark_render_required wrote that
        # fact; nothing read it at the point where it saves a credit.
        resp, _meta = fetch_with_full_fallback(
            url, timeout=FETCH_TIMEOUT_S, unblocker=unblocker, render=render)
    except Exception as ex:
        return FilterFetch.failed(f"{type(ex).__name__}: {str(ex)[:120]}")
    src = (_meta or {}).get("source") or "direct"
    # REFUSE a response we did not actually receive the page from, BEFORE scoring
    # it. fetch_with_full_fallback accepts any 2xx, so a challenge interstitial
    # arrives looking like a success; phrase-scoring it yields 0 and the caller
    # concludes "not a recipe" about a page it never saw. The detector for this
    # already existed (`blocked_reason`) but was consulted only when deciding
    # whether to spend on the paid tier — never on the path that writes the verdict.
    # strict=True: this decides the candidate's FATE, not whether to spend a
    # credit. An eager false positive here throws away a real recipe.
    why = blocked_reason(resp, strict=True)
    if why:
        return FilterFetch.failed(f"{why} [via {src}]")
    try:
        text, jsonld, lang = _response_to_filter_signals(resp)
    except Exception as ex:
        return FilterFetch.failed(f"parse failed — {type(ex).__name__}: {str(ex)[:100]}")
    # Carry the fetch SOURCE (direct | unblocker | wayback) so the candidate log
    # can show where each page's content actually came from.
    try:
        _ptitle, _alts = _page_title_and_alternates(resp.text, getattr(resp, "url", url) or url)
    except Exception:
        _ptitle, _alts = "", None
    return FilterFetch(ok=True, text=text, has_recipe_jsonld=jsonld,
                       lang=lang, source=src, page_title=_ptitle, alternates=_alts)


_OG_TITLE_RE = re.compile(
    r"""<meta[^>]+property\s*=\s*["']og:title["'][^>]*>""", re.IGNORECASE)
_META_CONTENT_RE = re.compile(r"""content\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _page_title_and_alternates(html: str, base_url: str) -> tuple[str, Optional[dict]]:
    """(title, {lang: absolute url}) from a page's <head>. Title is og:title when
    present (it usually omits the site name), else <title>. Alternates are the
    `<link rel="alternate" hreflang="..">` set: the publisher's own statement that
    two URLs are the same page in different languages."""
    head = (html or "")[:400_000]
    title = ""
    m = _OG_TITLE_RE.search(head)
    if m:
        c = _META_CONTENT_RE.search(m.group(0))
        if c:
            title = c.group(1) or c.group(2) or ""
    if not title:
        m = _HTML_TITLE_RE.search(head)
        if m:
            title = m.group(1)
    title = " ".join(html_lib.unescape(title or "").split())
    alts: dict = {}
    for tag in _LINK_TAG_RE.findall(head):
        attrs = {k.lower(): (a or b or "") for k, a, b in _ATTR_RE.findall(tag)}
        if "alternate" not in (attrs.get("rel") or "").lower():
            continue
        hl = (attrs.get("hreflang") or "").strip().lower()
        href = (attrs.get("href") or "").strip()
        if not hl or not href or hl == "x-default":
            continue
        alts.setdefault(hl[:2], urljoin(base_url, html_lib.unescape(href)))
    return title, (alts or None)


def _response_to_filter_signals(resp) -> tuple[str, bool, str]:
    """Derive the three filter signals (lower-cased visible text, has_recipe_jsonld,
    lang_code) from an already-fetched response. Shared by `_fetch_for_filter` and
    the render-escalation path so both score the page exactly the same way."""
    # JSON-LD usually lives in <script type="application/ld+json"> blocks —
    # extract BEFORE we strip scripts for phrase-scoring text.
    #
    # `page_declares_recipe`, not `extract_recipe_jsonld`: this is the IS-IT-A-
    # RECIPE question, and it counts a GATED declaration too. 177milkstreet.com
    # publishes its Recipe JSON-LD in a <meta name="application/ld+json"> tag
    # with isAccessibleForFree=false; every page scored 0 structure and dropped
    # as "no-recipe-structure", which was simply false about the page. Whether
    # we can READ it is a later question, answered by the extractor on the full
    # markdown — which for this publisher usually succeeds (the Jordanian
    # flatbread came through complete: 3 ingredients, 4 steps).
    try:
        has_recipe_jsonld = page_declares_recipe(resp.text, resp.url)
    except Exception as e:
        print(f"      JSON-LD parse error for {getattr(resp, 'url', '?')!r}: {e}")
        has_recipe_jsonld = False

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    normalized_text = " ".join(soup.get_text(separator=" ").split())
    # Language detection runs on the visible text BEFORE we lower-case it;
    # fasttext is mixed-case aware. Header dict is passed in case the server set
    # Content-Language (some CDNs do).
    lang_code = detect_language(
        resp.text, headers=dict(resp.headers), visible_text=normalized_text,
    )
    # Phrase matching expects lower-cased text (RECIPE_PHRASES is all-lower).
    return normalized_text.lower(), has_recipe_jsonld, lang_code


# Score we stamp on entries whose JSON-LD detection passes them
# without needing the phrase check. 100 is well above any phrase-derived
# score (the scorer caps in the 50s on rich English pages), making the
# stamp visually distinctive in the log + downstream display ("score=100
# means JSON-LD bypass; score=NN means phrase-derived").
_JSONLD_PASS_SCORE = 100

# A title whose MAIN part (before the site-name separator) contains the PLURAL word
# "recipes" is a collection / listicle / index page — "30 Greek Recipes", "Best
# Dinner Recipes", "Greek Recipes" — NOT a single dish. Singular "recipe" ("Authentic
# Tzatziki Recipe") is welcomed. Two deliberate scoping choices:
#   • LEADING segment only — so a brand suffix ("… | Simply Recipes", "… - Allrecipes")
#     doesn't trigger it. We split on the usual title separators.
#   • TITLE only, never the URL — a real recipe very commonly lives under a /recipes/
#     PATH prefix (Milk Street /recipes/hummus, Zimmern /recipes/popovers); a URL rule
#     would nuke real recipes.
# This is a HARD reject that overrides even a JSON-LD pass: a collection page can embed
# Recipe JSON-LD (that's exactly the leak), so the title verdict wins.
# 2026-11-27: "－" (full-width dash, Tesco), "/" (Fresh Eggs Daily), "»", "›", "~", "‒",
# "―" added — each dropped a single recipe as a collection because the SITE NAME
# ("… Recipes") was read as part of the title. All still need whitespace on both sides.
_TITLE_SEP_RE = re.compile(r"\s+(?:[|–—:•·－/»›~‒―]|-)\s+")
_PLURAL_RECIPES_RE = re.compile(r"\brecipes\b", re.IGNORECASE)

# Listicle signature: a COUNT (number) followed — within a couple of adjective words —
# by a plural noun ("10 Dinners", "30 Projects", "25 Easy Weeknight Pastas"). Serious
# Eats and similar don't separate recipes from roundups, so this is the tell. Two
# guards keep it off real recipes:
#   • a plural that is a TIME / MEASURE / COUNT unit is NOT a listicle head — so
#     "Tzatziki in 15 Minutes", "4 Ingredients Banana Bread", "Serves 4" survive.
#   • a bare-number token only — "5-Ingredient Dinner" tokenizes as one hyphenated
#     token, not a number, so it's never a listicle.
_LISTICLE_NUM_RE = re.compile(r"^\d{1,3}$")
_PLURAL_WORD_RE = re.compile(r"^[a-z][a-z'-]*[a-rt-z]s$", re.IGNORECASE)  # ends in s, not 'ss'/'us'-ish handled by stoplist
_LISTICLE_UNIT_STOP = {
    # time
    "minutes", "mins", "seconds", "secs", "hours", "hrs", "days", "weeks", "months", "years",
    # measure / serving / quantity
    "servings", "calories", "grams", "kg", "cups", "tablespoons", "tbsps", "teaspoons",
    "tsps", "ounces", "oz", "pounds", "lbs", "ml", "liters", "litres", "pieces", "slices",
    "portions", "ingredients", "calorie", "carbs", "macros",
    # method counts: "Toad in the hole in 4 easy steps" is ONE recipe (BBC Good Food,
    # dropped as a listicle in job 3326, 2026-11-27).
    "steps", "stages", "layers",
}


def _looks_like_listicle(text: str) -> bool:
    """True if `text` has a `<number> … <plural-noun>` listicle head (not a unit/time)."""
    toks = re.findall(r"[A-Za-z0-9'\-]+", text)
    for i, t in enumerate(toks):
        if _LISTICLE_NUM_RE.match(t):
            for w in toks[i + 1:i + 4]:  # allow up to 2 adjectives between (10 Easy Dinners)
                if _PLURAL_WORD_RE.match(w) and w.lower() not in _LISTICLE_UNIT_STOP:
                    return True
    return False


def _looks_like_recipe_collection(title: str) -> bool:
    """True if `title` (an ENGLISH title) reads as a collection / listicle / index page,
    NOT a single dish. Two signals, both checked on the LEADING segment (before the
    site-name separator) so a brand suffix can't trigger it:
      1. the plural word 'recipes' ("30 Greek Recipes", "Greek Recipes"); and
      2. a number-then-plural listicle head ("10 Dinners", "30 Projects").
    Singular "recipe" ("Authentic Tzatziki Recipe") is welcomed. Non-English titles
    must be translated first (see `_english_title`) — the plural word differs per
    language ('recetas', 'συνταγές', 'ricette')."""
    if not title:
        return False
    lead = _TITLE_SEP_RE.split(title.strip(), 1)[0]
    return bool(_PLURAL_RECIPES_RE.search(lead)) or _looks_like_listicle(lead)


def _english_title(title: str, lang_code: str) -> str:
    """The English form of a SERP title for the collection check. English titles pass
    through; a non-English title is translated (small, cheap Haiku call — titles are a
    few tokens). Best-effort: a translation failure returns '' so we don't false-drop."""
    if not title:
        return ""
    if not is_non_english(lang_code):
        return title
    try:
        return translate_title(title, lang_code)
    except Exception as ex:
        print(f"      [collection-title] title-translate failed ({type(ex).__name__}); skipping check")
        return ""


def _filter_fetch_workers(*, single_host: bool, n: int) -> int:
    """How many candidate fetches run in flight during the is-recipe stage.
    system_config `filter_fetch_workers` (default 6); 1 = the old sequential loop.
    Forced to 1 for a single-host run (publisher harvest): parallel hits on one
    publisher are what trips anti-bot, and the gated-publisher breaker there wants
    to stop after a few pages without having prefetched a dozen more."""
    if single_host or n <= 1:
        return 1
    try:
        from input.pipeline.system_config import get_setting as _gs
        w = int(_gs("filter_fetch_workers", 6) or 1)
    except Exception:
        w = 6
    return max(1, min(w, 12))


def _is_recipe_filter(entries: list[dict], *, capture_source: str = "unknown",
                      capture_provenance: dict | None = None,
                      unblocker: bool = False, url_prefilter: bool = False,
                      keyword_prescreen: bool = False, prescreen_domain: str | None = None,
                      domain_lang: str | None = None,
                      exclude_words=None, should_cancel=None,
                      render_escalate: bool = True,
                      render: bool = False,
                      subject_words=None,
                      wait_seconds: float = 0.0,
                      ) -> tuple[list[dict], list[dict]]:
    """Fetch each URL, decide is-this-a-recipe via JSON-LD first, then
    phrase check (with translation for non-English pages) as fallback.
    Stamps `recipe_score` and `_lang` on every entry.

    Every decision is also logged as a labeled training sample (best-effort,
    off the hot path, separate git-ignored training.db) via
    `intake.training_capture` — input content + signals + score + decision +
    reason — so we accumulate an is-recipe classifier dataset as a free
    byproduct. `capture_source`/`capture_provenance` tag which surface called us
    (dish_batch vs domain_harvest). See docs/corpus-ml-strategy.md.

    Decision tree:
      1. Fetch fails (HTTP / timeout / parse) -> DROP with reason 'fetch-failed'.
      2. Page publishes schema.org/Recipe JSON-LD -> KEEP with score=100.
         The site declared itself a recipe; we don't second-guess it.
         Catches non-English recipe sites where the phrase scorer would
         have dropped them on language alone — and skips translation cost
         entirely, since JSON-LD is language-agnostic.
      3. No JSON-LD, non-English page -> translate visible text via
         Haiku, then phrase-score against RECIPE_PHRASES. Catches
         non-English recipe sites that don't publish JSON-LD.
      4. No JSON-LD, English page -> phrase-score directly.
      5. KEEP if score >= IS_RECIPE_THRESHOLD, else DROP.

    `_lang` is stamped on every kept entry so downstream extraction can
    translate again at markdown_to_recipe time (one source of truth on
    language detection — filter and extract agree).

    Returns (kept, dropped).
    """
    # ε-EXPLORATION rate: a small random fraction of would-be url-prefilter SKIPS are let
    # through the full fetch+verify anyway, to mint UNBIASED ground-truth labels in the
    # region the filter skips (else the is-recipe classifier trains only on survivors and
    # re-learns the filter's blind spots). See docs/corpus-ml-strategy.md.
    explore_rate = 0.0
    if url_prefilter or keyword_prescreen:
        try:
            from input.pipeline.system_config import get_setting as _gs
            explore_rate = float(_gs("url_prefilter_explore_rate", 0.08) or 0.0)
        except Exception:
            explore_rate = 0.08

    # KEYWORD PRE-SCREEN (opt-in): one batched Haiku call up front classifies every
    # candidate recipe-vs-not from its URL slug + SEMrush Top Keyword, so confident
    # non-recipes are dropped BEFORE the (expensive) fetch + whole-page translation. Used
    # on non-English mixed publishers where the post-fetch path is a full-page translate
    # (~40 s/URL). Negative-only: only a 'not' verdict drops (in the loop below). Best-
    # effort — any failure leaves verdicts empty → nothing dropped. See docs/keyword-prescreen.md.
    _prescreen: dict = {}
    if keyword_prescreen and entries:
        try:
            from intake.url_prescreen import prescreen as _kw_prescreen
            kw_map = {}
            dom = prescreen_domain or (
                (capture_provenance or {}).get("domain") if capture_provenance else None)
            if dom:
                try:
                    from input.pipeline.dish_keywords import keywords_for_domain
                    kw_map = keywords_for_domain(dom)
                except Exception:
                    kw_map = {}
            _prescreen = _kw_prescreen([e["url"] for e in entries], keyword_map=kw_map)
            if _prescreen:
                _n_not = sum(1 for v in _prescreen.values() if v == "not")
                print(f"  [kw-prescreen] {len(_prescreen)} classified, {_n_not} 'not' "
                      f"(dropped pre-fetch){' + keywords' if kw_map else ' (slugs only)'}")
        except Exception as ex:
            print(f"  [kw-prescreen] skipped: {type(ex).__name__}: {ex}")

    # Scoring language:
    #  - DOMAIN-context call (publisher harvest, domain_lang is a string incl. '') → the
    #    curator-set domains.language (normalized, 'gr'→'el') is AUTHORITATIVE; '' (unspecified)
    #    defaults to the instance base language. Per-page auto-detect is NOT trusted here.
    #  - No-domain call (the multi-domain dish batch passes domain_lang=None) → there's no one
    #    domain, so fall back to each result's PER-PAGE detected language (computed in the loop).
    _base_lang = instance_base_language()
    _has_domain_ctx = domain_lang is not None
    _fixed_page_lang = (normalize_lang(domain_lang) or _base_lang) if _has_domain_ctx else None

    kept, dropped = [], []

    # Bounded render-escalation prerequisites for this run: the feature is on and
    # BYOK unblocker creds exist. WHICH entries may escalate is decided per-entry
    # (below) so a multi-domain dish batch can escalate only its render-flagged
    # domains, while a single-domain publisher harvest escalates the whole run.
    _render_ready = bool(render_escalate and unblocker_available())
    # Only escalate a page whose PLAIN fetch came back SUSPICIOUSLY THIN — the
    # signature of a JS shell (nav only, body injected client-side, e.g. Boston
    # Globe's ~2.2k-char shell). A page that returned its FULL text but simply
    # isn't a recipe (a news/restaurant feature) is NOT a shell — rendering it
    # again would only burn a credit to confirm what we already know. Configurable.
    _render_thin_chars = 3500
    # PROBE (the chicken-and-egg fix): a render escalation normally fires only for a
    # domain ALREADY known to need a real browser (render_required / unblocker). But a
    # FRESH JS site (e.g. delish.com) is never flagged until one of its pages is rescued
    # — so its every page comes back a thin stub, is dropped, and it's never learned.
    # When probing is on, a would-be-dropped THIN stub on a not-yet-eligible domain still
    # gets ONE render attempt; a success stamps `_render_escalated`, so the caller's
    # auto-learn (mark_render_required) flags the domain and the NEXT run renders it up
    # front. Bounded per-domain-per-run so a genuinely-thin non-recipe site can't burn
    # many credits confirming it's not a recipe. Configurable.
    _render_probe = True
    _render_probe_max = 3
    try:
        from input.pipeline.system_config import get_setting as _gs2
        _render_thin_chars = int(_gs2("render_escalate_thin_chars", 3500) or 3500)
        _render_probe = bool(_gs2("render_escalate_probe", True))
        _render_probe_max = int(_gs2("render_escalate_probe_max", 3) or 0)
    except Exception:
        pass
    _probe_counts: dict[str, int] = {}   # host -> probe escalations spent this run

    def _host_of(u: str) -> str:
        try:
            return u.split("//", 1)[1].split("/", 1)[0].lower() if "//" in u else ""
        except Exception:
            return ""

    # FILTER-STAGE translation cap: for a non-English page with no JSON-LD we translate the
    # visible text only to phrase-score keep-vs-drop — the EXTRACTION stage re-translates the
    # FULL page for the canonical recipe, so a cap here never degrades final quality; the only
    # risk is a false DROP of a recipe whose ingredients/method sit past the cut (long-intro
    # blogs). Translation latency is dominated by OUTPUT tokens, so capping the input ≈ caps the
    # cost. 0 = no cap (translate whole page). Configurable. See docs/keyword-prescreen.md.
    _xlate_max = 6000
    try:
        from input.pipeline.system_config import get_setting as _gs3
        _xlate_max = int(_gs3("filter_translate_max_chars", 6000) or 0)
    except Exception:
        pass

    def _render_rescue(e: dict, url: str, i: int) -> bool:
        """LAST RESORT for a JS-rendered publisher (e.g. Boston Globe) whose article
        body is injected client-side: the cheap render=False verify scored only the
        nav shell and would DROP a real recipe. Re-fetch this ONE page with a real
        browser (unblocker render=True) and re-evaluate. Bounded: fires only on a
        would-be drop, once per URL, only when the plain fetch looked like a THIN JS
        shell (a full non-recipe page is dropped without paying for a render), and only
        when the entry is either render-eligible (the harvest is unblocker-flagged OR the
        caller marked it `_allow_render`) OR — for a not-yet-learned domain — within the
        bounded PROBE budget (so a fresh JS site can be auto-learned). Returns True iff it
        now qualifies; on failure it leaves the caller's original verdict/score intact."""
        if not _render_ready:
            return False
        # R2: the capture was ALREADY the rendered variant (render_required domain, or
        # a prior escalation), so re-rendering asks the same question again. This is
        # what made 177milkstreet log "still scores N rendered" and then pay to
        # discover it a second time at extract.
        if e.get("_rendered_upfront") or e.get("_render_escalated"):
            return False
        # Skip pages that already returned their full text — they're genuinely not a
        # recipe, not a JS shell, so a render won't change the answer (saves a credit).
        if len(e.get("_cap_text") or "") >= _render_thin_chars:
            return False
        eligible = bool(unblocker or e.get("_allow_render"))
        probed = False
        if not eligible:
            # Domain isn't (yet) known to need a browser. PROBE this thin stub anyway,
            # bounded per-domain-per-run, so a fresh JS site (delish.com) can earn its
            # render_required flag on a success — otherwise it's dropped forever.
            if not (_render_probe and _render_probe_max):
                return False
            host = _host_of(url)
            if _probe_counts.get(host, 0) >= _render_probe_max:
                return False
            _probe_counts[host] = _probe_counts.get(host, 0) + 1
            probed = True
        try:
            # R1: go through fetch_with_full_fallback, NOT fetch_via_unblocker.
            # Only the former consults the page cache — the direct unblocker call
            # bypassed it in BOTH directions, so this rendered page was never
            # stored and the winner-extract had to fetch it again. Measured
            # 2026-08-13 on 177milkstreet: 54 unblocker calls for 20 URLs.
            # The harvest already wraps this whole phase in page_cache.enabled().
            resp2, _meta2 = fetch_with_full_fallback(
                url, timeout=FETCH_TIMEOUT_S, unblocker=True, render=True)
        except Exception as ex:
            print(f"      [render-escalate] {type(ex).__name__}: {ex}")
            return False
        if resp2 is None:
            return False
        # Same refusal as `_fetch_for_filter`: a rendered response can ALSO be a
        # challenge stub. Scoring it yields 0 and the caller would file the page
        # `no-recipe-structure` — the exact mislabel R7 exists to stop. Stamp the
        # reason so the drop site can say "blocked", not "not a recipe".
        why2 = blocked_reason(resp2, strict=True)
        if why2:
            e["_blocked_reason"] = f"{why2} [rendered]"
            print(f"      [render-escalate] {url}\n"
                  f"      why: {why2} — refusing to score a page we never received")
            return False
        try:
            text2, jsonld2, lang2 = _response_to_filter_signals(resp2)
        except Exception as ex:
            print(f"      [render-escalate] parse failed: {type(ex).__name__}: {ex}")
            return False
        n = len(entries)
        # Score the rendered page WITHOUT mutating e yet — only adopt it on success.
        used_translation = False
        if jsonld2:
            score = _JSONLD_PASS_SCORE
        else:
            scored = text2
            if is_non_english(lang2):
                try:
                    tr = translate_markdown(text2, lang2)
                    if is_translation_plausible(text2, tr.translated_markdown,
                                                complete=not tr.truncated)[0]:
                        scored = tr.translated_markdown.lower()
                        used_translation = True
                except Exception:
                    pass
            score = score_recipe_text(scored)
        if jsonld2 or score >= IS_RECIPE_THRESHOLD:
            # SUCCESS — adopt the rendered signals (better content + training label).
            e["_cap_text"] = text2
            e["_lang"] = lang2
            e["_render_escalated"] = True
            e["recipe_score"] = score
            e["jsonld_recipe"] = bool(jsonld2)
            if used_translation:
                e["_translated_for_filter"] = True
            kept.append(e)
            tag = "json-ld" if jsonld2 else f"score={score:>2}"
            print(f"  [{i:>2}/{n}] {'unblocker':<9} KEEP {tag}* {url}  (render-{'probe' if probed else 'escalated'})")
            return True
        # FAILURE — quiet sub-note (NOT a decision line); the caller logs the drop
        # and keeps the original plain score. No mutation of e.
        print(f"      [render-escalate] {url} still scores {score} rendered — not a recipe")
        return False

    # TRUST-EXTRACTION hosts: publishers whose real recipes have an unconventional
    # structure the cheap gate + cascade wrongly drop (Boston Globe) — keep their
    # candidates past the structure gate + cascade catch → the extractor decodes them.
    try:
        from input.pipeline.domains_lib import get_trust_extraction_hosts
        _trust_hosts = get_trust_extraction_hosts()
    except Exception:
        _trust_hosts = set()

    _src_tally: dict = {}   # fetch-source summary, printed before return
    # Gated-publisher breaker state (see the no-struct branch below). Only a
    # single-host run can be judged this way — a dish batch mixes publishers.
    _hosts = {(root_domain(e.get("url") or "") or "").lower() for e in entries}
    _single_host = next(iter(_hosts)) if len(_hosts) == 1 and "" not in _hosts else ""
    _nostruct_streak = 0
    # ---- PASS 1: pre-fetch gates, in order, sequential (cheap, no network) ----
    # Decides which candidates need a fetch at all. Drops here are the same drops
    # the old single loop made before its fetch line; only their log lines now
    # print together, ahead of the fetch stage.
    plan: list[tuple[int, dict, bool]] = []   # (i, entry, render_now)
    for i, e in enumerate(entries, start=1):
        # Cooperative cancel: a long publisher harvest can be aborted between
        # candidates (each is a fetch + score, the slow unit). Raises up to the job
        # runner → status 'cancelled'.
        if should_cancel and should_cancel():
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled(f"cancelled after {i - 1}/{len(entries)} candidates")
        url = e["url"]
        if _trust_hosts:
            _h = url.split("//", 1)[-1].split("/", 1)[0].lower()
            _h = _h[4:] if _h.startswith("www.") else _h
            if _h in _trust_hosts or (root_domain(url) or "").lower() in _trust_hosts:
                e["_trust_extraction"] = True
        # PER-DOMAIN EXCLUSION (admin-set, exclusionary): a URL whose path SECTION matches
        # one of this publisher's exclude words (bostonchefs: restaurant/chef/news) is the
        # site's own "not a recipe" taxonomy — skip outright, overriding any food word. No
        # ε-exploration (admin is certain). Distinct from the global, non-exclusionary food
        # gate below. See url_word_lists.url_excluded_by_domain.
        if exclude_words:
            from input.pipeline.url_word_lists import url_excluded_by_domain
            if url_excluded_by_domain(url, exclude_words):
                e["recipe_score"] = 0
                e["_dropped_reason"] = "domain-exclude"
                dropped.append(e)
                print(f"  [{i:>2}/{len(entries)}] EXCLUDE     {url}")
                continue
        # OPTIONAL URL-text skip (opt-in per caller) — drop URLs whose path names no
        # food/recipe word BEFORE the (paid) fetch, using the shared self-learning word
        # lists. The single canonical place for the pre-fetch skip, so the harvest AND
        # the dish batch share it. See input.pipeline.url_word_lists.
        # A candidate found by a NON-base-language query line skips the pre-filter
        # outright: the learned word lists are Latin/English, so a Chinese site's
        # pinyin or numeric path reads as "no signal" when it is really "no
        # vocabulary". Job #2010 (Xiamen Chow Mei Fun, Chinese-only line,
        # 2026-09-13): 13 of 22 results URL-SKIPped before any fetch, zero
        # candidates survived. The fetch-verify (which DOES read the page in its
        # own language) is the judge for these; the pre-filter only ever saved a
        # fetch. Non-latin-script paths are also let through inside the function.
        _foreign_line = any((h or "en")[:2].lower() != _base_lang
                            for h in (e.get("_hls") or []))
        # A result the TITLE SCREEN just read as "the dish" is not pre-filtered on
        # its URL words: the title is the stronger evidence. Jobs 3324/3339
        # (2026-11-27) never fetched davidlebovitz.com/moroccan-preser-1,
        # feastingathome.com/how-to-preserve-lemons ("Easy Preserved Lemons
        # Recipe") or a "Mung Bean Soup" page for want of a food word in the path.
        _title_says_dish = e.get("_title_verdict") == "same"
        if url_prefilter and not _foreign_line and not _title_says_dish:
            from input.pipeline.url_word_lists import url_lacks_recipe_signal
            # subject_words = what this run is FOR. A dish refresh must never
            # pre-filter away the word it searched for: Tiramisu dropped 48 of 94
            # results before the fetch because `tiramisu` was not among the 2,085
            # learned food words (job 914, 2026-08-22).
            if url_lacks_recipe_signal(url, extra_food=subject_words):
                if random.random() < explore_rate:
                    # ε-exploration: verify this would-be-skip anyway → unbiased label.
                    e["_explore"] = True
                    print(f"  [{i:>2}/{len(entries)}] fetched anyway: the address does not look like a recipe page, "
                          f"but one in a while is checked to keep that rule honest  {url}")
                    # fall through to the normal fetch+verify+capture path below
                else:
                    e["recipe_score"] = 0
                    e["_dropped_reason"] = "url-prefilter"
                    dropped.append(e)
                    print(f"  [{i:>2}/{len(entries)}] NO  - not fetched: the address does not look like a recipe page  {url}")
                    continue
        # Collection/listicle guard (English fast-path) — a plural-"recipes" SERP title
        # ("30 Greek Recipes") is an index page, not a dish. Drop BEFORE the fetch.
        # Non-English titles don't match the English word here; they're caught
        # post-fetch via the translated title (below).
        if _looks_like_recipe_collection(e.get("title", "")):
            e["recipe_score"] = 0
            e["_dropped_reason"] = "collection-title"
            dropped.append(e)
            print(f"  [{i:>2}/{len(entries)}] NO  - not fetched: the title is a list of recipes, not one recipe  {url}  (title: {e.get('title','')!r})")
            continue
        # KEYWORD PRE-SCREEN drop (negative-only): the up-front Haiku pass judged this URL a
        # clear non-recipe from its slug/keyword — skip the fetch + full-page translate. Same
        # ε-exploration as url_prefilter so we still mint unbiased labels in the skipped region.
        if keyword_prescreen and _prescreen.get(url) == "not":
            if random.random() < explore_rate:
                e["_explore"] = True
                print(f"  [{i:>2}/{len(entries)}] KW-EXPLORE  {url}  (would-skip; verifying for training)")
            else:
                e["recipe_score"] = 0
                e["_dropped_reason"] = "kw-prescreen"
                dropped.append(e)
                print(f"  [{i:>2}/{len(entries)}] KW-SKIP     {url}")
                continue
        plan.append((i, e, bool(render or e.get("_allow_render"))))

    # ---- PASS 2: fetch + judge. Fetches run AHEAD on a bounded pool; judging stays
    # strictly sequential and in order, so every decision, print, streak and tally
    # below is unchanged. workers=1 is the old loop exactly. Single-host runs
    # (publisher harvests) stay at 1 — hammering one publisher is how to get blocked.
    _workers = _filter_fetch_workers(single_host=bool(_single_host), n=len(plan))
    _pool = None
    _futs: dict = {}
    if _workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        _pool = ThreadPoolExecutor(max_workers=_workers, thread_name_prefix="isrecipe-fetch")
    _lookahead = max(1, _workers * 2)

    def _prefetch_from(k: int) -> None:
        if _pool is None:
            return
        for j in range(k, min(len(plan), k + _lookahead)):
            if j not in _futs:
                _pi, _pe, _prn = plan[j]
                # A pool thread starts with an EMPTY context, so without the copy
                # these fetches lose the job's acquisition context (their ledger
                # rows carried no job id: 613 of 949 rows on 2026-11-20/21) and
                # the page-cache switch. One copy per task — a context cannot be
                # entered by two threads at once.
                _futs[j] = _pool.submit(contextvars.copy_context().run, _fetch_for_filter,
                                        _pe["url"], unblocker=unblocker, render=_prn)

    def _stop_prefetch() -> None:
        if _pool is None:
            return
        for _f in _futs.values():
            _f.cancel()
        _pool.shutdown(wait=False, cancel_futures=True)

    if _pool is not None:
        print(f"      {len(plan)} page(s) to fetch, {_workers} at a time", flush=True)
    # WAIT BETWEEN PAGE REQUESTS (curator, 2026-11-24). atreatsaffair.com served
    # three pages directly, then timed out every direct request for the rest of
    # the run: each page then cost a 10 s timeout plus a paid fetch (job 3163).
    # A publisher harvest hands in its per-domain pause; it is taken before every
    # request after the first, never after a page that came from our own cache
    # (no request was made). Sequential runs only: with a fetch pool the requests
    # are already in flight, and the pool is never used for a single host.
    _wait = max(0.0, float(wait_seconds or 0.0)) if _pool is None else 0.0
    _last_src = None
    # RANDOMISED (curator, 2026-11-24): each pause is drawn evenly between half
    # and one and a half times the set value, so the average is the set value
    # and the requests do not arrive on a clock.
    if _wait:
        print(f"      waiting {_wait * 0.5:g}-{_wait * 1.5:g}s (random, average {_wait:g}s) "
              f"between page requests: about {int(_wait * max(0, len(plan) - 1) / 60)} min "
              f"of waiting for {len(plan)} page(s)", flush=True)
    for k, (i, e, _render_now) in enumerate(plan):
        if _wait and k > 0 and "cache" not in (_last_src or ""):   # source is "page-cache"
            _until = time.monotonic() + random.uniform(_wait * 0.5, _wait * 1.5)
            while True:
                _left = _until - time.monotonic()
                if _left <= 0:
                    break
                time.sleep(min(2.0, _left))
                if should_cancel and should_cancel():
                    break
        if should_cancel and should_cancel():
            _stop_prefetch()
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled(f"cancelled after {i - 1}/{len(entries)} candidates")
        url = e["url"]
        _prefetch_from(k)
        # Heartbeat BEFORE the wait (curator, 2026-09-06: two dish refreshes were
        # cancelled as "dead" while a delish.com fetch ground through the unblocker
        # ladder in silence). Says what we are waiting on.
        print(f"  [{i:>2}/{len(entries)}] fetching    {url}", flush=True)
        if _pool is not None:
            result = _futs.pop(k).result()
        else:
            result = _fetch_for_filter(url, unblocker=unblocker, render=_render_now)
        if _render_now:
            # Already the rendered variant — the escalation has nothing left to try.
            # DELIBERATELY not `_render_escalated`: that flag drives the auto-learn
            # (mark_render_required) and must keep meaning "a render RESCUED this",
            # not "we started rendered because we already knew".
            e["_rendered_upfront"] = True
        _last_src = getattr(result, "source", None)
        if not result.ok:
            e["recipe_score"] = 0
            # The reason travels with the drop. `fetch-failed` keeps its prefix so
            # the ledger's _REASON_MAP still classifies it (longest-prefix match),
            # while the suffix says WHAT we saw — the difference between "this page
            # is not a recipe" and "we were served a captcha".
            e["_dropped_reason"] = f"fetch-failed: {result.failure}"
            dropped.append(e)
            # ASCII only in log lines: the job runner's stdout is cp1252 on this
            # host and box-drawing characters raise UnicodeEncodeError mid-harvest.
            print(f"  [{i:>2}/{len(entries)}] {'':<9} FETCH-FAIL  {url}")
            print(f"                        why: {result.failure}")
            _src_tally["fetch-fail"] = _src_tally.get("fetch-fail", 0) + 1
            continue
        text, has_recipe_jsonld, lang_code, src = (
            result.text, result.has_recipe_jsonld, result.lang, result.source)
        e["_fetch_source"] = src
        _src_tally[src] = _src_tally.get(src, 0) + 1
        # Decision-line prefix carrying the fetch source (direct | unblocker | wayback),
        # so every post-fetch KEEP/DROP line shows where the content came from — aligned
        # in the same column as the [N/total] index.
        # Plain words for where the page came from (the stored `_fetch_source` is unchanged).
        _src_words = {"direct": "fetched directly", "unblocker": "paid fetch", "wayback": "web archive",
                      "page-cache": "our own copy"}.get(src, src)
        _dl = f"  [{i:>2}/{len(entries)}] {_src_words + ':':<17}"
        e["_lang"] = lang_code
        e["_cap_text"] = text  # transient: byproduct training capture (popped before return)
        if result.alternates:
            e["_alternates"] = result.alternates
        # A candidate that arrived WITHOUT a title (every SEMrush page export) takes
        # the page's own, and gets the collection check it has so far skipped: the
        # pre-fetch check above had nothing to read (2026-11-27, lacuisinedegeraldine.fr:
        # "25 idees de salades composees" kept as a recipe on its structured data).
        _title_from_page = False
        if not (e.get("title") or "").strip() and result.page_title:
            e["title"] = result.page_title
            _title_from_page = True
        # Effective scoring language for THIS page: the fixed domain language (publisher
        # harvest), else the per-page detected language (dish batch / no domain), else base.
        _eff_lang = _fixed_page_lang or normalize_lang(lang_code) or _base_lang

        # Collection guard (non-English) — the SERP title was in the source language,
        # so the English fast-path above couldn't see it. Translate the title now and
        # re-check. Runs BEFORE the JSON-LD branch so it overrides a JSON-LD pass (a
        # non-English listicle can carry Recipe JSON-LD too).
        if is_non_english(lang_code):
            title_en = _english_title(e.get("title", ""), lang_code)
            if _looks_like_recipe_collection(title_en):
                e["recipe_score"] = 0
                e["_dropped_reason"] = "collection-title"
                dropped.append(e)
                print(f"{_dl} NO  - a list of recipes, not one recipe [{lang_code}]  {url}  (title in English: {title_en!r})")
                continue
        elif _title_from_page and _looks_like_recipe_collection(e.get("title", "")):
            e["recipe_score"] = 0
            e["_dropped_reason"] = "collection-title"
            dropped.append(e)
            print(f"{_dl} NO  - a list of recipes, not one recipe  {url}  (page title: {e.get('title')!r})")
            continue

        if has_recipe_jsonld:
            # Author declared this a recipe via structured data. Trust it.
            # Language-agnostic; no translation needed at this stage.
            e["recipe_score"] = _JSONLD_PASS_SCORE
            e["jsonld_recipe"] = True
            kept.append(e)
            lang_tag = f" [{lang_code}]" if is_non_english(lang_code) else ""
            print(f"{_dl} yes - has a recipe card{lang_tag}  {url}")
            continue

        # RECIPE CARD MISSING: the page shows a recipe plugin's unrendered
        # shortcode where the recipe should be (validators.dead_recipe_card). No
        # structured data either (the branch above), so there is no recipe on
        # this page to extract, whatever words the story text contains. A FACT
        # about the page, not an inference: not offered for reconsideration.
        _dead = dead_recipe_card(text)
        if _dead:
            e["recipe_score"] = 0
            e["jsonld_recipe"] = False
            e["_dropped_reason"] = f"recipe-card-missing: {_dead[:60]}"
            dropped.append(e)
            print(f"{_dl} NO  - the page is gone or has no recipe on it ({_dead[:40]})  {url}")
            continue

        # No JSON-LD. Score by the EFFECTIVE language (_eff_lang: domain language for a
        # publisher harvest, else the page's detected language for a dish batch). Two cases:
        #  (a) that language has a phrase pack (or == base) → score RAW text against base+page
        #      lists (no per-page translation). A site MIXES base + its own language in the
        #      recipe body/headers, so score_recipe_bilingual sums both disjoint vocabularies
        #      (cross hits ~0; when page==base it's just the base list once).
        #  (b) language ≠ base AND no pack → translate (capped) then phrase-score (legacy path).
        if recipe_phrase_lang_available(_eff_lang) or _eff_lang == _base_lang:
            # FREE structural gate: a real recipe has BOTH an ingredients section AND a method
            # section (bilingual, accent-insensitive). A vocabulary-rich GUIDE/tips article has
            # at most one → dropped. This replaces the raw phrase-COUNT threshold, which
            # false-kept verbose guides. recipe_score (the count) is still stamped for the
            # training record + ranking signal, but it's not the keep decision.
            score, thr = score_recipe_bilingual(text, _eff_lang)
            e["recipe_score"] = score
            e["jsonld_recipe"] = False
            e["_lang_phrase_scored"] = True
            tag = "" if _eff_lang == _base_lang else f" [{_eff_lang}]"
            if has_recipe_structure(text, _base_lang, _eff_lang):
                kept.append(e)
                print(f"{_dl} yes - no recipe card, but it reads like a recipe (score {score}){tag}  {url}")
            elif e.get("_trust_extraction"):
                # Per-domain trust override: this publisher's pages are known to
                # carry a real recipe that the cheap structure gate can't see
                # (unconventional markup — e.g. Boston Globe's story-format
                # recipes with no "Ingredients" heading). The full extractor
                # decodes them correctly, so keep the entry and let extraction
                # do the real parse. Safe because trust is granted per-host on
                # the domains master, typically paired with a SEMrush URL=recipe
                # filter that already constrains the candidate set. See
                # docs/recipe-candidate-pipeline.md (Stage 2, trust gate).
                kept.append(e)
                print(f"{_dl} yes - trusted publisher, its recipes are laid out unusually (score {score}){tag}  {url}")
            elif _render_rescue(e, url, i):
                continue
            elif e.get("_blocked_reason"):
                # The render escalation got a challenge stub, not the page. This is
                # an ACQUISITION failure, not a judgment about the content — it must
                # not be filed as "no recipe structure" (overturnable → salvageable).
                e["_dropped_reason"] = f"fetch-failed: {e['_blocked_reason']}"
                dropped.append(e)
                print(f"{_dl} NO  - the page could not be fetched  {url}\n"
                      f"                        why: {e['_blocked_reason']}")
            else:
                e["_dropped_reason"] = "no-recipe-structure"
                dropped.append(e)
                print(f"{_dl} NO  - it has no ingredient list and method to be found (score {score}){tag}  {url}")
                # GATED-PUBLISHER BREAKER (mollybaz.com, 2026-09-08): a single-
                # host run whose first pages ALL come back as full, real pages
                # with no recipe structure is a membership wall, not bad luck —
                # the recipe body is behind a login the server does not have.
                # Each candidate costs two paid fetches; 119 of them buy
                # nothing. Stop after GATED_ABORT_AFTER in a row with no keep,
                # say so loudly, and leave the rest un-fetched. The curator's
                # answer is the domain's Human-capture-only flag (📋 Queue +
                # bookmarklet, signed in), as for Milk Street.
                _nostruct_streak += 1
                if (_single_host and not kept and _nostruct_streak >= GATED_ABORT_AFTER
                        and k + 1 < len(plan)):
                    rest = [_pe for (_pi, _pe, _prn) in plan[k + 1:]]
                    for r in rest:
                        r["recipe_score"] = 0
                        r["_dropped_reason"] = "gated-suspected: not fetched"
                        dropped.append(r)
                    print(f"\n  !! GATED PUBLISHER SUSPECTED — {_single_host}: the first "
                          f"{_nostruct_streak} pages fetched fine but carry NO recipe structure "
                          f"(a membership/login wall). Stopping here; {len(rest)} candidates "
                          f"left un-fetched to save unblocker credits. If the site really is "
                          f"members-only, set 'Human capture only' on the domain and use "
                          f"📋 Queue + your bookmarklet.\n", flush=True)
                    _stop_prefetch()
                    break
            continue

        # language ≠ base AND no phrase pack for it: translate the page's text (in its own
        # language), capped to _xlate_max for the filter only (extraction re-translates in full).
        xtext = text[:_xlate_max] if (_xlate_max and len(text) > _xlate_max) else text
        try:
            tr = translate_markdown(xtext, _eff_lang)
            ok, why = is_translation_plausible(xtext, tr.translated_markdown,
                                               complete=not tr.truncated)
            if not ok:
                e["_dropped_reason"] = f"translation-suspect:{why}"
                dropped.append(e)
                print(f"{_dl} NO  - its translation could not be trusted [{_eff_lang}: {why}]  {url}")
                continue
            score = score_recipe_text(tr.translated_markdown.lower())
            e["recipe_score"] = score
            e["jsonld_recipe"] = False
            e["_translated_for_filter"] = True
            if score >= IS_RECIPE_THRESHOLD:
                kept.append(e)
                print(f"{_dl} yes - reads like a recipe once translated (score {score}) [{_eff_lang}]  {url}")
            elif _render_rescue(e, url, i):
                continue
            else:
                e["_dropped_reason"] = f"recipe-score<{IS_RECIPE_THRESHOLD}"
                dropped.append(e)
                print(f"{_dl} NO  - does not read like a recipe once translated (score {score}) [{_eff_lang}]  {url}")
        except Exception as ex:
            # Translation API failure -> raw phrase check rather than dropping. Logged loudly.
            print(f"      translation failed ({type(ex).__name__}: {ex}); the page is judged in its own language instead")
            score = score_recipe_text(text)
            e["recipe_score"] = score
            e["jsonld_recipe"] = False
            e["_translation_failed"] = True
            if score >= IS_RECIPE_THRESHOLD:
                kept.append(e)
                print(f"{_dl} yes - reads like a recipe untranslated (score {score}) [{_eff_lang}]  {url}")
            elif _render_rescue(e, url, i):
                continue
            else:
                e["_dropped_reason"] = f"recipe-score<{IS_RECIPE_THRESHOLD}"
                dropped.append(e)
                print(f"{_dl} NO  - does not read like a recipe untranslated (score {score}) [{_eff_lang}]  {url}")

    # LLM cascade (system_config `is_recipe_cascade_mode`: off | shadow | decide;
    # back-compat with the legacy `is_recipe_cascade_shadow` bool). shadow_classify
    # stamps a three-way verdict (recipe|not_recipe|poor_quality) on the gray zone
    # (content-bearing, non-JSON-LD candidates); capture (below) records BOTH the
    # HEURISTIC decision and the cascade verdict. In 'decide' mode we then re-partition
    # kept/dropped per the asymmetric rescue/catch policy — AFTER capture, so the
    # training label stays the heuristic's call. Best-effort. See docs/is-recipe-classifier.md.
    _stop_prefetch()

    _casc_mode = "off"
    try:
        from intake.isrecipe_cascade import cascade_mode, shadow_classify
        _casc_mode = cascade_mode()
        if _casc_mode in ("shadow", "decide"):
            shadow_classify(kept + dropped)
    except Exception as _ex:  # never let the cascade break a harvest
        print(f"      the second opinion on borderline pages could not run ({type(_ex).__name__}: {_ex})")

    # Byproduct training-data capture (best-effort, off the hot path, separate
    # git-ignored training.db). One labeled sample per HEURISTIC decision + the cascade
    # verdict; then pop the transient content so it never leaks into the downstream JSON.
    try:
        from intake.training_capture import capture_samples
        capture_samples(kept, dropped, source=capture_source,
                        provenance=capture_provenance,
                        threshold=IS_RECIPE_THRESHOLD)
    except Exception:
        pass

    # DECIDE mode: now let the cascade override the heuristic (rescue lost recipes /
    # catch quality-leaks). Done AFTER capture so training keeps the heuristic label.
    if _casc_mode == "decide":
        try:
            from intake.isrecipe_cascade import apply_decide
            apply_decide(kept, dropped)
        except Exception as _ex:
            print(f"      the second opinion could not be applied ({type(_ex).__name__}: {_ex})")
    for _e in kept:
        _e.pop("_cap_text", None)
    for _e in dropped:
        _e.pop("_cap_text", None)
    if _src_tally:
        # One-line fetch tiering summary: where the content actually came from.
        # "unblocker" here = the paid tier rescued a page direct fetch lost;
        # "wayback" = both live tiers failed and the archive carried it.
        _tally_words = (("direct", "fetched directly"), ("unblocker", "through the paid fetch service"),
                        ("wayback", "from the web archive"), ("page-cache", "from our own copy"),
                        ("fetch-fail", "could not be fetched"))
        _parts = ", ".join(f"{_src_tally[k]} {w}" for k, w in _tally_words if k in _src_tally)
        _extra = ", ".join(f"{v} {k}" for k, v in sorted(_src_tally.items())
                           if k not in ("direct", "unblocker", "wayback", "page-cache", "fetch-fail"))
        print(f"      where the pages came from: {_parts}{(', ' + _extra) if _extra else ''}")
    # Acquisition ledger back-fill (phase 2, write-only): the STRUCTURE verdict
    # is what makes a fetch "usable" — a teaser page is a successful fetch and
    # a failed acquisition. One pass over the decisions, one row each.
    try:
        from input.pipeline import acquisition as _acq
        for _e in kept:
            _g = "jsonld" if _e.get("jsonld_recipe") else ("trust" if _e.get("_trust_extraction") else "phrase")
            _acq.gate(_e["url"], gate=_g, score=_e.get("recipe_score"), usable=True)
        for _e in dropped:
            _r = str(_e.get("_dropped_reason") or "")
            if _r.startswith("fetch-failed") or _r.startswith("gated-suspected"):
                continue                      # never had a body to judge
            if _r in ("no-recipe-structure",) or _r.startswith("recipe-score") or _r.startswith("translation"):
                _acq.gate(_e["url"], gate="phrase", score=_e.get("recipe_score"), usable=False)
    except Exception as _ex:
        print(f"[ACQ] gate back-fill skipped: {type(_ex).__name__}: {_ex}")
    return kept, dropped


def _moz_score(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Add pa/da/ou per URL via the existing in-process Moz helper.
    Drops URLs Moz can't score (missing credentials, no-such-page, etc).
    score_url_via_moz already computes ou internally."""
    kept, dropped = [], []
    from input.pipeline import url_scoring as _us
    _us.reset_moz_row_stats()
    # One batched lookup for the whole survivor set (≤50 targets per Moz call) —
    # identical per-URL decision to score_url_via_moz, 10-25x fewer HTTP calls.
    _batch = _us.score_urls_via_moz([e["url"] for e in entries])
    # SECOND TRY WITHOUT THE QUERY STRING. Moz indexes a page under its clean
    # address; a result link carrying a display switch missed it and a top
    # publisher was dropped (cooking.nytimes.com/recipes/10203-toad-in-the-hole
    # ?eafs_enabled=false, rank 7, job 3326, 2026-11-27). Only for a failed URL
    # with a real path whose query does not look like the page's own id - there
    # the bare path would be some other page (?recipeId=42, ?p=123).
    _bare: dict[str, str] = {}
    for e in entries:
        u = e["url"]
        if _batch.get(u) or "?" not in u:
            continue
        from urllib.parse import urlsplit, urlunsplit, parse_qs
        sp = urlsplit(u)
        if len(sp.path.strip("/")) < 3:
            continue
        if any(re.fullmatch(r"(p|id|v|page_id|post|recipe|recipeid|recipe_id|article|item|sku)", k, re.I)
               for k in parse_qs(sp.query, keep_blank_values=True)):
            continue
        _bare[u] = urlunsplit((sp.scheme, sp.netloc, sp.path, "", ""))
    if _bare:
        _again = _us.score_urls_via_moz(sorted(set(_bare.values())))
        for u, b in _bare.items():
            if _again.get(b):
                _batch[u] = _again[b]
                print(f"      looked up without the part of the address after '?': {u}")
    for i, e in enumerate(entries, start=1):
        url = e["url"]
        scores = _batch.get(url)
        if not scores:
            e["_dropped_reason"] = "moz-unavailable"
            dropped.append(e)
            print(f"  [{i:>2}/{len(entries)}] NO  - no authority figures exist for this page  {url}")
            continue
        # score_url_via_moz returns snake_case keys
        # (page_authority/domain_authority/ou_score/raw_title) — not the
        # camelCase _scoring shape the recipe blob uses.
        e["pa"] = scores.get("page_authority")
        e["da"] = scores.get("domain_authority")
        e["ou"] = scores.get("ou_score")
        # Provenance travels WITH the pa it describes, so the row that lands in
        # the DB says whether its PA was measured or a placeholder.
        e["moz_http_code"] = scores.get("moz_http_code")
        # Moz often has a better page title than SerpAPI; prefer Moz's
        # when present, otherwise keep what SerpAPI gave us.
        if scores.get("raw_title"):
            e["title"] = scores["raw_title"]
        kept.append(e)
        # Some Moz responses return one or more None scores even on a
        # successful call (page not in their crawl, etc). Render those
        # as '?' instead of crashing the print.
        def _fmt_num(v, width=3, decimals=None):
            if v is None:
                return "?".rjust(width)
            if decimals is None:
                return f"{v:>{width}}"
            return f"{v:>{width}.{decimals}f}"
        print(f"  [{i:>2}/{len(entries)}] yes - page {_fmt_num(e['pa']).strip()}, site {_fmt_num(e['da']).strip()}  {url}")
    _ms = _us.moz_row_stats()
    print(f"      authority lookups billed: {_ms['rows']} for {_ms.get('urls', len(entries))} page(s) in "
          f"{_ms['calls']} request(s) (about {_ms['saved_vs_4x']} fewer than trying every form of each address)")
    return kept, dropped


_MIN_FIT_N = 25  # Floor below which the regression isn't worth running
                  # (overfitting noise at small N). Falls back to whatever
                  # OU score_url_via_moz already computed via the global
                  # formula.

# === Exceptionalism grading ===
# T-score transformation of OU residuals into a school-style letter grade.
# Math: for each entry, grade_score = (OU / σ_effective) * 10 + 75.
# Base 75 (not 50) reflects the qualified cohort — even rank-100 passed
# SerpAPI's top organic + our domain blacklist + is_recipe filter + Moz
# OU>0 floor, so "average" is closer to B than to C/D.
#
# σ_effective = max(σ_observed, EXC_SIGMA_FLOOR). The floor prevents tight
# cohorts from auto-creating A+'s: when residuals cluster very tight, a
# tiny absolute lead becomes a huge z-score, which over-rewards small
# differences. 0.5 OU is roughly the noise band we've observed between
# back-to-back Moz refreshes on the same URL.
EXC_SIGMA_FLOOR = 0.5
EXC_BASE = 75.0
EXC_SIGMA_MULT = 10.0

# Grade buckets in descending threshold order. The score floor for each
# letter is the bucket's MIN — anything >= floor and < next-higher gets
# that letter. Mirrors a standard 4.0-scale boundary (A-/B+ at 87.5/82.5
# etc.) — 0.5σ wide buckets in T-score space.
_EXC_GRADE_BUCKETS = [
    (97.5, "A+"),
    (92.5, "A"),
    (87.5, "A-"),
    (82.5, "B+"),
    (77.5, "B"),
    (72.5, "B-"),
    (67.5, "C+"),
    (62.5, "C"),
    (57.5, "C-"),
    (52.5, "D+"),
    (47.5, "D"),
    (42.5, "D-"),
]


def _score_to_grade(score: float) -> str:
    """Return the letter grade for a T-score. Below the lowest bucket
    floor (42.5) returns 'F'. Score is assumed to be a finite number."""
    for floor, letter in _EXC_GRADE_BUCKETS:
        if score >= floor:
            return letter
    return "F"


def _r_squared(y_actual: np.ndarray, y_predicted: np.ndarray) -> float:
    """Coefficient of determination. 1.0 = perfect fit; 0.0 = no
    explanatory power vs the mean; can go negative if the model is
    worse than just predicting the mean."""
    ss_res = float(np.sum((y_actual - y_predicted) ** 2))
    ss_tot = float(np.sum((y_actual - y_actual.mean()) ** 2))
    if ss_tot <= 0:
        return 0.0   # all y values identical — degenerate
    return 1.0 - (ss_res / ss_tot)


def _compute_custom_ou(entries: list[dict]) -> dict:
    """Fit a regression of PA on DA across the URLs in THIS dish's batch,
    then recompute each entry's OU as `actual_PA - predicted_PA(DA)`.

    Replaces the global static OU formula (`-3.0273 * DA^0.6034 + PA`)
    that score_url_via_moz uses for single-recipe scoring. The static
    formula was fit on a broad sample of websites; the PA-vs-DA shape
    varies meaningfully by topic, so refitting per-dish surfaces the
    pages that genuinely outperform their domain *within this category*.

    Tries both linear (d=1) and quadratic (d=2) fits, picks the one with
    the higher R² for use, logs both for transparency. Coefficients are
    NOT persisted — fit is ephemeral per refresh.

    Returns a metadata dict (degree, coefficients, R², n) for the
    pipeline counts. The entries list is mutated in place: each entry's
    `ou` value is overwritten with the per-dish custom residual.

    If N < _MIN_FIT_N (25), the fit is skipped and the existing OU
    values (from the global formula) are left in place — a regression
    on a handful of points overfits to noise rather than identifying
    real exceptions.
    """
    # Collect (da, pa) for entries that have both. Some Moz responses
    # have one or the other as None — skip those for the fit, but they
    # still pass through with their existing OU.
    da_vals, pa_vals, fit_indices = [], [], []
    for i, e in enumerate(entries):
        da, pa = e.get("da"), e.get("pa")
        if isinstance(da, (int, float)) and isinstance(pa, (int, float)):
            da_vals.append(float(da))
            pa_vals.append(float(pa))
            fit_indices.append(i)

    n = len(da_vals)
    if n < _MIN_FIT_N:
        print(f"      -> SKIP custom-OU fit: only {n} URLs with PA+DA "
              f"(need >={_MIN_FIT_N}); using global OU formula values "
              f"already computed by Moz step")
        return {"used": False, "n": n, "reason": "below_min_n"}

    da_arr = np.array(da_vals)
    pa_arr = np.array(pa_vals)

    # === Candidate 1: linear  PA = m*DA + b  ===
    coeffs_lin = np.polyfit(da_arr, pa_arr, 1)
    pred_lin = np.polyval(coeffs_lin, da_arr)
    r2_lin = _r_squared(pa_arr, pred_lin)

    # === Candidate 2: quadratic  PA = a*DA^2 + b*DA + c  ===
    coeffs_quad = np.polyfit(da_arr, pa_arr, 2)
    pred_quad = np.polyval(coeffs_quad, da_arr)
    r2_quad = _r_squared(pa_arr, pred_quad)

    # === Candidate 3: power  PA = a*DA^b  ===
    # This is the form Moz's own published formula uses
    # (-3.0273 * DA^0.6034 + PA), so we test it on the current dish too.
    # Power isn't linear in (a, b), but log(PA) = log(a) + b*log(DA) IS
    # linear in (log a, b) — fit via polyfit on log-transformed inputs.
    # Mask out non-positive values where log is undefined.
    pos_mask = (da_arr > 0) & (pa_arr > 0)
    if pos_mask.sum() >= _MIN_FIT_N:
        log_da = np.log(da_arr[pos_mask])
        log_pa = np.log(pa_arr[pos_mask])
        slope, intercept = np.polyfit(log_da, log_pa, 1)
        pwr_a = float(np.exp(intercept))
        pwr_b = float(slope)
        # Compute predicted PA on the ORIGINAL scale across ALL points
        # so R² is comparable to the polynomial fits (DA=0 points
        # predict PA=0, which is the right limit for a power model).
        pred_pwr = np.where(da_arr > 0, pwr_a * (np.maximum(da_arr, 1e-9) ** pwr_b), 0.0)
        r2_pwr = _r_squared(pa_arr, pred_pwr)
        power_available = True
    else:
        pwr_a, pwr_b, r2_pwr, pred_pwr, power_available = 0.0, 0.0, float("-inf"), None, False

    # Standardized on QUADRATIC (user call 2026-06-02). Quadratic won the
    # best-R² selection on every dish (24/24), its margin over linear was
    # tiny, and pinning the model (a) kills "model-flip jitter" — a dish's
    # grades lurching because best-R² flipped quad↔power on a trivial data
    # shift — and (b) gives the SQL scorer ONE fixed formula shape
    # (a*DA^2 + b*DA + c). Linear/power are still computed above and
    # reported below for transparency; they're just never chosen.
    chosen_name, chosen_r2, chosen_coeffs, chosen_pred = (
        "quadratic", r2_quad, coeffs_quad, pred_quad)

    # Pretty-print the chosen model + the full comparison.
    if chosen_name == "quadratic":
        a, b, c = chosen_coeffs
        formula = f"predicted_PA = {a:+.4f}*DA^2 {b:+.4f}*DA {c:+.4f}"
    elif chosen_name == "linear":
        m, b = chosen_coeffs
        formula = f"predicted_PA = {m:+.4f}*DA {b:+.4f}"
    else:  # power
        a, b = chosen_coeffs
        formula = f"predicted_PA = {a:.4f} * DA^{b:.4f}"
    pwr_str = f"{r2_pwr:.4f}" if power_available else "n/a"
    _r2_used = {"quadratic": r2_quad, "linear": r2_lin}.get(chosen_name, r2_pwr if power_available else r2_quad)
    print(f"      worked out from {n} pages; site strength explains {_r2_used:.0%} of the differences in page authority.")
    print(f"      the formula ({chosen_name}): {formula}   "
          f"[fit quality: straight line {r2_lin:.4f}, curve {r2_quad:.4f}, power {pwr_str}]")

    # Rewrite OU per entry: residual against the chosen model. Entries
    # skipped from the fit (missing PA or DA) keep their existing OU
    # value from the Moz step.
    residuals = np.zeros(n)
    for fit_idx, e_idx in enumerate(fit_indices):
        actual_pa = pa_vals[fit_idx]
        e = entries[e_idx]
        # Paywall DA-adjustment: a gated publisher is scored against the bar for
        # the DA its WALLED SECTION behaves like, not the whole domain's. The
        # curve itself is fit on MEASURED (da, pa) — the observed relationship is
        # what we want to model; only this publisher's position on it moves.
        _eff_da = e.get("_da_eff")
        if _eff_da is not None and chosen_name in ("quadratic", "linear"):
            predicted_pa = float(np.polyval(chosen_coeffs, float(_eff_da)))
            e["_ou_da_effective"] = round(float(_eff_da), 2)   # provenance crumb
        else:
            predicted_pa = float(chosen_pred[fit_idx])
        residual = actual_pa - predicted_pa
        residuals[fit_idx] = residual
        e["ou"] = residual
        e["_ou_predicted_pa"] = predicted_pa  # debug crumb

    # === Exceptionalism grade ===
    # Compute σ across all post-fit residuals, apply floor, T-score each
    # entry, and stamp the grade. Residual mean is ~0 by construction
    # (polyfit produces zero-sum residuals on the fit set), so the
    # formula simplifies to (residual / σ_eff) * 10 + 75.
    sigma_observed = float(np.std(residuals, ddof=0))
    sigma_effective = max(sigma_observed, EXC_SIGMA_FLOOR)
    residual_mean = float(np.mean(residuals))
    print(f"      a typical page sits within {sigma_effective:.1f} points of that line "
          f"(measured spread {sigma_observed:.4f}, minimum allowed {EXC_SIGMA_FLOOR}, average miss {residual_mean:+.4f}). "
          f"Grades are based on this.")
    for fit_idx, e_idx in enumerate(fit_indices):
        residual = float(residuals[fit_idx])
        score = (residual / sigma_effective) * EXC_SIGMA_MULT + EXC_BASE
        entries[e_idx]["exceptionalism"] = {
            "score": round(score, 2),
            "grade": _score_to_grade(score),
            "basis": {
                "model": chosen_name,
                "sigma_effective": round(sigma_effective, 4),
                "sigma_observed": round(sigma_observed, 4),
                "n": n,
            },
        }

    return {
        "used": True,
        "n": n,
        "model": chosen_name,
        "r2_linear": r2_lin,
        "r2_quadratic": r2_quad,
        "r2_power": r2_pwr if power_available else None,
        "r2_chosen": chosen_r2,
        "coefficients": [float(x) for x in chosen_coeffs],
        # σ_effective is the cohort-wide grading scale. Persisted on the
        # dish row via last_ou_fit so future harvest-from-reject saves
        # can recompute Exceptionalism against the originating batch's
        # scale rather than today's cohort.
        "sigma_observed": round(sigma_observed, 4),
        "sigma_effective": round(sigma_effective, 4),
        "exc_base": EXC_BASE,
        "exc_sigma_mult": EXC_SIGMA_MULT,
        "exc_sigma_floor": EXC_SIGMA_FLOOR,
    }


# Two-letter TLDs that are used like generic gTLDs rather than as a real
# country signal — a `site:` operator on one of these is NOT treated as a
# foreign-locale batch. Any OTHER two-letter TLD (.gr, .it, .fr, .de, .es, …)
# in a `site:` operator IS.
_GENERIC_2L_TLDS = {"io", "co", "ai", "me", "tv", "cc", "ly", "fm", "gg", "app", "dev"}
_SITE_TLD_RE = re.compile(r"site:\s*(?:https?://)?(?:www\.)?[^\s/]*\.([a-z]{2})\b",
                          re.IGNORECASE)

# A query written in a NON-LATIN script is as strong a foreign-locale signal as
# `site:.gr` — it can only match foreign-language pages. Ranges cover the scripts
# we actually harvest in: Greek, Cyrillic, Hebrew, Arabic, Thai, the CJK block
# (Chinese/Japanese kanji), kana, and Hangul. Latin-with-accents (French,
# Spanish, Italian) is deliberately NOT here: those queries also match English
# pages, so the script tells us nothing. Those languages need the explicit dish
# locale field.
_NON_LATIN_RANGES = (
    (0x0370, 0x03FF),   # Greek
    (0x0400, 0x04FF),   # Cyrillic
    (0x0590, 0x05FF),   # Hebrew
    (0x0600, 0x06FF),   # Arabic
    (0x0E00, 0x0E7F),   # Thai
    (0x3040, 0x30FF),   # Hiragana + Katakana
    (0x3400, 0x4DBF),   # CJK Unified Extension A
    (0x4E00, 0x9FFF),   # CJK Unified
    (0xAC00, 0xD7AF),   # Hangul syllables
)


def _query_is_non_latin(q: str) -> bool:
    """True when the query carries characters from a non-Latin script."""
    return any(any(lo <= ord(ch) <= hi for lo, hi in _NON_LATIN_RANGES)
               for ch in (q or ""))


def _query_targets_foreign_country(queries: list[str]) -> bool:
    """TEMPORARY heuristic: True when a query can only be answered by foreign
    pages — either it pins results to a country via a `site:.<ccTLD>` operator
    (e.g. `site:.gr`), or it is WRITTEN in a non-Latin script (e.g. `担担面`).
    Such batches harvest low-authority foreign publishers that the
    global/US-calibrated OU baseline scores negative almost by construction, so
    the min-OU floor is relaxed for them (see `_min_ou_filter`).

    The script test was added 2026-08-14 after the Dan Dan Noodles run: the
    query was `担担面`, which pins results to Chinese-language pages just as
    hard as `site:.cn` would, but tripped none of the ccTLD checks. Both of
    that run's min-OU drops were its Chinese pages (OU -7.64 and -3.04) — the
    exact cull this relax exists to prevent.

    Replace once dishes carry an explicit locale/country field — see
    docs/dish-variants-membership.md §5/§7. Note this only ever relaxes a
    FLOOR; ranking still orders on OU, so a genuinely weak foreign page still
    loses on rank.
    """
    for q in queries or []:
        if _query_is_non_latin(q):
            return True
        for m in _SITE_TLD_RE.finditer(q or ""):
            tld = m.group(1).lower()
            if tld != "us" and tld not in _GENERIC_2L_TLDS:
                return True
    return False


def dish_source_language(dish: Optional[str]) -> str:
    """The ISO 639-1 language a dish harvests in, '' when unset or unknown.

    Read through a fresh read-only connection rather than threaded in as a
    parameter: `build_batch` already knows the dish NAME, and the name is the
    identity ([[feedback_cli_args_identity_not_query]]). Never raises — a
    missing table, a missing row or a missing column all mean "no locale
    stated", which is the same as English here.
    """
    if not dish:
        return ""
    try:
        from input.pipeline.db import connect as db_connect
        with db_connect("file:recipes.db?mode=ro", uri=True, timeout=5) as conn:
            row = conn.execute(
                "SELECT source_language FROM dishes WHERE name = ?", (dish,)
            ).fetchone()
        return ((row[0] or "").strip().lower()[:2] if row else "")
    except Exception:
        return ""


def _batch_is_foreign_locale(queries: list[str], dish: Optional[str],
                             query_rows: Optional[list[dict]] = None) -> tuple[bool, str]:
    """(is_foreign, why) for this batch, stated fact first, guess second.

    Order matters. A dish that DECLARES `source_language` has been given an
    answer by the curator and no inference should be able to overrule it —
    including the negative case: a dish explicitly marked `en` is domestic even
    if some query happens to carry a `site:.gr` operator, because the operator
    might be scoping one sub-query of an English dish.
    """
    base = (normalize_lang(instance_base_language()) or "en")[:2]
    lang = dish_source_language(dish)
    if lang:
        # Compare against THIS instance's base language, not a hardcoded 'en' —
        # a Greek-hosted instance harvesting Greek dishes is domestic, and its
        # English dishes are the foreign ones ([[project_portable_package]]).
        return (lang != base, f"dish locale={lang}")
    # A per-row locale is also curator-STATED, not guessed: any query row
    # carrying an explicit non-base hl makes this a foreign batch (its
    # low-authority native publishers hit the same mis-calibrated OU floor).
    row_langs = {r.get("hl") for r in (query_rows or []) if r.get("hl")}
    if row_langs - {base}:
        return (True, f"query-row locale={'/'.join(sorted(row_langs - {base}))}")
    return (_query_targets_foreign_country(queries), "inferred from query")


def _min_ou_filter(entries: list[dict], *,
                   drop_below_threshold: bool = True,
                   relaxed_queries: frozenset = frozenset()) -> tuple[list[dict], list[dict]]:
    """Drop entries whose Moz OU score is below MIN_OU_SCORE (default 0.0).

    Negative OU is Moz literally saying the page under-performs its
    domain baseline — almost always a roundup or article rather than a
    hero recipe page. The americastestkitchen articles/24-the-best-
    beef-stew case (OU=-6.64, slipped through every other filter on
    the first beef stew run) is the motivating example. Page-quality
    floor — separate concern from rank_by_ou's top-N truncation.

    `drop_below_threshold=False` relaxes the negative-OU floor for
    foreign-locale batches (e.g. `site:.gr`): the global/US-calibrated OU
    baseline scores low-authority foreign publishers negative almost by
    construction, so the floor would cull genuine hero recipes purely for
    being non-US. Unscoreable (None) entries are still dropped — ranking
    needs an OU. TEMPORARY until foreign cohorts get their own fit
    (docs/dish-variants-membership.md §5).
    """
    kept, dropped = [], []
    for i, e in enumerate(entries, start=1):
        ou = e.get("ou")
        # None OU happens when Moz didn't return ou_score for the page;
        # treat as "can't decide quality" and drop (always — ranking needs
        # an OU). The negative-threshold cut is what the relax flag governs.
        unscoreable = ou is None
        # PER-CANDIDATE relax on a MIXED batch (2026-08-30): a candidate
        # discovered by a foreign-locale line (its `_lines` intersect
        # relaxed_queries) gets the relaxed floor while base-language
        # candidates keep the strict one — one French line must not switch
        # off the negative-OU roundup protection for English candidates.
        # Keyed by LINE (text + locale, dishes.line_key), not text (2026-10-10):
        # "Pizza Sauce" (us/en) and "Pizza Sauce" (it/it) share a text, and a
        # text key handed the English line's candidates the Italian floor.
        line_relaxed = bool(relaxed_queries
                            and set(e.get("_lines") or e.get("_queries") or []) & relaxed_queries)
        below = (not unscoreable) and drop_below_threshold \
            and not line_relaxed and ou < MIN_OU_SCORE
        if unscoreable or below:
            e["_dropped_reason"] = f"ou<{MIN_OU_SCORE} (ou={ou})"
            dropped.append(e)
            ou_disp = f"{ou:.2f}" if isinstance(ou, (int, float)) else str(ou)
            print(f"  [{i:>2}/{len(entries)}] NO  - OU {ou_disp}  {e['url']}")
        else:
            kept.append(e)
    return kept, dropped


def dish_chapter(dish: Optional[str]) -> str:
    """The dish's chapter, '' when unset or unknown (read like
    dish_source_language: the name is the identity)."""
    if not dish:
        return ""
    try:
        from input.pipeline.db import connect as db_connect
        with db_connect("file:recipes.db?mode=ro", uri=True, timeout=5) as conn:
            row = conn.execute("SELECT chapter FROM dishes WHERE name = ?", (dish,)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _rank_entries(entries: list[dict], chapter: str) -> list[dict]:
    """rank_by_page_score on a read-only connection. When the database cannot
    be opened the ranking still runs, against the pages' own figures (scope
    'pool': load_score_cuts finds no cut points), rather than stopping the
    batch at its last step."""
    from input.pipeline.db import connect as db_connect
    try:
        conn = db_connect("file:recipes.db?mode=ro", uri=True, timeout=5)
    except Exception as e:
        print(f"      (the book's cut points could not be read: {e}; ranking against these pages)")
        conn = None
    try:
        return rank_by_page_score(entries, chapter or None, conn, da_eff_key="_da_eff")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _rank_blended(entries: list[dict], top_n_final: int,
                  reserve_n: int = 0,
                  line_quotas: Optional[dict] = None,
                  chapter: str = "") -> tuple[list[dict], list[dict]]:
    """Final ranking: each page's final score against the book's pages in the
    dish's chapter (input.pipeline.blend.rank_by_page_score), the paywall-
    adjusted DA (`_da_eff`) setting its OU bar. Returns (winners, reserve): the
    top top_n_final winners, plus the next `reserve_n` ranked as a backfill pool
    for the save loop (when a winner fails extract/save-gate, the next reserve
    candidate takes its slot so the dish still lands top_n_final). Every entry
    gets a continuous 1-indexed `rank`, so a promoted reserve keeps a truthful
    rank. Entries carry `da`, `pa`; the ranking stamps `book_ou`, `power`,
    `ou_score`, `power_score`, `final_score`."""
    ranked = _rank_entries(entries, chapter)
    for rank, e in enumerate(ranked, start=1):
        e["rank"] = rank
    final = ranked[:top_n_final]
    reserve = ranked[top_n_final:top_n_final + reserve_n]
    # A RESERVED line's candidates must REACH the save loop to be seated. The
    # pool was the top 2N by blend and nothing else - and a reserved line exists
    # precisely because its pages LOSE that race (the language tax), so its
    # seats could be promised and never offered. Carry each reserved line's own
    # best through: 3x its seats, margin for extract/save failures. They sit at
    # the END of the reserve in blend order, so they claim only their line's
    # seats (or a seat nobody else could fill).
    if line_quotas:
        in_pool = {id(e) for e in final} | {id(e) for e in reserve}
        for line, seats in line_quotas.items():
            mine = [e for e in ranked if line in (e.get("_lines") or [])]
            have = sum(1 for e in mine if id(e) in in_pool)
            extra = [e for e in mine if id(e) not in in_pool][:max(0, seats * 3 - have)]
            print(f"      search line {line!r} has {seats} reserved place(s): {len(mine)} of its pages "
                  f"were scored, {have} rank high enough on their own, {len(extra)} more are carried along "
                  f"so its places can be filled.")
            for e in extra:
                in_pool.add(id(e))
                reserve.append(e)
    return final, reserve


def _predict_pa_from_fit(ou_fit: dict, da: float) -> Optional[float]:
    """Predict PA for a given DA from the dish's stored OU fit (model +
    coefficients) — so a fetch-fail we couldn't crawl can still get an OU
    (= actual PA − predicted PA) from its Moz DA/PA. Returns None if the fit
    is unusable."""
    coeffs = ou_fit.get("coefficients") or []
    model = ou_fit.get("model")
    if da is None or not coeffs:
        return None
    da = float(da)
    try:
        if model == "linear" and len(coeffs) == 2:
            return coeffs[0] * da + coeffs[1]
        if model == "quadratic" and len(coeffs) == 3:
            return coeffs[0] * da * da + coeffs[1] * da + coeffs[2]
        if model == "power" and len(coeffs) == 2:
            return coeffs[0] * (da ** coeffs[1]) if da > 0 else 0.0
    except Exception:
        return None
    return None


def _apply_paywall_remap(entries: list[dict]) -> int:
    """SELECTION-side paywall correction (pa_gap_v1): lower a gated publisher's
    EXPECTATIONS BAR before the OU fit and the ranking (rank_by_page_score), so
    the winner SELECTOR stops penalizing the paywall. The same adjustment the
    stored cohort applies (chapters._score_dish_points).

    Stamps `_da_eff` — the DA the walled section behaves like — and leaves `da`
    and `pa` as the measurements they are. The previous version rewrote `pa` in
    place to a "free-equivalent"; that both destroyed the measured value on the
    entry and, because the free reference sigma was pooled across a DA±8 window
    while the publisher sigma was within-site, inflated the top of each gated
    publisher's band (a Boston Globe OU of +31.7 against a corpus maximum of
    +25.4). See input/pipeline/paywall_calibration.py.

    The caller snapshots RAW da/pa into fit_data_points (the ledger) and
    score_data_points re-derives the SAME adjustment there, so no double-count.
    Returns # of entries adjusted."""
    try:
        from input.pipeline.domains_lib import (get_paywall_da_adjustments,
                                                adjustment_for_url)
        adjustments = get_paywall_da_adjustments()
    except Exception:
        adjustments = {}
    if not adjustments:
        return 0
    n = 0
    for e in entries:
        url = e.get("url") or ""
        da = e.get("da")
        if not isinstance(da, (int, float)):
            continue
        # Resolve from the full URL, not a stripped apex — cooking.nytimes.com
        # must find its own domains row rather than falling through to nothing.
        adj = adjustment_for_url(url, adjustments)
        pct = float((adj or {}).get("discount_pct") or 0)
        if pct <= 0:
            continue
        e["_da_eff"] = float(da) * (1.0 - pct / 100.0)
        e["_da_discount_pct"] = pct     # provenance, for the run log + ledger
        n += 1
    return n


def build_batch(
    queries: list | str,
    *,
    dish: Optional[str] = None,
    top_n_serpapi: int = DEFAULT_TOP_SERPAPI,
    top_n_final: int = DEFAULT_TOP_FINAL,
    extra_urls: Optional[list[str]] = None,
    handed: Optional[list[dict]] = None,
    video: Optional[dict] = None,
    should_cancel=None,
) -> dict:
    """Run the full front-end pipeline. Accepts a single query string, a
    list of strings, OR a list of canonical query ROWS
    (`{"q","n","gl","hl"}` — dishes.normalize_query_rows; anything else
    is coerced to a row with the defaults). Each query runs separately
    against the SERP provider — at its OWN select size (`n`, falling
    back to `top_n_serpapi`) and its OWN Google locale (`gl`/`hl`) —
    then results are union-deduped before the rest of the pipeline runs.

    `dish` is the canonical name for the dish-library row. Required for
    multi-query (since neither phrasing alone is the right name);
    optional for single-query (defaults to the query string itself).
    Carried through to per-entry stamps for downstream consumption.

    `video` = the dish's YouTube search, {search, rows, top_n} (rows already
    resolved to locales). None = no YouTube search (a command-line batch).
    """
    # Normalize to canonical query rows (one shape for the SERP stage);
    # `queries` stays the plain-string projection for every downstream
    # consumer that only cares about the TEXT (foreign-locale inference,
    # batch stamps, the default dish name).
    from input.pipeline.dishes import normalize_query_rows
    query_rows = normalize_query_rows(queries)
    queries = [r["q"] for r in query_rows]
    if not queries:
        raise ValueError("at least one non-empty query is required")
    if len(queries) > 1 and not dish:
        raise ValueError(
            "multiple queries require an explicit `dish` name — "
            "no single query string is canonical for the dish"
        )
    if dish is None:
        dish = queries[0]

    t0 = time.perf_counter()
    print(f"\nSTEP 1 of 7 - SEARCH. Running the {len(queries)} search line(s) of {dish!r}, "
          f"up to {top_n_serpapi} results each.")
    # Cancel is read between STAGES too (2026-10-13), not only between candidates:
    # the search above, Moz scoring and ranking each ran to the end of a cancelled run.
    def _cc(stage: str) -> None:
        if should_cancel and should_cancel():
            from input.pipeline.jobs import JobCancelled
            raise JobCancelled(f"cancelled before {stage}")
    entries = _multi_query_lookup(query_rows, top_n_serpapi, should_cancel=should_cancel)
    serpapi_union = len(entries)
    print(f"      => {serpapi_union} pages found.")

    # Editor's Choice — merge curator-pinned URLs into the candidate pool so they
    # are scored alongside the SerpAPI results (and surface in the top-N IFF they
    # rank — junction-style membership, not a forced override). A pin already in
    # the SERP results is just tagged; a new one is appended as a candidate.
    if extra_urls:
        existing_norms = {normalize_url(e["url"]) or e["url"] for e in entries}
        pinned_added = 0
        for pin in extra_urls:
            pin = (pin or "").strip()
            if not pin:
                continue
            key = normalize_url(pin) or pin
            if key in existing_norms:
                for e in entries:
                    if (normalize_url(e["url"]) or e["url"]) == key:
                        e["_pinned"] = True
                continue
            entries.append({
                "url": pin, "title": "", "google_rank": None,
                "domain": root_domain(pin), "_queries": ["editors-choice"],
                "_pinned": True,
            })
            existing_norms.add(key)
            pinned_added += 1
        print(f"      -> + {pinned_added} Editor's Choice pin(s) merged into the pool "
              f"({len(extra_urls)} pinned total)")
    # HANDED ON (input/pipeline/dish_handoff.py): pages a refresh of a more
    # GENERAL dish found and judged to be this dish's. Ordinary candidates from
    # here: title screen, recipe check, Moz, this dish's ranking. Not pinned.
    if handed:
        existing_norms = {normalize_url(e["url"]) or e["url"] for e in entries}
        h_added = h_already = 0
        for h in handed:
            url = (h.get("url") or "").strip()
            if not url:
                continue
            key = normalize_url(url) or url
            tag = f"handed-on from {h.get('from_dish') or 'another dish'}"
            if key in existing_norms:
                for e in entries:
                    if (normalize_url(e["url"]) or e["url"]) == key:
                        e.setdefault("_handed_from", h.get("from_dish"))
                h_already += 1
                continue
            entries.append({"url": url, "title": h.get("title") or "", "google_rank": None,
                            "domain": root_domain(url), "_queries": [tag], "_lines": [],
                            "_handed_from": h.get("from_dish")})
            existing_norms.add(key)
            h_added += 1
        print(f"      -> + {h_added} page(s) handed on from more general dishes "
              f"({h_already} already in the search results)")
    # Surface a thin candidate pool rather than silently loosening the
    # query. A tight (quoted) query legitimately returns fewer matches;
    # the admin broadens it by hand if they want more. We never fall back
    # to an unquoted query — that would re-admit exactly the junk a tight
    # query was written to exclude.
    if serpapi_union < top_n_serpapi:
        print(f"      [thin] only {serpapi_union} candidate(s) for a target "
              f"of {top_n_serpapi} — broaden the query (add a `| \"phrasing\"` "
              f"term, or relax quotes) if you want more.")

    # Video lane, admission read (ledger first - counts, seats nothing).
    _cc("the video search")
    try:
        _vs = _video_search(dish, entries, video or {}, should_cancel=should_cancel)
        if _vs["ran"]:
            _sk = ", ".join(f"{n} {why}" for why, n in _vs["skipped"].items())
            print(f"      [video] YouTube searched with {len(_vs['lines'])} line(s): {_vs['found']} results, "
                  f"{_vs['added']} new to read" + (f"; set aside without reading: {_sk}" if _sk else ""))
    except Exception as _vse:
        if type(_vse).__name__ == "JobCancelled":
            raise
        print(f"      [video] video search skipped ({type(_vse).__name__}: {_vse})")
    _cc("the video read")
    try:
        _vid = _read_video_results(entries, should_cancel=should_cancel)
    except Exception as _ve:
        if type(_ve).__name__ == "JobCancelled":
            raise
        print(f"      [video] read skipped ({type(_ve).__name__}: {_ve})")
        _vid = {"results": 0, "read": 0, "classes": {}, "links": [], "admitted": [], "link_pages": [],
                "not_considered": []}
    try:
        _vid["linked"] = _hand_linked_pages(entries, _vid.get("link_pages") or [])
        if _vid["linked"]["handed"]:
            _lk = _vid["linked"]
            print(f"      [video] {_lk['handed']} video(s) link to a recipe on another page: {_lk['added']} of "
                  f"those pages now compete with the web pages, {_lk['already']} were already among them"
                  + (f", {_lk['skipped']} linked only to a home page and were left" if _lk["skipped"] else ""))
    except Exception as _le:
        print(f"      [video] linked pages not handed on ({type(_le).__name__}: {_le})")
    if _vid["results"]:
        _words = (("description", "with the whole recipe written"),
                  ("ingredients", "with ingredients written and the method spoken"),
                  ("link", "linking to a recipe page"),
                  ("transcript", "with the recipe only spoken"),
                  ("none", "with nothing written and no captions"),
                  ("unreadable", "that could not be read"))
        _split = ", ".join(f"{_vid['classes'][c]} {w}" for c, w in _words if _vid["classes"].get(c))
        print(f"      [video] SUMMARY: {_vid['results']} video(s) found, {_vid['read']} read: {_split or 'none read'}. "
              f"{len(_vid.get('admitted') or [])} have a recipe written under them and go on to be judged "
              f"after the web pages are saved (see VIDEOS further down).")
    else:
        # Say so. A silent lane read as "the lane did not run" (review 2026-11-27).
        print("      [video] SUMMARY: the searches returned no videos for this dish.")

    print("\nSTEP 2 of 7 - SITES WE NEVER USE. Pages from blocked sites or blocked address patterns are "
          "removed (videos are judged separately, under VIDEOS).")
    entries, dropped_disallowed = _filter_disallowed(entries)
    print(f"      => of {len(entries) + len(dropped_disallowed)} results (the pages found, plus any videos), "
          f"{len(entries)} pages go on and {len(dropped_disallowed)} are removed.")

    # TITLE SCREEN (intake/dish_title_screen.py): is each result even the dish?
    # Asked of the title, before the fetch, Moz and the extraction are paid for.
    # Its drops are counted with the is-recipe stage's (they are that stage's
    # kind of verdict: "not a page we want", inferred, overturnable).
    _cc("the title screen")
    dropped_off_dish: list[dict] = []
    try:
        from intake import dish_title_screen as _dts
        entries, dropped_off_dish, _ts = _dts.screen(dish, entries)
        if _ts["mode"] != "off" and _ts["judged"]:
            _verb = ("removed" if _ts["mode"] == "drop"
                     else "would be removed, but the title check is set to report only")
            print(f"\nSTEP 2b - DOES THE TITLE SAY IT IS THIS DISH? {_ts['judged']} titles read for {dish!r}: "
                  f"{_ts['same']} are the dish, {_ts['unclear']} unclear (kept), "
                  f"{_ts['different']} another dish or not a recipe - {_verb}:")
            for _t, _what in _ts["would_drop"]:
                print(f"         NO - {_what:<34} {_t[:80]}")
    except Exception as _te:
        if type(_te).__name__ == "JobCancelled":
            raise
        print(f"      The title check could not run ({type(_te).__name__}: {_te}), so every page goes on.")

    print(f"\nSTEP 3 of 7 - IS IT A RECIPE PAGE? Each page is fetched and read. A page with a recipe card "
          f"passes; one without must read like a recipe (score {IS_RECIPE_THRESHOLD} or more).")
    # LOUD by design (curator, 2026-09-06): this is the SLOW stage, and a quiet
    # log here reads as a hung job. Set the expectation before the silence.
    print(f"      This is the slow step: {len(entries)} pages are fetched live, and a site that blocks "
          f"robots can take a minute or more for one page. A quiet gap after a 'fetching' line means "
          f"that fetch is still going. Expect several minutes.")
    # URL-text pre-skip (shared self-learning word lists) before the SERP fetch — opt-in
    # via system_config 'url_prefilter_dish_batch'. Proven ~0.2% false-drop on the corpus
    # (foreign-script slugs only), so it's safe to skip obvious non-recipe SERP hits.
    try:
        from input.pipeline.system_config import get_setting as _get_setting
        _dish_url_prefilter = bool(_get_setting("url_prefilter_dish_batch", True))
    except Exception:
        _dish_url_prefilter = True
    # Dish batches span many domains, so render-escalation is gated PER ENTRY: mark
    # results whose publisher is render-eligible (render_required or unblocker) so the
    # filter may rescue a JS-rendered recipe (e.g. a Boston Globe result for "coq au
    # vin"). Bounded — escalation still fires only on a would-be drop. Best-effort.
    try:
        from input.pipeline.domains_lib import fetch_policy as _fetch_policy
        for _e in entries:
            if _fetch_policy(_e.get("url") or "").render_eligible:
                _e["_allow_render"] = True
    except Exception:
        pass
    # The dish's own name (and the words of its queries) are food words FOR THIS RUN,
    # whatever the learned list happens to know. Tokenised the same way the filter
    # tokenises a URL path, so "Lok Lak" contributes {lok, lak}.
    _subject_words = set()
    try:
        from input.pipeline.url_word_lists import name_tokens as _name_tokens
        for _src in [dish or ""] + [str(_q.get("q") if isinstance(_q, dict) else _q)
                                    for _q in (queries or [])]:
            _subject_words |= _name_tokens(_src)
    except Exception:
        _subject_words = set()
    # DISH-BATCH FALLBACK TIERS (curator, 2026-08-26): dish candidates come from
    # stranger domains with no per-domain fetch_strategy opt-in, so blocked pages
    # used to fall straight to Wayback (stale snapshots) or die. Pass unblocker=True
    # so the canonical chain runs direct -> unblocker (tier 1) -> wayback (tier 2).
    # The chain only spends unblocker credit on pages the FREE direct fetch already
    # lost. Config-gated: dish_unblocker_fallback (default on), 0/false disables.
    from input.pipeline.domains_lib import unblocker_fallback as _unblocker_fallback
    _dish_unblocker = _unblocker_fallback("dish") and unblocker_available()
    print("      How a page is fetched: directly first; "
          + ("if the site refuses, through the paid fetch service; if that fails too, from the web archive."
             if _dish_unblocker else
             "if the site refuses, from the web archive (the paid fetch service is "
             + ("switched off" if unblocker_available() else "not set up") + ")."))
    entries, dropped_not_recipe = _is_recipe_filter(
        entries, capture_source="dish_batch", capture_provenance={"dish": dish},
        url_prefilter=_dish_url_prefilter, should_cancel=should_cancel,
        unblocker=_dish_unblocker,
        subject_words=_subject_words)
    # Auto-learn the JS-rendered hint from a dish batch too (symmetry with the
    # publisher harvest): any kept result that needed a render escalation flags its
    # domain so the form shows it + future runs escalate up front.
    try:
        from input.pipeline import domains_lib
        from input.pipeline.url_utils import root_domain as _rd
        for _e in entries:
            if _e.get("_render_escalated"):
                _h = (_rd(_e.get("url") or "") or "")
                if _h:
                    domains_lib.mark_render_required(_h)
    except Exception:
        pass
    print(f"      => {len(entries)} pages go on, {len(dropped_not_recipe)} removed.")
    dropped_not_recipe = dropped_off_dish + dropped_not_recipe

    print("\nSTEP 4 of 7 - HOW STRONG IS THE PAGE AND ITS SITE? Looking up each page's authority (PA) "
          "and its site's authority (DA), both 1-100, from the links pointing at them.")
    _cc("Moz scoring")
    entries, dropped_moz = _moz_score(entries)
    print(f"      => {len(entries)} pages go on, {len(dropped_moz)} removed.")

    print(f"\nSTEP 5 of 7 - WHAT IS NORMAL FOR THIS DISH? From these pages we work out the page authority "
          f"a site of a given strength usually has. A page's OU is how far it sits above (+) or below (-) "
          f"that. (With fewer than {_MIN_FIT_N} pages the system-wide figure is used instead.)")
    # Snapshot the (url, DA, PA) cohort that feeds _compute_custom_ou
    # BEFORE the OU floor filter. Chapter-level aggregation depends on
    # the full cohort the per-dish fit saw, not the saved-winners
    # subset that survives extraction + save-gate. The handler will
    # persist these to dish_run_data_points for chapter rollups.
    fit_data_points = [
        # + the SERP evidence (best google position across the dish's query
        # lines, and which line surfaced it) — held here anyway, now
        # PERSISTED so demand-vs-authority questions are analyzable
        # (2026-08-29: Google's #1 finishing #10 by OU had no data trail).
        (e.get("url"), e.get("da"), e.get("pa"),
         e.get("google_rank"), ((e.get("_lines") or e.get("_queries") or [""])[0]))
        for e in entries
        if isinstance(e.get("da"), (int, float)) and isinstance(e.get("pa"), (int, float))
    ]
    # Selection-side paywall PA-remap (AFTER the raw fit_data_points snapshot, so the
    # ledger stays truthful and score_data_points re-applies the same remap without
    # double-counting). Lifts gated premium publishers so they're ranked + selected
    # on merit, not penalized for the paywall. No-op when no domains are flagged.
    _n_remap = _apply_paywall_remap(entries)
    if _n_remap:
        print(f"      {_n_remap} page(s) from paywalled publishers are measured against a lower bar, "
              f"because a paywall keeps links away from a page.")
    ou_fit = _compute_custom_ou(entries)

    # Foreign-locale batches harvest low-authority publishers the global/
    # US-calibrated OU baseline scores negative by construction; relax the
    # negative-OU floor so they aren't culled for being non-US.
    #
    # The DISH'S OWN `source_language` is authoritative when set — it is a stated
    # fact about what this dish harvests. The query-text heuristic stays as the
    # fallback for dishes that have not been given a locale yet (and for the
    # ad-hoc/no-dish path, which has no row to read), so nothing that worked
    # before stops working.
    foreign_locale, locale_src = _batch_is_foreign_locale(queries, dish, query_rows)
    # MIXED batches relax PER LINE, not run-wide (2026-08-30): when the foreign
    # verdict came from row locales (dish itself is base-language), only the
    # foreign lines' candidates get the relaxed floor — the English lines keep
    # the strict negative-OU protection. A dish-declared or query-inferred
    # foreign verdict still relaxes the whole run (single-locale batches).
    _base_lang = (normalize_lang(instance_base_language()) or "en")[:2]
    _foreign_line_qs = frozenset(
        _line_key(r) for r in (query_rows or [])
        if (r.get("hl") or "")[:2] not in ("", _base_lang))
    _mixed = (foreign_locale and locale_src.startswith("query-row locale")
              and any((r.get("hl") or "")[:2] in ("", _base_lang)
                      for r in (query_rows or [])))
    if _mixed:
        print(f"\nSTEP 6 of 7 - IS THE PAGE AT LEAST AS STRONG AS ITS SITE PREDICTS? Pages with OU below "
              f"{MIN_OU_SCORE} are removed. Pages found by the {len(_foreign_line_qs)} foreign-language search "
              f"line(s) are excused: their sites score low against English ones.")
        entries, dropped_low_ou = _min_ou_filter(
            entries, drop_below_threshold=True, relaxed_queries=_foreign_line_qs)
    else:
        relax_note = (f" This dish is searched in a foreign language ({locale_src}), so no page is "
                      f"removed here: its sites score low against English ones."
                      if foreign_locale else "")
        print(f"\nSTEP 6 of 7 - IS THE PAGE AT LEAST AS STRONG AS ITS SITE PREDICTS? Pages with OU below "
              f"{MIN_OU_SCORE} are removed.{relax_note}")
        entries, dropped_low_ou = _min_ou_filter(entries, drop_below_threshold=not foreign_locale)
    print(f"      => {len(entries)} pages go on, {len(dropped_low_ou)} removed.")

    _chapter = dish_chapter(dish)
    print(f"\nSTEP 7 of 7 - RANKING. Each page's score is {100 - POWER_BLEND_WEIGHT:.0f}% its OU and "
          f"{POWER_BLEND_WEIGHT:.0f}% its power (page plus site authority), each taken as its standing among "
          f"the book's {_chapter + ' ' if _chapter else ''}pages. The best {top_n_final} are chosen.")
    # Keep a reserve (the next top_n_final ranked) so the save loop can backfill
    # to top_n_final when a winner fails extract/save — "ensure 10 if available".
    _line_quotas = {_line_key(r): int(r.get("keep") or 0)
                    for r in (query_rows or []) if int(r.get("keep") or 0) > 0}
    _cc("ranking")
    final, reserve = _rank_blended(entries, top_n_final, reserve_n=top_n_final,
                                   line_quotas=_line_quotas, chapter=_chapter)
    print(f"      => {len(final)} pages chosen; {len(reserve)} more are held in reserve in case one of "
          f"them cannot be saved.")

    # Phase A — salvage FETCH-FAILS (likely anti-bot blocks). They were dropped
    # before Moz, but Moz scores by URL (no page crawl needed), so we can still
    # authority-rank them: Moz DA/PA -> OU via this dish's fit -> compare to the
    # cut bar (the #N winner's OU). Recorded as rejects so the dish UI flags the
    # ones that "would have qualified" for a Playwright/bookmarklet recovery.
    # startswith, not ==: fetch failures now carry their reason inline
    # ("fetch-failed: blocked — thin body ..."), and an exact match here would
    # have quietly excluded the very blocks this salvage exists to recover.
    fetch_fails = [e for e in dropped_not_recipe
                   if (e.get("_dropped_reason") or "").startswith("fetch-failed")]
    fetch_fail_candidates: list[dict] = []
    if fetch_fails:
        bar = float(final[-1]["ou"]) if final and isinstance(final[-1].get("ou"), (int, float)) else None
        scored_ff, _ff_moz_fail = _moz_score(fetch_fails)
        for e in scored_ff:
            da, pa = e.get("da"), e.get("pa")
            if not (isinstance(da, (int, float)) and isinstance(pa, (int, float))):
                continue
            ou = e.get("ou")
            if ou_fit.get("used"):
                pred = _predict_pa_from_fit(ou_fit, da)
                if pred is not None:
                    ou = float(pa) - pred
            would_qualify = (bar is not None and isinstance(ou, (int, float)) and float(ou) >= bar)
            fetch_fail_candidates.append({
                "url": e["url"], "da": float(da), "pa": float(pa),
                "ou": round(float(ou), 3) if isinstance(ou, (int, float)) else None,
                "would_qualify": bool(would_qualify),
                # what the fetch actually saw ("gone:404", "blocked - thin body ...")
                "why": str(e.get("_dropped_reason") or "")[len("fetch-failed"):].lstrip(": ").strip(),
            })
        n_qual = sum(1 for c in fetch_fail_candidates if c["would_qualify"])
        _bar_words = f"{bar:.1f}" if isinstance(bar, (int, float)) else "not known"
        print(f"\nPAGES THAT COULD NOT BE FETCHED: {len(fetch_fails)}. Authority figures exist for "
              f"{len(fetch_fail_candidates)} of them, and {n_qual} would have ranked in the top {top_n_final} "
              f"(the lowest chosen page has OU {_bar_words}). Those can still be captured by hand in a browser.")

        # Phase B (2026-08-25) — BOUNDED unblocker salvage. A fetch-fail whose
        # authority already clears the cut bar is a page that EARNED a batch
        # slot and lost it to a wall — the one case where paid escalation on a
        # stranger domain is justified. Bounded (salvage_unblocker_max,
        # default 3/run, 0 disables) so a hostile SERP can't run up a bill.
        # Goes through _is_recipe_filter with unblocker=True — the SAME
        # decision tree and the SAME cache-aware fetch (R1: never
        # fetch_via_unblocker directly), so a rescued page is cached for the
        # winner-extract that follows.
        try:
            from input.pipeline.system_config import get_setting as _gs2
            _salvage_max = int(_gs2("salvage_unblocker_max", 3))
        except Exception:
            _salvage_max = 3
        _qual = sorted((c for c in fetch_fail_candidates if c["would_qualify"]),
                       key=lambda c: -(c["ou"] if isinstance(c["ou"], (int, float)) else -999))
        if _qual and _salvage_max > 0 and _dish_unblocker:
            # Inline tier-1 unblocker already tried (and failed) these exact
            # fetches this run — a Phase B retry would spend the same credits
            # on the same walls. Skip with a truthful line.
            print(f"      No second attempt: the paid fetch service already tried those {n_qual} page(s) "
                  f"during step 3 and was refused.")
        elif _qual and _salvage_max > 0:
            _take_urls = [c["url"] for c in _qual[:_salvage_max]]
            _by_url = {e["url"]: e for e in fetch_fails}
            _rescue = [dict(_by_url[u]) for u in _take_urls if u in _by_url]
            for _e in _rescue:
                _e.pop("_dropped_reason", None)
                _e.pop("_stage", None)
            print(f"      Second attempt through the paid fetch service for {len(_rescue)} of those {n_qual} "
                  f"page(s) (at most {_salvage_max} per run):")
            _kept_r, _dropped_r = _is_recipe_filter(
                _rescue, capture_source="dish_batch_salvage",
                capture_provenance={"dish": dish}, unblocker=True,
                should_cancel=should_cancel, subject_words=_subject_words)
            _cand_by_url = {c["url"]: c for c in fetch_fail_candidates}
            for _e in _kept_r:
                _c = _cand_by_url.get(_e["url"]) or {}
                _e["da"], _e["pa"] = _c.get("da"), _c.get("pa")
                _e["ou"] = _c.get("ou")
                _e["_salvaged"] = "unblocker"
                if _c:
                    _c["rescued"] = True
                # Insert BY MERIT, not at the tail (first run 2026-08-25: an
                # OU-8.03 rescue queued at rank 37 behind an OU-2.26 winner and
                # missed the save cap — the opposite of "this page earned its
                # slot"). A page's final score depends only on its own figures
                # and its chapter's cut points, so a rescue is scored exactly as
                # the winners were; the displaced weakest winner slides past the
                # cap and becomes the natural reserve.
                _rank_entries([_e], _chapter)
                _fs = _e.get("final_score")
                _pos = len(final)
                if _fs is not None:
                    for _i, _w in enumerate(final):
                        if _w.get("final_score") is None or _fs > _w["final_score"]:
                            _pos = _i
                            break
                final.insert(_pos, _e)
            if _kept_r:
                print(f"      {len(_kept_r)} page(s) were fetched this time and join the chosen pages "
                      f"(now {len(final)}): "
                      + ", ".join((_e["url"].split("/")[-1] or _e["url"])[:40] for _e in _kept_r))
            if _dropped_r:
                print(f"      {len(_dropped_r)} still could not be used (refused again, or not a recipe).")

    elapsed = time.perf_counter() - t0
    print(f"\nSelection finished in {elapsed:.0f} seconds. Next: each chosen page's recipe is read and saved.")

    # Stamp the canonical dish name on every surviving entry so
    # downstream consumers (process_batch.py, eventually the
    # /master/refresh delete-and-replace logic) can key on it. See
    # the dish-library memo for the broader plan.
    for e in final:
        e["dish"] = dish

    # Field context (dish-level, identical across the cohort): the field's
    # absolute clout + any geo/site restriction in the query. Lets the editorial
    # commentary read "a field contested by established publishers" vs "a niche
    # field of specialist sites", and "among Greek (.gr) sites" when the search
    # is site-restricted. Stays relative/qualitative downstream — no raw score leaks.
    powers = [float(e["power"]) for e in final if e.get("power") is not None]
    field_ctx: dict = {}
    if powers:
        field_ctx["avg_power"] = round(sum(powers) / len(powers), 1)
        field_ctx["max_power"] = round(max(powers), 1)
        field_ctx["min_power"] = round(min(powers), 1)
        field_ctx["n"] = len(powers)
    sites = sorted({
        m.strip().lstrip(".").lower()
        for q in queries
        for m in re.findall(r"site:([^\s]+)", q, flags=re.IGNORECASE)
    })
    if sites:
        field_ctx["site_restriction"] = sites
    for e in final:
        e["_field"] = field_ctx

    after_min_ou = len(entries)
    after_moz_post_fit = after_min_ou + len(dropped_low_ou)
    after_is_recipe = after_moz_post_fit + len(dropped_moz)
    after_disallowed = after_is_recipe + len(dropped_not_recipe)
    return {
        "dish": dish,
        "queries": queries,
        "elapsed_s": elapsed,
        "counts": {
            "serpapi_per_query": top_n_serpapi,
            "num_queries": len(queries),
            "serpapi_union": serpapi_union,
            "after_disallowed": after_disallowed,
            "after_is_recipe": after_is_recipe,
            "after_moz": after_moz_post_fit,
            "after_min_ou": after_min_ou,
            "final": len(final),
            "dropped_disallowed": len(dropped_disallowed),
            "dropped_not_recipe": len(dropped_not_recipe),
            "dropped_moz": len(dropped_moz),
            "dropped_low_ou": len(dropped_low_ou),
        },
        "ou_fit": ou_fit,
        "entries": final,
        # The dropped entries themselves, not just the counts above. The caller
        # persists them via candidate_ledger — a reject is free to record HERE
        # (we are holding its url/title/rank/DA/PA/OU right now) and costs money
        # to reacquire later: the OU-dropped URLs land in neither the Moz cache
        # nor the extract cache. See docs/ai-editor-mediation.md.
        "dropped_disallowed": dropped_disallowed,
        "dropped_not_recipe": dropped_not_recipe,
        "dropped_moz": dropped_moz,
        "dropped_low_ou": dropped_low_ou,
        # Full (url, DA, PA) cohort fed to _compute_custom_ou — the
        # caller persists these to dish_run_data_points so the
        # chapter-level fit aggregates the same URL universe the
        # per-dish fit saw, not just the saved-winners subset.
        "fit_data_points": fit_data_points,
        # Fetch-fails authority-scored (Phase A) — recorded as rejects so the
        # dish UI can flag the would-have-qualified ones for recovery.
        "fetch_fail_candidates": fetch_fail_candidates,
        # Backfill pool: the next-ranked survivors beyond the top_n_final
        # winners. The save loop pulls from here when a winner fails.
        "reserve": reserve,
        "top_n_final": top_n_final,
        # The video lane's admission read: counts by class, and `admitted` - the
        # videos with a written recipe, in lane order. Seated by the caller.
        "video_lane": _vid,
    }


def to_flat_shape(entries: list[dict]) -> list[dict]:
    """Strip internal/dropped fields and emit the flat-shape JSON
    process_batch.py consumes. Keeps `recipe_score`, `dish`, and
    `_queries` because they're useful debug info; process_batch
    ignores fields it doesn't recognize."""
    out = []
    for e in entries:
        record = {
            "url": e["url"],
            "title": e.get("title", ""),
            "domain": e.get("domain", ""),
            "rank": e.get("rank"),
            "pa": e.get("pa"),
            "da": e.get("da"),
            "ou": e.get("ou"),
            "recipe_score": e.get("recipe_score"),
        }
        if e.get("google_rank") is not None:
            record["google_rank"] = e["google_rank"]
        if e.get("dish"):
            record["dish"] = e["dish"]
        if e.get("_queries"):
            record["queries"] = e["_queries"]
        out.append(record)
    return out


def write_batch_json(entries: list[dict], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    flat = to_flat_shape(entries)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(flat, f, indent=2)
    print(f"\n[OUT] Wrote {len(flat)} entries to {out_path}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # Backwards-compat: a single positional query still works (matches
    # the original CLI shape). Multi-query callers use --query repeatedly.
    ap.add_argument("query", type=str, nargs="?",
                    help="(legacy) Single SerpAPI Google query — kept for "
                         "backwards compat; prefer --query/--dish for new use")
    ap.add_argument("--query", dest="queries", action="append", default=[],
                    help="SerpAPI Google query. Pass multiple times to union "
                         "queries for one dish (e.g. --query 'spaghetti with "
                         "meat sauce' --query 'spaghetti and meat sauce').")
    ap.add_argument("--dish", type=str, default=None,
                    help="Canonical dish name (required when --query is used "
                         "multiple times; defaults to the single query string "
                         "otherwise). Stamped on every saved row as the "
                         "dish-library join key.")
    ap.add_argument("--out", type=str, required=True,
                    help="Output path for the batch JSON (e.g. intake/context-spanakopita.json)")
    ap.add_argument("--top-serpapi", type=int, default=DEFAULT_TOP_SERPAPI,
                    help=f"SerpAPI top-N PER QUERY (default {DEFAULT_TOP_SERPAPI}). "
                         f"Total candidates ~= this * len(queries) before dedup.")
    ap.add_argument("--top-final", type=int, default=DEFAULT_TOP_FINAL,
                    help=f"Final ranked top-N to keep (default {DEFAULT_TOP_FINAL})")
    ap.add_argument("--run", action="store_true",
                    help="After writing the JSON, invoke intake.process_batch on it")
    args = ap.parse_args()

    # Merge positional and --query forms. At least one needs to be set.
    queries = list(args.queries)
    if args.query:
        queries.insert(0, args.query)  # positional comes first by convention
    if not queries:
        ap.error("at least one query is required (positional or --query)")

    result = build_batch(
        queries,
        dish=args.dish,
        top_n_serpapi=args.top_serpapi,
        top_n_final=args.top_final,
    )
    out_path = Path(args.out).resolve()
    write_batch_json(result["entries"], out_path)

    if args.run:
        print(f"\n[RUN] Invoking intake.process_batch on {out_path}")
        # Lazy import so non-run usage doesn't pay process_batch's startup cost.
        from intake.process_batch import main as run_process_batch
        # process_batch.main reads sys.argv directly; rewrite argv to point at
        # the just-written file and let it run.
        old_argv = sys.argv
        sys.argv = [old_argv[0], str(out_path)]
        try:
            return run_process_batch()
        finally:
            sys.argv = old_argv
    return 0


if __name__ == "__main__":
    sys.exit(main())
