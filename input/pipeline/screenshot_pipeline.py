"""Page screenshot capture — Playwright headless Chromium → above-fold
view → process_thumbnail → image_store.

Why this exists:

The cooped og:image (input.pipeline.image_pipeline.coopt_image) gives
us a single hero photo per recipe — clean, consistent, designed for
sharing. But it's a portrait of THE DISH, not a portrait of THE PAGE.
For demo / cookbook / "this is a real source on a real site" framing,
a literal screenshot of the source carries different signal:
masthead + headline + hero photo + first paragraph of editorial =
"yes, this came from somewhere with editorial standards."

Capture details:
  - Headless Chromium via Playwright (sandbox/playwright/ already
    installed; same engine the bookmarklet runs in client-side).
  - Viewport 750×900: a tablet-width page, which most sites lay out in
    one column, so its text is still readable in the form's ~360px tile.
  - Capture height: 800px (above-fold view, masthead through start of
    body).
  - Wait for `domcontentloaded` + a 1.5s settle for JS-rendered
    content (recipe widgets, ingredient/method blocks loading async).
  - Pillow center-crop via the same process_thumbnail pipeline used
    for cooped previews → exact 1500×1000 output. Visually
    indistinguishable from og:image thumbnails in the gallery.

Key shape:
  recipe-screens/<recipe_id>-<sha8>.jpg

The <sha8> is the first 8 chars of sha256(recipe_id + capture_ts).
Lets the same recipe be re-captured later without overwriting the
prior version. Useful for "source page changed since last capture"
forensics. The recipe_id PREFIX is what makes files traceable back
to recipes without the DB — the user's explicit ask from 2026-05-28.

Failures are silent. A failed capture leaves _source.pageScreenshot
empty; the UI just doesn't show the screenshot well for that row.
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from typing import Optional


# 750 wide (curator, 2026-12-25; was 1500): the tile is ~360px, so a 1500px
# page showed at a quarter of its size and its text was a blur whatever the
# resolution. At 750 most sites drop the sidebar and the text is twice as big.
# Height 900 gives breathing room for the page to render before we cap at 800.
VIEWPORT_W = 750
VIEWPORT_H = 900

# Capture window — top of page after settle. 800 keeps it clearly
# "above the fold" without missing the recipe title + intro on most
# sites. The tile shows the top of it; the expanded view, all of it.
CAPTURE_HEIGHT = 800

# Settle delay after domcontentloaded — gives recipe widgets time to
# render. 1.5s is a sweet spot: enough for most JS-rendered content,
# not enough to wait out a paywall modal that'd ruin the shot.
SETTLE_MS = 1500

# Hard timeout per capture so a hung page can't stall the backfill.
NAV_TIMEOUT_MS = 25_000

# Pages shot at once by a BATCH (the refresh job), all in one browser. Each page
# is mostly waiting (network, settle, late-popup wait), so 4 at once is ~4x the
# throughput for little extra CPU. The live extract path still shoots one page.
PARALLEL = 4


# The five capture knobs above are the built-in DEFAULTS; each is overridable
# per-instance via a documented system_config key (screenshot_*), so a host can
# tune timing for a slow network or a different page shape WITHOUT a code change
# (portable-package principle: config defines the instance, not the code).
def _screenshot_cfg() -> dict:
    try:
        from input.pipeline import system_config as _cfg
        g = _cfg.get_setting
        return {
            "viewport_w":     int(g("screenshot_viewport_w", VIEWPORT_W)),
            "viewport_h":     int(g("screenshot_viewport_h", VIEWPORT_H)),
            "capture_height": int(g("screenshot_capture_height", CAPTURE_HEIGHT)),
            "settle_ms":      int(g("screenshot_settle_ms", SETTLE_MS)),
            "nav_timeout_ms": int(g("screenshot_nav_timeout_ms", NAV_TIMEOUT_MS)),
            "parallel":       int(g("screenshot_parallel", PARALLEL)),
        }
    except Exception:
        return {"viewport_w": VIEWPORT_W, "viewport_h": VIEWPORT_H,
                "capture_height": CAPTURE_HEIGHT, "settle_ms": SETTLE_MS,
                "nav_timeout_ms": NAV_TIMEOUT_MS, "parallel": PARALLEL}


def _resolve_playwright_browsers_path() -> Optional[str]:
    """Where Playwright's headless-Chromium browsers live — resolved at RUNTIME so
    capture works regardless of HOW the app was launched and on ANY host, with no
    machine-specific service-env surgery (portable-package). A Windows service runs
    as LocalSystem, whose %LOCALAPPDATA% has no browsers, so we can't rely on the
    default lookup. Precedence:
      1. PLAYWRIGHT_BROWSERS_PATH already in the environment — honored as-is.
      2. system_config `playwright_browsers_path` — the documented per-instance knob.
      3. Auto-detect: scan the standard install dirs (incl. EVERY Windows user
         profile, since the service account can't see the launching user's) for a
         chromium-* build.
    Returns a dir containing chromium-* builds, or None (let Playwright default)."""
    import glob
    env = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env and os.path.isdir(env):
        return env
    try:
        from input.pipeline import system_config as _cfg
        cfgp = os.path.expanduser((_cfg.get_setting("playwright_browsers_path", "") or "").strip())
        if cfgp and os.path.isdir(cfgp):
            return cfgp
    except Exception:
        pass
    candidates = [
        os.path.expanduser(os.path.join("~", "AppData", "Local", "ms-playwright")),   # Windows (per-user)
        os.path.expanduser(os.path.join("~", ".cache", "ms-playwright")),             # Linux
        os.path.expanduser(os.path.join("~", "Library", "Caches", "ms-playwright")),  # macOS
    ]
    if os.name == "nt":
        candidates += glob.glob(r"C:\Users\*\AppData\Local\ms-playwright")
    for c in candidates:
        try:
            if c and os.path.isdir(c) and glob.glob(os.path.join(c, "chromium-*")):
                return c
        except Exception:
            continue
    return None


def _key_for(recipe_id: str) -> str:
    """recipe-screens/<recipe_id>-<sha8 of ts>.jpg

    The sha8 component is what makes re-captures non-overwriting; the
    recipe_id PREFIX is the user's explicit ask for "file → recipe"
    traceability without the DB.
    """
    ts = datetime.now(timezone.utc).isoformat()
    salt = (recipe_id or "") + "|" + ts
    sha8 = hashlib.sha256(salt.encode("utf-8")).hexdigest()[:8]
    from input.pipeline.image_pipeline import THUMB_EXT
    return f"recipe-screens/{recipe_id}-{sha8}{THUMB_EXT}"


def _unblocker_html(url: str) -> Optional[str]:
    """The page's rendered HTML through the paid unblocker, for a site that
    serves headless Chromium a block page (williams-sonoma.com, 2026-09-24:
    72 of 72 captures were "unable to display the requested page"). Reuses the
    extract path's rung as is - credits, circuit breaker - under the SAME
    per-domain rule the extract uses (`domains_lib.fetch_policy`, run
    "extract": the rule that got the 70 Williams Sonoma extracts through).
    A screenshot never spends where an extract would not."""
    try:
        from input.pipeline import domains_lib
        from to_markdown.fetch import fetch_via_unblocker, unblocker_available
        if not unblocker_available():
            return None
        db = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "recipes.db")
        if not domains_lib.fetch_policy(url, run="extract", db_path=db).unblocker:
            return None
        got = fetch_via_unblocker(url, render=True)
        if not got:
            return None
        resp, _meta = got
        return resp.text or None
    except Exception as e:
        print(f"[screenshot] unblocker html failed for {url!r}: {e}")
        return None


def _shot_settings():
    """This app's capture settings (system_config, defaults = the constants
    above) as linkkit's ShotSettings. Quality 90: the shot is
    re-encoded once more before it is stored (_to_blob_jpeg)."""
    from linkkit.screenshot import ShotSettings
    cfg = _screenshot_cfg()
    return ShotSettings(
        viewport_w=cfg["viewport_w"], viewport_h=cfg["viewport_h"],
        capture_h=cfg["capture_height"], settle_ms=cfg["settle_ms"],
        nav_timeout_ms=cfg["nav_timeout_ms"], quality=90,
        parallel=max(1, cfg.get("parallel") or PARALLEL),
        browsers_path=_resolve_playwright_browsers_path())


def _after_block_page(url: str, shot) -> Optional[bytes]:
    """A shot linkkit refused as a block page / bot check gets ONE more rung:
    the paid unblocker's rendered HTML, drawn by the same browser, for a domain
    whose policy allows it. Otherwise nothing is stored (honest and
    re-capturable) and the refresh job's failure latch paces the retries."""
    from linkkit.screenshot import shoot
    via = _unblocker_html(url)
    if via:
        print(f"[screenshot] interstitial for {url!r} ({shot.reason}) - "
              f"rendering the unblocker's copy")
        again = shoot(url, html=via, settings=_shot_settings())
        if again.ok:
            return again.picture.data
        print(f"[screenshot] unblocker copy not captured for {url!r}: {again.reason}")
        return None
    print(f"[screenshot] REFUSED an interstitial for {url!r}: {shot.reason}")
    return None


