"""video_score - how a video does against its OWN CHANNEL (curator 2026-12-17).

The video lane used to rank on raw views a day, which mostly measures how big
the channel is: a 4,600-a-day upload from a large channel beat any small cook's
best video whatever its quality. That is the selection rule the web lane was
moved off (memory: two-stage selection - traffic SELECTS, OU RANKS). This is the
video counterpart of OU: a page is judged against what its SITE predicts, a
video against what its CHANNEL usually gets.

  channel_typical_v1    the median views a day of the channel's recent uploads,
                        read from its public Videos tab (up to 30, no API key,
                        nothing paid). Uploads under MIN_AGE_DAYS old are left
                        out: a new upload's first days inflate views a day. With
                        fewer than MIN_SAMPLE usable uploads the channel has no
                        typical figure (absent, not zero).
  video_outperformance_v1
                        the video's views a day / its channel's typical views a
                        day. 1.0 = an ordinary video for that channel; 3.0 = three
                        times what the channel usually gets.

The Videos tab states views and age in round figures ("20K", "2w ago", "1y
ago"). Ages are read as the middle of what the figure could mean ("1y ago" is
one to two years: 1.5 years), so a single upload can be off by a good margin;
the median over the sample is what is used. Each channel's figure is cached in
`channel_view_baselines` (value + method + sample size + the uploads it was
measured on) for CACHE_DAYS.
"""
from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

from input.pipeline import db as _db

TYPICAL_METHOD = "channel_typical_v1"
SCORE_METHOD = "video_outperformance_v1"
MIN_AGE_DAYS = 14      # default of the System setting video_min_age_days


def min_age_days() -> int:
    """Uploads younger than this are not judged on views a day (System setting
    `video_min_age_days`): the channel figure leaves them out, and so does the
    video OU (video_ou.too_new)."""
    try:
        from input.pipeline.system_config import get_setting
        return max(0, int(get_setting("video_min_age_days", MIN_AGE_DAYS)))
    except Exception:
        return MIN_AGE_DAYS
MIN_SAMPLE = 5
CACHE_DAYS = 30
# SHORTS. From 2026-12-17 a Short (three minutes or less) was left unscored,
# after a 17-second Chicken Gyro Short scored 1,812x against Derek Wolf's
# long-form uploads. Lifted 2026-12-22 (the curator: "a whole valid recipe in a
# minute and a half" is no less a recipe than the same video at three minutes).
# The data agreed: 40 Shorts with a channel figure sat on the all-videos line
# (PA 13.9 + 0.46 x DA vs 12.5 + 0.55 x DA), median 0.25x their channel, so the
# Gyro was one outlier. A Short is now scored, admitted and judged like any
# video; `short` is kept on the score as a fact, nothing reads it as a rule.
SHORT_MAX_S = 180

_COUNT_RE = re.compile(r"^\s*([\d.,]+)\s*([KMB]?)\s*(?:views?)?\s*$", re.I)
_AGE_RE = re.compile(r"^\s*(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|"
                     r"d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)\s+ago\s*$", re.I)
# days per unit (seconds, minutes and hours ago all read as half a day)
_UNIT_DAYS = {"d": 1, "w": 7, "mo": 30.4, "y": 365.25}


def _unit(u: str) -> str:
    u = u.lower()
    if u.startswith("mo"):
        return "mo"
    if u in ("m", "min", "mins", "minute", "minutes"):
        return "m"
    return u[0]


def parse_count(text: str) -> Optional[int]:
    """'20K' -> 20000, '1.2M views' -> 1200000, '847' -> 847; None if not a count."""
    m = _COUNT_RE.match(text or "")
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(round(n * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2).upper()]))


def parse_age_days(text: str) -> Optional[float]:
    """'13h ago' -> 0.5, '6d ago' -> 6, '2w ago' -> 17.5, '3mo ago' -> 106, '1y ago' -> 548."""
    m = _AGE_RE.match(text or "")
    if not m:
        return None
    n, u = int(m.group(1)), _unit(m.group(2))
    if u in ("s", "m", "h"):
        return 0.5
    per = _UNIT_DAYS[u]
    # "2w ago" is two to three weeks; read the middle. Days are exact enough.
    return n * per + (per / 2.0 if u in ("w", "mo", "y") else 0.0)


def _strings(o, acc: list) -> None:
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "content" and isinstance(v, str):
                acc.append(v)
            else:
                _strings(v, acc)
    elif isinstance(o, list):
        for v in o:
            _strings(v, acc)


