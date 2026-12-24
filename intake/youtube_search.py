"""YouTube's OWN search, for a dish's video lane (curator 2026-12-21).

Until now the video lane's extra search was Google with "site:youtube.com",
English only, and only when the web results were short of videos. YouTube's
own search box returns about 20 videos a query, in any language, and its
results page already states each video's views, age and length - so every
result gets a views a day (its PA) before any watch page is opened, and Shorts
and too-new uploads can be set aside for free. Measured on Vasilopita: the
refresh read 13 videos and seated 2; YouTube's search gave 19 (English) and 20
(Greek), with the Greek TV cooks (1.8M and 2.0M views) that an English Google
search never shows.

The lines a dish searches: its own `video_queries` rows when the curator has
written some, else derived from its web search lines - each line without
search operators, one per language (the "... Recipe" line for English, every
native-language line as written).

Read by text the page shows (ytInitialData); a layout change loses figures
rather than inventing them. Free; paced like the other YouTube reads.

MORE THAN ONE PAGE (2026-12-23): a line may ask for more than the ~20 a results
page holds. The rest come as YouTube serves them when you scroll: the page ends
with a continuation token, and posting it to the page's own search endpoint
returns the next ~20 and the next token. Free, like the first page; a refused
next page ends the line with what it has.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from input.pipeline.video_score import parse_age_days, parse_count

METHOD = "youtube_search_v1"


@dataclass
class SearchResult:
    video_id: str
    title: str
    channel: str
    channel_id: str
    views: Optional[int]
    age_days: Optional[float]          # from "3y ago": the middle of what it can mean
    length_s: Optional[int]            # None = not stated (a live or upcoming video)
    rank: int                          # 1-based position in YouTube's results
    query: str = ""
    hl: str = ""
    lines: list[str] = field(default_factory=list)

    @property
    def views_per_day(self) -> Optional[float]:
        if self.views is None or self.age_days is None:
            return None
        return round(self.views / max(self.age_days, 1.0), 2)

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def _text(o) -> str:
    if not isinstance(o, dict):
        return ""
    return "".join(r.get("text", "") for r in o.get("runs") or []) or o.get("simpleText", "")


def _length(text: str) -> Optional[int]:
    parts = (text or "").strip().split(":")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    s = 0
    for p in parts:
        s = s * 60 + int(p)
    return s


def parse_results(data: dict, *, start: int = 0) -> list[SearchResult]:
    """Every video on a results page's ytInitialData (or a continuation
    response), in page order (ads, channels, playlists and Shorts shelves are
    not videoRenderers). `start` = how many results came before this page, so
    rank counts on across pages."""
    out: list[SearchResult] = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get("videoRenderer")
            if isinstance(v, dict) and v.get("videoId"):
                owner = ((v.get("ownerText") or {}).get("runs") or [{}])[0]
                browse = ((owner.get("navigationEndpoint") or {}).get("browseEndpoint") or {})
                views_txt = _text(v.get("viewCountText"))
                out.append(SearchResult(
                    video_id=v["videoId"], title=_text(v.get("title")).strip(),
                    channel=(owner.get("text") or "").strip(), channel_id=browse.get("browseId") or "",
                    views=parse_count(re.sub(r"\s*views?$", "", views_txt.strip(), flags=re.I)) if views_txt else None,
                    age_days=parse_age_days(_text(v.get("publishedTimeText"))),
                    length_s=_length(_text(v.get("lengthText"))), rank=start + len(out) + 1))
                return
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return out


def continuation_token(data: dict) -> str:
    """The token for the next page of results ('' = no more): the last
    continuationItemRenderer on a results page or a continuation response."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            c = o.get("continuationItemRenderer")
            if isinstance(c, dict):
                tok = (((c.get("continuationEndpoint") or {}).get("continuationCommand") or {}).get("token"))
                if tok:
                    found.append(tok)
                return
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return found[-1] if found else ""