def _capture_raw_bytes(url: str, html: Optional[str] = None) -> Optional[bytes]:
    """The above-fold JPEG of `url`, or None. The browser work is linkkit's
    (linkkit.screenshot, moved there 2026-12-18 under the curator's rule that
    anything a kit covers goes through the kit): consent and popup clean-up,
    block-page refusal, the address guard, the subprocess. What stays here is
    this app's: its settings and the unblocker rung.

    `html`: render THIS document instead of navigating (the unblocker rung).
    Shared by capture_screenshot (image_store URL) and capture_and_store_blob
    (media.db BLOB)."""
    if not url or not url.strip():
        return None
    try:
        from linkkit.screenshot import shoot
        shot = shoot(url, html=html, settings=_shot_settings())
    except Exception as e:
        print(f"[screenshot] capture failed for {url!r}: {e}")
        return None
    if shot.ok:
        return shot.picture.data
    if shot.code == "interstitial" and html is None:
        return _after_block_page(url, shot)
    print(f"[screenshot] no capture for {url!r}: {shot.code} {shot.reason[:160]}")
    return None


def capture_screenshot(url: str, recipe_id: str) -> Optional[str]:
    """Capture above-fold view of a URL with headless Chromium, run
    through process_thumbnail, store via image_store, return public URL.

    Returns None on any failure (Playwright launch failure, navigation
    timeout, processing failure, store failure). Caller stamps the
    returned URL on `_source.pageScreenshot` only if non-None.

    This is a SYNCHRONOUS call — wraps Playwright's sync API. Wall
    time per capture is dominated by page-load + settle (1.5s settle
    + however long the page takes to load, typically 2-5s). At
    ~4s/page wall, a 354-row backfill takes ~25 minutes.
    """
    if not url or not url.strip():
        return None
    if not recipe_id:
        return None

    raw_bytes = _capture_raw_bytes(url)
    if not raw_bytes:
        return None

    # Normalize through the same Pillow pipeline used for cooped
    # og:image: exact 1500×1000 (landscape) or 1000×1500 (portrait) after
    # process_thumbnail's center-crop (the slight aspect difference
    # adds a thin matching padding band).
    try:
        from input.pipeline.image_pipeline import process_thumbnail, THUMB_CONTENT_TYPE
        processed = process_thumbnail(raw_bytes)
    except Exception as e:
        print(f"[screenshot] post-process failed: {e}")
        return None
    if not processed:
        return None

    # Store via the active backend. Key includes recipe_id prefix so
    # files trace back without the DB.
    try:
        from input.pipeline.image_store import get_image_store
        store = get_image_store()
        key = _key_for(recipe_id)
        return store.put(key, processed, content_type=THUMB_CONTENT_TYPE)
    except Exception as e:
        print(f"[screenshot] store put failed: {e}")
        return None


