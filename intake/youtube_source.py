"""youtube_source.py — a YouTube video as a recipe source: the LADDER.

A recipe video carries its recipe in one of a few places, and we read them in
a fixed order, stopping at the first that holds one (curator, 2026-10-16):

    1. the DESCRIPTION  — the text under the video; many creators paste the
                          whole recipe there (Fallow's beef pie: 5,000 chars of
                          ingredients and method)
    2. a LINK           — the description points at a written recipe on a blog;
                          that page is our ordinary URL path and beats anything
                          spoken, so the importer offers it instead
    3. the FIRST COMMENT — the creator's own (often pinned) comment, where
                          some channels put the recipe; only the browser sees
                          comments (YouTube loads them on scroll), so they
                          arrive with a bookmarklet capture or not at all
    4. the TRANSCRIPT   — the auto-generated captions: a cook talking, with
                          "a knob of butter" where a recipe would say 30 g.
                          Usable, flagged as spoken, never silently precise
    5. a polite REJECT  — none of the above holds a recipe we can read

Whichever rung supplies the recipe, the transcript (when the video has one)
rides along in the staged markdown as corroboration: the extractor sees what
was actually said and checks sequence, times and temperatures against it.
That is the audit, done at the one point where it can still change the
result. The thumbnail is lifted from the video id.

NO YouTube Data API (decision 2026-10-16, "option 2"). The API cannot download
another channel's captions (captions.download needs edit permission on the
video), and its Developer Policies forbid an API client from deriving scores
from view/like counts, from storing statistics past 30 days, and from fetching
YouTube data by any other means. Everything here comes from the public watch
page and the caption endpoint the page itself uses, under YouTube's ordinary
terms — the same footing as every other page we fetch. Transcripts are read
with youtube-transcript-api, which works from a residential/business address
(ours) and is blocked from cloud ranges; that is a property of where BCC runs,
not of the code.

Doors that reach this module (all end in the ONE staged-markdown path):
  - POST /stage-capture   the bookmarklet's capture (description + comments)
  - POST /stage-markdown  the bookmarklet payload on a page whose policy let it run
  - extract_recipe_from_url  a pasted URL; the server fetches the watch page
See docs/youtube-ladder.md.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timezone
from typing import Callable, Optional

import requests

from video_lookup import youtube_id

__all__ = [
    "LadderResult", "VideoInfo", "ladder", "fetch_watch", "fetch_transcript",
    "recipe_signal", "recipe_links", "build_markdown", "canonical_url",
    "thumbnail_url", "is_youtube_url", "views_per_day", "VIEWS_PER_DAY_METHOD",
]

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
_WATCH_TIMEOUT_S = 20
# A transcript longer than this is cut (a 60-minute video runs ~12k words);
# the recipe is never in the last third of a cooking video, the credits are.
TRANSCRIPT_MAX_WORDS = 12000
# Below this a "transcript" is a jingle, not a cook talking.
TRANSCRIPT_MIN_WORDS = 150


def is_youtube_url(url: str) -> bool:
    return youtube_id(url or "") is not None


def canonical_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def thumbnail_url(video_id: str) -> str:
    """Derived from the id, never fetched here: img.youtube.com serves the
    creator-sanctioned stills (same rule as the recipe form's video field)."""
    return f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"


@dataclass
class VideoInfo:
    video_id: str
    title: str = ""
    channel: str = ""
    channel_id: str = ""        # YouTube's UC… id: stable across renames; the channels table key
    handle: str = ""            # @FallowChefs, from the watch page's ownerProfileUrl
    description: str = ""
    length_s: int = 0
    caption_tracks: list[tuple[str, str]] = field(default_factory=list)  # (lang, kind)
    playable: bool = True
    unplayable_reason: str = ""
    # The watch page's own count and date (videoDetails.viewCount,
    # microformat.publishDate) - read off the page like the title, no Data API.
    # None / "" when the page does not state them: absent, never zero.
    views: Optional[int] = None
    published: str = ""         # ISO date or datetime, as the page gives it
    # The page's reaction counts and the channel's size (ytInitialData), for the
    # video score (2026-12-21, curator: fold the other signals into a video
    # "PA", the way SEO vendors aggregate signals). None = not stated.
    likes: Optional[int] = None
    comments: Optional[int] = None
    subscribers: Optional[int] = None

    @property
    def url(self) -> str:
        return canonical_url(self.video_id)

    @property
    def thumbnail(self) -> str:
        return thumbnail_url(self.video_id)


def yt_get(url: str, *, params: Optional[dict] = None, timeout: float = _WATCH_TIMEOUT_S, session=None):
    """GET a public YouTube page the way every reader here does: English, an
    ordinary browser's user agent, and the consent cookies that skip the EU
    consent wall. Raises requests.RequestException; callers handle status.
    (One place: the watch page, the channel resolver and the Videos-tab read
    each carried their own copy, and their user agents had drifted.)"""
    return (session or requests).get(url, params={"hl": "en", **(params or {})},
                        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
                        cookies={"CONSENT": "YES+1", "SOCS": "CAI"}, timeout=timeout)


def initial_json(html_text: str, var: str) -> Optional[dict]:
    """A page's `var <name> = {...}` data (ytInitialPlayerResponse,
    ytInitialData) as a dict. raw_decode from the first brace, so a '};'
    inside a string cannot end the match early."""
    m = re.search(re.escape(var) + r"\s*=\s*\{", html_text or "")
    if not m:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html_text, m.end() - 1)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


_SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9}
_COUNT_TXT = re.compile(r"([\d][\d,.]*)\s*(k|m|b|thousand|million|billion)?\b", re.I)