def parse_uploads(html_text: str) -> list[dict]:
    """The Videos tab's uploads as [{video_id, views, age_days}] (either may be
    None when the tile does not state it)."""
    from videokit.youtube import page_data
    data = page_data(html_text, "ytInitialData")
    if not data:
        return []
    out: list[dict] = []

    def walk(o):
        if isinstance(o, dict):
            if "lockupViewModel" in o:
                lv = o["lockupViewModel"] or {}
                acc: list = []
                _strings(lv.get("metadata") or {}, acc)
                views = next((c for c in (parse_count(s) for s in acc) if c is not None), None)
                age = next((a for a in (parse_age_days(s) for s in acc) if a is not None), None)
                out.append({"video_id": lv.get("contentId"), "views": views, "age_days": age})
                return
            if "videoRenderer" in o:                     # the older layout
                v = o["videoRenderer"] or {}
                vc = (v.get("viewCountText") or {}).get("simpleText") or ""
                pt = (v.get("publishedTimeText") or {}).get("simpleText") or ""
                out.append({"video_id": v.get("videoId"), "views": parse_count(vc),
                            "age_days": parse_age_days(pt.replace("Streamed ", ""))})
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    return out


def fetch_uploads(channel_id: str, timeout: float = 15.0) -> Optional[list[dict]]:
    """The channel's Videos tab, parsed. None when the page could not be read."""
    import requests
    from videokit.youtube import get_page
    try:
        r = get_page(f"https://www.youtube.com/channel/{channel_id}/videos", params={"gl": "US"}, timeout=timeout)
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    return parse_uploads(r.text)


def typical_from_uploads(uploads: list[dict]) -> dict:
    """-> {value, n, method, uploads_seen}; value None when the sample is too small."""
    vpds = sorted(u["views"] / max(u["age_days"], 1.0) for u in uploads
                  if u.get("views") is not None and u.get("age_days") is not None
                  and u["age_days"] >= min_age_days())
    value = round(statistics.median(vpds), 2) if len(vpds) >= MIN_SAMPLE else None
    return {"value": value, "n": len(vpds), "method": TYPICAL_METHOD, "uploads_seen": len(uploads)}


# ------------------------------------------------------------------ cache
_table_ready = False


def ensure_table(conn) -> None:
    """Create the cache table once per process (not on every lookup)."""
    global _table_ready
    if _table_ready:
        return
    conn.execute(_db.sql(
        """CREATE TABLE IF NOT EXISTS channel_view_baselines (
            channel_id   TEXT PRIMARY KEY,
            typical_vpd  REAL,
            n            INTEGER,
            uploads_seen INTEGER,
            method       TEXT NOT NULL,
            sample       TEXT,
            measured_at  TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS channel_view_baselines (
            channel_id   text PRIMARY KEY,
            typical_vpd  double precision,
            n            integer,
            uploads_seen integer,
            method       text NOT NULL,
            sample       jsonb,
            measured_at  text NOT NULL)"""))
    conn.commit()
    _table_ready = True


def _cached(conn, channel_id: str) -> Optional[dict]:
    """The cached figure when it is under CACHE_DAYS old and was measured by the
    current method, else None."""
    row = conn.execute(_db.sql(
        "SELECT typical_vpd, n, uploads_seen, method, measured_at FROM channel_view_baselines WHERE channel_id = ?",
        "SELECT typical_vpd, n, uploads_seen, method, measured_at FROM channel_view_baselines WHERE channel_id = %s"),
        (channel_id,)).fetchone()
    if not row or row[3] != TYPICAL_METHOD:
        return None
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row[4])
    except ValueError:
        return None
    if age >= timedelta(days=CACHE_DAYS):
        return None
    return {"value": row[0], "n": row[1], "uploads_seen": row[2], "method": row[3],
            "measured_at": row[4], "cached": True}


def _measure(channel_id: str) -> Optional[tuple[dict, list]]:
    """Read the channel's Videos tab (network only, no database). None when it
    could not be read."""
    uploads = fetch_uploads(channel_id)
    if uploads is None:
        return None
    return typical_from_uploads(uploads), uploads


def _store(conn, channel_id: str, t: dict, uploads: list) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(_db.sql(
        "INSERT INTO channel_view_baselines (channel_id, typical_vpd, n, uploads_seen, method, sample, measured_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(channel_id) DO UPDATE SET typical_vpd = excluded.typical_vpd, "
        "n = excluded.n, uploads_seen = excluded.uploads_seen, method = excluded.method, "
        "sample = excluded.sample, measured_at = excluded.measured_at",
        "INSERT INTO channel_view_baselines (channel_id, typical_vpd, n, uploads_seen, method, sample, measured_at) "
        "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s) ON CONFLICT (channel_id) DO UPDATE SET typical_vpd = excluded.typical_vpd, "
        "n = excluded.n, uploads_seen = excluded.uploads_seen, method = excluded.method, "
        "sample = excluded.sample, measured_at = excluded.measured_at"),
        (channel_id, t["value"], t["n"], t["uploads_seen"], t["method"], json.dumps(uploads[:30]), now))
    return dict(t, measured_at=now, cached=False)


def channel_typical(conn, channel_id: str, *, refresh: bool = False) -> Optional[dict]:
    """One channel's typical views a day, from the cache when it is fresh, else
    measured now. -> {value, n, method, uploads_seen, measured_at, cached} or
    None when the Videos tab could not be read (nothing is cached for that)."""
    return channel_typicals(lambda: _nullctx(conn), [channel_id], refresh=refresh).get(
        (channel_id or "").strip())