# === Durable screenshot BLOB store (media.db) ==============================
# Screenshots live in a SEPARATE git-ignored media.db (NOT recipes.db) so the
# binary never bloats the git-tracked recipe DB. Keyed by url_normalized so a
# re-extract of the same URL overwrites exactly one row (dedup). The recipe
# carries only the short /screenshot/<id> URL; the table-reading endpoint
# serves the BLOB on demand. Regenerable on re-extract, so "not in git" is
# safe — even total loss of media.db is recovered by the next extraction.

def screenshot_id_for(url_normalized: str) -> str:
    """Deterministic 16-char id from the normalized URL — both the public
    /screenshot/<id> path component and the BLOB table primary key. Stable
    across re-extracts so the same URL overwrites one row."""
    return hashlib.sha256((url_normalized or "").encode("utf-8")).hexdigest()[:16]


def ensure_page_screenshots_table(conn) -> None:
    if getattr(conn, "is_postgres", False):
        return                       # Postgres (db.PG_FILES): pgmigrate's schema
    conn.execute(
        """CREATE TABLE IF NOT EXISTS page_screenshots (
               screenshot_id  TEXT PRIMARY KEY,
               url_normalized TEXT NOT NULL,
               jpeg           BLOB NOT NULL,
               created_at     TEXT NOT NULL
           )"""
    )
    conn.commit()