def _client_version(html_text: str) -> str:
    m = re.search(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"', html_text or "")
    return m.group(1) if m else "2.20241201.00.00"


def _next_page(token: str, version: str, gl: str, timeout: float, session=None) -> Optional[dict]:
    """The next ~20 results for a continuation token, or None when refused.
    Through the paid unblocker (`session`), the read goes in the ledger like
    the first page did."""
    import requests
    from videokit.youtube import USER_AGENT
    body = {"context": {"client": {"clientName": "WEB", "clientVersion": version, "hl": "en",
                                   **({"gl": gl.upper()} if gl else {})}},
            "continuation": token}
    r = (session or requests).post("https://www.youtube.com/youtubei/v1/search?prettyPrint=false", json=body,
                                   headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
                                   cookies={"CONSENT": "YES+1", "SOCS": "CAI"}, timeout=timeout)
    try:
        data = r.json() if r.status_code == 200 else None
    except ValueError:
        data = None
    if session is not None:
        from intake.youtube_source import record_paid
        record_paid(r.url, bool(data), "" if data else f"search page: HTTP {r.status_code}: {r.text[:200]}",
                    r.status_code, len(r.content))
    return data


def search(query: str, *, hl: str = "en", gl: str = "", want: int = 20, timeout: float = 20.0,
           log=print) -> list[SearchResult]:
    """One YouTube search, up to `want` videos (capped at the dish module's
    VIDEO_LINE_MAX). [] when the page could not be read. The page itself stays
    in English (hl=en) so "3y ago" and "1.2K views" parse; `gl` steers the
    results to a country, and the query's own language does the rest. Past the
    first page, the next pages are asked for the way the first was read (free
    or paid)."""
    from input.pipeline.dishes import VIDEO_LINE_MAX
    want = max(1, min(int(want or 20), VIDEO_LINE_MAX))
    from intake.youtube_source import paid_session, record_paid
    from videokit.youtube import get_page, page_data
    params = {"search_query": query, **({"gl": gl.upper()} if gl else {})}
    data, html, used = None, "", None
    # Free first; when YouTube refuses (an error status, or a page with no
    # results data - its "unusual traffic" page), once more through the paid
    # unblocker, at most `youtube_search_paid_max_per_run` times in one run
    # (one job = one process). Measured 2026-12-21: a results page through the
    # unblocker is 1.45 MB uncompressed, about 1.5 cents at ~$10/GB - the same
    # as a recipe page - and search grows with dishes, not with recipes.
    global _paid_used
    from input.pipeline.system_config import get_setting
    cap = int(get_setting("youtube_search_paid_max_per_run", 20) or 0)
    paid_ok = bool(get_setting("youtube_search_paid_fallback", True)) and _paid_used < cap
    for route, sess in (("free", None),) + ((("paid", "paid"),) if paid_ok else ()):
        if sess == "paid":
            sess = paid_session()
            if sess is None:
                break
            _paid_used += 1
            if _paid_used == cap:
                log(f"[YT-SEARCH] the {cap} paid searches this run allows are used; "
                    f"later refused searches are skipped")
        try:
            r = get_page("https://www.youtube.com/results", params=params, timeout=timeout, session=sess)
            data = page_data(r.text, "ytInitialData") if r.status_code == 200 else None
            html, used = r.text, sess
            if route == "paid":
                record_paid(r.url, bool(data), "" if data else f"search: HTTP {r.status_code}: {r.text[:200]}",
                            r.status_code, len(r.content))
            if data:
                if route == "paid":
                    log(f"[YT-SEARCH] {query!r}: read through the paid unblocker")
                break
            log(f"[YT-SEARCH] {query!r}: refused on the {route} route (HTTP {r.status_code})")
        except Exception as e:                                      # network: try the next route
            log(f"[YT-SEARCH] {query!r}: {route} route failed: {type(e).__name__}: {e}")
    results = parse_results(data or {})
    token, version, seen = continuation_token(data or {}), _client_version(html), {x.video_id for x in results}
    while data and token and len(results) < want:
        # a next page read through the unblocker is a paid search like the first
        if used is not None:
            if _paid_used >= cap:
                log(f"[YT-SEARCH] {query!r}: stopped at {len(results)}: the {cap} paid searches this run allows are used")
                break
            _paid_used += 1
        try:
            more = _next_page(token, version, gl, timeout, session=used)
        except Exception as e:                                      # network: keep what we have
            log(f"[YT-SEARCH] {query!r}: the next page failed after {len(results)}: {type(e).__name__}: {e}")
            break
        if not more:
            log(f"[YT-SEARCH] {query!r}: the next page was refused after {len(results)} results")
            break
        page = [x for x in parse_results(more, start=len(results)) if x.video_id not in seen]
        if not page:
            break
        seen.update(x.video_id for x in page)
        results += page
        token = continuation_token(more)
    results = results[:want]
    for x in results:
        x.query, x.hl = query, hl or "en"
    return results


_paid_used = 0                                 # paid searches this process (one job) has made

_OPERATORS = re.compile(r'"|\bsite:\S+|-\S+|\|')


def default_lines(web_rows: list[dict]) -> list[dict]:
    """A dish's YouTube lines when none are written: its web lines stripped of
    search operators, one per language. English takes the line that says
    "recipe" (else the first); each other language takes its lines as written.
    -> [{q, hl, gl}]."""
    out, seen = [], set()
    rows = [r for r in web_rows or [] if isinstance(r, dict) and (r.get("q") or "").strip()]
    english = [r for r in rows if (r.get("hl") or "en") == "en"]
    pick = next((r for r in english if "recipe" in r["q"].lower()), english[0] if english else None)
    for r in ([pick] if pick else []) + [r for r in rows if (r.get("hl") or "en") != "en"]:
        q = " ".join(_OPERATORS.sub(" ", r["q"]).split())
        key = q.lower()
        if q and key not in seen:
            seen.add(key)
            out.append({"q": q, "hl": r.get("hl") or "en", "gl": r.get("gl") or ""})
    return out
