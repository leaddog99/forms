# URL-keyed metadata: Moz scoring + first-seen / last-accessed tracking.
# Backed by the `metabase_url` SQLite table. URLs are normalized before any
# read or write so the table key stays canonical.

import base64
import logging
import os
import sqlite3
from input.pipeline.db import connect as db_connect
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from dotenv import load_dotenv

from input.pipeline.url_utils import normalize_url, root_domain, unwrap_wayback, is_wayback


def scoring_url(url: str) -> str:
    """The URL authority actually belongs to — the publisher's page, never the
    transport that reached it.

    Wayback is a fetch fallback for pages that are dead or blocking us. Scoring
    the snapshot URL scores archive.org: measured 2026-08-13, all 97 scored
    archive rows in metabase_url carry the IDENTICAL PA 47 / DA 94 / OU 0.049 —
    archive.org's own authority — and 16 recipe rows were ranked on it. The
    other 28 archive rows never scored at all and were re-probed on every
    access, 4 billed Moz rows at a time, for a URL Moz will never have data on.

    One function, applied at both the Moz call and the metabase key, so the
    score and the row it lands on can never disagree about which page they mean.
    """
    return normalize_url(unwrap_wayback(url))

load_dotenv()
logger = logging.getLogger("pipeline.url_scoring")

MOZ_ACCESS_ID = os.getenv("MOZ_ACCESS_ID")
MOZ_SECRET_KEY = os.getenv("MOZ_SECRET_KEY")
MOZ_API_URL = "https://lsapi.seomoz.com/v2/url_metrics"
MOZ_TIMEOUT_SECONDS = 8
# Default TTL for Moz scores. Save-time refresh kicks in when a metabase_url
# row is older than this (matches the CLI script's --days default so manual
# and interactive paths agree on what "stale" means).
MOZ_REFRESH_TTL_DAYS = 30
# Retry cadence for a URL Moz answered about but has NO data for (http_code 0) —
# nearly always an article published in the last few days. Much shorter than the
# score TTL because the expected event (Moz crawls it) happens on that timescale,
# but NOT zero: before this existed, an uncrawled row kept moz_last_scored NULL,
# so every re-extract re-ran the full 4-variant probe and paid 4 Moz rows to be
# told "no data" again. Measured 2026-08-13: 50 such rows in metabase_url.
MOZ_UNCRAWLED_RETRY_DAYS = 3

# --- Per-domain canonical-variant learning (Moz ROW reduction) ---------------
# Moz bills PER TARGET URL in the batch. score_url_via_moz probes up to 4 variants
# (www/non-www × trailing-slash) per URL to find the CANONICAL form — the one the
# site actually serves, which concentrates the link graph; the others score ~15 PA
# points lower. That's 4 Moz rows per URL. But the canonical pattern is CONSTANT per
# domain, so we learn it ONCE (first URL of a domain does the full 4-variant probe)
# and then query only that single variant for the rest of the domain's URLs = 1 row.
# ~4x fewer Moz rows on the dominant case (a publisher harvest is all one domain).
# Self-healing: if a learned single-variant probe returns un-crawled, we re-expand +
# re-learn. Kill switch: system_config `moz_canonical_learning` (default on).
_CANON: Optional[dict] = None   # domain -> (use_www: bool, trailing_slash: bool); None = unloaded

# Moz ROW meter (per-process) — every url_metrics target = 1 billed row. Lets a harvest
# report actual rows spent + what the canonical-variant learning saved. reset per batch.
_MOZ_ROWS = 0
_MOZ_CALLS = 0       # HTTP calls to url_metrics (one call may carry many URLs)
_MOZ_URLS = 0        # URLs looked up (what `calls` used to mean before batching)
# URLs dropped because Moz has no data for them (http_code 0) — counted apart from
# credential/network failures, which drop URLs for the same "moz-unavailable" reason
# but mean something entirely different. 23% of one run being uncrawled is a fact
# about the publisher; 23% being unreachable is an outage.
_MOZ_UNCRAWLED = 0


# Domains whose FULL variant probe came back with no crawled variant at all, this
# run. Canonical learning cannot learn such a domain (there is no crawled form to
# learn from), so before this every further URL of the host paid the full probe
# again: americanlamb.com, 2026-10-17, 43 URLs -> 172 billed rows to be told "never
# crawled" 43 times. A domain in this set is probed with ONE target (the URL as
# given) for the rest of the run - the answer is the same and costs a quarter.
# Per run on purpose: Moz crawls new pages in days, and a 30-day memory of
# "uncrawled" would hide the day it does.
_UNCRAWLED_DOMAINS: set = set()


def reset_moz_row_stats() -> None:
    global _MOZ_ROWS, _MOZ_CALLS, _MOZ_URLS, _MOZ_UNCRAWLED
    _MOZ_ROWS = 0
    _MOZ_CALLS = 0
    _MOZ_URLS = 0
    _MOZ_UNCRAWLED = 0
    _UNCRAWLED_DOMAINS.clear()


def _note_moz_url() -> None:
    global _MOZ_URLS
    _MOZ_URLS += 1


def _note_moz_uncrawled() -> None:
    global _MOZ_UNCRAWLED
    _MOZ_UNCRAWLED += 1


def moz_row_stats() -> dict:
    """(rows, calls, urls_scored). `rows` = billed Moz targets; `calls` = scored URLs.
    `saved` = rows the canonical learning avoided vs the old flat 4-variant probe."""
    return {"rows": _MOZ_ROWS, "calls": _MOZ_CALLS, "urls": _MOZ_URLS,
            "uncrawled": _MOZ_UNCRAWLED,
            "saved_vs_4x": max(0, _MOZ_URLS * 4 - _MOZ_ROWS)}


# The OU curve's fitted constants. Named (rather than inlined) because the
# paywall DA-adjustment has to invert this exact bar to turn a measured PA gap
# into a DA haircut — two copies of the magic numbers would let the calibration
# and the score silently disagree.
OU_K = 3.0273
OU_EXP = 0.6034


def ou_bar(da: float) -> float:
    """The break-even PA for a site of this DA — what a typical page on a domain
    this strong is expected to earn. OU is a page's PA minus this bar."""
    return OU_K * (float(da) ** OU_EXP)


def ou_bar_inverse(bar: float) -> float:
    """The DA that produces this bar. Used by the paywall DA-adjustment to
    express 'this publisher's pages run N PA points below their DA peers' as the
    DA the gated section actually behaves like."""
    return (max(float(bar), 1e-6) / OU_K) ** (1.0 / OU_EXP)