def crop_above_fold(raw_bytes: bytes) -> Optional[bytes]:
    """Crop a full-length capture down to the same above-the-fold window a
    headless capture produces.

    A browser-rendered capture (html2canvas, from the user's own signed-in page)
    is the WHOLE recipe element and can be several thousand pixels tall, where a
    server capture is one viewport. Both end up in the same tile, so they have to
    be framed the same way — otherwise a paywalled site's screenshot is a long
    ribbon next to everyone else's clip.

    The window is taken from VIEWPORT_W/CAPTURE_HEIGHT rather than a literal, so
    this stays tied to the server geometry: change the viewport and both paths
    move together. Shorter-than-the-window images are returned untouched — we
    crop, never pad or upscale.
    """
    try:
        # Through imagekit (curator: anything a kit covers goes through the kit).
        # max_bytes: a full-length element capture is ours and can be large.
        from imagekit import Crop, derive, validate
        probe = validate(raw_bytes, max_bytes=max(len(raw_bytes) + 1, 25 * 1024 * 1024))
        want_h = max(1, round(probe.width * (CAPTURE_HEIGHT / float(VIEWPORT_W))))
        if probe.height <= want_h:
            return raw_bytes
        return derive(raw_bytes, width=probe.width, fmt="PNG", keep_alpha=False,
                      crop=Crop(0, 0, probe.width, want_h)).data
    except Exception as e:
        print(f"[screenshot] above-fold crop failed ({e}); keeping the full capture")
        return raw_bytes


# Below this width a "screenshot" is not one. This pipeline only ever crops and
# downscales — never pads, never upscales — so a small capture stays small all
# the way into media.db, where it reads as a corrupt tile rather than an obvious
# failure. Four phone captures were stored at 65x35 through 138x74 on 2026-08-13
# before anyone noticed, because nothing between the browser and the blob had an
# opinion about what "too small to be a page" means.
MIN_USABLE_W = 320

