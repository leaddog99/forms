"""Video PA / DA / OU (curator 2026-12-21; design in docs/universal-score.md).

The text lane judges a page by how far its page authority (PA) lands above or
below what its site's domain authority (DA) predicts: that gap is OU. This is
the same measure for a video.

  DA   video_da_v1   its channel's typical views a day (video_score's
                     channel_typical_v1), on a 0-100 log scale
  PA   video_pa_v1   the video's own views a day, on the same scale
                     (views only for now; likes and comments per view are
                     recorded from 2026-12-21 and get folded in once a fit
                     shows what they add)
  OU   video_ou_v1   PA minus the PA a channel of that DA is expected to get,
                     from a straight-line fit PER CHAPTER (the dish's chapter)

The scale: 20 points per tenfold, 0 at 1 view a day, capped 0-100
(10 a day = 20, 1,000 = 60, 100,000 = 100). So OU +20 means the video got ten
times what its channel's size predicts in that chapter.

THE FIT. Every video a dish refresh has read (the acquisition ledger, gate
'video:*'), not just the winners: the winners all cleared the views floor,
which flattens the line. One point per video (its latest read), where both its
views a day and its channel's typical are known. A small chapter leans on the
line fitted over all chapters: its slope, intercept and spread are blended
with the pooled ones, weight n / (n + SHRINK_N). Fits are stored in
`ou_fits` under lane 'video' (chapter '' = all chapters) with their sizes; each saved video
row keeps its OU with the inputs and the fit it used, so it can be checked and
recomputed.
"""
from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timezone
from typing import Optional


PA_METHOD = "video_pa_v1"
DA_METHOD = "video_da_v1"
OU_METHOD = "video_ou_v1"
LANE = "video"
POINTS_PER_TENFOLD = 20.0
SHRINK_N = 25          # default of the System setting video_ou_shrink_n
MIN_POINTS = 3         # below this a chapter has no line of its own


def _shrink_n() -> float:
    """How many videos a chapter needs to count half against the pooled line
    (System setting `video_ou_shrink_n`)."""
    try:
        from input.pipeline.system_config import get_setting
        return max(1.0, float(get_setting("video_ou_shrink_n", SHRINK_N)))
    except Exception:
        return float(SHRINK_N)


def min_da() -> float:
    """The smallest channel judged: DA of the views floor (System setting
    `video_min_views_per_day`, 10 = DA 20). A channel whose typical video would
    not clear our own floor is not a fair line to beat. Chosen 2026-12-21 from
    six fits (none, 5, 10, 15, 20, 25): the line hardly moved (slope 0.51-0.55,
    spread 14.6-14.8), so the floor only decides which videos are judged."""
    try:
        from input.pipeline.system_config import get_setting
        return scale(float(get_setting("video_min_views_per_day", 10) or 0)) or 0.0
    except Exception:
        return scale(10)


def scale(views_per_day) -> Optional[float]:
    """Views a day -> 0-100 (20 points per tenfold). None when not stated."""
    if views_per_day is None:
        return None
    v = float(views_per_day)
    if v <= 0:
        return 0.0
    return round(max(0.0, min(100.0, POINTS_PER_TENFOLD * math.log10(v))), 1)


