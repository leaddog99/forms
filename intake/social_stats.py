"""The public counts of a social post, read once when it is imported.

Curator 2026-12-20 ("yes keep the counts"): the raw numbers a later platform score
(an OU and a power for TikTok and Instagram, like the YouTube lane's
views-per-day over the channel's typical) will be calibrated on. We keep only
the counts and the moment they were read; no score yet, and nothing derived.

What each network shows to an anonymous request (measured 2026-12-20):
  TikTok     plays, likes, comments, shares, saves, followers - in the video
             page's own data block.
  Instagram  likes and comments - in the post's link preview
             ('4,268 likes, 66 comments - handle on ...'); followers - in the
             profile's link preview ('104M Followers, 94 Following, ...').
  Facebook   nothing: the embedded player page carries no counts.

-> {"plays", "likes", "comments", "shares", "saves", "followers", "at"} with
only the counts that were found, or None. Never raises: counts are a courtesy.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Optional

_DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_PHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
_HEADERS = {"Accept-Language": "en-US,en;q=0.9"}


def _num(s) -> Optional[int]:
    """'4,268' -> 4268, '1.2M' -> 1200000, 5000000 -> 5000000; None if not a count."""
    if isinstance(s, (int, float)):
        return int(s)
    m = re.fullmatch(r"\s*([\d.,]+)\s*([KkMmBb]?)\s*", str(s or ""))
    if not m:
        return None
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[m.group(2).lower()]
    raw = m.group(1).replace(",", "")
    try:
        return int(float(raw) * mult)
    except ValueError:
        return None


def _get(url: str, ua: str) -> str:
    import requests
    r = requests.get(url, headers={"User-Agent": ua, **_HEADERS}, timeout=20)
    return r.text or ""


def _tiktok(url: str) -> dict:
    h = _get(url, _DESKTOP_UA)
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', h, re.S)
    if not m:
        return {}
    scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__") or {}
    det = scope.get("webapp.video-detail") or scope.get("webapp.reflow.video.detail") or {}
    item = (det.get("itemInfo") or {}).get("itemStruct") or {}
    st = item.get("statsV2") or item.get("stats") or {}
    out = {"plays": _num(st.get("playCount")), "likes": _num(st.get("diggCount")),
           "comments": _num(st.get("commentCount")), "shares": _num(st.get("shareCount")),
           "saves": _num(st.get("collectCount")),
           "followers": _num((item.get("authorStats") or {}).get("followerCount"))}
    return out


def _og_description(h: str) -> str:
    import html as _html
    m = (re.search(r'<meta\s+(?:property|name)=["\']og:description["\']\s+content=["\']([^"\']*)', h, re.I)
         or re.search(r'<meta\s+content=["\']([^"\']*)["\']\s+(?:property|name)=["\']og:description', h, re.I))
    return _html.unescape(m.group(1)) if m else ""


def _instagram(url: str) -> dict:
    desc = _og_description(_get(url, _PHONE_UA))
    m = re.match(r"^([\d.,]+[KMB]?)\s+likes?,\s+([\d.,]+[KMB]?)\s+comments?\s+-\s+([\w.]+)\s", desc)
    if not m:
        return {}
    out = {"likes": _num(m.group(1)), "comments": _num(m.group(2))}
    try:
        prof = _og_description(_get(f"https://www.instagram.com/{m.group(3)}/", _PHONE_UA))
        f = re.match(r"^([\d.,]+[KMB]?)\s+Followers", prof, re.I)
        if f:
            out["followers"] = _num(f.group(1))
    except Exception:  # noqa: BLE001 - followers are a bonus
        pass
    return out


def stats_for(url: str, kind: str) -> Optional[dict]:
    """The post's public counts, for kind 'tiktok' or 'instagram'; None otherwise
    or when nothing was found."""
    try:
        if kind == "tiktok":
            got = _tiktok(url)
        elif kind == "instagram":
            got = _instagram(url)
        else:
            return None
    except Exception as e:  # noqa: BLE001
        print(f"[SOCIAL-STATS] {kind} counts skipped for {url[:80]}: {type(e).__name__}: {e}")
        return None
    got = {k: v for k, v in got.items() if v is not None}
    if not got:
        return None
    got["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return got