# A capture can be the right SIZE and still contain nothing. html2canvas returns a
# correctly-shaped blank when it cannot rasterize a page, and the headless path
# produces one for a cookie wall or a loading skeleton — both look like successes
# to every check we had.
#
# Threshold measured over all 6,619 stored screenshots on 2026-08-14, using the
# standard deviation of luminance:
#
#     21 rows sit at EXACTLY 0.000   (pure single-colour; xiachufang, southernliving,
#                                     timoleondiamantis, cbsnews, archive.org, ...)
#     1st percentile of the rest     = 10.06
#
# So real page views and blanks are separated by an enormous gap. REFUSE below 2.0
# (the entire frame is one tone — unambiguous), and merely WARN up to 8.0, where a
# near-blank cluster lives that is probably junk but that we will not destroy on a
# guess: e.g. 11 timoleondiamantis captures at 3.38 and 3 marthastewart at 1.21,
# each group byte-identical to its siblings — the signature of one shared template,
# not of eleven different recipes.
MIN_USABLE_STDDEV = 2.0
SUSPECT_STDDEV = 8.0


# The stored copy: the capture's own width, so the page's text stays sharp in the
# viewer. The cap is for a capture sent from a person's own browser, which is as
# wide as their window; a headless one is VIEWPORT_W. Was 800px at quality 65 until 2026-12-25, when
# the curator found the screenshots hazy (~30 KB a page then, ~105 KB now).
BLOB_MAX_W = 1500
BLOB_QUALITY = 80


def _to_blob_jpeg(raw_bytes: bytes, *, max_w: int = BLOB_MAX_W,
                  quality: int = BLOB_QUALITY) -> Optional[bytes]:
    """Re-encode the raw capture as the JPEG we store: BLOB_MAX_W wide at
    BLOB_QUALITY (~105KB for a typical page). Wider captures are shrunk to it.

    REFUSES an implausibly small capture. Returning None means the recipe has no
    screenshot, which is honest and re-capturable; storing a 65px smudge is a
    permanent wrong answer that looks like a rendering bug on every surface."""
    try:
        # Measured and encoded through imagekit (curator: anything a kit
        # covers goes through the kit); the thresholds stay here, they are ours.
        from imagekit import derive, tone_spread, validate
        im = validate(raw_bytes, max_bytes=max(len(raw_bytes) + 1, 25 * 1024 * 1024))
        if im.width < MIN_USABLE_W:
            print(f"[screenshot] REFUSED a {im.width}x{im.height} capture — under "
                  f"{MIN_USABLE_W}px wide it is not a page view. Nothing stored; the "
                  f"recipe keeps no screenshot rather than a smudge. (A tall mobile "
                  f"capture scaled by its long edge is the usual cause.)")
            return None
        # Right size, no content. Same principle as the width guard: no screenshot is
        # honest and re-capturable, a blank one is a permanent wrong answer that reads
        # as a rendering bug on every surface that shows it.
        _sd = tone_spread(raw_bytes)
        if _sd < MIN_USABLE_STDDEV:
            print(f"[screenshot] REFUSED a {im.width}x{im.height} capture — it is BLANK "
                  f"(luminance stddev {_sd:.2f} < {MIN_USABLE_STDDEV}; a real page view "
                  f"measures 10+). Nothing stored. Usual causes: html2canvas could not "
                  f"rasterize the page, or the headless capture photographed a cookie "
                  f"wall / loading skeleton.")
            return None
        if _sd < SUSPECT_STDDEV:
            print(f"[screenshot] WARNING: {im.width}x{im.height} capture is nearly blank "
                  f"(luminance stddev {_sd:.2f}). Stored anyway — below "
                  f"{MIN_USABLE_STDDEV} it would be refused. Worth an eyeball.")
        # `contain` never upscales, so a capture narrower than max_w keeps its size.
        return derive(raw_bytes, width=max_w, fmt="JPEG", quality=quality,
                      keep_alpha=False).data
    except Exception as e:
        print(f"[screenshot] blob encode failed: {e}")
        return None