def _count(text: str) -> Optional[int]:
    """'4,168' / '1.2K' / '39.6 thousand subscribers' -> an int; None if no number."""
    m = _COUNT_TXT.search(text or "")
    if not m:
        return None
    n = m.group(1).replace(",", "")
    try:
        return int(round(float(n) * _SCALE.get((m.group(2) or "").lower(), 1)))
    except ValueError:
        return None


def engagement(data: dict) -> dict:
    """likes, comments and subscribers from a watch page's ytInitialData, each
    None when the page does not state it (absent, never zero). Read by text the
    page shows, so a layout change loses a figure rather than inventing one."""
    blob = json.dumps(data, ensure_ascii=False)
    likes = re.search(r"like this video along with ([\d,]+) other", blob)
    subs = re.search(r'"subscriberCountText":\s*\{[^}]*?"(?:label|simpleText)":\s*"([^"]+)"', blob)
    comments = None
    for p in data.get("engagementPanels") or []:
        r = (p or {}).get("engagementPanelSectionListRenderer") or {}
        if "comment" in (r.get("panelIdentifier") or "") or "comment" in (r.get("targetId") or ""):
            runs = ((((r.get("header") or {}).get("engagementPanelTitleHeaderRenderer") or {})
                     .get("contextualInfo") or {}).get("runs")) or []
            comments = _count("".join(x.get("text", "") for x in runs))
            break
    return {"likes": _count(likes.group(1)) if likes else None, "comments": comments,
            "subscribers": _count(subs.group(1)) if subs else None}


def _player_response(html_text: str) -> Optional[dict]:
    return initial_json(html_text, "ytInitialPlayerResponse")