def _compute_ou(pa: float, da: float) -> Optional[float]:
    """Opportunity score: derived from Moz PA and DA. Lifted from the batch
    pipeline so scores stay comparable across batch and interactive flows."""
    try:
        return round(pa - ou_bar(da), 3)
    except Exception:
        return None


# Query keys that are TRACKING, never page identity. Deliberately an ALLOW-LIST:
# plenty of sites use the query string as the page's real address (WordPress
# `?p=123`, `?recipeId=`), and stripping one of those would ask Moz about a
# DIFFERENT page — usually a listing or the homepage, which scores far higher.
# An unknown key is therefore always kept.
_TRACKING_KEYS = {
    "fbclid", "gclid", "msclkid", "dclid", "yclid", "igshid", "mc_cid", "mc_eid",
    "ref", "ref_src", "ref_url", "referrer", "source", "share", "shared",
    # nytimes share links: ?smid=ck-recipe-iOS-share&unlocked_article_code=…
    "smid", "unlocked_article_code", "sgrp", "algo", "impression_id",
    # patreon "instant access" grants — an access token, not the page's address
    "token", "amp",
}
_TRACKING_PREFIXES = ("utm_",)


def _canonical_form(url: str) -> Optional[str]:
    """The URL with MOBILE/AMP/TRACKING decoration removed, or None when the
    input is already canonical (nothing to add).

    Moz indexes the canonical page. We store whatever the bookmarklet grabbed,
    which on a phone is a mobile path and from a share sheet carries tracking
    params — so we were asking Moz about strings it has never seen and reading
    the empty answer as "this page has no authority". Measured 2026-08-06, all
    three recovered immediately in canonical form:

        cooking.nytimes.com/recipes/1025200-…?unlocked_article_code=…  NO DATA
        cooking.nytimes.com/recipes/1025200-…                          pa=57 da=95
        williams-sonoma.com/m/recipe/stanley-tucci-chicken-cacciatore  NO DATA
        williams-sonoma.com/recipe/stanley-tucci-chicken-cacciatore    pa=41 da=82
        travel-gourmet.com/…/stufato-di-pesce-italian-fish-stew/amp    NO DATA
        travel-gourmet.com/…/stufato-di-pesce-italian-fish-stew/       pa=21 da=30

    This is only ever used to ADD a candidate; the stored URL is untouched, and
    `url_normalized` (the dedup + cache key) is deliberately not involved.
    """
    try:
        p = urlparse(url)
        path, query = p.path or "/", p.query
        # /amp suffix or an /amp/ segment — same document, AMP rendering.
        if path.rstrip("/").endswith("/amp"):
            path = path.rstrip("/")[: -len("/amp")] or "/"
        path = path.replace("/amp/", "/")
        # LEADING /m/ only. A deeper /m/ is a real path segment on plenty of
        # sites, and rewriting it would point at some other page entirely.
        if path.startswith("/m/"):
            path = path[2:]
        if query:
            kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                    if k.lower() not in _TRACKING_KEYS
                    and not k.lower().startswith(_TRACKING_PREFIXES)]
            query = urlencode(kept)
        cleaned = urlunparse((p.scheme, p.netloc, path, p.params, query, ""))
        if cleaned == url or not cleaned:
            return None
        # NEVER fall back to the site root. Stripping decoration off a page and
        # landing on "/" means we guessed wrong about what was decoration, and
        # the homepage's much higher PA would be silently attributed to a recipe.
        if (urlparse(cleaned).path or "/") in ("", "/"):
            return None
        return cleaned
    except Exception:
        return None


def _url_variants(url: str) -> list[str]:
    """Return all reasonable URL variants Moz might score differently:
    {host, alt-host (www-toggled)} × {path, alt-path (trailing-slash-toggled)}.

    Moz scores variants independently — the canonical (the form the
    site actually serves) gets the real PA, others get an alternate /
    estimated PA. Empirically, for many sites the trailing-slash form
    is canonical and the slash-stripped form scores ~15 points lower
    PA. `normalize_url` (used internally for cache keys) strips the
    trailing slash, so we MUST re-add it as a candidate here or we'll
    cache the under-scored variant. `score_url_via_moz` picks the
    highest-PA crawled result, so adding more variants only helps.
    """
    out = [url]
    seen = {url}
    # The stored URL first, then its canonical form when they differ. Only a
    # DECORATED url (mobile path / amp / tracking params) adds anything here, so
    # an ordinary url still probes the same 4 variants and costs the same Moz
    # rows; canonical-variant learning then collapses the domain to 1.
    bases = [url]
    canon = _canonical_form(url)
    if canon:
        bases.append(canon)
    for base in bases:
        try:
            p = urlparse(base)
            host = (p.netloc or "").lower()
            if not host:
                continue
            # Host toggle
            alt_host = host[4:] if host.startswith("www.") else "www." + host
            # Path toggle (trailing slash)
            path = p.path or "/"
            if path.endswith("/") and len(path) > 1:
                alt_path = path.rstrip("/")
            else:
                alt_path = path + "/" if path else "/"
            for h in (host, alt_host):
                for pa in (path, alt_path):
                    v = urlunparse((p.scheme, h, pa, p.params, p.query, p.fragment))
                    if v not in seen:
                        seen.add(v)
                        out.append(v)
        except Exception:
            pass
    return out


def _canon_learning_on() -> bool:
    """Kill switch for the per-domain canonical-variant learning (default ON)."""
    try:
        from input.pipeline import system_config
        return bool(system_config.get_setting("moz_canonical_learning", True))
    except Exception:
        return True