def store_screenshot_blob(db_path: str, url_normalized: str, jpeg_bytes: bytes) -> Optional[str]:
    """Upsert the JPEG BLOB for this URL into media.db. Returns the public
    /screenshot/<id> path, or None on failure / empty input."""
    if not url_normalized or not jpeg_bytes:
        return None
    sid = screenshot_id_for(url_normalized)
    try:
        from input.pipeline import db as db_lib
        from input.pipeline.db import connect as db_connect
        with db_connect(db_path, timeout=30) as conn:
            ensure_page_screenshots_table(conn)
            conn.execute(db_lib.sql(
                """INSERT INTO page_screenshots
                       (screenshot_id, url_normalized, jpeg, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(screenshot_id) DO UPDATE SET
                       jpeg       = excluded.jpeg,
                       created_at = excluded.created_at""",
                """INSERT INTO page_screenshots
                       (screenshot_id, url_normalized, jpeg, created_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (screenshot_id) DO UPDATE SET
                       jpeg = excluded.jpeg, created_at = excluded.created_at"""),
                (sid, url_normalized, jpeg_bytes,
                 datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        return f"/screenshot/{sid}"
    except Exception as e:
        print(f"[screenshot] blob store failed: {e}")
        return None


def read_screenshot_blob(db_path: str, screenshot_id: str) -> Optional[bytes]:
    """Fetch a stored JPEG BLOB by id. None on miss / error."""
    if not screenshot_id:
        return None
    try:
        from input.pipeline import db as db_lib
        from input.pipeline.db import connect as db_connect
        with db_connect(db_path, timeout=30) as conn:
            ensure_page_screenshots_table(conn)
            row = conn.execute(db_lib.sql(
                "SELECT jpeg FROM page_screenshots WHERE screenshot_id = ?",
                "SELECT jpeg FROM page_screenshots WHERE screenshot_id = %s"),
                (screenshot_id,),
            ).fetchone()
            return row[0] if row else None
    except Exception as e:
        print(f"[screenshot] blob read failed: {e}")
        return None


def capture_and_store_blob(url: str, url_normalized: str, db_path: str) -> Optional[str]:
    """Capture the source page, shrink to a compact JPEG, store the BLOB in
    media.db keyed by url_normalized, and return the public /screenshot/<id>
    URL. None on any failure (caller leaves pageScreenshot unset)."""
    if not url or not url_normalized:
        return None
    raw = _capture_raw_bytes(url)
    if not raw:
        return None
    blob = _to_blob_jpeg(raw)
    if not blob:
        return None
    return store_screenshot_blob(db_path, url_normalized, blob)


# === Batch capture (2026-12-18) =============================================
# One browser for the whole list, `screenshot_parallel` pages at a time, through
# linkkit.screenshot.shoot_many. Was one Python + one Chromium per page, ~16 s.

def capture_many(urls, *, parallel: Optional[int] = None):
    """Yield (index, raw_jpeg_bytes | None) for each url, in the order they
    FINISH, with the unblocker rung for block pages. Closing the generator (a
    cancelled job) stops the browser."""
    from dataclasses import replace as _replace
    from linkkit.screenshot import shoot_many
    urls = list(urls)
    if not urls:
        return
    settings = _shot_settings()
    if parallel:
        settings = _replace(settings, parallel=max(1, int(parallel)))
    shots = shoot_many(urls, settings=settings)
    try:
        for i, shot in shots:
            if shot.ok:
                yield i, shot.picture.data
            elif shot.code == "interstitial":
                yield i, _after_block_page(urls[i], shot)
            else:
                print(f"[screenshot] no capture for {urls[i]!r}: {shot.code} {shot.reason[:160]}")
                yield i, None
    finally:
        shots.close()


def capture_and_store_many(items, db_path: str, *, parallel: Optional[int] = None):
    """items = [(url, url_normalized), ...]. Yield (index, "/screenshot/<id>" |
    None) as each page finishes: shot, shrunk and stored exactly as
    capture_and_store_blob does one."""
    items = list(items)
    for i, raw in capture_many([u for u, _ in items], parallel=parallel):
        blob = _to_blob_jpeg(raw) if raw else None
        yield i, (store_screenshot_blob(db_path, items[i][1], blob) if blob else None)