def too_new(published: str, read_at: str) -> bool:
    """Read under video_min_age_days after upload: a new video's first days inflate
    its views a day (the Ham video, 2026-12-21: 35,182 views at 2 days read as
    17,591 a day, about 1,200 at a month). The channel figure already leaves
    such uploads out; so does this. Unknown dates are not 'too new'."""
    from intake.youtube_source import age_days
    try:
        at = datetime.fromisoformat(str(read_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    age = age_days(published or "", at)
    from input.pipeline.video_score import min_age_days
    return age is not None and age < min_age_days()


def _line(points: list[tuple[float, float]]) -> Optional[dict]:
    if len(points) < MIN_POINTS:
        return None
    xs, ys = zip(*points)
    if len(set(xs)) < 2:
        return None
    slope, intercept = statistics.linear_regression(xs, ys)
    res = [y - (intercept + slope * x) for x, y in points]
    return {"slope": slope, "intercept": intercept, "sigma": statistics.pstdev(res), "n": len(points)}


def fit(points_by_chapter: dict[str, list[tuple[float, float]]]) -> dict[str, dict]:
    """{chapter: [(da, pa), ...]} -> {chapter: line}; '' is the pooled line.
    Pure: the database half is `refit`."""
    pooled = _line([p for pts in points_by_chapter.values() for p in pts])
    k = _shrink_n()
    if not pooled:
        return {}
    out = {"": dict(pooled, weight=1.0)}
    for ch, pts in points_by_chapter.items():
        if not ch:
            continue
        own = _line(pts)
        w = len(pts) / (len(pts) + k) if own else 0.0
        mix = (lambda k: w * own[k] + (1 - w) * pooled[k]) if own else (lambda k: pooled[k])
        out[ch] = {"slope": mix("slope"), "intercept": mix("intercept"), "sigma": mix("sigma"),
                   "n": len(pts), "weight": round(w, 3)}
    return out


def compute(views_per_day, channel_typical, chapter: str, fits: dict[str, dict], *,
            young=False) -> dict:
    """The video's PA, DA and OU: value + methods + inputs + the fit used.
    `ou` is None (absent), with `why`, when the video was read under
    video_min_age_days old (`young`), an input is missing, its channel is under
    min_da(), or there is no fit yet. A Short is judged like any video
    (2026-12-22, video_score's SHORTS note)."""
    pa, da = scale(views_per_day), scale(channel_typical)
    line = fits.get(chapter or "") or fits.get("")
    ou = expected = None
    from input.pipeline.video_score import min_age_days
    why = (f"read under {min_age_days()} days after upload" if young
           else "views or channel not measured" if pa is None or da is None
           else f"channel too small to judge (DA under {min_da():g})" if da < min_da()
           else "no fit yet" if not line else None)
    if why is None:
        expected = line["intercept"] + line["slope"] * da
        ou = round(pa - expected, 1)
    return {"pa": None if young else pa, "da": da, "ou": ou, "why": why,
            "expected_pa": None if expected is None else round(expected, 1),
            "ou_sigmas": None if ou is None or not line["sigma"] else round(ou / line["sigma"], 2),
            "method": OU_METHOD, "pa_method": PA_METHOD, "da_method": DA_METHOD,
            "chapter": chapter or "", "views_per_day": views_per_day, "channel_typical": channel_typical,
            "fit": None if not line else {"chapter": chapter if fits.get(chapter or "") else "",
                                          **{k: round(line[k], 4) for k in ("slope", "intercept", "sigma")},
                                          "n": line["n"], "weight": line.get("weight")}}


def rate(figures: dict, typical: Optional[dict], chapter: str, fits: dict[str, dict], *,
         read_at: str) -> dict:
    """`figures` (LadderResult.figures) plus the video's score against its own
    channel (video_score.score) and its PA / DA / OU against the chapter's line
    (compute). The one step a dish refresh and an imported video both take.
    `typical` is the channel's figure (video_score.channel_typicals) or None.
    `read_at` is kept with the figures: the nightly re-read (reread_young) finds
    the videos whose figures were read too new to judge by it."""
    from input.pipeline.video_score import min_age_days, score
    sc = score(figures.get("views_per_day"), typical, figures.get("length_s"))
    young = too_new(figures.get("published") or "", read_at)
    if young:
        # A new video's first days inflate (or, on day one, flatten) its views a
        # day; the channel figure leaves such uploads out, and so does this.
        sc = dict(sc, value=None, why=f"read under {min_age_days()} days after upload")
    return dict(figures, read_at=read_at, score=sc,
                ou=compute(sc["views_per_day"], sc["channel_typical"], chapter, fits, young=young))


def rate_for_dish(connect, figures: dict, dish: str, *, read_at: str) -> dict:
    """`rate` for ONE video: its channel's figure (cached 30 days, so usually no
    read) and its dish's chapter line looked up here. The import and the nightly
    re-read take this path; a dish refresh, which rates many videos of one dish
    at once, reads the channels together and calls `rate` itself."""
    from input.pipeline.video_score import channel_typicals
    ch = (figures.get("channel_id") or "").strip()
    typical = channel_typicals(connect, [ch]).get(ch) if ch else None
    with connect() as conn:
        fits = load_fits(conn)
        chapter = dish_chapter(conn, dish) if dish else ""
    return rate(figures, typical, chapter, fits, read_at=read_at)


# ------------------------------------------------------------------ database
_table_ready = False


def _ensure(conn) -> None:
    global _table_ready
    if _table_ready:
        return
    # ONE table for every lane's lines (video now; web when S is built,
    # docs/universal-score.md): derived values, replaced whole on a refit, so
    # they live here rather than on the curated chapters table.
    conn.execute("""CREATE TABLE IF NOT EXISTS ou_fits (
        lane text NOT NULL, chapter text NOT NULL, slope double precision,
        intercept double precision, sigma double precision, n integer,
        weight double precision, method text NOT NULL, fitted_at text NOT NULL,
        PRIMARY KEY (lane, chapter))""")
    conn.commit()
    _table_ready = True


def load_fits(conn) -> dict[str, dict]:
    _ensure(conn)
    return {r[0]: {"slope": r[1], "intercept": r[2], "sigma": r[3], "n": r[4], "weight": r[5]}
            for r in conn.execute("SELECT chapter, slope, intercept, sigma, n, weight FROM ou_fits "
                                  "WHERE lane = ? AND method = ?", (LANE, OU_METHOD)).fetchall()}


def dish_chapter(conn, dish_name: str) -> str:
    row = conn.execute("SELECT chapter FROM dishes WHERE name = ?", (dish_name,)).fetchone()
    return (row[0] or "") if row else ""


def _population(conn) -> dict[str, list[tuple[float, float]]]:
    """(DA, PA) per chapter: each video's latest read in the ledger whose views a
    day and channel typical are both known."""
    rows = conn.execute("""
        SELECT DISTINCT ON (a.url_normalized) d.chapter,
               (a.notes::jsonb #>> '{views_per_day}')::float, b.typical_vpd,
               (a.notes::jsonb #>> '{length_s}')::int, a.ts, a.notes::jsonb #>> '{published}',
               (a.notes::jsonb #>> '{age_days}')::float
          FROM acquisition_attempts a
          JOIN jobs j ON j.id = a.job_id AND j.entity_ref LIKE 'dish:%'
          JOIN dishes d ON d.name = substr(j.entity_ref, 6)
          JOIN channel_view_baselines b ON b.channel_id = (a.notes::jsonb #>> '{channel_id}')
         WHERE a.gate LIKE 'video:%' AND a.notes LIKE '{%'
           AND (a.notes::jsonb #>> '{views_per_day}') IS NOT NULL AND b.typical_vpd > 0
         ORDER BY a.url_normalized, a.id DESC""").fetchall()
    floor = min_da()
    out: dict[str, list] = {}
    from input.pipeline.video_score import min_age_days
    for ch, vpd, typ, length_s, read_at, published, age in rows:
        if (too_new(published, read_at) or scale(typ) < floor
                or (age is not None and age < min_age_days())):
            continue
        out.setdefault(ch or "", []).append((scale(typ), scale(vpd)))
    return out


def refit(conn, *, log=print) -> dict[str, dict]:
    """Fit the lines from the ledger and store them (replacing this method's)."""
    _ensure(conn)
    pop = _population(conn)
    fits = fit(pop)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM ou_fits WHERE lane = ?", (LANE,))
    for ch, f in fits.items():
        conn.execute("INSERT INTO ou_fits(lane, chapter, slope, intercept, sigma, n, weight, method, fitted_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (LANE, ch, f["slope"], f["intercept"], f["sigma"], f["n"], f["weight"], OU_METHOD, now))
    conn.commit()
    p = fits.get("")
    if p:
        log(f"[VIDEO-OU] fitted {sum(len(v) for v in pop.values())} videos in {len(fits) - 1} chapters; "
            f"all chapters: PA = {p['intercept']:.1f} + {p['slope']:.2f} x DA, spread {p['sigma']:.1f}")
    return fits


# (table, where the figures sit in `data`, its row filter, the row's own read
# time for figures stamped before `read_at` was kept, the dish it is rated
# against): a dish refresh's kept videos, then imported ones in both tables.
_IMPORT_DISH = ("COALESCE(m.data #>> '{_master,dish}', CASE WHEN (m.data #>> '{_match,confident}') = 'true' "
                "THEN m.data #>> '{_match,dish}' END)")
_BACKFILL_SOURCES = (
    ("master_recipes", "{_master,video}", "m.master_kind = 'video'",
     "m.data #>> '{_master,refreshed_at}'", "m.data #>> '{_master,dish}'"),
    ("master_recipes", "{_source,capture,video}",
     "m.source_class = 'video' AND m.data #> '{_source,capture,video,score}' IS NOT NULL",
     "m.created_at", _IMPORT_DISH),
    ("recipes", "{_source,capture,video}",
     "m.source_class = 'video' AND m.data #> '{_source,capture,video,score}' IS NOT NULL",
     "m.created_at", _IMPORT_DISH),
)


def backfill(conn, *, log=print) -> dict:
    """Restamp the OU of every saved video from the current fits. A row is
    written only when its OU, or the reason it has none, changed: this runs
    every night after the refit, over a library meant to grow large."""
    fits = load_fits(conn)
    rows_seen = done = changed = 0
    for table, path, where, row_read_at, dish_sql in _BACKFILL_SOURCES:
        rows = conn.execute(f"""
            SELECT m.id, COALESCE(d.chapter, ''), m.data #>> '{path}', {row_read_at}
              FROM {table} m LEFT JOIN dishes d ON d.name = ({dish_sql})
             WHERE {where}""").fetchall()
        writes = []
        for rid, ch, video, row_at in rows:
            video = json.loads(video) if video else {}
            sc, old = video.get("score") or {}, video.get("ou") or {}
            # The last read's own time: a video read again when old enough must
            # not be judged by the day it was first kept.
            o = compute(sc.get("views_per_day"), sc.get("channel_typical"), ch, fits,
                        young=read_too_new(video, str(row_at or "")))
            done += o["ou"] is not None
            if any(o.get(k) != old.get(k) for k in ("ou", "why", "pa", "da", "chapter")) or not old:
                writes.append((json.dumps(o), rid))
        if writes:
            conn.executemany(f"UPDATE {table} SET data = jsonb_set(data, '{path[:-1]},ou}}', ?::jsonb) "
                             "WHERE id = ?", writes)
        rows_seen += len(rows)
        changed += len(writes)
    conn.commit()
    log(f"[VIDEO-OU] {rows_seen} saved videos: {done} with an OU, {rows_seen - done} without "
        f"(read too new, a channel too small, or not measured); {changed} rewritten")
    return {"rows": rows_seen, "with_ou": done, "changed": changed}


def refresh_all(connect, *, log=print) -> dict:
    """Refit the lines on every video read so far, then restamp every saved
    video. The nightly chapter_rollups job runs it before the page-score cut
    points, which are taken from these OUs."""
    with connect() as conn:
        refit(conn, log=log)
        return backfill(conn, log=log)


def score_of(conn, video: dict, chapter: Optional[str]) -> dict:
    """A rated video's 0-100 OU score, power score and final score: THE score,
    against the book's videos (chapters.page_score, lane 'video'). {} when it
    has no OU."""
    from input.pipeline.chapters import page_score
    o = (video or {}).get("ou") or {}
    return page_score(conn, o.get("ou"), o.get("da"), o.get("pa"), chapter or None, lane=LANE)


def stamp_score(recipe: dict, s: dict) -> None:
    """Keep a video's scores where a web page's are kept (_scoring), so search
    and every list read one place. The nightly restamp keeps them current."""
    if s:
        sc = recipe.get("_scoring")
        recipe["_scoring"] = dict(sc if isinstance(sc, dict) else {},
                                  ouPercentile=s["ou_score"], powerPercentile=s["power_score"])


# ------------------------------------------------------------------ the re-read
# A video read in its first days (too_new) is shown without a score or OU: its
# views a day mean nothing yet. Nothing else reads it again - an import keeps the
# figures of the moment it was taken, a dish refresh keeps them until that dish's
# next refresh - so the nightly job `video_reread` re-reads every saved video
# whose LAST read was too new, until a read lands past the age and it is judged.

# (table, the figures' path in `data`, its row filter, the row's own read time
# for figures stamped before `read_at` was kept, the dish it is rated against)
_REREAD_SOURCES = (
    ("master_recipes", "{_master,video}", "master_kind = 'video'",
     "data #>> '{_master,refreshed_at}'", "data #>> '{_master,dish}'"),
    ("recipes", "{_source,capture,video}", "(data #>> '{_source,capture,kind}') = 'youtube'",
     "created_at", "CASE WHEN (data #>> '{_match,confident}') = 'true' "
                   "THEN data #>> '{_match,dish}' END"),
)


def read_too_new(video: dict, fallback_read_at: str) -> bool:
    """Were these figures read under video_min_age_days after upload? From the
    `read_at` rate stamps, else the row's own read time. Unknown dates: no."""
    if not isinstance(video, dict):
        return False
    return too_new(video.get("published") or "", video.get("read_at") or fallback_read_at or "")


def reread(old: dict, fresh: dict, *, keep=("class", "method_from", "method_check",
                                            "recipe_from", "bar")) -> dict:
    """A re-read's figures: the watch page's numbers from `fresh`
    (LadderResult.figures, read without captions), and from `old` what that read
    does not see again - how the recipe was read and checked, the bar the dish
    refresh let it in on. Score and OU are left for `rate` to redo."""
    out = {k: v for k, v in old.items() if k not in ("score", "ou", "read_at")}
    out.update({k: v for k, v in fresh.items() if k not in keep or k not in old})
    return out


def reread_young(connect, *, dry_run: bool = False, log=print, _ladder=None) -> dict:
    """Re-read every saved video whose figures were read too new, rate it again
    and save it with the time of this read. One watch-page read per video, no
    captions; a page that comes back without its view count leaves the row as
    it was, for the next night."""
    from intake import youtube_source as ys
    lad = _ladder or ys.ladder
    now = datetime.now(timezone.utc).isoformat()
    counts = {"young": 0, "reread": 0, "now_judged": 0, "unreadable": 0}
    for table, path, where, row_read_at, dish_sql in _REREAD_SOURCES:
        with connect() as conn:
            rows = conn.execute(
                f"SELECT id, data #> '{path}', data #>> '{{_source,originalUrl}}', "
                f"{row_read_at}, {dish_sql} FROM {table} "
                f"WHERE {where} AND (data #> '{path}') IS NOT NULL").fetchall()
        for rid, video, url, row_at, dish in rows:
            video = json.loads(video) if isinstance(video, str) else video
            if not read_too_new(video, row_at or ""):
                continue
            counts["young"] += 1
            if dry_run:
                log(f"[VIDEO-REREAD] would re-read {table} #{rid} {video.get('channel')!r} "
                    f"(uploaded {video.get('published')}, read {video.get('read_at') or row_at})")
                continue
            try:
                fresh = lad(url or "", want_transcript=False, log=lambda *a: None).figures()
            except Exception as e:
                fresh = {}
                log(f"[VIDEO-REREAD] {table} #{rid}: {type(e).__name__}: {e}")
            if fresh.get("views") is None:
                counts["unreadable"] += 1
                log(f"[VIDEO-REREAD] {table} #{rid} {url}: no view count on the page; tried again tomorrow")
                continue
            rated = rate_for_dish(connect, reread(video, fresh), dish or "", read_at=now)
            with connect() as conn:
                conn.execute(f"UPDATE {table} SET data = jsonb_set(data, '{path}', ?::jsonb) "
                             "WHERE id = ?", (json.dumps(rated), rid))
                conn.commit()
            counts["reread"] += 1
            counts["now_judged"] += rated["ou"]["ou"] is not None
            log(f"[VIDEO-REREAD] {table} #{rid} {rated.get('channel')!r}: "
                f"{rated.get('views_per_day')} a day at {rated.get('age_days')} days, "
                f"OU {rated['ou']['ou']}" + (f" ({rated['ou']['why']})" if rated['ou']['why'] else ""))
    log(f"[VIDEO-REREAD] {counts['young']} read too new: {counts['reread']} re-read, "
        f"{counts['now_judged']} now judged, {counts['unreadable']} unreadable"
        + (" (dry run)" if dry_run else ""))
    return counts


if __name__ == "__main__":
    import sys
    from input.pipeline.db import connect
    c = connect()
    try:
        if "fit" in sys.argv[1:] or "all" in sys.argv[1:]:
            refit(c)
        if "backfill" in sys.argv[1:] or "all" in sys.argv[1:]:
            backfill(c)
    finally:
        c.close()
    if "reread" in sys.argv[1:]:
        reread_young(connect, dry_run="--dry-run" in sys.argv[1:])