def fetch_watch(video_id: str, *, timeout: float = _WATCH_TIMEOUT_S,
                log: Callable[[str], None] = print) -> Optional[VideoInfo]:
    """The watch page's own player data: title, channel, full description,
    length, which caption tracks exist. None when the page could not be read
    (network, consent wall, a playability block) — the caller falls back to
    whatever the browser captured."""
    try:
        r = yt_get(canonical_url(video_id), timeout=timeout)
    except requests.RequestException as e:
        log(f"[YOUTUBE] watch page fetch failed for {video_id}: {type(e).__name__}: {e}")
        return None
    if r.status_code != 200:
        log(f"[YOUTUBE] watch page HTTP {r.status_code} for {video_id}")
        return None
    pr = _player_response(r.text)
    if not pr:
        log(f"[YOUTUBE] no player response in watch page for {video_id}")
        return None
    vd = pr.get("videoDetails") or {}
    status = pr.get("playabilityStatus") or {}
    mf = ((pr.get("microformat") or {}).get("playerMicroformatRenderer") or {})
    # ownerProfileUrl is "http://www.youtube.com/@FallowChefs"; the handle is
    # the one piece of channel identity videoDetails does not carry.
    _h = re.search(r"/@([^/?#]+)", mf.get("ownerProfileUrl") or "")
    tracks = (((pr.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {})
              .get("captionTracks")) or []
    info = VideoInfo(
        video_id=video_id,
        title=(vd.get("title") or "").strip(),
        channel=(vd.get("author") or "").strip(),
        channel_id=(vd.get("channelId") or "").strip(),
        handle=_h.group(1) if _h else "",
        description=(vd.get("shortDescription") or "").strip(),
        length_s=int(vd.get("lengthSeconds") or 0),
        caption_tracks=[((t.get("languageCode") or ""), (t.get("kind") or "manual")) for t in tracks],
        playable=(status.get("status") or "OK") == "OK",
        unplayable_reason=(status.get("reason") or ""),
        views=int(vd["viewCount"]) if str(vd.get("viewCount") or "").isdigit() else None,
        published=(mf.get("publishDate") or mf.get("uploadDate") or "").strip(),
        **engagement(initial_json(r.text, "ytInitialData") or {}),
    )
    log(f"[YOUTUBE] {video_id}: {info.title!r} by {info.channel!r}, "
        f"{len(info.description)} desc chars, {info.length_s}s, "
        f"captions={info.caption_tracks or 'none'}"
        + ("" if info.playable else f", NOT playable: {info.unplayable_reason}"))
    return info


# ----------------------------------------------------------------- the signal
# Does a block of text hold a recipe? Conservative on purpose: a description
# that merely says "full recipe on my blog" must NOT pass, or the ladder stops
# on the wrong rung and the written recipe behind the link is never offered.
_QTY_RE = re.compile(
    r"(?:^|[\s(])(?:\d+(?:[.,/]\d+)?(?:\s*[-–]\s*\d+(?:[.,/]\d+)?)?|\d*\s?[½¼¾⅓⅔⅛⅜⅝⅞]|"
    r"(?:a|one|two|three|four|half a|a couple of|a few|a pinch of|a handful of|a splash of|a knob of)\s)"
    r"\s*(?:g|kg|mg|ml|l|cl|dl|oz|fl\.? ?oz|lb|lbs|pounds?|ounces?|grams?|kilos?|cups?|c\.|tbsp|tsp|"
    r"tablespoons?|teaspoons?|pints?|quarts?|gallons?|litres?|liters?|cloves?|sprigs?|sticks?|"
    r"cans?|tins?|jars?|packets?|slices?|bunch(?:es)?|heads?|stalks?|large|medium|small|whole|"
    r"pinch|handful|knob|dash|splash|egg|eggs|onions?|carrots?|potatoes|lemons?|limes?)\b",
    re.I)
_ING_HEAD_RE = re.compile(r"^\W*(?:ingredients?|you(?:'|’)ll need|what you(?:'|’)ll need|shopping list)\b", re.I)
# "Step by Step" (Fallow's Butter Chicken, 2026-10-17) was not a method heading,
# so its two unnumbered step blocks counted for nothing and a description that
# held the whole recipe fell through to the transcript rung. Headings may wear
# markdown stars ("*Step by Step*") — the leading \W* eats them.
_METHOD_HEAD_RE = re.compile(
    r"^\W*(?:method|instructions?|directions|steps|step[\s-]+by[\s-]+step|how to (?:make|cook)"
    r"|preparation|procedure)\b", re.I)
_NUMBERED_RE = re.compile(r"^\W*(?:\d{1,2}[.)]|step\s*\d+)\s*\S", re.I)
_LINK_ONLY_RE = re.compile(r"(?:full|written|printable|complete)\s+recipe\b.{0,40}(?:link|below|blog|website|site|here|description)", re.I)


@dataclass
class RecipeSignal:
    ingredient_lines: int = 0
    step_lines: int = 0
    has_ingredient_heading: bool = False
    has_method_heading: bool = False
    points_elsewhere: bool = False

    @property
    def has_recipe(self) -> bool:
        if self.has_ingredient_heading and self.has_method_heading and self.ingredient_lines >= 3:
            return True
        if self.ingredient_lines >= 4 and (self.step_lines >= 2 or self.has_method_heading):
            return True
        return False

    @property
    def has_ingredient_list(self) -> bool:
        """The written half of a recipe: an ingredient list with no method —
        the creator lists what to buy and SHOWS how. Cooking Con Claudia's
        carne asada (2026-10-19): an "Ingredients:" heading, 26 quantity lines,
        not one step, and the method spoken over 197 seconds. With a transcript
        that is a recipe (rung 1b); without one it is not."""
        if self.has_ingredient_heading and self.ingredient_lines >= 3:
            return True
        return self.ingredient_lines >= 6


def recipe_signal(text: str) -> RecipeSignal:
    sig = RecipeSignal()
    lines = [ln.strip() for ln in (text or "").splitlines()]
    after_method = False
    for ln in lines:
        if not ln:
            continue
        if _ING_HEAD_RE.match(ln) and len(ln) < 60:
            sig.has_ingredient_heading = True
            after_method = False
            continue
        if _METHOD_HEAD_RE.match(ln) and len(ln) < 60:
            sig.has_method_heading = True
            after_method = True
            continue
        if len(ln) <= 140 and _QTY_RE.search(ln) and not after_method:
            sig.ingredient_lines += 1
            continue
        if _NUMBERED_RE.match(ln) and len(ln.split()) >= 4:
            sig.step_lines += 1
            continue
        if after_method and len(ln.split()) >= 6:
            sig.step_lines += 1
    sig.points_elsewhere = bool(_LINK_ONLY_RE.search(text or ""))
    return sig


# ------------------------------------------------------------------- the links
# Hosts that are never a written recipe: the creator's other channels, the
# shop, the sponsor. A description link that survives this is offered as the
# recipe's real address (rung 2).
_NOT_A_RECIPE_HOST = (
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com", "facebook.com", "fb.com",
    "twitter.com", "x.com", "threads.net", "pinterest.com", "snapchat.com", "discord.gg",
    "discord.com", "patreon.com", "ko-fi.com", "buymeacoffee.com", "paypal.com", "paypal.me",
    "linkedin.com",   # a company page, handed to the web lane as a recipe (job 3340, 2026-11-27)
    "amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.ca", "amzn.to", "amzn.eu",
    "linktr.ee", "beacons.ai", "spotify.com", "apple.com", "music.apple.com", "podcasts.apple.com",
    "teespring.com", "shopify.com", "merch", "google.com", "goo.gl", "epidemicsound.com",
    "artlist.io", "squarespace.com", "nordvpn", "expressvpn", "hellofresh", "skillshare",
    # Link shorteners and affiliate wrappers: a shortened address is never the
    # recipe of record — it hides a shop (geni.us wrapped a cookbook, 2026-10-19),
    # and a written recipe is linked by its own URL.
    "geni.us", "bit.ly", "tinyurl.com", "rebrand.ly", "buff.ly", "t.co", "cutt.ly",
    "shorturl.at", "linkin.bio", "stan.store", "lnk.bio", "lnk.to", "ow.ly",
    # Bookshops and general retail: the creator's cookbook, apron, knife.
    "fourthwall.com", "bookshop.org", "barnesandnoble.com", "penguinrandomhouse.com",
    "prh.com", "indiebound.org", "target.com", "walmart.com", "etsy.com", "gumroad.com",
    "bigcartel.com", "shop.app", "ebay.com", "williams-sonoma.com", "surlatable.com",
)
# A shop under the creator's own domain: shop.example.com, store.example.com,
# example-shop.fourthwall.com. The recipe lives at the apex or under /recipes.
_SHOP_HOST_RE = re.compile(r"(?:^|[.-])(?:shop|store|merch|books?)\.", re.I)
# A credit, not a recipe: the editor's or designer's studio linked at the foot
# of the description (kristasdesignstudio.com under Not Another Cooking Show,
# 2026-10-21). Matched anywhere in the host, so a cook who names their site
# "studio" would be missed — none has yet; revisit if one does.
_CREDIT_HOST_RE = re.compile(r"(?:design|studio)", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


def _host(u: str) -> str:
    m = re.match(r"https?://(?:www\.)?([^/?#]+)", u, re.I)
    return m.group(1).lower() if m else ""


def is_recipe_host(host: str) -> bool:
    """False for the hosts above, a shop/store subdomain, and a design/studio credit."""
    h = (host or "").lower()
    if not h:
        return False
    if any(h == b or h.endswith("." + b) or b in h for b in _NOT_A_RECIPE_HOST):
        return False
    return not (_SHOP_HOST_RE.search(h) or _CREDIT_HOST_RE.search(h))


# A link whose LAST path segment is one of these is a section of the creator's
# site, not a recipe page (jamieoliver.com/nutrition and
# profoodhomemade.com/recipes were handed to the web lane as "the recipe",
# jobs 3326/3328, 2026-11-27). Such a link goes last, never first.
_INDEX_SEGMENTS = frozenset({
    "", "recipes", "recipe", "nutrition", "about", "about-us", "contact", "shop", "store", "books",
    "book", "cookbook", "cookbooks", "subscribe", "newsletter", "membership", "members", "join",
    "blog", "home", "index", "videos", "courses", "classes", "merch", "links", "faq", "press",
})
_WORD_RE = re.compile(r"[a-z]{3,}")
_TITLE_NOISE = frozenset({"the", "and", "for", "with", "how", "make", "recipe", "recipes", "best", "easy",
                          "you", "your", "this", "that", "from", "video", "ever", "home", "homemade"})


def _link_rank(u: str, about_words: frozenset) -> tuple:
    """Sort key, likeliest recipe page first: a page that names what the video
    is about, then one that says 'recipe', then any deep page; a bare section
    of the site (see _INDEX_SEGMENTS) last."""
    path = re.sub(r"^https?://[^/?#]+", "", u).split("?")[0].split("#")[0]
    last = path.rstrip("/").rsplit("/", 1)[-1].lower()
    is_index = last in _INDEX_SEGMENTS
    overlap = len(about_words & set(_WORD_RE.findall(path.lower()))) if about_words else 0
    return (1 if is_index else 0, -overlap, 0 if "recipe" in u.lower() else 1,
            0 if len(u.split("/")) > 4 else 1)


def recipe_links(text: str, about: str = "") -> list[str]:
    """Outbound links in a description that could be a written recipe, the
    likeliest first. `about` is the video's title: a link whose address shares
    its words (…/classic-toad-in-the-hole under "Toad in the Hole") outranks
    one that only says 'recipe', and a section page (/nutrition, /recipes)
    goes last. The order is stable, so equal links keep the description's."""
    seen, out = set(), []
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?)")
        h = _host(u)
        # every Amazon storefront, whatever the country (amazon.in/shop/... was
        # taken as HomeCookingShow's recipe link, job 3328)
        if not is_recipe_host(h) or re.search(r"(?:^|\.)(?:amazon|amzn)\.", h):
            continue
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    words = frozenset(_WORD_RE.findall((about or "").lower())) - _TITLE_NOISE
    out.sort(key=lambda u: _link_rank(u, words))
    return out


# -------------------------------------------------------------- the transcript
@dataclass
class Transcript:
    text: str
    language: str
    is_generated: bool
    words: int
    truncated: bool = False


# ---------------------------------------------------------- captions: store, pace, paid
# 2026-11-24: after a day of heavy caption reading YouTube refused this machine's
# caption requests outright (IpBlocked). Three answers, all here so every door
# that reads a transcript gets them:
#   STORE  a transcript is read from YouTube ONCE and kept (page_cache.db,
#          table video_transcripts). Captions do not change; re-reading the
#          same video was most of that day's volume.
#   PACE   live reads are spaced by `caption_wait_seconds` on average (random
#          0.5x-1.5x), across processes - the last read time is in the same db.
#   PAID   when YouTube refuses, the read is retried once through the paid
#          unblocker proxy (`caption_paid_fallback`), about three paid requests.
_CAPTION_DB = str(Path(__file__).resolve().parents[1] / "page_cache.db")
_BLOCK_ERRORS = ("IpBlocked", "RequestBlocked", "YouTubeRequestFailed")
_refused_this_process = False          # after one refusal, later reads go straight to paid


def _caption_db():
    from input.pipeline import db as db_lib
    conn = db_lib.connect(_CAPTION_DB, timeout=30)     # Postgres too: db.PG_FILES
    if db_lib.is_pg():
        return conn                                      # pgmigrate's schema
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("CREATE TABLE IF NOT EXISTS video_transcripts ("
                 "video_id TEXT PRIMARY KEY, language TEXT, is_generated INTEGER, words INTEGER, "
                 "text_gz BLOB NOT NULL, source TEXT, fetched_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS caption_pace (k TEXT PRIMARY KEY, at REAL NOT NULL)")
    return conn


def _setting(key: str, default):
    try:
        from input.pipeline.system_config import get_setting
        v = get_setting(key, default)
        return default if v is None else v
    except Exception:
        return default


def _shape(all_words: list[str], language: str, is_generated: bool, max_words: int) -> Transcript:
    truncated = len(all_words) > max_words
    text = " ".join(all_words[:max_words])
    # Auto-captions carry no sentence breaks; a paragraph every ~120 words
    # keeps the block readable for the model and for a curator.
    text = re.sub(r"((?:\S+\s+){119}\S+)\s+", r"\1\n\n", text)
    return Transcript(text=text, language=language, is_generated=is_generated,
                      words=min(len(all_words), max_words), truncated=truncated)


def _stored_transcript(video_id: str):
    """-> (words, language, is_generated, source) or None."""
    try:
        import gzip
        with _caption_db() as conn:
            row = conn.execute("SELECT text_gz, language, is_generated, source FROM video_transcripts "
                               "WHERE video_id = ?", (video_id,)).fetchone()
        if row:
            return gzip.decompress(row[0]).decode("utf-8").split(), row[1] or "", bool(row[2]), row[3] or ""
    except Exception:
        pass
    return None


def _store_transcript(video_id: str, words: list[str], language: str, is_generated: bool, source: str) -> None:
    try:
        import gzip
        from datetime import datetime, timezone
        from input.pipeline import db as db_lib
        with _caption_db() as conn:
            conn.execute(db_lib.sql(
                "INSERT OR REPLACE INTO video_transcripts VALUES (?,?,?,?,?,?,?)",
                "INSERT INTO video_transcripts VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (video_id) DO UPDATE SET language = excluded.language, "
                "is_generated = excluded.is_generated, words = excluded.words, "
                "text_gz = excluded.text_gz, source = excluded.source, "
                "fetched_at = excluded.fetched_at"),
                         (video_id, language, 1 if is_generated else 0, len(words),
                          gzip.compress(" ".join(words).encode("utf-8")), source,
                          datetime.now(timezone.utc).isoformat()))
    except Exception:
        pass                                   # the store is a convenience, never a failure


def _pace(log: Callable[[str], None]) -> None:
    """Wait so live caption reads are `caption_wait_seconds` apart on average."""
    import random
    import time
    avg = float(_setting("caption_wait_seconds", 20) or 0)
    try:
        with _caption_db() as conn:
            row = conn.execute("SELECT at FROM caption_pace WHERE k = 'last'").fetchone()
            now = time.time()
            wait = 0.0
            if avg > 0 and row:
                wait = max(0.0, random.uniform(avg * 0.5, avg * 1.5) - (now - row[0]))
            from input.pipeline import db as db_lib
            conn.execute(db_lib.sql(
                "INSERT OR REPLACE INTO caption_pace VALUES ('last', ?)",
                "INSERT INTO caption_pace VALUES ('last', %s) "
                "ON CONFLICT (k) DO UPDATE SET at = excluded.at"), (now + wait,))
    except Exception:
        return
    if wait >= 1:
        log(f"[YOUTUBE] pacing caption reads: waiting {wait:.0f}s")
        time.sleep(wait)


def paid_proxy() -> Optional[str]:
    """The paid unblocker's proxy address, for a YouTube read the free route was
    refused (captions since 2026-11-24; search pages only when
    `youtube_search_paid_fallback` is on). None
    when the fallback is switched off (`caption_paid_fallback`) or no
    proxy-style unblocker is configured."""
    if not _setting("caption_paid_fallback", True):
        return None
    try:
        from urllib.parse import quote
        from to_markdown import fetch as _f
        cfg = _f._unblocker_cfg()
        if cfg["provider"] not in _f._UNBLOCKER_PROXY_PROVIDERS or not _f._has_creds(cfg):
            return None
        host, port, _hdr = _f._UNBLOCKER_PROXY_PROVIDERS[cfg["provider"]]
        return (f"http://{quote(cfg['proxy_user'], safe='')}:{quote(cfg['proxy_pass'], safe='')}"
                f"@{cfg.get('proxy_host') or host}:{cfg.get('proxy_port') or port}")
    except Exception:
        return None


def paid_session():
    """A requests session through the paid unblocker, or None (see paid_proxy)."""
    from input.pipeline import paid_service as _paid
    proxy = paid_proxy()
    if not proxy or _paid.is_out(_paid.UNBLOCKER):
        return None
    import requests
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass
    sess = requests.Session()
    sess.proxies = {"http": proxy, "https": proxy}
    sess.verify = False                        # the unblocker intercepts TLS, as for pages
    return sess


def record_paid(url: str, ok: bool, reason: str = "", status_code=None, nbytes=None) -> None:
    """Put one paid YouTube read (captions, search) in the acquisition ledger,
    as a page fetch through the unblocker is, so the month's paid requests are
    counted in one place, and tell the outage guard (input/pipeline/paid_service)
    whether the account answered. Never raises."""
    try:
        from input.pipeline import paid_service as _paid
        if ok:
            _paid.mark_ok(_paid.UNBLOCKER)
        elif _paid.account_refusal(reason):
            _paid.mark_out(_paid.UNBLOCKER, reason)
    except Exception:
        pass
    try:
        from input.pipeline import acquisition as _acq
        _acq.record(url, "unblocker", ok=ok, reason=reason, status_code=status_code, nbytes=nbytes,
                    stamp_domain=False)
    except Exception:
        pass


def _paid_api():
    """A transcript client routed through the paid unblocker, or None."""
    sess = paid_session()
    if sess is None:
        return None
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api.proxies import GenericProxyConfig
        proxy = sess.proxies["https"]
        return YouTubeTranscriptApi(proxy_config=GenericProxyConfig(http_url=proxy, https_url=proxy),
                                    http_client=sess)
    except Exception:
        return None


def _read_captions(api, video_id: str, languages: tuple[str, ...]):
    """-> (words, language, is_generated) or None when the video has no caption
    track. Raises whatever the library raises."""
    tl = api.list(video_id)
    try:
        tr = tl.find_transcript(list(languages))
    except Exception:
        tr = next(iter(tl), None)
    if tr is None:
        return None
    fetched = tr.fetch()
    pieces = [re.sub(r"\s+", " ", s.text).strip() for s in fetched.snippets]
    return (" ".join(p for p in pieces if p).split(),
            getattr(fetched, "language_code", "") or tr.language_code,
            bool(getattr(fetched, "is_generated", tr.is_generated)))


def fetch_transcript(video_id: str, *, languages: tuple[str, ...] = ("en",),
                     max_words: int = TRANSCRIPT_MAX_WORDS,
                     log: Callable[[str], None] = print, refresh: bool = False) -> Optional[Transcript]:
    """The caption track as one block of prose (no timestamps — the extractor
    wants what was said, not when). English first, then whatever the video
    has. None when the video has no captions or they could not be read.

    Read from YouTube once and kept (see the block above); `refresh=True`
    reads again. Live reads are paced; a refusal by YouTube is retried once
    through the paid unblocker."""
    global _refused_this_process
    if not refresh:
        hit = _stored_transcript(video_id)
        if hit:
            out = _shape(hit[0], hit[1], hit[2], max_words)
            log(f"[YOUTUBE] {video_id}: transcript {out.words} words, {out.language}, from our store")
            return out
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        log("[YOUTUBE] youtube-transcript-api not installed; transcript rung off")
        return None
    got, source = None, "direct"
    refused = _refused_this_process
    if not refused:
        _pace(log)
        try:
            got = _read_captions(YouTubeTranscriptApi(), video_id, languages)
            if got is None:
                log(f"[YOUTUBE] {video_id}: no caption tracks")
                return None
        except Exception as e:  # noqa: BLE001 — the library raises a family of its own
            if type(e).__name__ in _BLOCK_ERRORS:
                refused = _refused_this_process = True
                log(f"[YOUTUBE] {video_id}: YouTube refused the caption request ({type(e).__name__})")
            else:
                log(f"[YOUTUBE] {video_id}: transcript unavailable ({type(e).__name__}: {str(e)[:120]})")
                return None
    if got is None and refused:
        paid = _paid_api()
        if paid is None:
            log(f"[YOUTUBE] {video_id}: captions refused and no paid route to retry through")
            return None
        try:
            got = _read_captions(paid, video_id, languages)
            source = "unblocker"
            record_paid(canonical_url(video_id), True)
        except Exception as e:  # noqa: BLE001
            record_paid(canonical_url(video_id), False, f"captions: {type(e).__name__}: {str(e)[:200]}")
            log(f"[YOUTUBE] {video_id}: captions refused, and the paid retry failed "
                f"({type(e).__name__}: {str(e)[:120]})")
            return None
        if got is None:
            log(f"[YOUTUBE] {video_id}: no caption tracks")
            return None
    words, language, is_generated = got
    _store_transcript(video_id, words, language, is_generated, source)
    out = _shape(words, language, is_generated, max_words)
    log(f"[YOUTUBE] {video_id}: transcript {out.words} words, {out.language}, "
        f"{'auto-generated' if out.is_generated else 'manual'}{', truncated' if out.truncated else ''}"
        f"{' (read through the paid unblocker)' if source == 'unblocker' else ''}")
    return out


# --------------------------------------------------------------------- the result
@dataclass
class LadderResult:
    video_id: str
    url: str
    title: str
    channel: str
    channel_id: str                     # the channels table key (intake/pipeline/channels_lib.py)
    handle: str
    thumbnail: str
    rung: Optional[str]                 # description | description+transcript | link | comment | transcript | None
    markdown: Optional[str]             # staged text; None for link / reject
    links: list[str]
    reject: Optional[str]               # user-facing sentence when nothing is extractable
    description_chars: int
    comments_used: int
    transcript_words: int
    caption_language: str
    length_s: int
    # Rung 2 points at a page we have not read. When the video ALSO carries a
    # spoken (or commented) recipe, that text is staged beside the link so the
    # importing page can offer it the moment the link disappoints — Not Another
    # Cooking Show's post page held no recipe at all (2026-10-19) and the
    # curator was left with nothing while a 2,255-word transcript existed.
    fallback_markdown: Optional[str] = None
    fallback_rung: Optional[str] = None     # comment | transcript
    # What the WATCH PAGE alone says, whichever rung was taken - set by the
    # ladder at the one place the description is judged, so the harvest's video
    # lane (which reads the watch page only, no transcript) classifies with the
    # same test every door uses. docs/video-recipes-lane.md 4.1.
    readable: bool = True                   # the watch page gave us its player data
    views: Optional[int] = None             # the page's view count; None = not stated
    published: str = ""                     # the page's publish date; "" = not stated
    likes: Optional[int] = None             # VideoInfo.likes / comments / subscribers
    comments: Optional[int] = None
    subscribers: Optional[int] = None
    written: str = "none"                   # recipe | ingredients | link | none
    has_captions: bool = False              # a caption track exists (a transcript could be read)
    # How many method steps are WRITTEN under the video. A "description" rung
    # can be reached on a method HEADING with no step lines under it; the
    # extractor then takes the steps from the captions that ride along as
    # corroboration (Dosa 0xyV0q49WrA, 2026-11-27: 15 ingredient lines, 0 step
    # lines, saved with 14 steps). The seat reads this to know the method is
    # really spoken and must pass the method check. None = not counted.
    written_steps: Optional[int] = None

    @property
    def watch_class(self) -> str:
        """The harvest class of this video from its watch page alone:
        description   the whole recipe is written under the video (ADMITTED)
        ingredients   the ingredient list is written, the method is spoken
        link          the description points at a written recipe elsewhere
        transcript    nothing written; captions exist, so the recipe is only spoken
        none          nothing written and nothing to read
        unreadable    the watch page could not be read"""
        if not self.readable:
            return "unreadable"
        if self.written == "recipe":
            return "description"
        if self.written == "ingredients" and self.has_captions:
            return "ingredients"
        if self.links:
            return "link"
        return "transcript" if self.has_captions else "none"

    def capture_extra(self) -> dict:
        """The fields stamped on the staged grab's `capture` block and, from
        there, on the recipe's `_source.capture`."""
        return {"rung": self.rung, "channel": self.channel or None,
                "channel_id": self.channel_id or None, "handle": self.handle or None,
                "length_s": self.length_s or None,
                "transcript_words": self.transcript_words or None,
                "caption_language": self.caption_language or None,
                "links": self.links or None, "reject": self.reject,
                "written_steps": self.written_steps,
                "fallback_rung": self.fallback_rung}


VIEWS_PER_DAY_METHOD = "views_per_day_v1"


def views_per_day(views: Optional[int], published: str,
                  now: Optional[datetime] = None) -> Optional[float]:
    """A video's traffic indicator (curator, 2026-11-21): lifetime views divided
    by days since it was published. views_per_day_v1 = views / max(days, 1),
    days counted in whole UTC days. None when either input is missing or the
    date does not parse - absent, never zero. The caller stores the two inputs
    and the method id beside the value."""
    days = age_days(published, now)
    if views is None or days is None:
        return None
    return round(views / max(days, 1), 2)


def age_days(published: str, now: Optional[datetime] = None) -> Optional[int]:
    """Whole UTC days since the video was published; None when the date is
    missing or does not parse. The same count views_per_day divides by (and
    comments per day, curator 2026-12-21)."""
    if not published:
        return None
    try:
        d = datetime.fromisoformat(published.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.fromisoformat(published.strip()[:10])
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - d).days


def _strip_title(t: str) -> str:
    """document.title on a watch page: '(12) Title - YouTube'."""
    t = re.sub(r"^\(\d+\+?\)\s*", "", t or "").strip()
    return re.sub(r"\s*-\s*YouTube$", "", t).strip()


def build_markdown(info: Optional[VideoInfo], *, video_id: str, source_url: str, title: str,
                   description: str, comments: list[str], transcript: Optional[Transcript],
                   rung: str, captured_at: Optional[str] = None) -> str:
    """The staged envelope every other grab writes (title, Source, Captured,
    rule, body) — `markdown_passthrough` reads it back identically — with the
    video's parts under their own headings so the model (and a curator) can
    tell written from spoken."""
    captured_at = captured_at or datetime.now(timezone.utc).isoformat()
    head = (info.title if info and info.title else _strip_title(title)) or "YouTube recipe"
    parts = [f"# {head}\n", f"*Source: {source_url}*  ", f"*Captured: {captured_at}*",
             "*Captured from: YouTube video*"]
    if info and info.channel:
        parts.append(f"*Channel: {info.channel}*")
    if info and info.length_s:
        parts.append(f"*Length: {info.length_s // 60} min {info.length_s % 60} s*")
    parts.append(f"*Recipe found in: {rung}*")
    parts.append("\n---\n")
    if (description or "").strip():
        parts.append("## Video description\n\n" + description.strip())
    for i, c in enumerate(comments or [], 1):
        if (c or "").strip():
            parts.append(f"\n## Comment {i}\n\n{c.strip()}")
    if transcript:
        role = ("the recipe itself — the cook speaking" if rung == "transcript"
                else "the METHOD — the cook speaking; the ingredient list above is written"
                if rung == "description+transcript"
                else "corroboration of the written recipe above")
        parts.append(f"\n## Transcript ({'auto-generated' if transcript.is_generated else 'creator'} captions, "
                     f"{transcript.words} words{', cut at the limit' if transcript.truncated else ''}; {role})\n\n"
                     + transcript.text)
    md = "\n".join(parts)
    return re.sub(r"\n{3,}", "\n\n", md).strip() + "\n"


def _reject_text(*, had_comments: bool, had_transcript: bool, links: list[str]) -> str:
    looked = "this video's description"
    if had_comments:
        looked += ", its first comments"
    looked += " and its transcript" if had_transcript else ", and it has no transcript we can read"
    s = f"We read {looked}, and did not find a recipe."
    if links:
        s += f" The description links to {_host(links[0])}; the written recipe may be there."
    else:
        s += " If the creator links to a written recipe elsewhere, import from that page."
    return s


def ladder(url: str, *, description: Optional[str] = None, comments: Optional[list[str]] = None,
           want_transcript: bool = True, log: Callable[[str], None] = print,
           _fetch_watch=None, _fetch_transcript=None) -> LadderResult:
    """Climb the ladder for one video. `description` / `comments` are what the
    browser captured (may be None: a pasted URL has no browser); the server's
    own read of the watch page is preferred for the description because it is
    the clean text, not the DOM's. Never raises for an unreadable video — the
    result says so in `reject`. Raises ValueError for a non-YouTube URL."""
    vid = youtube_id(url or "")
    if not vid:
        raise ValueError(f"not a YouTube video URL: {url!r}")
    fw = _fetch_watch or fetch_watch
    ft = _fetch_transcript or fetch_transcript
    info = fw(vid, log=log)
    desc = (info.description if info and info.description else (description or "")).strip()
    comments = [c.strip() for c in (comments or []) if (c or "").strip()][:3]
    sig = recipe_signal(desc)
    links = recipe_links(desc, about=(info.title if info else "") or "")
    comment_hits = [c for c in comments if recipe_signal(c).has_recipe]
    has_captions = bool(info.caption_tracks) if info else True   # unknown → try
    transcript = ft(vid, log=log) if (want_transcript and has_captions) else None
    if transcript and transcript.words < TRANSCRIPT_MIN_WORDS:
        log(f"[YOUTUBE] {vid}: transcript too short to be a cook talking ({transcript.words} words)")
        transcript = None

    title = (info.title if info else "") or ""
    channel = (info.channel if info else "") or ""
    length_s = info.length_s if info else 0
    base = dict(video_id=vid, url=canonical_url(vid), title=title, channel=channel,
                channel_id=(info.channel_id if info else "") or "",
                handle=(info.handle if info else "") or "",
                thumbnail=thumbnail_url(vid), links=links, description_chars=len(desc),
                comments_used=0, transcript_words=transcript.words if transcript else 0,
                caption_language=transcript.language if transcript else "", length_s=length_s,
                readable=info is not None, has_captions=bool(info.caption_tracks) if info else False,
                views=info.views if info else None, published=(info.published if info else "") or "",
                likes=info.likes if info else None, comments=info.comments if info else None,
                subscribers=info.subscribers if info else None,
                written_steps=sig.step_lines,
                written=("recipe" if sig.has_recipe
                         else "ingredients" if (sig.has_ingredient_list
                                                and not (links and sig.points_elsewhere))
                         else "link" if links else "none"))

    if sig.has_recipe:
        rung = "description"
        md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                            comments=[], transcript=transcript, rung=rung)
        log(f"[YOUTUBE] {vid}: rung 1 — recipe in the description "
            f"({sig.ingredient_lines} ingredient lines, {sig.step_lines} step lines)")
        return LadderResult(rung=rung, markdown=md, reject=None, **base)
    if sig.has_ingredient_list and transcript and not (links and sig.points_elsewhere):
        # Rung 1b: the ingredient list is written, the method is spoken. Ahead
        # of the link rung because a creator who lists the ingredients in the
        # description and demonstrates the rest is giving THIS as the recipe;
        # the links underneath are the cookbook and the apron. Unless the
        # description SAYS the full recipe is at a link — then the written
        # page is the recipe of record and rung 2 keeps it.
        rung = "description+transcript"
        md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                            comments=[], transcript=transcript, rung=rung)
        log(f"[YOUTUBE] {vid}: rung 1b — ingredients in the description "
            f"({sig.ingredient_lines} lines), method in the transcript ({transcript.words} words)")
        return LadderResult(rung=rung, markdown=md, reject=None, **base)
    if links:
        log(f"[YOUTUBE] {vid}: rung 2 — description points at {links[0]}")
        fb_md, fb_rung = None, None
        if comment_hits:
            fb_rung = "comment"
            fb_md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                                   comments=comment_hits, transcript=transcript, rung=fb_rung)
        elif transcript:
            fb_rung = "transcript"
            fb_md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                                   comments=[], transcript=transcript, rung=fb_rung)
        if fb_rung:
            log(f"[YOUTUBE] {vid}: ... and the {fb_rung} is staged beside it, should that page hold no recipe")
        return LadderResult(rung="link", markdown=None, reject=None,
                            fallback_markdown=fb_md, fallback_rung=fb_rung, **base)
    if comment_hits:
        rung = "comment"
        md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                            comments=comment_hits, transcript=transcript, rung=rung)
        base["comments_used"] = len(comment_hits)
        log(f"[YOUTUBE] {vid}: rung 3 — recipe in a comment")
        return LadderResult(rung=rung, markdown=md, reject=None, **base)
    if transcript:
        rung = "transcript"
        md = build_markdown(info, video_id=vid, source_url=url, title=title, description=desc,
                            comments=[], transcript=transcript, rung=rung)
        log(f"[YOUTUBE] {vid}: rung 4 — transcript only ({transcript.words} words)")
        return LadderResult(rung=rung, markdown=md, reject=None, **base)
    reject = _reject_text(had_comments=bool(comments), had_transcript=False, links=links)
    log(f"[YOUTUBE] {vid}: rung 5 — nothing to read; rejecting politely")
    return LadderResult(rung=None, markdown=None, reject=reject, **base)