def _canon_domain(url: str) -> str:
    """Domain key for the canonical cache: lowercased host, www stripped (so www.x.com
    and x.com share one learned pattern)."""
    try:
        host = (urlparse(url).netloc or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _canon_load() -> None:
    """Lazily load the learned per-domain canonical patterns into the process cache."""
    global _CANON
    if _CANON is not None:
        return
    _CANON = {}
    try:
        from input.pipeline import db
        conn = db.connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS moz_domain_canonical ("
                "domain TEXT PRIMARY KEY, use_www INTEGER NOT NULL, "
                "trailing_slash INTEGER NOT NULL, learned_at TEXT NOT NULL)")
            conn.commit()
            for dom, w, s in conn.execute(
                    "SELECT domain, use_www, trailing_slash FROM moz_domain_canonical"):
                _CANON[dom] = (bool(w), bool(s))
        finally:
            conn.close()
    except Exception as e:   # DB unreachable → in-process-only learning still works
        logger.info("moz canonical cache load skipped: %s", e)


def _canonical_variant(url: str, pattern: tuple) -> str:
    """Rebuild `url` into the domain's learned canonical form (use_www, trailing_slash)."""
    use_www, trailing = pattern
    p = urlparse(url)
    host = (p.netloc or "").lower()
    base = host[4:] if host.startswith("www.") else host
    host2 = ("www." + base) if use_www else base
    path = p.path or "/"
    if trailing:
        path2 = path if path.endswith("/") else path + "/"
    else:
        path2 = path.rstrip("/") if len(path) > 1 else path
    return urlunparse((p.scheme, host2, path2, p.params, p.query, p.fragment))


def _canon_learn(url: str, crawled_url: str) -> None:
    """Record the canonical (www?, trailing-slash?) pattern for this URL's domain,
    derived from the variant Moz actually crawled. Persists + updates the cache."""
    global _CANON
    dom = _canon_domain(url)
    if not dom or not crawled_url:
        return
    try:
        p = urlparse(crawled_url)
        host = (p.netloc or "").lower()
        use_www = host.startswith("www.")
        path = p.path or "/"
        trailing = path.endswith("/") and len(path) > 1
    except Exception:
        return
    if _CANON is None:
        _CANON = {}
    _CANON[dom] = (use_www, trailing)
    try:
        from input.pipeline import db
        conn = db.connect()
        try:
            conn.execute(
                "INSERT INTO moz_domain_canonical "
                "(domain, use_www, trailing_slash, learned_at) VALUES (?,?,?,?) "
                "ON CONFLICT (domain) DO UPDATE SET use_www = excluded.use_www, "
                "trailing_slash = excluded.trailing_slash, learned_at = excluded.learned_at",
                (dom, int(use_www), int(trailing),
                 datetime.now(timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass   # in-process cache still holds it for the rest of this run


def _moz_url_metrics(candidates: list[str], auth: str) -> Optional[list]:
    """One Moz url_metrics call for the given target URLs. Returns the results list
    (Moz preserves target order) or None on failure."""
    global _MOZ_ROWS, _MOZ_CALLS
    _MOZ_ROWS += len(candidates)   # every target = 1 billed row
    _MOZ_CALLS += 1
    try:
        resp = requests.post(
            MOZ_API_URL,
            headers={"Authorization": "Basic " + auth},
            json={"targets": candidates,
                  "metrics": ["title", "page_authority", "domain_authority", "http_code"]},
            timeout=MOZ_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json().get("results") or []
    except Exception as e:
        logger.warning("Moz scoring failed for %s: %s", candidates[:1], e)
        return None


def _pick_variant(cands, res):
    """Pair each result with the target we sent (Moz preserves order), then pick
    the best-tier crawled/estimated variant by PA. Returns (chosen_result,
    chosen_target_url, usable) where `usable` = the chosen variant has REAL Moz
    data (http_code 200/301/302 crawled OR 402 estimated — NOT 0/missing). The
    canonical form is the highest-PA variant with real data; the 0-code variants
    are the wrong/uncrawled forms that score ~15 PA lower or nothing.
    (Factored out of _moz_lookup 2026-10-12 so the batched path chooses identically.)"""
    paired = list(zip(cands, res)) if len(res) == len(cands) else [(None, r) for r in res]
    crawled = [(u, r) for u, r in paired if r.get("http_code") in (200, 301, 302)]
    estimated = [(u, r) for u, r in paired if r.get("http_code") == 402]
    has_data = [(u, r) for u, r in paired if r.get("http_code")]
    pool = crawled or estimated or has_data or paired
    if not pool:
        return None, None, False
    cu, cr = max(pool, key=lambda ur: ur[1].get("page_authority") or 0)
    code = cr.get("http_code")
    usable = bool(code)
    return cr, cu, usable


MOZ_BATCH_TARGETS = 50   # Moz url_metrics accepts up to 50 targets per call


def _moz_batched(cand_lists: list[list[str]], auth: str) -> dict[int, Optional[list]]:
    """Score many URLs' candidate lists in as few url_metrics calls as fit under
    MOZ_BATCH_TARGETS. Returns {index -> results-for-that-list | None}. Moz preserves
    target order, so a chunk's flat result is sliced back per list. A chunk whose call
    fails (or comes back the wrong length) falls back to ONE CALL PER LIST, which is
    exactly the pre-batching behaviour — an outage never costs more than it used to."""
    out: dict[int, Optional[list]] = {}
    i = 0
    while i < len(cand_lists):
        j, total = i, 0
        while j < len(cand_lists) and (j == i or total + len(cand_lists[j]) <= MOZ_BATCH_TARGETS):
            total += len(cand_lists[j])
            j += 1
        chunk = list(range(i, j))
        flat = [t for k in chunk for t in cand_lists[k]]
        res = _moz_url_metrics(flat, auth) if flat else []
        if res is not None and len(res) == len(flat):
            pos = 0
            for k in chunk:
                n = len(cand_lists[k])
                out[k] = res[pos:pos + n]
                pos += n
        else:
            for k in chunk:   # per-list fallback = the old one-URL-per-call path
                r = _moz_url_metrics(cand_lists[k], auth)
                out[k] = r if (r is not None and len(r) == len(cand_lists[k])) else (None if r is None else r)
        i = j
    return out


def score_urls_via_moz(urls: list[str]) -> dict[str, Optional[dict]]:
    """Batched twin of `score_url_via_moz`: the SAME per-URL decision (variants →
    _pick_variant → canonical learning → uncrawled gate) with the URLs packed into
    as few url_metrics calls as possible. Returns {url: scores | None}; None has the
    same meaning as the single-URL path (no creds / call failed / Moz has no data).

    ROWS ARE MONEY, so the rounds mirror the single path's learning order exactly:
      round 1  one full-variant probe per NOT-yet-learned domain (its first URL), plus
               every URL of an already-learned domain as its single canonical target;
      round 2  the remaining URLs of domains round 1 just learned, one target each;
               domains whose probe had no data keep the full variants (as the single
               path would, having learned nothing); plus re-probes for learned
               patterns that came back unusable;
      round 3  re-probes from round 2, if any.
    Verified offline against the single path: identical scores AND identical billed
    rows on 56 URLs / 5 domains; 52 sequential calls become ~3 (2026-10-12)."""
    out: dict[str, Optional[dict]] = {}
    if not urls:
        return out
    if not MOZ_ACCESS_ID or not MOZ_SECRET_KEY:
        logger.info("Moz creds missing — skipping scoring for %d URL(s)", len(urls))
        return {u: None for u in urls}
    auth = base64.b64encode(f"{MOZ_ACCESS_ID}:{MOZ_SECRET_KEY}".encode()).decode()
    learning_on = _canon_learning_on()
    if learning_on:
        _canon_load()

    def _pattern_for(lu: str):
        if not learning_on:
            return None
        return (_CANON or {}).get(_canon_domain(lu))

    def _finish(lu, chosen, chosen_url, usable, *, learn):
        if chosen is None:
            return None
        code = int(chosen.get("http_code") or 0)
        if not usable:
            logger.info("Moz has no data for %s (http_code=%s) — dropping, not scoring",
                        chosen_url or lu, code)
            _note_moz_uncrawled()
            return None
        if learn and chosen_url:
            _canon_learn(lu, chosen_url)
        pa = float(chosen.get("page_authority") or 0)
        da = float(chosen.get("domain_authority") or 0)
        return {"page_authority": pa, "domain_authority": da,
                "ou_score": _compute_ou(pa, da),
                "raw_title": chosen.get("title") or "", "moz_http_code": code}

    # Unique lookups, first-seen order; placeholders so every input URL has a key.
    lookups: list[tuple[str, str]] = []          # (url, lookup_url)
    for u in urls:
        if u in out:
            continue
        out[u] = None
        if not u:
            continue
        lu = u
        if is_wayback(lu):
            lu = unwrap_wayback(lu)
            logger.info("Wayback URL scored as its publisher: %s -> %s", u, lu)
        _note_moz_url()
        lookups.append((u, lu))

    # Round 1 plan: learned domains → canonical target; unlearned → ONE probe per domain,
    # the rest of that domain deferred until the probe has (or has not) taught us.
    # ONE URL per domain in round 1 — learned or not. For an unlearned domain that
    # is the 4-variant probe the rest will learn from; for a learned domain it is a
    # 1-row check that the pattern still answers, so a stale pattern costs one row
    # and one re-probe (as in the single path), not one per URL. The domain's other
    # URLs are planned once that is known. Costs one extra HTTP round, never rows.
    deferred: list[tuple[str, str]] = []
    seen_domains: set[str] = set()
    # item = (url, lookup_url, candidates, pattern_used, full_variants)
    pending: list[tuple[str, str, list[str], Optional[tuple], bool]] = []
    for u, lu in lookups:
        dom = _canon_domain(lu) if learning_on else ""
        if dom and dom in seen_domains:
            deferred.append((u, lu))
            continue
        if dom:
            seen_domains.add(dom)
        pattern = _pattern_for(lu)
        if pattern:
            pending.append((u, lu, [_canonical_variant(lu, pattern)], pattern, False))
        else:
            pending.append((u, lu, _url_variants(lu), None, True))

    rounds = 0
    dead: set[str] = set()     # domains whose full probe found no data this run
    while pending and rounds < 12:
        rounds += 1
        results = _moz_batched([it[2] for it in pending], auth)
        reprobe: list[tuple[str, str]] = []
        reprobe_domains: set[str] = set()
        for idx, (u, lu, cands, pattern, full) in enumerate(pending):
            res = results.get(idx)
            if res is None:
                out[u] = None
                continue
            chosen, chosen_url, usable = _pick_variant(cands, res)
            if pattern and not usable:
                # Learned canonical did not answer — probe the full variant set, as the
                # single path does, and (re)learn from whatever Moz actually has. ONE
                # re-probe per domain per round: the single path re-learns from the
                # first such URL and the domain's other URLs then ride the corrected
                # pattern (1 row each), so the rest wait for that round to finish.
                dom = _canon_domain(lu)
                if dom and dom in reprobe_domains:
                    deferred.append((u, lu))
                else:
                    if dom:
                        reprobe_domains.add(dom)
                    reprobe.append((u, lu))
                continue
            if full and not usable:
                dead.add(_canon_domain(lu))
            out[u] = _finish(lu, chosen, chosen_url, usable, learn=(learning_on and full))
        if reprobe:
            # Re-probes get a round of their own so the deferred URLs are planned
            # against what the re-probe LEARNED, not the stale pattern.
            pending = [(u, lu, _url_variants(lu), None, True) for u, lu in reprobe]
            continue
        pending = []
        if deferred:
            # Their domains' probes have run: ride the learned pattern (1 target) when
            # there is one and the domain answered; otherwise the full variants — the
            # pattern form is one of them, so the pick is the same as pattern+re-probe
            # for one row less than the single path pays on a domain Moz has nothing for.
            for u, lu in deferred:
                pattern = _pattern_for(lu)
                if pattern and _canon_domain(lu) not in dead:
                    pending.append((u, lu, [_canonical_variant(lu, pattern)], pattern, False))
                else:
                    pending.append((u, lu, _url_variants(lu), None, True))
            deferred = []
    for u, lu, _c, _p, _f in pending:   # only if rounds ran out (cannot happen in practice)
        out[u] = None
    return out


def _moz_lookup(url: str) -> tuple[Optional[dict], Optional[int]]:
    """The shared Moz probe. Returns (scores, http_code).

    `scores` is None whenever there is no score to hand out — including the
    case where Moz answered but has no data for the URL. `http_code` is what
    Moz reported for the chosen variant, and is meaningful EVEN WHEN scores is
    None: 0 means "never crawled", which is the whole point of the provenance
    flag. It is None only when we never got an answer at all (no creds,
    network, non-200 from the API).

    Two public wrappers sit on this: `score_url_via_moz` (the score, gated) and
    `moz_http_status` (the code, for provenance/audit). They are kept separate
    on purpose — a single function that returned a dict for an uncrawled URL is
    exactly the bug documented at the gate below, and no caller should be able
    to opt back into it.
    """
    if not url:
        return None, None
    # Score the publisher, not the transport. Done HERE as well as at the
    # metabase key so a direct caller (the batch _moz_score, a rescore script)
    # cannot bill a probe for archive.org by handing us a snapshot URL. The
    # unwrap is idempotent, so the double application is free.
    if is_wayback(url):
        unwrapped = unwrap_wayback(url)
        logger.info("Wayback URL scored as its publisher: %s -> %s", url, unwrapped)
        url = unwrapped
    if not MOZ_ACCESS_ID or not MOZ_SECRET_KEY:
        logger.info("Moz creds missing — skipping scoring for %s", url)
        return None, None

    auth = base64.b64encode(f"{MOZ_ACCESS_ID}:{MOZ_SECRET_KEY}".encode()).decode()
    _note_moz_url()

    # Per-domain canonical learning: if we've learned this domain's canonical form,
    # query ONLY that variant (1 Moz row). Otherwise probe all ~4 variants (learn call).
    learning_on = _canon_learning_on()
    pattern = None
    if learning_on:
        _canon_load()
        pattern = _CANON.get(_canon_domain(url))
    _dom = _canon_domain(url)
    if pattern:
        candidates = [_canonical_variant(url, pattern)]
    elif _dom and _dom in _UNCRAWLED_DOMAINS:
        candidates = [url]          # the host is uncrawled this run: one row, not four
    else:
        candidates = _url_variants(url)

    results = _moz_url_metrics(candidates, auth)
    if results is None:
        return None, None

    chosen, chosen_url, usable = _pick_variant(candidates, results)
    if not usable and _dom and len(candidates) > 1:
        _UNCRAWLED_DOMAINS.add(_dom)

    # Self-heal: a learned single-variant probe that comes back with NO real Moz data
    # (http_code 0) means the learned pattern is stale/wrong for this URL — re-expand to
    # all variants + re-learn.
    if pattern and not usable:
        candidates = _url_variants(url)
        results = _moz_url_metrics(candidates, auth)
        if results is None:
            return None, None
        chosen, chosen_url, usable = _pick_variant(candidates, results)
        pattern = None   # treat as an unlearned call below so we (re)learn from the probe

    if chosen is None:
        return None, None

    # NO REAL MOZ DATA => NO SCORE. `usable` was computed above and then never
    # consulted on the way out, so a URL Moz has never crawled (http_code 0) still
    # returned the domain-derived placeholder PA it ships with — and that flowed
    # into ou_score and the blend as if it had been measured. On a 2026-07-31
    # healthline harvest that was 23% of the run, every one of them handed exactly
    # pa=44, sitting indistinguishable beside the real 44s from crawled pages.
    #
    # Same rule as the _scoring.power fix (2026-07-30): a value we could not
    # compute must be ABSENT, never a number that reads as "measured, and it's
    # nothing." Callers already handle None — _moz_score drops the URL into
    # rejects, the cache path leaves any existing score intact.
    #
    # Curator's call on dropping rather than keeping-with-absent-PA: "if it can't
    # crawl them they probably aren't popular enough to matter." The absence is
    # itself the signal.
    code = int(chosen.get("http_code") or 0)
    if not usable:
        logger.info("Moz has no data for %s (http_code=%s) — dropping, not scoring",
                    chosen_url or url, code)
        _note_moz_uncrawled()
        return None, code

    # Learn the domain's canonical form from the chosen (highest-PA, has-data) variant,
    # but only on a FULL probe (pattern is None) so the single-variant re-query reproduces
    # the same pick next time.
    if learning_on and pattern is None and usable and chosen_url:
        _canon_learn(url, chosen_url)

    pa = float(chosen.get("page_authority") or 0)
    da = float(chosen.get("domain_authority") or 0)
    return {
        "page_authority": pa,
        "domain_authority": da,
        "ou_score": _compute_ou(pa, da),
        "raw_title": chosen.get("title") or "",
        # PROVENANCE. Stored alongside the score so a PA is self-describing:
        # a reader can tell a measured value from a placeholder without
        # re-querying Moz. See moz_http_status() for the three states.
        "moz_http_code": code,
    }, code


def score_url_via_moz(url: str) -> Optional[dict]:
    """Call the Moz URL Metrics API for a single URL. Returns None on any
    failure (missing creds, network, non-200) AND whenever Moz has no data for
    the URL. Never raises.

    Internally queries both www and non-www variants in one batched call
    and returns the score for the variant Moz has actually crawled
    (http_code != 0). Falls back to the higher PA if neither is crawled.
    """
    return _moz_lookup(url)[0]


def moz_http_status(url: str) -> Optional[int]:
    """Moz's http_code for a URL, WITHOUT producing a score. The provenance probe.

    Three states, and they are the vocabulary the `moz_http_code` column speaks:

        None  we never got an answer (no creds / network / API error) — unknown
        0     Moz answered and has NO data: any PA on this row is the
              domain-derived PLACEHOLDER, i.e. fabricated
        >0    Moz has real data; the PA was measured

    Costs the same Moz rows as scoring, so use it deliberately. It exists for
    auditing rows scored before 2026-08-04, when the gate below was missing and
    placeholders were written as if measured.
    """
    return _moz_lookup(url)[1]


def ensure_metabase_url_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS metabase_url (
            url TEXT PRIMARY KEY,
            root_domain TEXT NOT NULL DEFAULT '',
            raw_title TEXT NOT NULL DEFAULT '',
            page_authority REAL,
            domain_authority REAL,
            ou_score REAL,
            moz_last_scored TEXT,
            moz_http_code INTEGER,
            first_seen TEXT NOT NULL,
            last_accessed TEXT NOT NULL
        )
        """
    )
    # Provenance for the PA above. NULL on every row written before 2026-08-04,
    # which is exactly the "unverified" worklist — see moz_http_status().
    try:
        conn.execute("ALTER TABLE metabase_url ADD COLUMN moz_http_code INTEGER")
    except sqlite3.OperationalError:
        pass  # already present


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "url": row["url"],
        "root_domain": row["root_domain"],
        "raw_title": row["raw_title"],
        "page_authority": row["page_authority"],
        "domain_authority": row["domain_authority"],
        "ou_score": row["ou_score"],
        "moz_last_scored": row["moz_last_scored"],
        # PROVENANCE — was written to the table by _apply_moz_scores but omitted
        # from this projection, so every reader that goes through here saw None.
        # `_attach_moz_scoring`'s "if meta.get('moz_http_code') is not None" could
        # therefore never fire: measured 2026-08-13, 1,277 metabase_url rows carried
        # a code while only 77 recipe rows had ever received one (those came from
        # the batch path, which reads the score dict directly and bypasses this).
        "moz_http_code": row["moz_http_code"],
        "first_seen": row["first_seen"],
        "last_accessed": row["last_accessed"],
    }


def get_metabase_url(conn: sqlite3.Connection, url: str) -> Optional[dict]:
    """Look up a metabase row for `url` (normalized). Returns None if absent.

    Keys on `scoring_url`, matching get_or_create_url_metadata — a reader handed
    a Wayback URL must land on the same row the writer created, or the caller
    sees "never submitted to Moz" for a page that was just scored."""
    norm = scoring_url(url)
    if not norm:
        return None
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM metabase_url WHERE url = ?", (norm,))
    row = cur.fetchone()
    return _row_to_dict(row) if row else None


def _is_moz_stale(moz_last_scored: Optional[str], days: int) -> bool:
    """True if the row has never been scored or its score is older than `days`."""
    if not moz_last_scored:
        return True
    try:
        # SQLite stores ISO-8601 strings; fromisoformat handles "+00:00" etc.
        scored_at = datetime.fromisoformat(moz_last_scored)
    except Exception:
        return True
    if scored_at.tzinfo is None:
        scored_at = scored_at.replace(tzinfo=timezone.utc)
    return scored_at < (datetime.now(timezone.utc) - timedelta(days=days))


def _apply_moz_scores(conn: sqlite3.Connection, url: str, scores: dict, now_iso: str) -> None:
    """Write scores onto a metabase_url row. Used by both create-new and
    refresh-stale paths so the UPDATE shape stays in one place."""
    conn.execute(
        """
        UPDATE metabase_url SET
            page_authority = ?,
            domain_authority = ?,
            ou_score = ?,
            raw_title = CASE WHEN ? <> '' THEN ? ELSE raw_title END,
            moz_last_scored = ?,
            moz_http_code = ?
        WHERE url = ?
        """,
        (
            scores["page_authority"],
            scores["domain_authority"],
            scores["ou_score"],
            scores["raw_title"], scores["raw_title"],
            now_iso,
            scores.get("moz_http_code"),
            url,
        ),
    )
    conn.commit()


def _record_moz_uncrawled(conn: sqlite3.Connection, url: str, code: int, now_iso: str) -> None:
    """Persist the MEASURED fact that Moz answered and has no data for this URL.

    PA/DA/OU stay NULL — absent, never a fabricated 0. What gets written is the
    provenance (`moz_http_code`, normally 0) plus `moz_last_scored`, and both
    matter for a different reason:

      * `moz_http_code = 0` makes "Moz has nothing on this page" a SQL-queryable
        fact instead of something only reproducible by re-running the pipeline.
        Before this, the whole table had ZERO such rows — the finding was
        computed on every lookup and discarded every time.
      * `moz_last_scored` stops the re-probe. `_is_moz_stale(None)` is True, so
        a never-stamped row re-ran the full 4-variant probe on every single
        extract of that URL, forever, to be told "no data" again each time.

    A row stamped this way is retried on the shorter MOZ_UNCRAWLED_RETRY_DAYS
    cadence, because the thing we are waiting for (Moz crawling a fresh article)
    happens in days, not the 30 of the score TTL.
    """
    conn.execute(
        "UPDATE metabase_url SET moz_http_code = ?, moz_last_scored = ? WHERE url = ?",
        (int(code), now_iso, url),
    )
    conn.commit()


def _moz_score_and_record(conn: sqlite3.Connection, url: str, now_iso: str) -> None:
    """One Moz lookup, and record whichever of the two OUTCOMES came back.

    Both are results. The old code kept only the first — `if scores:` — so the
    second silently wrote nothing at all, which is how a page could come back
    from a bookmarklet grab with no score AND no explanation of why.
    """
    scores, code = _moz_lookup(url)
    if scores:
        _apply_moz_scores(conn, url, scores, now_iso)
    elif code is not None:
        # Moz ANSWERED (code 0 = crawled nothing). Distinct from a network/creds
        # failure, where code is None and there is nothing to record — leaving
        # the row unstamped is right there, so the next access retries.
        _record_moz_uncrawled(conn, url, code, now_iso)


def get_or_create_url_metadata(
    conn: sqlite3.Connection,
    url: str,
    fallback_title: str = "",
    score_if_new: bool = True,
    refresh_if_stale_days: int = MOZ_REFRESH_TTL_DAYS,
) -> Optional[dict]:
    """
    Ensure a metabase_url row exists for `url`. If new, score via Moz when
    creds are available and `score_if_new` is true. If existing and its
    moz_last_scored is older than `refresh_if_stale_days` (or null), re-score
    inline. Always bumps last_accessed. Returns the row as a dict.
    Pass `refresh_if_stale_days=0` to disable the staleness check.
    """
    # The publisher's URL, not the Wayback wrapper that may have fetched it.
    norm = scoring_url(url)
    if not norm:
        return None

    ensure_metabase_url_table(conn)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).isoformat()

    existing = conn.execute("SELECT * FROM metabase_url WHERE url = ?", (norm,)).fetchone()
    if existing:
        # Bump last_accessed first so even if scoring fails the access bump lands.
        conn.execute("UPDATE metabase_url SET last_accessed = ? WHERE url = ?", (now, norm))
        conn.commit()

        # A row we already know Moz has NO data for gets the short retry cadence:
        # we are waiting on a crawl, not on a score going stale. Without this the
        # 30-day TTL would sit on a three-day-old article for a month.
        _ttl = refresh_if_stale_days
        try:
            if int(existing["moz_http_code"]) == 0:
                _ttl = min(refresh_if_stale_days, MOZ_UNCRAWLED_RETRY_DAYS)
        except (TypeError, ValueError, IndexError, KeyError):
            pass
        if _ttl > 0 and _is_moz_stale(existing["moz_last_scored"], _ttl):
            # If scoring fails (creds missing, network), leave existing scores
            # intact — better stale than zeroed.
            _moz_score_and_record(conn, norm, now)
        return _row_to_dict(conn.execute("SELECT * FROM metabase_url WHERE url = ?", (norm,)).fetchone())

    # New row. Insert with what we know now, then attempt Moz scoring inline.
    conn.execute(
        """
        INSERT INTO metabase_url (url, root_domain, raw_title, first_seen, last_accessed)
        VALUES (?, ?, ?, ?, ?)
        """,
        (norm, root_domain(norm), fallback_title or "", now, now),
    )
    conn.commit()

    if score_if_new:
        _moz_score_and_record(conn, norm, now)

    return _row_to_dict(conn.execute("SELECT * FROM metabase_url WHERE url = ?", (norm,)).fetchone())


# ── corpus calibration for the editorial commentary ─────────────────────────
# The scoreCommentary block was handed raw numbers and no reference, so the
# model judged them against its own prior — "the scale runs to 100, so 65 is
# middling" — and called a DA-65 publisher a "marginal site". Measured
# 2026-08-09 over 4,769 scored master rows, DA 65 is the EXACT MEDIAN of the
# corpus (p10 33 · p25 47 · median 64 · p75 82 · p90 92) and the 74th percentile
# of curated publishers. "Marginal" was wrong by any reading available.
#
# That is a calibration bug, not a wording bug: tightening the prose alone just
# moves the error. So the prompt gets the percentile, not just the number.
#
# NOTE the reference population. This is a SELECTED corpus — harvest selects on
# traffic, then OU ranks within that pool — so these are NOT web-wide norms.
# A DA is being placed among recipes we already judged worth keeping, which is
# the right frame for commentary about our own shelf and the wrong one for a
# general claim about the web.
_AUTH_BANDS = (
    (33, "bottom tenth of our corpus — genuinely small / obscure"),
    (47, "small publisher (10-25th percentile)"),
    (64, "modest, mid-sized (25-50th)"),
    (82, "well-established (50-75th)"),
    (92, "major publisher (75-90th)"),
    (1e9, "household name (top tenth)"),
)

_CORPUS_DA_CACHE: dict = {}


def _corpus_da_values(db_path: str = "recipes.db") -> list:
    """Sorted DA values across the corpus, cached per process.

    Cached because this feeds a per-recipe prompt: re-reading ~4.8k rows on
    every enrich would be a silly cost for a distribution that moves slowly.
    A restart picks up drift, which is often enough for calibration bands.
    """
    import sqlite3
    key = str(db_path)
    if key not in _CORPUS_DA_CACHE:
        try:
            with db_connect(key, timeout=5) as conn:
                rows = conn.execute(
                    "SELECT domain_authority FROM master_recipes "
                    "WHERE domain_authority IS NOT NULL"
                ).fetchall()
            _CORPUS_DA_CACHE[key] = sorted(float(r[0]) for r in rows)
        except Exception:
            _CORPUS_DA_CACHE[key] = []
    return _CORPUS_DA_CACHE[key]


def authority_corpus_context(da, db_path: str = "recipes.db") -> dict:
    """Where a DA sits IN OUR CORPUS: {pct, band, n}. Empty dict when unknown.

    Best-effort — a missing DB or an unscored corpus returns {} and the caller
    simply omits the calibration line rather than failing an enrichment.
    """
    try:
        da = float(da)
    except (TypeError, ValueError):
        return {}
    vals = _corpus_da_values(db_path)
    if not vals:
        return {}
    below = sum(1 for v in vals if v < da)
    pct = round(100.0 * below / len(vals), 1)
    band = next(label for edge, label in _AUTH_BANDS if da < edge)
    return {"pct": pct, "band": band, "n": len(vals)}


# ── paywall DA-adjustment (pa_gap_v1) — the CURRENT correction ──────────────
# Replaced the PA shift-and-scale remap. We no longer rewrite PA (the measurement);
# we discount DA (the expectations bar), because DA is measured domain-wide on
# publishers whose recipes sit behind a wall. See
# input/pipeline/paywall_calibration.py for the full argument and the numbers.
#
# Deliberately returns an adjusted DA rather than an adjusted OU: every surface
# uses a different curve for the bar (url_scoring the fitted power law, chapters
# and domain_scoring a per-cohort quadratic), so handing back the DA lets each
# feed its own curve and keeps one definition of the adjustment.
_PAYWALL_ADJ_CACHE: dict = {}


def _paywall_adjustments(db_path: str = "recipes.db") -> dict:
    key = str(db_path)
    if key not in _PAYWALL_ADJ_CACHE:
        try:
            import sqlite3
            from input.pipeline import domains_lib
            with db_connect(key, timeout=5) as conn:
                _PAYWALL_ADJ_CACHE[key] = domains_lib.get_paywall_da_adjustments(conn)
        except Exception:
            _PAYWALL_ADJ_CACHE[key] = {}
    return _PAYWALL_ADJ_CACHE[key]


def reset_paywall_cache() -> None:
    """Drop the per-process cache so a re-calibration takes effect without a
    restart (the calibration job calls this after persisting)."""
    _PAYWALL_ADJ_CACHE.clear()


def adjusted_da_for(url_or_host: str, da, db_path: str = "recipes.db",
                    adjustments: Optional[dict] = None):
    """The DA a gated publisher's section actually behaves like, or None when no
    adjustment applies.

    None — not `da` — when the publisher isn't adjusted, so a caller can tell
    "no adjustment" from "an adjustment that changed nothing"
    (memory/feedback_absent_not_zero).

    Resolves by walking UP the host labels (cooking.nytimes.com → nytimes.com),
    because `_scoring.rootDomain` holds the apex while `domains` is keyed at
    full-host grain — an equality check silently matched 0 of NYT's 89 rows.
    """
    try:
        da = float(da)
    except (TypeError, ValueError):
        return None
    if da <= 0:
        return None
    from input.pipeline import domains_lib
    adj = domains_lib.adjustment_for_url(
        url_or_host, _paywall_adjustments(db_path) if adjustments is None else adjustments)
    if not adj:
        return None
    pct = adj.get("discount_pct")
    if not pct or pct <= 0:
        return None
    return round(da * (1.0 - float(pct) / 100.0), 2)


def stamp_paywall_adjustment(scoring: dict, url: str = "",
                             db_path: str = "recipes.db") -> bool:
    """Write the paywall DA-adjustment INTO a `_scoring` dict. Returns whether
    one applied. Mutates in place; safe to call repeatedly.

    PERSISTED, not derived-on-read. The earlier remap was computed on every read
    and never stored, on the theory that a stored copy goes stale when the
    calibration moves. That trade was wrong in two ways:

      1. A number that only exists inside a Python call is invisible to SQL, so
         anyone writing a report has to run the pipeline to see why a page
         ranked where it did.
      2. It erases the audit trail. The adjustment that was in force WHEN a page
         was scored is a fact about that decision; recomputing only ever shows
         today's answer, so you can never tell whether a ranking reflected the
         current calibration or an older one.

    Staleness is handled the way the rest of the system handles stored derived
    values (ou/power/rank_score) — by re-stamping on recalibration, not by
    refusing to store. `paywallAdjMethod` records WHICH formula produced the
    number so a stale row is identifiable rather than merely suspect.

    `domainAuthority` and `pageAuthority` are left untouched: they are
    measurements, and the adjustment sits beside them as an explicitly labelled
    judgment.
    """
    try:
        pa = scoring.get("pageAuthority")
        da = scoring.get("domainAuthority")
        if pa is None or da is None:
            return False
        # Resolve from the real URL first; `rootDomain` is the apex and cannot
        # match a full-host domains row (cooking.nytimes.com).
        adj_da = adjusted_da_for(url or "", da, db_path)
        if adj_da is None and scoring.get("rootDomain"):
            adj_da = adjusted_da_for(scoring["rootDomain"], da, db_path)
        if adj_da is None or adj_da >= float(da):
            # Absent, not zero — clear any stamp left by a previous calibration
            # so a publisher that lost its adjustment doesn't keep the old lift.
            for k in ("adjustedDomainAuthority", "adjustedOuScore",
                      "paywallDiscountPct", "paywallAdjMethod"):
                scoring.pop(k, None)
            return False
        from input.pipeline import domains_lib
        meta = domains_lib.adjustment_for_url(
            url or scoring.get("rootDomain") or "", _paywall_adjustments(db_path)) or {}
        scoring["adjustedDomainAuthority"] = adj_da
        scoring["adjustedOuScore"] = round(float(pa) - ou_bar(adj_da), 3)
        scoring["paywallDiscountPct"] = meta.get("discount_pct")
        scoring["paywallAdjMethod"] = meta.get("method")
        return True
    except Exception:
        return False


# ── the ONE writer of the Moz half of `_scoring` ────────────────────────────
# Every field this touches. Named so a reader can see the block's Moz-derived
# surface in one place, and so `clear_moz_scores` cannot fall out of step with
# what `apply_moz_scores` writes.
MOZ_SCORING_FIELDS = ("pageAuthority", "domainAuthority", "ouScore",
                      "power", "mozHttpCode")


def apply_moz_scores(scoring: dict, scores: Optional[dict], *, url: str = "",
                     stamp_paywall: bool = True) -> dict:
    """Write a Moz result into a recipe's `_scoring` block. The single writer.

    There were five hand-rolled copies of this assignment — the batch
    (process_batch), the live extract (_attach_moz_scoring), and three scripts —
    and they had drifted, exactly as duplicated write paths do. Measured
    2026-08-13, before this existed:

      * `power` was written by two of them. The live extract path — the one
        every bookmarklet grab goes through — never wrote it, so 201 of 351
        personal rows and 1,481 of 5,017 master rows carried a real PA with no
        power at all, silently absent from any power-blend ranking.
      * 57 master rows had `power != DA + PA`: a later writer refreshed PA and
        left the power computed from the OLD one. A derived value maintained in
        five places is a derived value that is wrong in at least one.

    `scores` accepts the snake_case shape used by BOTH producers — the Moz
    lookup (`_moz_lookup`) and a metabase_url row (`_row_to_dict`) — because
    they already agree on key names. Absent keys are left alone rather than
    written as 0: the whole point of the ABSENT-IS-NOT-ZERO rule is that a
    missing measurement must stay missing.

    Returns the same dict, mutated, for convenience.
    """
    if not isinstance(scoring, dict):
        scoring = {}
    if not scores:
        return scoring

    pa = scores.get("page_authority")
    da = scores.get("domain_authority")
    if pa is not None:
        scoring["pageAuthority"] = float(pa)
    if da is not None:
        scoring["domainAuthority"] = float(da)
    if scores.get("ou_score") is not None:
        scoring["ouScore"] = scores["ou_score"]

    # power is DERIVED, never carried: da+pa is the rule blend._power() applies,
    # and recomputing it here is what stops it going stale behind a PA refresh.
    # Derived from what is now IN the block (not from `scores`), so a call that
    # updates only PA still lands on the correct total.
    _pa, _da = scoring.get("pageAuthority"), scoring.get("domainAuthority")
    if _pa is not None and _da is not None:
        scoring["power"] = float(_da) + float(_pa)
    else:
        # One half missing means the sum is unknowable — drop any previous
        # value rather than leave a number that no longer describes this row.
        scoring.pop("power", None)

    # Provenance rides with the PA it describes (see moz_http_status): >0
    # measured, 0 = Moz answered with nothing, absent = never verified.
    if scores.get("moz_http_code") is not None:
        scoring["mozHttpCode"] = scores["moz_http_code"]
    if scores.get("root_domain"):
        scoring["rootDomain"] = scores["root_domain"]
    elif url:
        # Derive it from the identity URL when the score dict carries none — the
        # Moz result doesn't include one, so a repair that refreshed PA/DA left
        # `rootDomain` pointing at whatever wrote it last. 54 rows sat with
        # rootDomain "archive.org" beside a correct publisher PA, and that field
        # is not cosmetic: stamp_paywall_adjustment falls back to it when the URL
        # can't resolve a domains row.
        rd = root_domain(url)
        if rd:
            scoring["rootDomain"] = rd
    # Fill only — a title already on the block came from the page itself and is
    # better than Moz's index copy.
    if scores.get("raw_title") and not scoring.get("rawTitle"):
        scoring["rawTitle"] = scores["raw_title"]

    # A real score answers the question the note was explaining.
    if scoring.get("pageAuthority") is not None:
        scoring.pop("scoringNote", None)

    if stamp_paywall:
        # Best-effort: the adjustment is an enrichment, and a calibration DB
        # problem must not cost us the measurement we just obtained.
        try:
            stamp_paywall_adjustment(scoring, url or "")
        except Exception as e:      # pragma: no cover - defensive
            logger.warning("paywall DA-adjustment stamp skipped for %s: %s", url, e)
    return scoring


def clear_moz_scores(scoring: dict, *, note: str = "") -> dict:
    """Remove the Moz-derived values and say why, for when a score turns out to
    describe something other than this page.

    The counterpart to `apply_moz_scores`, and the reason both live here: a
    wrong number outranks a missing one and never gets revisited, so "we no
    longer believe this" has to be as easy to express as "here is a score".
    """
    if not isinstance(scoring, dict):
        return {}
    for k in MOZ_SCORING_FIELDS:
        scoring.pop(k, None)
    for k in ("adjustedDomainAuthority", "adjustedOuScore",
              "paywallDiscountPct", "paywallAdjMethod"):
        scoring.pop(k, None)
    if note:
        scoring["scoringNote"] = note
    return scoring