class _nullctx:
    """Lend an open connection to code that expects `with connect() as conn`."""
    def __init__(self, conn): self.conn = conn
    def __enter__(self): return self.conn
    def __exit__(self, *exc): return False


def channel_typicals(connect, channel_ids, *, refresh: bool = False, workers: int = 4) -> dict:
    """{channel_id: typical or None} for several channels at once - the one path
    both the dish refresh and the backfill use. `connect()` must give a
    `with`-able connection; one is held only to read the cache and to write the
    new figures, never while the Videos tabs are being read. The channels not
    cached are read `workers` at a time."""
    from concurrent.futures import ThreadPoolExecutor
    ids = list(dict.fromkeys(c for c in ((x or "").strip() for x in channel_ids) if c))
    out: dict = {}
    with connect() as conn:
        ensure_table(conn)
        for ch in ids:
            out[ch] = None if refresh else _cached(conn, ch)
    todo = [ch for ch in ids if out[ch] is None]
    if not todo:
        return out
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(todo)))) as pool:
        measured = dict(zip(todo, pool.map(_measure, todo)))
    with connect() as conn:
        for ch, m in measured.items():
            out[ch] = _store(conn, ch, *m) if m else None
        conn.commit()
    return out


def is_short(length_s) -> bool:
    try:
        return 0 < int(length_s) <= SHORT_MAX_S
    except (TypeError, ValueError):
        return False


def score(views_per_day: Optional[float], typical: Optional[dict], length_s=None) -> dict:
    """The video's score against its channel: value + method + inputs. `value` is
    None (absent) when either input is missing or the channel's typical is 0.
    A Short is scored like any video (2026-12-22); `short` records that it is one."""
    tv = (typical or {}).get("value")
    value = None
    short = is_short(length_s)
    if views_per_day is not None and tv:
        value = round(float(views_per_day) / float(tv), 2)
    return {"value": value, "method": SCORE_METHOD, "length_s": length_s, "short": short,
            "views_per_day": views_per_day, "channel_typical": tv,
            "channel_typical_n": (typical or {}).get("n"),
            "channel_typical_method": (typical or {}).get("method"),
            "channel_measured_at": (typical or {}).get("measured_at")}


# ------------------------------------------------------------------ backfill
def backfill(conn, *, log=print) -> dict:
    """Score the saved video winners that have no score yet (kept before
    2026-12-17). Only a BLANK `_master.video.score` is written; a row that has
    one is left alone. One Videos-tab read per channel (cached). Postgres only.
    -> {rows, scored, unscored, channels, unreadable}."""
    if not _db.is_pg():
        raise RuntimeError("video_score.backfill is written for Postgres")
    rows = conn.execute(_db.sql("SELECT 1 WHERE 0",
        "SELECT id, data #>> '{_master,video,channel_id}', (data #>> '{_master,video,views_per_day}')::float, "
        "COALESCE(data #>> '{_master,video,length_s}', data #>> '{_source,capture,length_s}') "
        "FROM master_recipes WHERE user_id = 0 AND master_kind = 'video' "
        "AND (data #> '{_master,video,score}' IS NULL "
        "     OR (data #>> '{_master,video,score,method}' = %s AND data #> '{_master,video,score,short}' IS NULL) "
        "     OR (data #>> '{_master,video,score,short}' = 'true' AND data #> '{_master,video,score,value}' = 'null'::jsonb)) "
        "ORDER BY id"), (SCORE_METHOD,)).fetchall()
    out = {"rows": len(rows), "scored": 0, "unscored": 0, "channels": 0, "unreadable": 0}
    typ = channel_typicals(lambda: _nullctx(conn), [r[1] for r in rows])
    out["channels"] = len(typ)
    out["unreadable"] = sum(1 for t in typ.values() if t is None)
    for rid, ch, vpd, length_s in rows:
        ch = (ch or "").strip()
        s = score(vpd, typ.get(ch) if ch else None, int(length_s) if (length_s or "").isdigit() else None)
        # blank, written before Shorts were known (no `short` key), or a Short
        # left unscored under the 2026-12-17 rule (lifted 2026-12-22)
        conn.execute(_db.sql("SELECT 1 WHERE 0",
            "UPDATE master_recipes SET data = jsonb_set(data, '{_master,video,score}', %s::jsonb) "
            "WHERE id = %s AND (data #> '{_master,video,score}' IS NULL "
            "OR data #> '{_master,video,score,short}' IS NULL "
            "OR (data #>> '{_master,video,score,short}' = 'true' "
            "    AND data #> '{_master,video,score,value}' = 'null'::jsonb))"), (json.dumps(s), rid))
        out["scored" if s["value"] is not None else "unscored"] += 1
        if (out["scored"] + out["unscored"]) % 50 == 0:
            conn.commit()
            log(f"[VIDEO-SCORE] {out['scored'] + out['unscored']} of {len(rows)} rows done")
    conn.commit()
    return out


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] != ["backfill"]:
        print("usage: python -m input.pipeline.video_score backfill")
        raise SystemExit(2)
    with _db.connect() as _c:
        print(backfill(_c))