def markdown_result(url: str, *, log: Callable[[str], None] = print) -> dict:
    """`html_to_markdown`'s return shape for the server-side URL path, so
    `extract_recipe_from_url` treats a watch URL like any fetched page.
    Raises RuntimeError with the user-facing sentence when the ladder ends in
    a reject or a link (the written recipe lives at the link; the caller
    surfaces it rather than extracting a description that has none)."""
    res = ladder(url, log=log)
    extra = res.capture_extra()
    markdown = res.markdown
    if res.rung == "link":
        if not res.fallback_markdown:
            raise RuntimeError(f"This video's description does not hold the recipe; it links to "
                               f"{res.links[0]} — import from that page.")
        # The pasted-URL door has no link-out to offer (the form asked for a
        # recipe, not a choice), so the spoken recipe is read and the link is
        # kept on the capture for the editor to show.
        log(f"[YOUTUBE] {res.video_id}: URL door — reading the {res.fallback_rung}; "
            f"the description's link ({res.links[0]}) rides on the capture")
        markdown, extra["rung"] = res.fallback_markdown, res.fallback_rung
    if not markdown:
        raise RuntimeError(res.reject or "No recipe found in this video.")
    # og_meta is what the extractor's hero coopt and site-name stamp read for an
    # ordinary page; the video supplies the same three things.
    return {"markdown": markdown, "source_url": url, "title": res.title,
            "has_jsonld": False, "jsonld": [], "youtube": extra,
            "hero_image_url": res.thumbnail,
            "og_meta": {"image": res.thumbnail, "siteName": "YouTube", "author": res.channel}}
