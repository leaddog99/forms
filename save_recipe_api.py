# TODO (revisit): persist the original source image used during AI extraction.
# Today /extract reads the upload and discards it. Consider saving it to a stable
# location (e.g. input/ or object storage) and returning its URL so it can be
# stored on the recipe and shown in the edit view. See matching TODOs in
# recipe_model.py (sourceImage field) and recipe_form_styled.html (UI).
# Decide: storage location, retention, multi-image (re-extractions), privacy.

import sys

# Windows console defaults to cp1252 ("charmap") which can't encode common
# recipe characters like ℉ (℉), curly quotes, em-dashes, etc. Without
# this, the first `print(payload)` that hits one of those throws
# UnicodeEncodeError before save_recipe can even validate input. `replace`
# falls back to "?" rather than crashing if a stranger character appears.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# Load .env BEFORE the app's modules are imported below: settings and API
# keys are read from the environment (the model gateway's clients take their
# keys from it when first built).
from dotenv import load_dotenv  # noqa: E402
load_dotenv()

from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, Response, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from typing import Optional
from pydantic import ValidationError
import hashlib
import sqlite3
from input.pipeline.db import connect as db_connect
from input.pipeline import db as db_lib
import unicodedata
import uuid
import asyncio
import json
import re
import time
from datetime import datetime, timezone, timedelta
import os
import traceback
import threading   # deferred page-screenshot capture (see _attach_page_screenshot)
from pathlib import Path

# Shadow the builtin print so every existing `print(...)` call in this
# module emits a leading timestamp. Cheaper than converting 100+ call
# sites to the logging module; uvicorn's own INFO/access lines are
# timestamped separately via log_config.json.
import builtins as _builtins
_real_print = _builtins.print
def print(*args, **kwargs):  # noqa: A001 — intentional shadow
    # Local wall clock WITH the offset (…13:18:40-0400). Stored timestamps are
    # UTC, so a bare local log line means doing timezone arithmetic in your head
    # to line a log entry up against the row it wrote. astimezone() is what makes
    # %z produce anything — datetime.now() alone is naive and %z renders empty.
    _real_print(f"[{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S%z')}]", *args, **kwargs)

# In-memory staging for bookmarklet → form handoff. One-time read, TTL pruned.
_STAGE_TTL_SECONDS = 600
_staged_markdown: dict[str, dict] = {}

# IMPORTANT: Keep the imports for the critical business logic files
try:
    from recipe_model import RecipeModel, static_subset

    print("[OK] RecipeModel imported successfully")
except Exception as e:
    print(f"[ERROR] Failed to import RecipeModel: {e}")
    raise

try:
    from sanitize_recipe_data import sanitize_recipe_data

    print("[OK] sanitize_recipe_data imported successfully")
except Exception as e:
    print(f"[ERROR] Failed to import sanitize_recipe_data: {e}")
    raise

try:
    from to_markdown.html_to_markdown import html_to_markdown
    from to_markdown.image_to_markdown import (image_to_markdown, images_to_markdown,  # noqa: F401
                                               IMAGE_TO_MARKDOWN_PROMPT, PAGES_TO_MARKDOWN_PROMPT,
                                               MAX_PAGES as _PHOTO_MAX_PAGES)
    from to_markdown.markdown_passthrough import markdown_passthrough
    from to_markdown.pdf_to_markdown import pdf_url_to_markdown, PDF_TO_MARKDOWN_PROMPT
    from extract.markdown_to_recipe import markdown_to_recipe, SYSTEM_PROMPT as _MD_PROMPT
    from extract.jsonld_to_recipe import jsonld_to_recipe, best_recipe_jsonld
    from extract.enrich_recipe import enrich_recipe, SYSTEM_PROMPT as _ENRICH_PROMPT
    from extract.chapter_classifier import classify_chapter, CHAPTERS

    print("[OK] new to_markdown/extract layer imported successfully")
except Exception as e:
    print(f"[ERROR] Failed to import new to_markdown/extract layer: {e}")
    raise

try:
    from input.pipeline.url_utils import normalize_url, unwrap_wayback, is_wayback
    from input.pipeline import (
        ensure_metabase_url_table,
        get_or_create_url_metadata,
        get_metabase_url,
    )
    from input.pipeline.url_scoring import (
        MOZ_UNCRAWLED_RETRY_DAYS, MOZ_SCORING_FIELDS, scoring_url,
        apply_moz_scores, clear_moz_scores,
    )
    from input.pipeline.token_journal import (
        ensure_bcc_token_journal_table,
        write_usage_entries,
    )
    from input.pipeline.extract_cache import (
        ensure_llm_extract_cache_table,
        get_cached_extract,
        set_cached_extract,
        backfill_source_fingerprint,
        compute_recipe_fingerprint,
        prompt_version_for,
    )
    from input.pipeline import dishes as dishes_lib
    from input.pipeline import jobs as jobs_lib
    from input.pipeline.grading import compute_exceptionalism
    from input.pipeline.embeddings import find_best_dish_match
    from extract.dish_signal import generate_dish_signal_for_recipe
    from extract.identity_card import generate_identity_card_for_recipe

    print("[OK] url_utils / url_scoring imported successfully")
except Exception as e:
    print(f"[ERROR] Failed to import url_utils / url_scoring: {e}")
    raise

print("[START] Starting API setup...")

DB_PATH = "recipes.db"

# The FTS5 index columns, in bm25 weight order (see _materialise_text_match and
# the index build in setup). Changing this list rebuilds the index at startup.
FTS_COLUMNS = ("name", "dish", "ingredients", "cuisine", "author", "domain")
# Where a typed word may be aimed: `author:kenji`, `site:nytimes`. Several names
# per column because people say chef, publisher and site for the same thing.
FTS_FIELD_ALIASES = {
    "name": "name", "title": "name",
    "dish": "dish",
    "ingredient": "ingredients", "ingredients": "ingredients", "ing": "ingredients",
    "cuisine": "cuisine",
    "author": "author", "chef": "author", "by": "author",
    "domain": "domain", "site": "domain", "publisher": "domain", "host": "domain",
}
# The columns a hit must land in to count as ABOUT the query (tier 1): who and
# what the recipe is, not what it contains.
FTS_ABOUT_COLUMNS = ("name", "dish", "author", "domain")

# SOURCE CLASS (docs/video-recipes-lane.md §3, 2026-10-17): web | video | social,
# a generated column on both recipe tables, faceted like cuisine. The capture
# kind stamped by the staged-markdown doors decides; rows saved before the stamp
# existed fall back to the source URL's host, so the two YouTube recipes in the
# master table from before the ladder are video too. scripts/add_source_class_column.py
# applies it to a live database (ALTER TABLE needs sqlite-vec loaded); the
# startup loop below only reaches a table without vec triggers (a fresh install).
# The recipe's resolved ethnicity, behind the `ethnicity` facet column (see FACET
# COLUMNS in the schema setup; scripts/redefine_ethnicity_column.py).
ETHNICITY_FACET_PATH = "$.provenance.ethnicity"
_SRC_URL = "json_extract(data,'$._source.originalUrl')"
SOURCE_CLASS_SQL = (
    "CASE json_extract(data,'$._source.capture.kind') "
    "WHEN 'youtube' THEN 'video' "
    "WHEN 'facebook' THEN 'social' WHEN 'instagram' THEN 'social' WHEN 'tiktok' THEN 'social' "
    "ELSE CASE "
    f"WHEN {_SRC_URL} LIKE '%youtube.com/%' OR {_SRC_URL} LIKE '%youtu.be/%' THEN 'video' "
    f"WHEN {_SRC_URL} LIKE '%facebook.com/%' OR {_SRC_URL} LIKE '%fb.watch/%' "
    f"OR {_SRC_URL} LIKE '%instagram.com/%' OR {_SRC_URL} LIKE '%tiktok.com/%' THEN 'social' "
    "ELSE 'web' END END"
)
SOURCE_CLASSES = ("web", "video", "social")


# Typographic characters that appear in recipe titles and would otherwise sort
# above every letter. Mapped to the ASCII the same title uses elsewhere in the
# corpus — this is a normalisation, not a preference.
_TYPOGRAPHIC = {
    "‘": "'", "’": "'",          # curly single quotes
    "“": '"', "”": '"',          # curly double quotes
    "–": "-", "—": "-",          # en / em dash
    "−": "-",                          # minus sign
    " ": " ",                          # non-breaking space
}


def _sort_key_fold(s):
    """Sort key for TEXT columns, matching what the browser was doing.

    The recipe sidebar sorted names client-side with

        localeCompare(other, undefined, { sensitivity: 'base' })

    which ignores BOTH case and accents. Moving that sort into SQL naively —
    `COLLATE NOCASE` — folds case but not accents, and that is not a rounding
    error: over the 5,435 master names it reorders 1,083 positions, the first at
    index 395, where "Basic Béchamel Sauce" jumps from before "Basic bread
    recipe" to long after it. A-Z that puts the accented titles in a different
    place is a visible regression, not an implementation detail.

    NFKD splits an accented letter into base + combining mark; dropping the
    combining marks leaves the base letter, and casefold() handles case. Applied
    as an ORDER BY expression it is evaluated once per row into the sorter
    record, not once per comparison — measured at 475ms over master against
    496ms for plain NOCASE, i.e. free, because the cost of that query is reading
    the JSON rather than ordering it. (Registering it as a COLLATION instead
    costs 842ms, since that form really does call back per comparison.)

    Typographic characters are folded to their ASCII equivalents for a reason
    the verification found rather than predicted: the corpus contains BOTH
    "Chef John's Spaghetti al Tonno" and "Chef John’s Buttermilk Biscuits",
    and U+2019 sorts far above any letter by code point, so the two Chef John
    recipes landed in different parts of the alphabet. Same for "BA’s Best
    Hash Browns" vs "Bavarian ... Strudel", and en/em dashes in
    "Bougatsa – Greek-Style Custard Pastry".

    Four foldings were measured against the browser comparator over all 5,435
    master names, counting inversions (pairs the server orders one way and the
    browser the other):

        accent-fold only ............ 45
        + typographic to ASCII ...... 26   <- this one
        + also drop apostrophes ..... 42
        + drop ALL punctuation ...... 114

    Dropping all punctuation is the intuitive move and it is the WORST of the
    four — ICU weights punctuation low but not to zero, so removing it entirely
    overshoots as badly as ignoring it undershoots. Spaces are kept for the same
    reason; ICU weights them, and dropping them would re-order "Char Siu"
    against "CharSiu".

    The residual 26 of 5,435 (0.5%) are genuine ICU collation subtleties that
    cannot be reproduced without PyICU (not installed, and not worth a native
    dependency for this). They are all adjacent-name orderings inside the same
    letter. NOT byte-identical to ICU, deliberately, and measured rather than
    assumed — if that 0.5% ever matters, the fix is PyICU, not more folding.
    """
    if s is None:
        return None
    return "".join(
        _TYPOGRAPHIC.get(ch, ch)
        for ch in unicodedata.normalize("NFKD", str(s))
        if not unicodedata.combining(ch)
    ).casefold()


def _db() -> sqlite3.Connection:
    """The ONE connection factory for the server (was 120+ sites each carrying
    their own timeout=). 30s busy_timeout so concurrent writers — the out-of-process
    harvest/cook jobs and the server — WAIT for the WAL lock instead of failing with
    'database is locked'. Mirrors input/pipeline/db.connect for the library side."""
    conn = db_connect(DB_PATH)   # shared factory: 30s busy_timeout lives there
    # Registered HERE so every query in the app can order text the same way;
    # a per-endpoint registration is how two call sites end up sorting
    # differently. deterministic=True lets SQLite use it in an index later.
    conn.create_function("bcc_sortkey", 1, _sort_key_fold, deterministic=True)
    return conn


def _detached_flags() -> int:
    """creationflags for a spawned job: CREATE_NO_WINDOW = a HIDDEN console, inherited
    by any console child the job spawns (so nothing pops a window).

    We deliberately do NOT use DETACHED_PROCESS: it gives the job NO console, so the
    first console CHILD it spawns (an extract/render helper, git, etc.) makes Windows
    allocate a fresh VISIBLE console — an empty DOS window. Restart-survival does NOT
    come from the spawn flags regardless (the child's PARENT pid still points at the
    server); it comes from bcc_restart.bat SKIPPING 'python -m jobs' processes when it
    kills the listener's child tree. That's the half that actually keeps jobs alive."""
    import subprocess
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


# Binary media (page screenshots) live in a SEPARATE, git-ignored DB so the
# 29MB+ git-tracked recipes.db never accumulates BLOBs. Regenerable on
# re-extract; backed up to ADAM/S3, not git. See screenshot_pipeline.py.
MEDIA_DB_PATH = "media.db"

# Strangler flag (DL-6, docs/split-decisions-log.md): route the EXTRACT step
# through the Recipe Enrichment API (enrich.enrich) instead of the
# inline extract calls. OFF by default — with it off, the extract path is
# byte-for-byte the current inline code and the API path is dead. Set
# BCC_ENRICHMENT_API=1 to exercise the seam; unset to revert instantly.
_USE_ENRICHMENT_API = os.getenv("BCC_ENRICHMENT_API", "0").strip() == "1"
print(f"[SPLIT] Enrichment API extract path: {'ON' if _USE_ENRICHMENT_API else 'off'}")

# Instance default canonical language (portable-package: a Greek deployment runs
# BCC_TARGET_LANGUAGE=el). The enrichment API translates IFF source != target, so
# the default "en" preserves today's behavior exactly. A per-user preference,
# once wired, takes precedence over this instance default.
INSTANCE_TARGET_LANGUAGE = (os.getenv("BCC_TARGET_LANGUAGE", "en").strip().lower()[:2] or "en")
print(f"[SPLIT] Instance target language: {INSTANCE_TARGET_LANGUAGE}")

# Placeholder user id until the user-identity field is wired into the form
# (will eventually come from Ghost). Recipes and token-journal rows both use it.
PLACEHOLDER_USER_ID = 1

# Cross-cutting tunables loaded from bcc_config.json (with built-in
# defaults in input/pipeline/config.py). Re-imported here so the live
# form's save gate, self-URL minting, and self-URL recognition all
# track the same single source of truth.
from input.pipeline.config import (  # noqa: E402
    BCC_PUBLIC_DOMAIN,
    BCC_LINK_DOMAIN,
    SAVE_GATE_MIN_INGREDIENTS,
    SAVE_GATE_MIN_INSTRUCTIONS,
)
from input.pipeline.site_names import friendly_site_name  # noqa: E402


def _bcc_permalink(recipe_id: str) -> str:
    """Canonical BCC URL for any saved recipe — what gets displayed in
    the form's Permalink field and copied to the clipboard for sharing."""
    return f"https://{BCC_PUBLIC_DOMAIN}/r/{recipe_id}"


def _bcc_link_permalink(recipe_id: str) -> str:
    """User-facing "Open in BCC" link for the dishes page. Uses
    BCC_LINK_DOMAIN, which normally equals BCC_PUBLIC_DOMAIN but can be
    pointed at the Cloudflare tunnel host (recipes.tbotb.com) via
    bcc_config.json while the bcc domain transfer is in flight. See the
    BCC_LINK_DOMAIN note in input/pipeline/config.py."""
    return f"https://{BCC_LINK_DOMAIN}/r/{recipe_id}"


def _enable_vec_for_delete(conn) -> None:
    """Load sqlite-vec on `conn` so the vec-cleanup AFTER DELETE triggers
    (trg_master_vec_cleanup / trg_dish_vec_cleanup, created in
    vector_store.ensure_vec_triggers) can run. Required on any path that
    may DELETE from master_recipes or dishes — the triggers delete from
    vec0 tables, so the module must be loaded or the DELETE fails. This
    is the single place app delete paths funnel through for that
    prerequisite; the trigger itself is the one canonical cleanup.
    Best-effort: if sqlite-vec is genuinely absent there's no index to
    keep in sync."""
    try:
        from input.pipeline import vector_store
        vector_store.enable_vec(conn)
    except Exception as e:
        print(f"[VEC] enable_vec for delete skipped: {e}")


# Hosts that point at our own /r/<id> redirect. New self-URLs mint under
# BCC_PUBLIC_DOMAIN; recipes.tbotb.com is the legacy host the 16
# pre-2026-05-22 self-URLs use. Either resolves to the same form via
# the /r/<id> route. www. prefix is folded in `_is_bcc_self_url`.
_BCC_SELF_HOSTS = frozenset({
    BCC_PUBLIC_DOMAIN,
    "recipes.tbotb.com",
})


def _is_bcc_self_url(url: str) -> bool:
    """True when the URL is one of our own self-minted permalinks.

    Self-URLs point at OUR database via the /r/<id> redirect to the
    form. Fetching one server-side returns form HTML, not recipe
    content — so feeding a self-URL into html_to_markdown / Moz /
    llm_extract_cache produces garbage. Three guards use this to
    short-circuit:
      - `_extract_cache_lookup` / `_extract_cache_write` keep the
        cache table free of self-URL rows (so the nightly refresh
        script never tries to re-extract one).
      - `/extract-from-url` rejects self-URL extract attempts and
        points the caller at the correct route (GET /recipes/<id>).
    """
    if not url:
        return False
    try:
        from urllib.parse import urlparse  # one-line import; not hot path
        host = (urlparse(url).netloc or "").lower().split(":", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        return host in _BCC_SELF_HOSTS
    except Exception:
        return False


def _recipes_table_for(user_id: int) -> str:
    """Pick the recipes table based on owner. user_id=0 → master_recipes
    (sys-admin / batch-curated content); anything else → recipes (personal
    collection). Used by every endpoint that touches the recipes table —
    do NOT inline the choice elsewhere.

    Returns one of two hardcoded literals, so f-string interpolation of
    the result into SQL is safe by construction (never user-controlled).
    """
    table = "master_recipes" if (user_id == 0) else "recipes"
    assert table in ("master_recipes", "recipes")
    return table


def _seed_users_from_recipes(conn: sqlite3.Connection) -> None:
    """One-time bootstrap: ensure every user_id that already appears in
    recipes (or master_recipes) has a matching row in `users`, so the
    picker has something to show on first boot of an existing DB. user_id=0
    is excluded (master/curator pseudo-user). Idempotent — uses INSERT OR
    IGNORE; reruns are no-ops once seeded."""
    try:
        now = datetime.now(timezone.utc).isoformat()
        existing_uids = {
            row[0] for row in conn.execute(
                "SELECT user_id FROM recipes WHERE user_id IS NOT NULL AND user_id != 0 "
                "UNION SELECT user_id FROM master_recipes WHERE user_id IS NOT NULL AND user_id != 0"
            )
        }
        # Always ensure user_id=1 exists (the existing PLACEHOLDER_USER_ID
        # default) even on a fresh DB with no recipes yet.
        existing_uids.add(1)
        for uid in sorted(existing_uids):
            conn.execute(
                "INSERT OR IGNORE INTO users "
                "(user_id, name, status, created_at, updated_at) "
                "VALUES (?, ?, 'test', ?, ?)",
                (uid, f"User {uid}", now, now),
            )
        conn.commit()
    except Exception as e:
        print(f"[WARN] _seed_users_from_recipes failed: {e}")


def _find_recipe_owner(recipe_id: str) -> int | None:
    """Search both recipes and master_recipes for the given UUID; return
    the row's user_id (0 for master, else personal), or None if absent.

    Used by URL-addressed access (/r/<id>) and by the claim endpoint so
    callers don't need to know which table holds the recipe. Cheap — two
    indexed lookups by recipe_id (UUID column).
    """
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT user_id FROM master_recipes WHERE recipe_id = ?",
                (recipe_id,),
            ).fetchone()
            if row:
                return row[0]
            row = conn.execute(
                "SELECT user_id FROM recipes WHERE recipe_id = ?",
                (recipe_id,),
            ).fetchone()
            if row:
                return row[0]
    except Exception as e:
        print(f"[WARN] _find_recipe_owner({recipe_id}) failed: {e}")
    return None

# Pipeline cache identity. One key shape for both the JSON-LD fast lane
# (jsonld_to_recipe + enrich_recipe) and the markdown-LLM path
# (markdown_to_recipe). When any of the three load-bearing prompts change,
# the combined version flips and every cache row naturally invalidates.
EXTRACT_MODEL = "claude-haiku-4-5"  # the model markdown_to_recipe defaults to
EXTRACT_PROMPT_VERSION = prompt_version_for(
    _MD_PROMPT + "\n---ENRICH---\n" + _ENRICH_PROMPT
    + "\n---IMAGE---\n" + IMAGE_TO_MARKDOWN_PROMPT
    + "\n---PDF---\n" + PDF_TO_MARKDOWN_PROMPT
)
print(f"[CACHE] EXTRACT_PROMPT_VERSION = {EXTRACT_PROMPT_VERSION}")


def _journal_usage(usage_log, *, recipe_id=None, user_id=PLACEHOLDER_USER_ID):
    """Best-effort token-journal write. Opens its own connection so it can be
    called from anywhere in the request lifecycle; never raises.

    user_id defaults to the placeholder for back-compat with callers that
    haven't been updated to thread it. Batch flows pass user_id=0 so
    master-batch LLM costs are attributable separately from personal usage.

    Also flushes any GATEWAY-buffered usage: modules migrated to llm.py journal via
    the ambient context set by llm.enter() at the handler top, and this is the
    handler's exit point. Best-effort. (Migrated modules no longer append to
    usage_log, so the write below is a no-op for them — no double-count.)
    """
    try:
        import llm
        llm.flush()
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] llm.flush failed: {e}")
    if not usage_log:
        return
    try:
        with _db() as conn:
            write_usage_entries(
                conn,
                user_id=user_id,
                recipe_id=recipe_id,
                entries=usage_log,
            )
    except Exception as e:
        print(f"[WARN] token-journal write failed: {e}")


# =====================================================================
# Cache layer — URL-keyed, model+prompt-versioned, TTL=30 days.
#
# Why it exists: stage B (markdown → recipe via LLM) costs ~$0.001 and
# ~15-25s per call and is stable across users for the same source URL.
# Hits skip the LLM entirely; stale rows are refreshed on the next
# extract and used to flag source drift.
#
# Why it was stubbed before this revision: the cache poisoned itself
# with empty extractions (paywall / 404 / anti-bot pages cached as
# empty recipes) and one wildly wrong row ("Easy Meatloaf" cached for
# a curry-chicken URL — the LLM picked a sidebar carousel). Two
# safeguards keep that from recurring now:
#   1. _is_cacheable() refuses to cache rows that look empty or thin
#      (no name, < 2 ingredients, < 2 instructions). Bad extracts no
#      longer pollute the cache.
#   2. Cache stores the STATIC subset only (recipe_model.static_subset)
#      — no per-user fields, no claim provenance, no current_status
#      timestamps. Same boundary discipline as claim.
#
# Lookup order in extract endpoints (unchanged): jsonld-direct fast
# lane (when the source page ships JSON-LD) → cache → LLM. Cache
# catches everything the JSON-LD path doesn't.
# =====================================================================

# === Auto-enrich policy ==============================================
#
# WHO PAYS decides who gets it. Enrichment is ~$0.05 and ~10s of Haiku per row
# (provenance + classification + editorial), so it is deliberately NOT free for
# everyone.
#
#   MASTER (user_id == 0)  -> always. The corpus is ours, the cost is ours, and
#                             the "no un-enriched master row" invariant is what
#                             lets every future claimer inherit rich data
#                             through static_subset.
#   A REAL USER            -> only if their tier includes it. Today: NOBODY.
#
# ANTICIPATED, NOT YET SOLD. `users.subscription_tier` already exists and today
# holds 'Free' | 'Premium' | 'Admin' | NULL. When enrichment becomes a paid
# add-on, add the qualifying tiers to _AUTO_ENRICH_TIERS below and this starts
# working with no other change. Two things to settle BEFORE flipping it:
#   1. It must be a per-user OPT-IN, not just a tier property — a Premium user
#      who does not want to wait ~10s on every save must be able to decline.
#      That wants a `users.auto_enrich` column (nullable; NULL = follow tier),
#      which is why the check below is a function and not an inline tier test.
#   2. Metering. Token spend is already journaled per user_id in
#      bcc_token_journal, so per-user cost is answerable — but nothing enforces
#      a ceiling, and enrichment is the most expensive per-save operation we
#      have. Decide the cap before the first paying user, not after.
# See [[project_multiuser_reality]] (marginal user ~$0.05/mo today; this would
# change that number materially) and [[project_portable_package]].
_AUTO_ENRICH_TIERS: frozenset[str] = frozenset()   # empty = paid tier not sold yet


def _enrich_available(user: dict | None) -> bool:
    """Should the UI offer the Enrich button to this caller?

    While enrichment is NOT sold (`_AUTO_ENRICH_TIERS` empty) it is available to
    any resolved user — there is no paid tier to withhold it from, and the
    endpoint is open to every role anyway. Once tiers are sold this narrows to
    those tiers automatically, with no client change.
    """
    if not user:
        return False
    if not _AUTO_ENRICH_TIERS:
        return True
    tier = (user.get("subscription_tier") or "").strip().lower()
    return tier in {t.lower() for t in _AUTO_ENRICH_TIERS}


def _auto_enrich_applies(user_id: int) -> bool:
    """True when a save to `user_id` should auto-enrich.

    Master always. Real users only when their tier qualifies AND they have not
    opted out — neither of which is true today, so this returns False for every
    human. Kept as a function so turning enrichment on for paying users is a
    data change plus a tier list, not a rewrite of the save path.
    """
    if user_id == 0:
        return True
    if not _AUTO_ENRICH_TIERS:
        return False
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT subscription_tier FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        tier = (row[0] if row else "") or ""
        return tier.strip().lower() in {t.lower() for t in _AUTO_ENRICH_TIERS}
    except Exception as e:
        # Never let a policy lookup fail a SAVE. Erring to "no enrich" also errs
        # to "no surprise charge", which is the safe direction for a paid feature.
        print(f"[SAVE-ENRICH] tier lookup failed for user {user_id} ({e}); not enriching")
        return False


# The save-quality gate lives in input/pipeline/save_gate.py so the batch
# pre-filter (intake/process_batch.py) and this file share ONE function —
# they used to be hand-kept mirrors, and the mirror went stale the day the
# first escape hatch landed in only one of them (2026-08-28).
from input.pipeline.save_gate import is_cacheable as _is_cacheable  # noqa: E402
from input.pipeline.save_gate import real_instruction_count as _real_instruction_count  # noqa: E402

# What a NON-STAFF user is told when a row could not be scored. Deliberately
# says nothing about which vendor we buy authority data from, why they haven't
# crawled it, or what an operator would do about it — a member capturing a
# recipe is a customer of the product, not an operator of the pipeline. Staff
# still get the full diagnostic; see the redaction at the /recipes boundary.
GENERIC_UNSCORED_NOTE = (
    "Score not yet available for this page — it usually appears within a few days.")

# How many consecutive failed captures retire a row from the nightly sweep, and
# how long before it is tried again. Two rather than one: a single failure is a
# transient (a slow page, a restart mid-render) and retiring on it would quietly
# shrink coverage. 90 days because the causes seen are publisher-side and slow-
# moving — a TLS chain, a paywall, a timeout — not things that change weekly.
SCREENSHOT_FAIL_LATCH = 2
SCREENSHOT_RETRY_DAYS = 90


# Save-gate thresholds — SAVE_GATE_MIN_INGREDIENTS /
# SAVE_GATE_MIN_INSTRUCTIONS are now loaded from bcc_config.json at the
# top of this file (see the `from input.pipeline.config import ...`
# block). The values keep the recipes/master_recipes tables clean for
# aggregated stats — Wikipedia-style narrative articles that survive
# is_recipe and produce thin extractions land here.


def _extract_cache_lookup(url_normalized, *, usage_log=None):
    """Look up a cached LLM extract for this URL+model+prompt.

    Returns (recipe, prior_fingerprint, status):
      recipe              cached recipe dict (the static subset that was
                          written), or None on miss/stale/error.
      prior_fingerprint   semantic fingerprint of the cached row; passed
                          forward so the eventual cache_write can detect
                          source drift. Empty string on miss.
      status              "skip"  no URL — nothing to key on
                          "hit"   fresh — serve recipe verbatim
                          "stale" past TTL — caller re-extracts; drift
                                  detection runs on next write
                          "miss"  no row, or lookup failed

    Fresh hits append a zero-token 'cache_hit_markdown_to_recipe' entry
    to usage_log so cost reports can total tokens *saved* alongside
    actual spend.
    """
    if not url_normalized:
        return None, "", "", "skip"
    if _is_bcc_self_url(url_normalized):
        # BCC self-URLs aren't extractable via the URL path — they
        # resolve to our form HTML, not recipe content. Treat them
        # like "no URL" so the caller falls through to vision / LLM /
        # whatever path actually has real content to work with.
        return None, "", "", "skip"
    result = get_cached_extract(
        DB_PATH,
        url_normalized=url_normalized,
        model=EXTRACT_MODEL,
        prompt_version=EXTRACT_PROMPT_VERSION,
    )
    if result is None:
        return None, "", "", "miss"
    if result["is_stale"]:
        # Pass the prior fingerprint forward; the write step on the
        # fresh re-extract will compare and surface drift.
        return None, result["semantic_fingerprint"], result.get("source_fingerprint", ""), "stale"
    if usage_log is not None:
        usage_log.append({
            "operation": "cache_hit_markdown_to_recipe",
            "model": EXTRACT_MODEL,
            "input_tokens": 0,
            "output_tokens": 0,
            "meta": {"cached_at": result["cached_at"]},
        })
    return result["llm_output"], result["semantic_fingerprint"], result.get("source_fingerprint", ""), "hit"


def _extract_cache_write(url_normalized, recipe, *, prior_fingerprint="", source_fingerprint=""):
    """Persist a freshly-extracted recipe to the cache.

    Skips the write entirely if `recipe` looks empty/thin (see
    _is_cacheable) so paywall pages and anti-bot stubs don't poison
    future hits. Writes only the static subset of the recipe so on
    hit, callers treat it like a fresh extract result and downstream
    stages (chapter, Moz, save-time validation) re-stamp anything
    per-extract.

    Returns (status, drift):
      status  "written"      row created or refreshed
              "skip"         no URL / no recipe / failed _is_cacheable
              "miss"         write failed (rare; logged)
      drift   True when prior_fingerprint is set (stale-lookup branch)
              AND the new fingerprint differs. Caller stamps
              source_changed_at on the saved recipe row so the UI
              surfaces "source page changed since you last saved."
    """
    if not url_normalized or not recipe:
        return "skip", False
    if _is_bcc_self_url(url_normalized):
        # Never cache a recipe under a self-URL key. The nightly cache
        # refresh would later try to re-extract from that URL, hit our
        # own /r/<id> redirect, and corrupt the cache with form-HTML
        # extractions. Self-URLs live in the recipes table; that's the
        # canonical store, no cache needed.
        return "skip", False
    ok, reason = _is_cacheable(recipe)
    if not ok:
        print(f"[CACHE] refused to cache {url_normalized!r}: {reason}")
        return "skip", False
    try:
        cacheable = static_subset(recipe)
        new_fp = compute_recipe_fingerprint(cacheable)
        set_cached_extract(
            DB_PATH,
            url_normalized=url_normalized,
            model=EXTRACT_MODEL,
            prompt_version=EXTRACT_PROMPT_VERSION,
            llm_output=cacheable,
            semantic_fingerprint=new_fp,
            source_fingerprint=source_fingerprint,
        )
    except Exception as e:
        print(f"[CACHE] write failed for {url_normalized!r}: {e}")
        return "miss", False
    drift = bool(prior_fingerprint) and new_fp != prior_fingerprint
    return "written", drift


def _stamp_cache_timings(timings, *, status, url_normalized, drift=False):
    """Push cache state into the extract trace so the form can render it."""
    if timings is None:
        return
    timings["cache"] = status
    timings["cache_key_url"] = url_normalized or "(no url — cache skipped)"
    if drift and url_normalized:
        timings["source_drift"] = True
        timings["drift_url"] = url_normalized


def _probe_url_head(url: str, timeout: int = 5) -> str:
    """HEAD request to learn Content-Type before fetching the body. Used to
    dispatch PDFs to pdf_to_markdown vs HTML to html_to_markdown. Returns
    the content-type header or empty string on any failure (caller treats
    missing as HTML, which is the existing default)."""
    import requests
    try:
        # allow_redirects so a 301/302 (common for shopify CDN PDFs etc.)
        # lands on the real Content-Type.
        r = requests.head(url, allow_redirects=True, timeout=timeout)
        return r.headers.get("content-type", "") or ""
    except Exception:
        return ""


def _attach_chapter(recipe, *, usage_log=None):
    """Run the cookbook-chapter classifier at extract time and stamp
    recipe.classification.chapter. Cheap: most recipes hit the Tier-1
    keyword shortcut layer (zero API cost); only ambiguous titles fall
    through to a small claude-haiku-4-5 call.

    Doesn't overwrite an existing non-empty chapter — lets the
    /enrich-recipe path and user overrides survive. Skips entirely
    when the recipe has no name."""
    if not recipe:
        return
    cls = recipe.get("classification") or {}
    if cls.get("chapter"):
        return  # already set (user edit, previous extract, etc.)
    name = recipe.get("name") or ""
    if not name.strip():
        return
    # Canonical-dish chapter override (#2): a native-anchored dish (Kolokithopita,
    # Spanakopita…) has ONE authoritative chapter regardless of how the English title
    # wobbles (pumpkin/squash/zucchini) — pin it so the whole family stays together and
    # doesn't re-scatter. Matched off the unambiguous transliterated/native anchor in the
    # name / _source.originalTitle / _master.dish. See docs/dish-alias-normalization.md.
    try:
        from intake import dish_alias
        alias_ch = dish_alias.canonical_chapter(
            name, (recipe.get("_source") or {}).get("originalTitle") or "",
            (recipe.get("_master") or {}).get("dish") or "")
    except Exception:
        alias_ch = None
    if alias_ch:
        cls["chapter"] = alias_ch
        recipe["classification"] = cls
        return
    ingredients = recipe.get("recipeIngredient") or []
    chapter = classify_chapter(name, ingredients, usage_log=usage_log)
    cls["chapter"] = chapter
    recipe["classification"] = cls


def _fill_origin_from_card(recipe: dict) -> None:
    """Copy the identity card's cuisine / ethnicity / origin region into the recipe's
    own fields (recipeCuisine, provenance.ethnicity, provenance.originRegion) where
    they are BLANK. Called once, where the card is first made (extract, or the save
    core for a recipe that arrives without one), so a value a person later clears is
    not put back. ORDER OF AUTHORITY (curator 2026-11-28): the page's own value, then
    the dish's, then the card's. `provenance.fromCard` lists the fields taken here so
    _inherit_dish_origin can replace them with the dish's. The card's region is only
    taken when the recipe's ethnicity is the card's own reading, never beside a
    different ethnicity it would contradict."""
    card = recipe.get("_identity")
    if not isinstance(card, dict):
        return
    prov = dict(recipe.get("provenance") or {})
    c_cui = str(card.get("cuisine") or "").strip()
    c_eth = str(card.get("ethnicity") or "").strip() or c_cui
    c_reg = str(card.get("originRegion") or "").strip()
    took = []
    if c_eth and not str(prov.get("ethnicity") or "").strip():
        prov["ethnicity"] = c_eth
        took.append("ethnicity")
    _eth_now = str(prov.get("ethnicity") or "").strip().lower()
    if (c_reg and not str(prov.get("originRegion") or "").strip()
            and _eth_now in (c_eth.lower(), c_cui.lower())):
        prov["originRegion"] = c_reg
        took.append("originRegion")
    if c_cui and not str(recipe.get("recipeCuisine") or "").strip():
        recipe["recipeCuisine"] = c_cui
        took.append("recipeCuisine")
    if took:
        prov["fromCard"] = sorted(set(prov.get("fromCard") or []) | set(took))
        recipe["provenance"] = prov


def _attach_identity_card(recipe, *, usage_log=None):
    """Generate + stamp `_identity` on a fresh extract if absent.

    Card carries the structured dish fingerprint (cuisine, ingredient
    roles, technique, likelyDish, primaryIngredients) — the same
    artifact the save flow generates. Running it at extract time
    means the form's identity card panel populates immediately, so
    the curator can verify the cohort fit before saving (or skip the
    save if the card looks wrong).

    Cost: ~$0.0001 + ~2s via Haiku. Idempotent: the save flow checks
    `_identity` and skips regeneration. Best-effort: failures don't
    block extract (the panel just hides).
    """
    name = (recipe.get("name") or "").strip() if recipe else ""
    if not name:
        return
    existing = recipe.get("_identity")
    if isinstance(existing, dict) and (existing.get("likelyDish") or "").strip():
        return
    try:
        card = generate_identity_card_for_recipe(recipe, usage_log=usage_log)
    except Exception as e:
        print(f"[IDENTITY] extract stamping failed (continuing): {e}")
        return
    if not card:
        return
    recipe["_identity"] = card
    _fill_origin_from_card(recipe)
    # Mirror to classification.dishSignal so backward-compat consumers
    # (any UI/code still reading dishSignal) see the canonical phrase.
    cls = recipe.get("classification") or {}
    cls["dishSignal"] = (card.get("likelyDish") or "").strip()
    recipe["classification"] = cls
    print(f"[IDENTITY] extract stamped: likelyDish={card.get('likelyDish')!r}")


def _attach_moz_scoring(recipe, url_normalized):
    """Run Moz scoring at extract time and denormalize PA/DA/OU/rootDomain
    into recipe._scoring so the form can display them before save. The
    metabase_url row is written/refreshed as a side effect.

    No-op when url_normalized is empty. Never raises — Moz outages
    leave the recipe's existing _scoring intact.
    """
    if not url_normalized or not recipe:
        return
    try:
        with _db() as conn:
            ensure_metabase_url_table(conn)
            fallback_title = (
                (recipe.get("_scoring") or {}).get("rawTitle")
                or recipe.get("name")
                or ""
            )
            meta = get_or_create_url_metadata(conn, url_normalized, fallback_title=fallback_title)
            if not meta:
                return
            # ONE writer (input.pipeline.url_scoring.apply_moz_scores). This
            # block used to assign the six fields by hand and, alone among the
            # writers, never wrote `power` — which is why 201 personal and 1,481
            # master rows carried a measured PA that no power-blend ranking could
            # see. It also stamps the paywall DA-adjustment AT SCORING TIME, so
            # the adjustment a page was actually scored under is stored with it —
            # queryable via the adjusted_da / effective_ou_score columns without
            # running the pipeline, and still readable after a recalibration.
            recipe["_scoring"] = apply_moz_scores(
                recipe.get("_scoring") or {}, meta, url=url_normalized)
    except Exception as e:
        print(f"[WARN] Moz scoring at extract failed for {url_normalized!r}: {e}")


def _cache_row_complete(recipe) -> bool:
    """True when a cached recipe already carries the EXPENSIVE URL-static
    enrichment — page screenshot + identity card — so a cache hit can be
    served without re-running them (the ~2s Haiku + ~3-5s screenshot that
    made cache hits feel slow). Rows written before this enrichment was
    cached lack these; they read as incomplete so the full path re-caches
    them once, after which future hits go straight to the fast path."""
    if not recipe:
        return False
    has_shot = bool((recipe.get("_source") or {}).get("pageScreenshot"))
    idy = recipe.get("_identity")
    has_idy = isinstance(idy, dict) and bool((idy.get("likelyDish") or "").strip())
    return has_shot and has_idy


def _maybe_stamp_source_drift(timings, *, user_id):
    """When markdown_to_recipe sets timings["source_drift"] (a TTL-expired
    re-extract whose semantic fingerprint differs from the cached one),
    stamp source_changed_at on every saved recipe matching that URL + user.
    The form reads the stamp and shows a "source updated — review and
    re-save" banner; save clears the stamp.

    Dispatches to recipes or master_recipes based on user_id."""
    if not timings or not timings.get("source_drift"):
        return
    url_normalized = timings.get("drift_url") or ""
    if not url_normalized:
        return
    table = _recipes_table_for(user_id)
    try:
        now = datetime.now(timezone.utc).isoformat()
        with _db() as conn:
            cursor = conn.execute(
                f"UPDATE {table} SET source_changed_at = ? "
                f"WHERE url_normalized = ? AND user_id = ?",
                (now, url_normalized, user_id),
            )
            conn.commit()
            if cursor.rowcount:
                print(f"[DRIFT] Stamped source_changed_at on "
                      f"{cursor.rowcount} recipe(s) in {table} for {url_normalized!r}")
    except Exception as e:
        print(f"[WARN] source_changed_at stamp failed: {e}")


# Ensure tables exist
def _init_db_postgres():
    """init_db for DB_BACKEND=postgres. The schema is not built or migrated here:
    pgmigrate made it from the SQLite schema, and a schema change after the cut-over
    is a Postgres migration, not an ALTER in this function. What stays are the
    runtime steps: the dish preview backfill and the reset of jobs a dead process
    left 'running'. Statistics come from autovacuum, not PRAGMA optimize."""
    print("[SETUP] PostgreSQL backend: schema owned by pgmigrate, skipping SQLite setup")
    with _db() as conn:
        try:
            n_prev = dishes_lib.refresh_preview_images(conn)
            if n_prev:
                print(f"[SETUP] dish preview_image backfill: {n_prev} row(s) updated")
        except Exception as e:
            print(f"[WARN] dish preview_image backfill failed: {e}")
        if not os.getenv("BCC_SKIP_JOB_RESET"):
            interrupted = jobs_lib.reset_interrupted_jobs(conn)
            if interrupted:
                print(f"[JOBS] reset {interrupted} interrupted job(s) from prior run")
    print("[OK] Database ready (PostgreSQL)")


def init_db():
    if db_lib.is_pg():
        return _init_db_postgres()
    print("[SETUP] Creating database tables if needed...")
    try:
        with _db() as conn:
            # WAL is a hard prerequisite for running batch jobs as their own
            # out-of-process executable (docs/jobs-as-executables.md §6): a job
            # process and the server both writing recipes.db under the default
            # journal_mode=delete collide on the whole-file write lock and blow
            # past busy_timeout with "database is locked". WAL lets one writer +
            # many readers coexist across processes. The mode is PERSISTENT —
            # stored in the DB header, so setting it once here sticks for every
            # future connection in any process. The -wal/-shm side files are not
            # a backup concern: our backup is the recipes.sql dump + ADAM disk,
            # and .gitignore already excludes -wal/-shm.
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                print(f"[WARN] requested WAL journal_mode but DB reports '{mode}'")
            else:
                print("[SETUP] recipes.db journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS recipes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recipe_id TEXT NOT NULL UNIQUE,
                    user_id INTEGER,
                    data TEXT,
                    url_normalized TEXT NOT NULL DEFAULT '',
                    source_changed_at TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
            """)
            # Migration for pre-existing DBs: add url_normalized column +
            # backfill from each row's _source.originalUrl, then create a
            # partial UNIQUE index on (url_normalized, user_id) so future
            # inserts can't make a dup for the same URL+user. Empty URLs
            # are exempt (handwritten/typed/photo recipes).
            existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(recipes)").fetchall()}
            if "url_normalized" not in existing_cols:
                print("[SETUP] Migrating recipes: adding url_normalized column...")
                conn.execute("ALTER TABLE recipes ADD COLUMN url_normalized TEXT NOT NULL DEFAULT ''")
                rows = conn.execute("SELECT id, data FROM recipes").fetchall()
                for row_id, data_json in rows:
                    try:
                        d = json.loads(data_json) if data_json else {}
                        raw = (d.get("_source") or {}).get("originalUrl") or ""
                        norm = normalize_url(raw) if raw else ""
                        if norm:
                            conn.execute("UPDATE recipes SET url_normalized = ? WHERE id = ?", (norm, row_id))
                    except Exception as e:
                        print(f"[WARN] backfill failed for recipes.id={row_id}: {e}")
                conn.commit()
                print(f"[OK] Backfilled url_normalized on {len(rows)} row(s)")
            # Migration for pre-existing DBs: add source_changed_at column.
            # Stamped on every saved recipe sharing a URL when an LLM
            # re-extract reveals the source page meaningfully changed; cleared
            # when the user saves (i.e. acknowledges the update).
            if "source_changed_at" not in existing_cols:
                print("[SETUP] Migrating recipes: adding source_changed_at column...")
                conn.execute("ALTER TABLE recipes ADD COLUMN source_changed_at TEXT")
                conn.commit()
            # Partial UNIQUE index. If existing data already has dups, this
            # will fail — we log and continue; the application-level upsert
            # still keeps new dups from being created.
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uniq_recipes_url_user "
                    "ON recipes(url_normalized, user_id) WHERE url_normalized != ''"
                )
            except sqlite3.IntegrityError as e:
                print(f"[WARN] could not add unique index (existing dups?): {e}")

            # === master_recipes ===
            # Identical schema to `recipes`. Holds sys-admin / batch-curated
            # content (user_id=0 by convention). Lives in the same DB file
            # so cross-table queries are trivial JOINs, but the table boundary
            # is the authoritative master/user split. Save dispatches by
            # user_id: 0 → master_recipes, else → recipes.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS master_recipes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recipe_id TEXT NOT NULL UNIQUE,
                    user_id INTEGER,
                    data TEXT,
                    url_normalized TEXT NOT NULL DEFAULT '',
                    source_changed_at TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
            """)
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uniq_master_recipes_url_user "
                    "ON master_recipes(url_normalized, user_id) WHERE url_normalized != ''"
                )
            except sqlite3.IntegrityError as e:
                print(f"[WARN] could not add master_recipes unique index: {e}")
            # Migration (2026-05-30): source-of-truth embedding BLOB on the
            # master row (mirrors dishes.embedding). recipes_master_vec is
            # now a DERIVED index rebuilt from this column for free/offline
            # via vector_store.rebuild_master_vec_from_blobs — so the git
            # .sql dump (which excludes vec0 tables) no longer loses the
            # master vectors, and the AFTER DELETE trigger keeps the index
            # clean. 1536 float32 = 6144 bytes/row.
            master_cols = {row[1] for row in conn.execute("PRAGMA table_info(master_recipes)")}
            if "embedding" not in master_cols:
                conn.execute("ALTER TABLE master_recipes ADD COLUMN embedding BLOB")
                print("[MIGRATE] added master_recipes.embedding BLOB column")
            # Typed-membership-block fast paths: VIRTUAL generated columns that surface
            # the dish / domain block markers, each indexed. Makes "best for this dish
            # AND this site" (both non-null), "all dish winners", and "all domain
            # winners" index scans instead of json_extract table scans. VIRTUAL (not
            # STORED) is the only kind addable via ALTER, and it's fully indexable.
            # NOTE: generated columns appear in PRAGMA table_xinfo but NOT table_info,
            # so guard with try/except (idempotent) rather than the master_cols set.
            for _gc, _expr in (("dish_key", "$._master.dish"),
                               ("publisher_key", "$._master.publisher")):
                try:
                    conn.execute(f"ALTER TABLE master_recipes ADD COLUMN {_gc} TEXT "
                                 f"GENERATED ALWAYS AS (json_extract(data,'{_expr}')) VIRTUAL")
                    print(f"[MIGRATE] added master_recipes.{_gc} generated column")
                except sqlite3.OperationalError:
                    pass  # already present
            # EVERY recipe resolves a dish (docs/dish-product-matching.md,
            # step 1, 2026-08-28): curated membership, else the confident
            # match, else the NEAREST dish with no gate (already stored as
            # _match.candidates[0] by every sweep). dish_effective_source
            # says which rung answered ('assigned'|'matched'|'nearest') so
            # gear surfaces can badge a loose inherit. Generated → the
            # nightly dish_rematch sweep updates these for free.
            for _gc, _expr in (
                ("dish_effective",
                 "COALESCE(json_extract(data,'$._master.dish'),"
                 "json_extract(data,'$._match.dish'),"
                 "json_extract(data,'$._match.candidates[0].dish'))"),
                ("dish_effective_source",
                 "CASE WHEN json_extract(data,'$._master.dish') IS NOT NULL THEN 'assigned' "
                 "WHEN json_extract(data,'$._match.dish') IS NOT NULL THEN 'matched' "
                 "WHEN json_extract(data,'$._match.candidates[0].dish') IS NOT NULL THEN 'nearest' "
                 "END"),
            ):
                try:
                    conn.execute(f"ALTER TABLE master_recipes ADD COLUMN {_gc} TEXT "
                                 f"GENERATED ALWAYS AS ({_expr}) VIRTUAL")
                    print(f"[MIGRATE] added master_recipes.{_gc} generated column")
                except sqlite3.OperationalError:
                    pass  # already present
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_dish_effective "
                         "ON master_recipes(dish_effective)")
            # SAME ladder on the personal table (curator call 2026-08-28: "not
            # just for the master — required for the user as well"). The
            # _master.dish arm never fires there (user rows carry none), kept
            # identical so both tables read through one code path.
            for _tbl, _idx in (("recipes", "idx_recipes_dish_effective"),):
                for _gc, _expr in (
                    ("dish_effective",
                     "COALESCE(json_extract(data,'$._master.dish'),"
                     "json_extract(data,'$._match.dish'),"
                     "json_extract(data,'$._match.candidates[0].dish'))"),
                    ("dish_effective_source",
                     "CASE WHEN json_extract(data,'$._master.dish') IS NOT NULL THEN 'assigned' "
                     "WHEN json_extract(data,'$._match.dish') IS NOT NULL THEN 'matched' "
                     "WHEN json_extract(data,'$._match.candidates[0].dish') IS NOT NULL THEN 'nearest' "
                     "END"),
                ):
                    try:
                        conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_gc} TEXT "
                                     f"GENERATED ALWAYS AS ({_expr}) VIRTUAL")
                        print(f"[MIGRATE] added {_tbl}.{_gc} generated column")
                    except sqlite3.OperationalError:
                        pass  # already present
                conn.execute(f"CREATE INDEX IF NOT EXISTS {_idx} ON {_tbl}(dish_effective)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_dish_key ON master_recipes(dish_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_publisher_key ON master_recipes(publisher_key)")
            # PLAIN url_normalized indexes (2026-08-28). The tables' only
            # url_normalized indexes were the PARTIAL unique ones (WHERE
            # url_normalized != ''), which SQLite may use ONLY when a query
            # restates that predicate — and ~10 call sites don't, so every one
            # of them was a full table scan. The publisher-ledger LEFT JOIN in
            # get_collection_top measured 34.3s → 0.00s from this index alone
            # (the visible symptom: the domains form's harvest panels popping
            # in ~6-24s after the page). A plain index serves them all with no
            # query edits.
            conn.execute("CREATE INDEX IF NOT EXISTS idx_master_recipes_url ON master_recipes(url_normalized)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_recipes_url ON recipes(url_normalized)")
            # Scoring fast paths (2026-07-30). The blend INPUTS were reachable only
            # by parsing `data` in Python, so a plain corpus question — "top 200 by
            # blended score, grouped by domain" — meant loading every row and
            # recomputing. These make the inputs SQL-native and indexable.
            #
            # The BLEND ITSELF is deliberately NOT here: it is a percentile over a
            # cohort, which needs a window function, and generated columns cannot
            # contain subqueries, joins or window functions. Rank in SQL with
            # PERCENT_RANK() over these columns (see memory/project_ou_power_blend);
            # what the cohort IS remains the open design question.
            #
            # `source_host` is parsed in SQL rather than read from
            # `_scoring.rootDomain`, which is NOT the host — it returns registry
            # suffixes like "co.uk". Scheme stripped, path/query/fragment cut,
            # leading www. dropped, lowercased.
            _url = "json_extract(data,'$._source.originalUrl')"
            _after_scheme = (f"CASE WHEN instr({_url},'://') > 0 "
                             f"THEN substr({_url}, instr({_url},'://') + 3) ELSE {_url} END")
            _host = (f"CASE WHEN instr({_after_scheme},'/') > 0 "
                     f"THEN substr({_after_scheme}, 1, instr({_after_scheme},'/') - 1) "
                     f"ELSE {_after_scheme} END")
            _host_nq = (f"CASE WHEN instr({_host},'?') > 0 "
                        f"THEN substr({_host}, 1, instr({_host},'?') - 1) ELSE {_host} END")
            _host_final = (f"lower(CASE WHEN {_host_nq} LIKE 'www.%' "
                           f"THEN substr({_host_nq}, 5) ELSE {_host_nq} END)")
            # FACET COLUMNS. Everything the search UI can filter or sort on gets a
            # real, indexed SQL surface — reaching into JSON with json_extract at
            # query time is what made DISTINCT cuisine cost 471ms while the
            # indexed source_host equivalent cost 14.6ms over 6.5x more distinct
            # values. The dropdowns are built by SELECT DISTINCT against these,
            # scoped to the filters already chosen, so they have to be cheap.
            #
            # cuisine: `_identity.cuisine` (the identity card), NOT the site-declared
            # recipeCuisine (whatever the publisher typed: 1,438 distinct values on
            # master, 2026-12-04). A resolved, canonical cuisine is the place-model
            # plan's (docs/place-model-plan.md).
            # ethnicity: ETHNICITY_FACET_PATH = provenance.ethnicity, the RESOLVED
            # value (page, then dish, then card: _fill_origin_from_card /
            # _inherit_dish_origin) and the one the form edits. It read the card
            # until 2026-12-04, when provenance had reached 100% coverage; until then
            # a curator's correction never reached the dropdowns or the book grid.
            # scripts/redefine_ethnicity_column.py moved existing databases.
            #
            # TRIM + NULLIF because a facet must distinguish "not set" from "set
            # to blank": a '' would otherwise be offered as a selectable cuisine.
            # Semantic junk ("<UNKNOWN>") is scrubbed at the extractor instead —
            # see extract/identity_card._scrub_placeholders — because the sink
            # should not have to know the model's vocabulary of evasions.
            def _facet(path):
                return f"NULLIF(TRIM(COALESCE(json_extract(data,'{path}'),'')),'')"

            for _tbl in ("master_recipes", "recipes"):
                for _gc, _type, _expr in (
                    ("cuisine", "TEXT", _facet('$._identity.cuisine')),
                    ("ethnicity", "TEXT", _facet(ETHNICITY_FACET_PATH)),
                    ("chapter", "TEXT", _facet('$.classification.chapter')),
                    ("recipe_name", "TEXT", _facet('$.name')),
                    ("ou_score", "REAL", "json_extract(data,'$._scoring.ouScore')"),
                    ("domain_authority", "REAL", "json_extract(data,'$._scoring.domainAuthority')"),
                    ("page_authority", "REAL", "json_extract(data,'$._scoring.pageAuthority')"),
                    # power = DA + PA, the blend's second term, DERIVED not read.
                    # `_scoring.power` IS stored, and it is 0.0 on 1,775 master
                    # rows (51%) whose DA and PA are both real and non-zero —
                    # the zero propagated into powerPercentile, so anything
                    # ranked on the stored pair put half the corpus at the floor
                    # of the power dimension. Computing from DA/PA is correct on
                    # every row, so this column is the trustworthy one.
                    ("power", "REAL", "json_extract(data,'$._scoring.domainAuthority') + "
                                      "json_extract(data,'$._scoring.pageAuthority')"),
                    ("source_host", "TEXT", _host_final),
                    # SEMrush per-page monthly organic traffic, on ~54% of master
                    # rows (publisher harvests carry it; SERP-sourced dish harvests
                    # do not). Exposed as a column so it can be the ORDER BY
                    # tiebreaker when the authority score ties — which it does
                    # constantly, because PA saturates: 23 of shop.legalseafoods'
                    # 30 recipes share PA=30, and allrecipes has 18 distinct PA
                    # values across 153 rows. Ties were being broken on `m.id`.
                    ("traffic", "REAL", "json_extract(data,'$._scoring.traffic')"),
                    # The page's share of ITS OWN publisher's tracked traffic —
                    # the "flagship" metric behind the Hotlist sort (2026-08-24).
                    ("traffic_pct", "REAL", "json_extract(data,'$._scoring.trafficPct')"),
                    # The is-recipe confidence, on ~100% of rows.
                    ("recipe_score", "REAL", "json_extract(data,'$._scoring.recipeScore')"),
                    # The STORED percentiles, exposed for AUDIT rather than for
                    # ranking: they carry the zero-power bug above, and they were
                    # computed per dish-run so they are not comparable across the
                    # corpus anyway (fieldScope is empty on every row, so the
                    # cohort they belong to isn't even recorded). Rank with
                    # PERCENT_RANK() over ou_score/power instead.
                    # PAYWALL DA-ADJUSTMENT (pa_gap_v1) — stored, not derived on
                    # read, so a report can be written in plain SQL instead of by
                    # running the pipeline, and so the adjustment IN FORCE when a
                    # page was scored stays auditable after a recalibration.
                    # `domain_authority` above remains the raw Moz measurement;
                    # these sit beside it as an explicitly labelled judgment.
                    ("adjusted_da", "REAL",
                     "json_extract(data,'$._scoring.adjustedDomainAuthority')"),
                    ("adjusted_ou_score", "REAL",
                     "json_extract(data,'$._scoring.adjustedOuScore')"),
                    ("paywall_discount_pct", "REAL",
                     "json_extract(data,'$._scoring.paywallDiscountPct')"),
                    # WHICH formula produced the number, so a row calibrated by a
                    # superseded method is identifiable rather than merely suspect.
                    ("paywall_adj_method", "TEXT",
                     "json_extract(data,'$._scoring.paywallAdjMethod')"),
                    # THE COLUMN TO RANK ON. Falls back to the raw OU when no
                    # adjustment applies, so a query never has to know whether a
                    # publisher is gated — and can't accidentally rank gated rows
                    # on the un-adjusted figure by forgetting the COALESCE.
                    ("effective_ou_score", "REAL",
                     "COALESCE(json_extract(data,'$._scoring.adjustedOuScore'), "
                     "json_extract(data,'$._scoring.ouScore'))"),
                    ("stored_ou_pct", "REAL", "json_extract(data,'$._scoring.ouPercentile')"),
                    ("stored_power_pct", "REAL", "json_extract(data,'$._scoring.powerPercentile')"),
                    ("stored_power", "REAL", "json_extract(data,'$._scoring.power')"),
                    # PA PROVENANCE — the flag that makes a fabricated authority
                    # score selectable in SQL instead of invisible. Three states:
                    #   NULL  scored before 2026-08-04, when the Moz gate was
                    #         missing — provenance UNKNOWN, needs re-verifying
                    #   0     verified: Moz has no data, so page_authority on
                    #         this row is the domain-derived PLACEHOLDER
                    #   >0    verified measured
                    # The placeholder parks a row near the OU=0 line (measured
                    # 2026-08-04: 0 of the top 200 by OU are fabricated, which is
                    # why they were left in place rather than stripped), but it
                    # must be excluded from any fit over PA — notably the paid-PA
                    # calibration, whose population IS these blocked publishers.
                    ("moz_http_code", "INTEGER", "json_extract(data,'$._scoring.mozHttpCode')"),
                    # web | video | social — the lane a recipe belongs to
                    # (docs/video-recipes-lane.md). Added to live DBs by
                    # scripts/add_source_class_column.py, see SOURCE_CLASS_SQL.
                    ("source_class", "TEXT", SOURCE_CLASS_SQL),
                ):
                    try:
                        conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_gc} {_type} "
                                     f"GENERATED ALWAYS AS ({_expr}) VIRTUAL")
                        print(f"[MIGRATE] added {_tbl}.{_gc} generated column")
                    except sqlite3.OperationalError as _ge:
                        # "duplicate column" = already present, the normal case.
                        # Anything else is the ALTER re-validating this table's
                        # vec cleanup trigger on a connection without sqlite-vec
                        # ("no such module: vec0") - the column is NOT there and
                        # has to be added by the one-off with vec loaded.
                        if "duplicate column" not in str(_ge).lower():
                            print(f"[MIGRATE] {_tbl}.{_gc} NOT added ({_ge}) - run "
                                  f"scripts/add_source_class_column.py (ALTER needs sqlite-vec)")
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_source_host "
                             f"ON {_tbl}(source_host)")
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_ou_score "
                             f"ON {_tbl}(ou_score)")
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_power "
                             f"ON {_tbl}(power)")
                # Facet indexes. (user_id, col) because every list/facet query
                # filters by owner first, so the owner has to lead or the index
                # is only half usable.
                for _fc in ("cuisine", "ethnicity", "chapter", "recipe_name", "source_class"):
                    try:
                        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_{_fc} "
                                     f"ON {_tbl}(user_id, {_fc})")
                    except sqlite3.OperationalError as _ie:
                        # source_class may be absent until the one-off has run.
                        print(f"[SETUP] index idx_{_tbl}_{_fc} skipped: {_ie}")
                # THE HOTLIST index (2026-09-19). The hotlist sort SELECTS one
                # flagship page per publisher with a window over (source_host,
                # traffic_pct, traffic) - three VIRTUAL columns, so every one of
                # ~11k rows had its ~16 KB JSON parsed to read them: 341 ms, and
                # the search issues that selection SIX times per request (count,
                # page, four facet tallies) = ~2.1 s for 7 rows, worse on a cold
                # cache (the morning iPad "drag"). This index holds exactly those
                # columns, in the window's own order, for only the qualifying
                # rows: the selection reads the index and never opens `data`.
                # PARTIAL: the WHERE must be restated VERBATIM by the query
                # (_recipes_search_impl) or the planner cannot use it.
                # SORT indexes (2026-09-19): each mirrors one SORT_SQL order
                # EXACTLY, owner first. The sort keys are virtual columns, so an
                # unfiltered authority sort parsed every row's JSON and then
                # sorted ~11k rows to return 60: ~390 ms warm, far worse cold.
                # With the order already in an index the page is read straight
                # off it (ou_desc: 352 ms -> <1 ms). DESC NULLS LAST is SQLite's
                # natural DESC order, so the index satisfies it. Keep these in
                # step with SORT_SQL - an order that drifts silently falls back
                # to the slow path, it does not break.
                for _sn, _cols in (
                    # chapter_asc orders by chapter then name: both in one index
                    # so the id-only inner query is covered.
                    ("sort_chapter", "chapter, recipe_name, id"),
                    ("sort_ou", "ou_score DESC, traffic DESC, id"),
                    ("sort_pa", "page_authority DESC, traffic DESC, id"),
                    ("sort_power", "power DESC, page_authority DESC, traffic DESC, id"),
                    ("sort_quality", "ou_score DESC, recipe_score DESC, updated_at DESC, "
                                     "traffic DESC, id"),
                ):
                    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_{_sn} "
                                 f"ON {_tbl}(user_id, {_cols})")
                conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_hotlist ON {_tbl}"
                    f"(user_id, source_host, traffic_pct DESC, traffic DESC) "
                    f"WHERE traffic >= 1000 AND traffic_pct IS NOT NULL")
            # Same source-of-truth embedding on USER recipes: every save embeds
            # the recipe so its vector is available for dish-matching, "find
            # similar", dedup, and recommendations (not single-use). 2026-06-02.
            recipes_cols = {row[1] for row in conn.execute("PRAGMA table_info(recipes)")}
            if "embedding" not in recipes_cols:
                conn.execute("ALTER TABLE recipes ADD COLUMN embedding BLOB")
                print("[MIGRATE] added recipes.embedding BLOB column")

            # === users ===
            # Test scaffolding for multi-user flows until Ghost (or another
            # auth provider) lands. Column shape mirrors Ghost's `members`
            # table so the eventual migration is a UPSERT-by-email or a
            # UPSERT-by-ghost_uuid, not a schema rewrite:
            #   - user_id: our existing INTEGER surrogate, already wired
            #     into every other table (recipes.user_id, journal rows,
            #     etc.). Keep this as the stable internal key.
            #   - ghost_uuid: nullable; populated when Ghost integrates
            #     (Ghost member id is a UUID).
            #   - email: Ghost's natural key. Nullable for stub users.
            #   - status: 'free' | 'paid' | 'comped' (Ghost values) + 'test'.
            # user_id=0 is reserved for master_recipes (curator pseudo-user)
            # and is NOT a row in this table.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    ghost_uuid        TEXT,
                    email             TEXT,
                    name              TEXT,
                    status            TEXT NOT NULL DEFAULT 'test',
                    subscription_tier TEXT,
                    created_at        TEXT NOT NULL,
                    updated_at        TEXT NOT NULL
                );
            """)
            # Chef conversation ledger — memory + audit for Ask-Chef exchanges
            # (cook view + notes chat). DDL lives in cook_chat.py.
            import cook_chat as _cook_chat
            _cook_chat.ensure_table(conn)
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uniq_users_email "
                    "ON users(email) WHERE email IS NOT NULL AND email != ''"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uniq_users_ghost_uuid "
                    "ON users(ghost_uuid) WHERE ghost_uuid IS NOT NULL AND ghost_uuid != ''"
                )
            except sqlite3.IntegrityError as e:
                print(f"[WARN] could not add users unique indexes: {e}")
            # Migration (2026-05-27): add `role` column to mirror Ghost's
            # staff/member identity model (owner/admin/editor/author/
            # contributor for staff; 'member' for subscribers). Defaults
            # to 'member' — admin status is hand-promoted manually until
            # Ghost integrates and tier-driven promotion can replace it.
            user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            if "role" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
                print("[MIGRATE] added users.role column (default 'member')")
            # 2026-10-21: the user's own defaults for the recipe editor's search
            # box (JSON: sort, source, chapter, cuisine, ethnicity, domain), the
            # record Clear resets to; NULL inherits system_config search_default_*.
            if "search_defaults" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN search_defaults TEXT")
                print("[MIGRATE] added users.search_defaults column")
            _seed_users_from_recipes(conn)

            ensure_metabase_url_table(conn)
            ensure_bcc_token_journal_table(conn)
            ensure_llm_extract_cache_table(conn)
            dishes_lib.ensure_dishes_table(conn)
            # Video lane: the channel master beside the domain master.
            from input.pipeline import channels_lib as _channels_lib
            _channels_lib.ensure_channels_table(conn)
            # Materialized dish card thumbnails: catch-all sweep at startup so a
            # restored/synced DB (BAILEY) or rows changed outside the job hooks
            # converge. Quiet when nothing changed; prints each row it touches.
            try:
                n_prev = dishes_lib.refresh_preview_images(conn)
                if n_prev:
                    print(f"[SETUP] dish preview_image backfill: {n_prev} row(s) updated")
            except Exception as e:
                print(f"[WARN] dish preview_image backfill failed: {e}")
            from input.pipeline.chapters import ensure_chapters_table
            ensure_chapters_table(conn)
            jobs_lib.ensure_jobs_table(conn)
            from input.pipeline.system_config import ensure_system_config_table
            ensure_system_config_table(conn)
            from input.pipeline.scheduled_jobs import ensure_scheduled_jobs_table
            ensure_scheduled_jobs_table(conn)
            from input.pipeline.cook_kb import ensure_cook_kb_table
            ensure_cook_kb_table(conn)
            # Per-user bookmarklet API keys (users.api_key_*).
            from input.pipeline.auth import (ensure_api_key_columns,
                                             ensure_password_column,
                                             ensure_api_keys_table)
            ensure_api_key_columns(conn)
            ensure_password_column(conn)
            ensure_api_keys_table(conn)   # per-device keys + migrate the old column
            # Generic admin-managed tables (status_messages, etc.) — each
            # registered AdminModel's table is created + seeded here.
            from admin_models import ensure_admin_tables
            ensure_admin_tables(conn)
            # sqlite-vec virtual tables for dish + master recipe KNN.
            # Best-effort: if the extension is missing the cohort matcher
            # falls back to the in-Python scan path (which has been
            # kept intact during the migration as belt + suspenders).
            try:
                from input.pipeline import vector_store
                vector_store.ensure_vec_tables(conn)
                print("[VEC] sqlite-vec virtual tables ready")
            except Exception as e:
                print(f"[WARN] sqlite-vec init failed (KNN disabled): {e}")
            # Reset any jobs that were 'running' when the prior process died —
            # they're not coming back, but they'd otherwise sit blocking new
            # enqueues for the same entity. SKIP when imported by the jobs CLI
            # (BCC_SKIP_JOB_RESET=1): a worker importing us must NOT wipe a job
            # running concurrently in another process — only the server does this
            # cleanup, on its own startup.
            if not os.getenv("BCC_SKIP_JOB_RESET"):
                interrupted = jobs_lib.reset_interrupted_jobs(conn)
                if interrupted:
                    print(f"[JOBS] reset {interrupted} interrupted job(s) from prior run")
            # Performance indexes (2026-06-15 query audit). Expression indexes on the
            # hot JSON fields the corpus filters/groups by — without them every such
            # query SCANs + parses all ~19KB master_recipes blobs (the recommender
            # path measured 21.9ms -> 0.23ms, ~95x, with idx_mr_dish). Mirrors the
            # existing idx_recipe_json_id precedent. Plus DROP two prefix-redundant
            # indexes (single-col indexes whose columns are a prefix of a composite/
            # unique index that already covers them). All idempotent → safe every boot.
            for _ix_stmt in (
                "CREATE INDEX IF NOT EXISTS idx_mr_dish ON master_recipes(json_extract(data,'$._master.dish'))",
                "CREATE INDEX IF NOT EXISTS idx_mr_likelydish ON master_recipes(json_extract(data,'$._identity.likelyDish'))",
                "CREATE INDEX IF NOT EXISTS idx_recipes_likelydish ON recipes(json_extract(data,'$._identity.likelyDish'))",
                "CREATE INDEX IF NOT EXISTS idx_mr_chapter ON master_recipes(json_extract(data,'$.classification.chapter'))",
                # The sidebar's DEFAULT sort, and the only one that had no index:
                # WHERE user_id = ? ORDER BY updated_at DESC planned as a full SCAN
                # plus a temp B-tree, which is why "Last modified (newest)" measured
                # 187ms on master while the indexed OU sort measured 4ms — the
                # cheapest list in the app was paying the most. DESC in the index so
                # the scan direction matches; user_id leads because every list query
                # filters on it.
                "CREATE INDEX IF NOT EXISTS idx_master_recipes_user_updated "
                "ON master_recipes(user_id, updated_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_recipes_user_updated "
                "ON recipes(user_id, updated_at DESC)",
                # Same shape for "Date added (newest)".
                "CREATE INDEX IF NOT EXISTS idx_master_recipes_user_created "
                "ON master_recipes(user_id, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_recipes_user_created "
                "ON recipes(user_id, created_at DESC)",
                "DROP INDEX IF EXISTS idx_drdp_dish",                  # prefix of idx_drdp_dish_rank
                "DROP INDEX IF EXISTS idx_dish_editors_choice_dish",   # prefix of the (dish,url) unique
            ):
                try:
                    conn.execute(_ix_stmt)
                except Exception as _ix_e:  # noqa: BLE001
                    print(f"[SETUP] perf-index skipped ({_ix_stmt[:48]}…): {_ix_e}")

            # ---- FULL-TEXT SEARCH -------------------------------------------
            # The list used to search with LIKE %needle%, a CONTIGUOUS SUBSTRING
            # test rather than a search: "shrimp and corn chowder" could not
            # match "Corn and Shrimp Chowder", and "corn" matched Pop-corn
            # Shrimp because a substring has no word boundaries.
            #
            # `porter` stems, so "chowders" finds Chowder — the word-breaking +
            # stemming half of what SQL Server FREETEXT gives. Accents fold via
            # remove_diacritics so "bechamel" finds "Bechamel", matching what
            # bcc_sortkey already does for the name sort.
            #
            # Columns are the two retrieval surfaces plus what bridges them:
            #   name         what the publisher called it — what people type
            #   dish         _identity.likelyDish, the canonical name, so
            #                "risotto" finds every risotto whatever its title.
            #                It is also the ONE field both engines index: the
            #                vector embeds it and so does this.
            #   ingredients  lets "shrimp" reach a dish whose title never says
            #                so — 31 master rows have shrimp AND corn in their
            #                ingredients and were invisible to search entirely
            #   cuisine      cheap, and lets a typed word stand in for the facet
            #   author       who wrote it (author.name: 7,919 of 13,217 master
            #                rows) — "kenji" finds the recipes BY Kenji
            #   domain       who published it: the host, its words, the
            #                publisher's display name and the page's own
            #                og:site_name — so "serious eats", "seriouseats"
            #                and "nyt cooking" all reach the publisher. Author
            #                and domain added 2026-10-17 (curator).
            #
            # A content-carrying table (not content=) so ordinary INSERT/UPDATE/
            # DELETE by rowid work and the triggers stay readable. ~10MB.
            #
            # WHEN THE COLUMN LIST CHANGES, edit FTS_COLUMNS: an index built with
            # a different column list is dropped and rebuilt from the rows (13k
            # rows, a few seconds, once). Dropping a separate virtual table
            # re-validates nothing on master_recipes, unlike an ALTER TABLE
            # (feedback_alter_table_vec_triggers).
            for _tbl in ("master_recipes", "recipes"):
                _fts = f"{_tbl}_fts"
                # Opening a search index can fail for an instant while other
                # processes are starting against the same file: nine dish
                # refreshes launched together (2026-11-27) and two died right
                # here with "vtable constructor failed: recipes_fts". Nothing is
                # wrong with the index, so wait briefly and look again.
                for _try in range(8):
                    try:
                        _have = [r[1] for r in conn.execute(f"PRAGMA table_info({_fts})")]
                        break
                    except sqlite3.OperationalError as _fts_e:
                        if "vtable constructor failed" not in str(_fts_e) or _try == 7:
                            raise
                        print(f"[SETUP] {_fts}: busy at start ({_fts_e}); retry {_try + 1}")
                        time.sleep(0.4 * (_try + 1))
                if _have and _have != list(FTS_COLUMNS):
                    print(f"[SETUP] {_fts}: columns {_have} -> {list(FTS_COLUMNS)}, rebuilding")
                    conn.execute(f"DROP TABLE {_fts}")
                conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS {_fts} USING fts5("
                    f"  {', '.join(FTS_COLUMNS)},"
                    f"  tokenize='porter unicode61 remove_diacritics 2')"
                )
                # The ingredient list is a JSON array, flattened with json_each.
                # Doing this in a TRIGGER rather than in Python means a row
                # written by ANY path — server save, harvest job, migration
                # script — lands in the index. That is the only way an index
                # like this stays honest. ONE column expression serves the
                # triggers (row = NEW) and the backfill (row = t).
                def _fts_cols(row: str) -> str:
                    return (
                        f"json_extract({row}.data,'$.name'), "
                        f"json_extract({row}.data,'$._identity.likelyDish'), "
                        f"(SELECT group_concat(value, ' ') "
                        f" FROM json_each({row}.data, '$.recipeIngredient')), "
                        f"json_extract({row}.data,'$._identity.cuisine'), "
                        f"json_extract({row}.data,'$.author.name'), "
                        # host as typed ("seriouseats.com"), host with the dots
                        # as word breaks ("seriouseats com"), the publisher
                        # record's display name ("Serious Eats") and the page's
                        # og:site_name. source_host is a generated column, and
                        # NEW.<generated> is readable in a trigger.
                        f"COALESCE({row}.source_host, '') || ' ' || "
                        f"replace(COALESCE({row}.source_host, ''), '.', ' ') || ' ' || "
                        f"COALESCE((SELECT display_name FROM domains d "
                        f"          WHERE d.domain = {row}.source_host), '') || ' ' || "
                        f"COALESCE(json_extract({row}.data,'$._source.siteName'), '')"
                    )
                _col_list = ", ".join(FTS_COLUMNS)
                # (Re)create a trigger ONLY when its definition changed. This used
                # to DROP and CREATE all three on every start of every process,
                # so for a moment the table had no index triggers at all, and
                # processes starting together rewrote the schema under each other:
                # four dish refreshes launched side by side (2026-11-27) and one
                # died at import with "vtable constructor failed: recipes_fts".
                # SQLite keeps the CREATE text verbatim, so the comparison is exact.
                _want = {
                    "ai": (f"CREATE TRIGGER {_tbl}_fts_ai AFTER INSERT ON {_tbl} BEGIN "
                           f"  INSERT INTO {_fts}(rowid, {_col_list}) "
                           f"  VALUES (NEW.id, {_fts_cols('NEW')}); END"),
                    "au": (f"CREATE TRIGGER {_tbl}_fts_au AFTER UPDATE OF data ON {_tbl} BEGIN "
                           f"  DELETE FROM {_fts} WHERE rowid = OLD.id; "
                           f"  INSERT INTO {_fts}(rowid, {_col_list}) "
                           f"  VALUES (NEW.id, {_fts_cols('NEW')}); END"),
                    "ad": (f"CREATE TRIGGER {_tbl}_fts_ad AFTER DELETE ON {_tbl} BEGIN "
                           f"  DELETE FROM {_fts} WHERE rowid = OLD.id; END"),
                }
                for _sfx, _sql in _want.items():
                    _cur = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                        (f"{_tbl}_fts_{_sfx}",)).fetchone()
                    if _cur and " ".join((_cur[0] or "").split()) == " ".join(_sql.split()):
                        continue
                    conn.execute(f"DROP TRIGGER IF EXISTS {_tbl}_fts_{_sfx}")
                    conn.execute(_sql)
                    print(f"[SETUP] {_tbl}_fts_{_sfx}: trigger (re)created")
                # Backfill whatever the triggers never saw. Self-healing: a row
                # that somehow misses the index is picked up on the next boot
                # instead of staying unsearchable forever.
                _missing = conn.execute(
                    f"SELECT COUNT(*) FROM {_tbl} t "
                    f"WHERE NOT EXISTS (SELECT 1 FROM {_fts} f WHERE f.rowid = t.id)"
                ).fetchone()[0]
                if _missing:
                    conn.execute(
                        f"INSERT INTO {_fts}(rowid, {_col_list}) "
                        f"SELECT t.id, {_fts_cols('t')} FROM {_tbl} t "
                        f"WHERE NOT EXISTS (SELECT 1 FROM {_fts} f WHERE f.rowid = t.id)"
                    )
                    print(f"[SETUP] {_fts}: indexed {_missing} row(s)")

            # Refresh query-planner statistics. WITHOUT them SQLite mis-planned the
            # dish top-10 JOIN — scanning all of master_recipes instead of using the
            # (url_normalized, user_id) index — turning a ~9ms query into a multi-
            # second one on a cold cache (the "long loading" on a fresh dish run,
            # 2026-06-15). PRAGMA optimize re-ANALYZEs only what changed, cheaply,
            # every boot — and establishes stats on a fresh/portable install so the
            # good plan is the default out of the box.
            try:
                conn.execute("PRAGMA optimize")
            except Exception as _opt_e:  # noqa: BLE001
                print(f"[SETUP] PRAGMA optimize skipped: {_opt_e}")
        print("[OK] Database tables ready")
    except Exception as e:
        print(f"[ERROR] Database initialization error: {e}")
        raise


# Initialize the app without lifespan for now to avoid hanging
app = FastAPI()


# ONE PLACE THAT DECIDES WHAT A NON-STAFF CALLER IS TOLD WHEN SOMETHING BREAKS.
#
# 31 endpoints an ordinary member can reach raise `detail=f"...: {e}"` — the raw
# exception, straight to the client. A sqlite error names columns and tables; an
# SDK error names the model and provider we call; an OSError names a path on this
# machine. None of that is meaningful to someone capturing a recipe, and all of it
# is ours.
#
# Fixed HERE rather than at 31 call sites, for the same reason the unscored-note
# redaction lives at the response boundary: a rule applied in one place cannot be
# forgotten by the 32nd endpoint. The detailed text is still LOGGED in full, and
# staff still receive it — an operator debugging a failure needs the real error.
#
# 5xx only. 4xx details are written for the user ("Recipe must have a name",
# "url is required") and are the actionable half of the API; blanketing those
# would make the product worse, not safer.
GENERIC_SERVER_ERROR = (
    "Something went wrong on our end. Your work wasn't lost — please try again.")


@app.exception_handler(HTTPException)
async def _redact_server_errors(request: Request, exc: HTTPException):
    detail = exc.detail
    if exc.status_code >= 500:
        print(f"[HTTP {exc.status_code}] {request.method} {request.url.path} :: {detail}")
        try:
            staff = auth_lib.is_staff(_resolve_caller(request) or {})
        except Exception:
            staff = False          # fail CLOSED — an auth hiccup must not leak
        if not staff:
            detail = GENERIC_SERVER_ERROR
    return JSONResponse(status_code=exc.status_code, content={"detail": detail},
                        headers=getattr(exc, "headers", None))


# Initialize DB immediately instead of using lifespan
print("[SETUP] Initializing database...")
init_db()
# Load the ingredient synonym map (cached) so embeddings.normalize() canonicalizes
# ingredient phrasing during embed composition. Seeds the table on first run.
try:
    with _db() as _c:
        from input.pipeline import ingredients_lib
        ingredients_lib.load_map(_c)
        print(f"[SETUP] ingredient synonym map loaded ({len(ingredients_lib._MAP or {})} terms)")
except Exception as _e:
    print(f"[SETUP] ingredient synonym map load failed: {_e}")
print("[OK] Database initialized successfully")

print("[NET] Setting up CORS...")

# CORS for frontend interaction. Any origin may call us (the bookmarklet runs
# on publishers' pages and authenticates with a key in a header), but never
# WITH CREDENTIALS: allow_credentials=True made Starlette echo the caller's
# Origin and let any website read responses to a member's cookie-carrying
# request (pentest 2026-12-19). Our own pages are same-origin and need no CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Compress anything worth compressing. The list endpoints return JSON that is
# almost all repeated keys, so it deflates to ~17% of its raw size — measured
# 2026-08-20 on GET /recipes?user_id=0&summary=1: 6.89 MB -> 1.18 MB.
#
# Cloudflare already does this for traffic arriving through the tunnel, so the
# win here is for clients that reach the app DIRECTLY (LAN address, localhost,
# a job, the bookmarklet). Those were downloading the full uncompressed body.
# Doubly-compressing is not a risk: CF sees the Content-Encoding and passes it
# through rather than re-encoding.
#
# 1 KB floor so tiny JSON replies don't pay the gzip framing overhead, and
# level 5 because the marginal bytes past that cost more CPU than they save
# wall-clock (0.07s to compress the 6.89 MB list).
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


class _NoGzipForSSE:
    """Keep GZipMiddleware away from Server-Sent Events.

    FOUND IN USE, 2026-08-20, hours after adding compression: a publisher-refresh
    job ran to completion and wrote a 127KB log, and BOTH job-log viewers showed
    nothing at all while it ran. The job was fine; the transport was not.

    /jobs/<id>/stream is an SSE endpoint, and SSE only works because each event
    is flushed as it is produced. Compression is a buffering operation — it
    holds bytes back to find something to compress — so gzipping a live stream
    turns "one line at a time" into "everything, eventually". The endpoint
    already sends `X-Accel-Buffering: no`, but that is a request to an upstream
    PROXY and says nothing to middleware running inside this app.

    Content negotiation happens before a handler is chosen, so the response's
    content-type is not known when GZipMiddleware makes its decision. What IS
    known is what the client asked for: EventSource always sends
    `Accept: text/event-stream`. Dropping Accept-Encoding on those requests
    means GZipMiddleware sees a client that does not want compression and leaves
    the stream alone, without reaching into its internals.

    Registered AFTER GZipMiddleware deliberately: Starlette builds the stack in
    reverse, so the last middleware added is the OUTERMOST and runs first — which
    is the only order in which the header can be removed before gzip reads it.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = scope.get("headers") or []
            wants_sse = any(
                k == b"accept" and b"text/event-stream" in v.lower()
                for k, v in headers
            )
            if wants_sse:
                scope = dict(scope)
                scope["headers"] = [(k, v) for k, v in headers
                                    if k != b"accept-encoding"]
        await self.app(scope, receive, send)


app.add_middleware(_NoGzipForSSE)

# --- Public-host gate -------------------------------------------------------
# bestcooksclub.com (customers) and recipes.tbotb.com (staff) are the same app
# behind the same tunnel. On the public host, serve ONLY the customer allowlist
# in input/pipeline/host_gate.py; everything else 404s.
#
# 404 rather than 403 on purpose: a public visitor should not learn that
# /domains is a real endpoint. Staff hosts are untouched and still enforce
# _require_perm — this is a perimeter, not a substitute for the permission
# checks.
from input.pipeline import host_gate as _host_gate  # noqa: E402


@app.middleware("http")
async def _public_host_gate(request: Request, call_next):
    reason = _host_gate.blocked_reason(
        request.headers.get("host", ""), request.url.path, request.method)
    if reason:
        print(f"[HOSTGATE] {reason}")
        # A browser gets a page with a way out; an API client gets the JSON it
        # expects. Both are 404 and both are IDENTICAL for a blocked admin route
        # and a genuinely nonexistent one — that indistinguishability is the
        # point, and is why this stays a 404 rather than a 403.
        if "text/html" in (request.headers.get("accept") or ""):
            return HTMLResponse(_NOT_FOUND_HTML, status_code=404)
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return await call_next(request)


# The admin host: everything beyond the customer list is staff only (see
# host_gate.staff_only for why). A page navigation (a log link, an EventSource
# stream) cannot send the X- headers, so unlocking also sets an HttpOnly cookie
# carrying the same master token. The cookie is honoured for GET/HEAD only:
# a write must still send the header, so another site can never make a
# logged-in browser change anything (SameSite=Strict as well).
MASTER_COOKIE = "bcc_master"
SESSION_COOKIE = "bcc_session"


def _cookie_secure(request: Request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto") == "https")


def _set_session_cookie(resp, request: Request, token: str) -> None:
    """The member session as an HttpOnly cookie, so page navigations, pictures
    and the cook view (which sends no headers) count as signed in. SameSite=
    Strict: another site can never make the browser send it."""
    resp.set_cookie(SESSION_COOKIE, token, max_age=auth_lib.USER_TOKEN_TTL,
                    httponly=True, samesite="strict", secure=_cookie_secure(request))


def _caller_or_cookie(request: Request) -> Optional[dict]:
    """Who is calling, by header first, then by the session or master cookie."""
    caller = _resolve_caller(request)
    if caller is not None:
        return caller
    if auth_lib.verify_master_token(request.cookies.get(MASTER_COOKIE)):
        return auth_lib.MASTER_USER
    tok = request.cookies.get(SESSION_COOKIE)
    if tok and "." in tok:
        with _db() as conn:
            return auth_lib.resolve_user(conn, tok.split(".", 1)[0], None, None, tok)
    return None


_MEMBERS_ONLY_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Members only</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#faf6f1;color:#1f1611;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
.b{text-align:center;padding:32px;max-width:26rem}h1{font-size:1.4rem;margin:0 0 8px}
p{color:#6b5b4f;margin:0 0 20px;line-height:1.5}
a{display:inline-block;padding:10px 20px;background:#b8602a;color:#fff;
text-decoration:none;border-radius:9px;font-weight:600}
</style></head><body><div class="b">
<h1>Members only</h1>
<p>Best Cooks Club is in a private beta. Sign in to continue.</p>
<a href="/">Sign in</a>
</div><script>
/* A member signed in before the session cookie existed holds the token only in
   this browser's storage, which a page navigation cannot send. Trade it for the
   cookie once, then come back. Throttled so a bad token cannot loop. */
try {
  var t = localStorage.getItem('app:session_token'), m = localStorage.getItem('app:master_token'),
      u = localStorage.getItem('app:self_user_id'), last = +sessionStorage.getItem('bcc_heal') || 0;
  if ((t || m) && Date.now() - last > 60000) {
    sessionStorage.setItem('bcc_heal', String(Date.now()));
    var h = {}; if (u !== null) h['X-Self-User-Id'] = u;
    if (t) h['X-Session-Token'] = t; if (m) h['X-Master-Token'] = m;
    fetch('/auth/session', {method: 'POST', headers: h}).then(function (r) { if (r.ok) location.reload(); });
  }
} catch (e) {}
</script></body></html>"""


@app.middleware("http")
async def _admin_host_staff_gate(request: Request, call_next):
    if not _host_gate.staff_only(request.headers.get("host", ""),
                                 request.url.path, request.method):
        return await call_next(request)
    if request.method in ("GET", "HEAD") and auth_lib.verify_master_token(
            request.cookies.get(MASTER_COOKIE)):
        return await call_next(request)
    from starlette.concurrency import run_in_threadpool
    try:
        caller = await run_in_threadpool(_resolve_caller, request)
    except Exception as e:                # fail closed, and say why in the log
        print(f"[STAFFGATE] caller lookup failed: {type(e).__name__}: {e}")
        caller = None
    if caller is not None and auth_lib.is_staff(caller):
        return await call_next(request)
    ip = (request.client.host if request.client else "?") or "?"
    print(f"[STAFFGATE] {'anonymous' if caller is None else 'user ' + str(caller.get('user_id'))} "
          f"refused {request.method} {request.url.path} from {ip}")
    status = 401 if caller is None else 403
    msg = ("Staff only. Unlock admin to continue." if caller is None else
           "Staff only. This account is not staff, or admin is locked — unlock admin to continue.")
    if "text/html" in (request.headers.get("accept") or ""):
        return HTMLResponse(_NOT_FOUND_HTML.replace("That page isn't here", "Staff only")
                            .replace("The link may be wrong, or the page may live on a different part of the site.",
                                     "Unlock admin on any admin page, then open this link again."),
                            status_code=status)
    return JSONResponse({"detail": msg}, status_code=status)


_NOT_FOUND_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Not found</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#faf6f1;color:#1f1611;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
.b{text-align:center;padding:32px;max-width:26rem}h1{font-size:1.4rem;margin:0 0 8px}
p{color:#6b5b4f;margin:0 0 20px;line-height:1.5}
a{display:inline-block;padding:10px 20px;background:#b8602a;color:#fff;
text-decoration:none;border-radius:9px;font-weight:600}
</style></head><body><div class="b">
<h1>That page isn't here</h1>
<p>The link may be wrong, or the page may live on a different part of the site.</p>
<a href="/">Go to the home page</a>
</div></body></html>"""


print(f"[NET] Public-host gate active for: {', '.join(sorted(_host_gate.public_hosts()))}")

# Dev shield: keep the whole app OUT of search indexes while it's a development
# surface reachable via the Cloudflare tunnel (recipes.tbotb.com). robots.txt
# governs CRAWLING; this X-Robots-Tag governs INDEXING — so a crawler that is
# allowed to fetch (Cloudflare's managed robots.txt currently Allows search)
# still won't index the page. This header is the reliable in-app shield; the
# /robots.txt route below is belt-and-suspenders. SCOPE/REMOVE per path when
# real public pages ship (SEO recipe pages); for hard shielding use Cloudflare
# Access (auth) in front of the tunnel.
@app.middleware("http")
async def _noindex_header(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    # Browser hardening (pentest 2026-12-19): HTTPS only, no framing by other
    # sites (clickjacking), no MIME sniffing, no full URLs leaked to other sites.
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


@app.get("/robots.txt")
def robots_txt():
    # Dev: disallow all crawling. (Cloudflare may shadow this at the edge with
    # its managed file; the X-Robots-Tag middleware above is what reliably keeps
    # us out of the index.)
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


print("[FILE] Setting up static files...")

# Serve the web frontend (HTML / JS / CSS / bookmarklet) from the
# dedicated forms/ subdirectory. Previously this mount pointed at the
# project root, which meant /forms/save_recipe_api.py would have leaked
# Python source — moving the static surface into its own directory
# scopes the mount to web assets only. URL paths (`/forms/...`) are
# unchanged; the bat file, bookmarklet, and every <link>/<script>
# reference continue to work as-is.
class _NoCacheHTMLStatic(StaticFiles):
    """StaticFiles that makes browsers REVALIDATE .html on every load.

    HTML pages carry no `?v=` cache-buster (unlike our JS/CSS, which do), so
    without this a soft reload serves a stale page — the recurring "I don't see
    my change" trap (flagged repeatedly in bcc-state-code.md). `no-cache` does
    NOT mean "don't cache"; it means "always revalidate", so ETag/Last-Modified
    still yield cheap 304s when the page is unchanged — only genuinely-changed
    pages re-download. Versioned assets keep StaticFiles' default long cache.
    Also signals Cloudflare not to edge-cache the HTML."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        try:
            if isinstance(path, str) and path.endswith(".html"):
                resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        except Exception:
            pass
        return resp


try:
    forms_path = os.path.join(os.path.dirname(__file__), "forms")
    app.mount("/forms", _NoCacheHTMLStatic(directory=forms_path), name="forms")
    print(f"[OK] Static files mounted: {forms_path}")
except Exception as e:
    print(f"[WARN] Static files mount failed: {e}")

# Per-run log files for dish refreshes. Each /dishes/<name>/refresh
# call tees stdout to a file in this directory; the dish row stores
# the filename, and the dishes form surfaces a "View latest log" link
# via /logs/<filename>.
LOGS_DIR = Path(__file__).resolve().parent / "logs"
LOGS_DIR.mkdir(exist_ok=True)
try:
    app.mount("/logs", StaticFiles(directory=str(LOGS_DIR)), name="logs")
    print(f"[OK] Logs mount: {LOGS_DIR}")
except Exception as e:
    print(f"[WARN] Logs mount failed: {e}")

# AI-generated dish images (image_gen_openai, through the model gateway). Each generation
# saves to forms/generated/<recipe_id>.jpg and gets served from here.
# Future: move to S3 / object storage when we have multi-image storage.
GENERATED_DIR = Path(__file__).resolve().parent / "generated"
GENERATED_DIR.mkdir(exist_ok=True)
try:
    app.mount("/generated", StaticFiles(directory=str(GENERATED_DIR)), name="generated")
    print(f"[OK] Generated images mount: {GENERATED_DIR}")
except Exception as e:
    print(f"[WARN] Generated images mount failed: {e}")

# Mount the Recipe Enrichment API (the third entity) as a sub-app so its test
# harness + /enrich are reachable through the main server (and thus the tunnel):
#   /enrich-api/        -> test form     /enrich-api/enrich -> POST
#   /enrich-api/blocks  -> registry      /enrich-api/health
# Build-up convenience: lets us exercise the API in-process / over the tunnel
# before it has its own deployment. The form's fetches are mount-relative.
try:
    from enrich.service import app as _enrichment_app
    app.mount("/enrich-api", _enrichment_app, name="enrichment_api")
    print("[OK] Recipe Enrichment API mounted at /enrich-api")
except Exception as e:
    print(f"[WARN] Enrichment API mount failed: {e}")


# Per-job Tee/lock/log-filename used to live here; moved to
# input/pipeline/jobs.py once the dish refresh became a job. The runner
# in jobs.py owns the tee context now — handlers just print() normally.

print("[ROUTE] Setting up routes...")


# Health check
@app.get("/healthz")
def health_check():
    """Liveness probe. Was served at `/` until 2026-07-30, when the front door
    needed that slot. Kept as JSON at a conventional path so anything polling it
    has somewhere to move to."""
    return {"status": "ok", "message": "Full API with error handling"}


@app.get("/")
def home_page(request: Request):
    """The front door. The URL picks the page:

        bestcooksclub.com  ->  forms/home.html        customer: sign in / sign up
        recipes.tbotb.com  ->  forms/admin_home.html  curator: sign in + alert tiles

    Decided HERE, by the same host_gate.is_public_host() the gate middleware
    calls, on the same Host header. It used to be one file that detected its own
    flavour in JS, which meant a second hostname list to keep in step (it had
    already drifted: the page counted bestcooks.club and every
    *.bestcooksclub.com subdomain as customer, the gate counted only the apex and
    www) and a flavour that could be answered out of the browser cache. A URL
    maps to a page; nothing downstream needs to guess.

    Falls back to the old health JSON if the file is missing, so a bad deploy
    degrades rather than 500s."""
    name = "home.html" if _host_gate.is_public_host(request.headers.get("host", "")) else "admin_home.html"
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "forms", name)
    if os.path.exists(path):
        return FileResponse(path, media_type="text/html")
    return {"status": "ok", "message": "Full API with error handling"}


# Open-by-self-URL: /r/{recipe_id} → form pre-loaded with that recipe.
# This is the canonical addressable URL for any recipe. For URL-less
# recipes (handwritten, photo, typed) extract endpoints mint this same
# URL into _source.originalUrl so every recipe has a self-reference.
# Auth is intentionally NOT here yet — that's the visibility / users
# layer, which is a separate change. Right now, knowing the UUID == access.
from fastapi.responses import RedirectResponse

@app.get("/r/{recipe_id}")
def open_recipe_by_url(recipe_id: str):
    # Resolve which table the recipe lives in so the redirect carries the
    # right user_id — otherwise a master recipe URL fails to load when the
    # sidebar default user_id doesn't match the row's table. Unknown UUIDs
    # still redirect (form shows a not-found state); a 404 here would
    # confusingly bypass the form entirely.
    owner = _find_recipe_owner(recipe_id)
    target = f"/forms/recipe_form_styled.html?recipe_id={recipe_id}"
    if owner is not None:
        target += f"&user_id={owner}"
    return RedirectResponse(url=target, status_code=302)


@app.get("/cook/{recipe_id}")
def open_cook_view(recipe_id: str):
    """Clean entry to the hands-free cook view (Phase-4 renderer, forms/cook.html).
    Mirrors /r/<id>: resolve the owner so the page fetches from the right table,
    then redirect. Unknown UUIDs still redirect (the page shows a friendly
    not-reworked / not-found state) rather than 404-ing past the renderer."""
    owner = _find_recipe_owner(recipe_id)
    target = f"/forms/cook.html?recipe_id={recipe_id}"
    if owner is not None:
        target += f"&user_id={owner}"
    return RedirectResponse(url=target, status_code=302)


@app.post("/cook/ask")
def cook_ask_endpoint(payload: dict = Body(...)):
    """Chef — grounded cooking Q&A for the cook view (Tier-3 keystone of the
    hands-free experience; see cook_ask.py + recipe_anchor/voice-cook-spec.md).
    The voice loop will later feed this STT text and speak the reply; today it
    backs the typed "Ask Chef" box. Loads the recipe, answers grounded in its
    `_cook`, journals tokens, and degrades to a friendly 503 on an LLM failure."""
    recipe_id = (payload.get("recipe_id") or "").strip()
    question = (payload.get("question") or "").strip()
    current_step = payload.get("current_step")
    view = payload.get("view") if isinstance(payload.get("view"), dict) else None   # what the cook's screen shows (2026-10-13)
    # The voice loop sets allow_actions=true: a wake-gated utterance becomes ONE
    # call that either answers OR returns a navigate action (conversational nav
    # like "I'm done, move on"). The typed "Ask Chef" box leaves it off (the user
    # navigates by clicking) and gets a plain answer.
    allow_actions = bool(payload.get("allow_actions"))
    try:
        user_id = int(payload.get("user_id", PLACEHOLDER_USER_ID))
    except (TypeError, ValueError):
        user_id = PLACEHOLDER_USER_ID
    if not recipe_id or not question:
        raise HTTPException(status_code=400, detail="recipe_id and question are required.")

    table = _recipes_table_for(user_id)
    import cook_chat
    with _db() as conn:
        row = conn.execute(
            f"SELECT data FROM {table} WHERE recipe_id = ?", (recipe_id,)
        ).fetchone()
        # Chef's memory: the last N exchanges for this recipe+user ride along as
        # real conversation turns (cook_chat ledger; see the module docstring).
        history = cook_chat.recent_history(conn, recipe_id=recipe_id, user_id=user_id)
    if not row:
        raise HTTPException(status_code=404, detail="Recipe not found.")
    recipe = json.loads(row[0])

    usage_log: list = []
    import llm  # gateway: attribute this Q&A's usage to the recipe/user
    llm.enter(recipe_id=recipe_id, user_id=user_id)
    try:
        if allow_actions:
            from cook_ask import ask_or_act
            result = ask_or_act(recipe, question, current_step=current_step,
                                usage_log=usage_log, history=history, view=view)
        else:
            from cook_ask import ask as chef_ask
            result = {"kind": "answer",
                      "text": chef_ask(recipe, question, current_step=current_step,
                                       usage_log=usage_log, history=history, view=view)}
    except Exception as e:
        print(f"[ERROR] /cook/ask({recipe_id}): {e}")
        raise HTTPException(status_code=503, detail="Chef is unavailable right now — try again in a moment.") from e
    _journal_usage(usage_log, recipe_id=recipe_id, user_id=user_id)
    if result.get("kind") == "action":
        return {"action": result.get("action"), "step": result.get("step")}
    answer = result.get("text", "")
    # Persist the exchange (memory for the next ask + audit trail). Nav actions
    # aren't conversation, so only answers land in the ledger. Never fatal.
    if answer:
        try:
            with _db() as conn:
                cook_chat.record_exchange(conn, recipe_id=recipe_id, user_id=user_id,
                                          surface="cook", question=question, answer=answer)
                conn.commit()
        except Exception as e:  # noqa: BLE001 — the answer still goes out
            print(f"[WARN] cook_chat record failed for {recipe_id}: {e}")
    # Back-compat: always include `answer` so existing callers keep working.
    return {"answer": answer}


@app.post("/cook/ask-stream")
def cook_ask_stream_endpoint(payload: dict = Body(...)):
    """Streaming Chef — the low-latency voice path. Streams the answer as SSE
    `sentence` events (so the cook view speaks the first sentence while Chef is
    still composing the rest) OR a single `action` event when Chef navigates
    conversationally. Recipe adapter over the generic voice_agent engine
    (voice_agent.py / cook_ask.ask_or_act_stream). Tokens journaled at stream end."""
    recipe_id = (payload.get("recipe_id") or "").strip()
    question = (payload.get("question") or "").strip()
    current_step = payload.get("current_step")
    view = payload.get("view") if isinstance(payload.get("view"), dict) else None   # what the cook's screen shows (2026-10-13)
    try:
        user_id = int(payload.get("user_id", PLACEHOLDER_USER_ID))
    except (TypeError, ValueError):
        user_id = PLACEHOLDER_USER_ID
    if not recipe_id or not question:
        raise HTTPException(status_code=400, detail="recipe_id and question are required.")

    table = _recipes_table_for(user_id)
    import cook_chat
    with _db() as conn:
        row = conn.execute(
            f"SELECT data FROM {table} WHERE recipe_id = ?", (recipe_id,)
        ).fetchone()
        history = cook_chat.recent_history(conn, recipe_id=recipe_id, user_id=user_id)
    if not row:
        raise HTTPException(status_code=404, detail="Recipe not found.")
    recipe = json.loads(row[0])

    usage_log: list = []

    def events():
        spoken: list = []   # sentences streamed — joined into the ledger's answer row
        try:
            # NOTE: streaming SSE journals via the plain usage_log (voice_agent appends
            # to it), NOT the llm.py contextvar gateway — Starlette drives this generator
            # across separate threadpool contexts, so a contextvar set here is discarded
            # before the flush. The shared list survives. _journal_usage writes it below.
            from cook_ask import ask_or_act_stream
            for ev in ask_or_act_stream(recipe, question, current_step=current_step,
                                        usage_log=usage_log, history=history, view=view):
                if ev.get("type") == "sentence" and ev.get("text"):
                    spoken.append(ev["text"])
                yield ev
        except Exception as e:  # noqa: BLE001
            print(f"[ERROR] /cook/ask-stream({recipe_id}): {e}")
            yield {"type": "error", "detail": "Chef is unavailable right now — try again in a moment."}
        finally:
            _journal_usage(usage_log, recipe_id=recipe_id, user_id=user_id)
            # Persist the exchange (memory + audit) — answers only, nav actions
            # aren't conversation. Same ledger the non-streaming path writes.
            if spoken:
                try:
                    with _db() as conn2:
                        cook_chat.record_exchange(
                            conn2, recipe_id=recipe_id, user_id=user_id,
                            surface="cook-voice", question=question,
                            answer=" ".join(spoken))
                        conn2.commit()
                except Exception as e:  # noqa: BLE001
                    print(f"[WARN] cook_chat record failed for {recipe_id}: {e}")

    import voice_agent
    return StreamingResponse(
        voice_agent.sse(events()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/cook/listen")
async def cook_listen(audio: UploadFile = File(...)):
    """Speech-to-text for the hands-free loop: one VAD-endpointed utterance
    (WAV from the browser) -> faster-whisper (base.en, CPU) -> text. The browser
    routes the text (command keyword vs Chef question). Audio stays on the
    host. Degrades to a friendly 503 if the model can't load/transcribe."""
    data = await audio.read()
    try:
        from starlette.concurrency import run_in_threadpool
        from cook_stt import transcribe
        # OFF the event loop. transcribe() is ~420ms of CPU-bound work behind a
        # global model lock (measured 2026-07-29, base.en/int8: 414-478ms, flat
        # across 1-3s clips because Whisper pads to a 30s window). Called inline
        # in an `async def` it froze EVERY endpoint for that whole window — one
        # user never sees it, three concurrent cooks do.
        text = await run_in_threadpool(transcribe, data)
    except Exception as e:
        print(f"[ERROR] /cook/listen: {e}")
        raise HTTPException(status_code=503, detail="Speech recognition is unavailable.") from e
    return {"text": text}


@app.post("/cook/speak")
def cook_speak(payload: dict = Body(...)):
    """Text-to-speech in Chef's warm voice (OpenAI gpt-4o-mini-tts) — speaks
    a step or a Chef answer. Returns MP3 bytes the cook view plays via an
    <audio> element. The page falls back to browser SpeechSynthesis on failure."""
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required.")
    try:
        from cook_tts import synthesize_cached
        # Cache-first (media.db): a step spoken before — any session/device/user —
        # serves instantly and free. Miss synthesizes once and stores.
        audio, hit = synthesize_cached(text, MEDIA_DB_PATH)
    except Exception as e:
        print(f"[ERROR] /cook/speak: {e}")
        raise HTTPException(status_code=503, detail="Voice synthesis is unavailable.") from e
    return Response(content=audio, media_type="audio/mpeg",
                    headers={"X-TTS-Cache": "hit" if hit else "miss"})


@app.post("/cook/voice-log")
def cook_voice_log(payload: dict = Body(...)):
    """Persist a cook-view voice-debug buffer (client-captured STT transcripts +
    how each routed) to a per-day file under logs/ so the dev can SEE what the mic
    actually heard on a remote device — the whole point being a closed debug loop
    for the voice loop (#5). Best-effort; never errors the caller."""
    try:
        rid = (payload.get("recipe_id") or "").strip()
        name = (payload.get("recipe_name") or "").strip()
        entries = payload.get("entries") or []
        reason = (payload.get("reason") or "").strip()   # manual | start-failed | start-watchdog (2026-10-13)
        if not entries:
            return {"ok": True, "written": 0}
        os.makedirs("logs", exist_ok=True)
        day = datetime.now().strftime("%Y-%m-%d")
        fname = f"{day}_cook_voice.log"   # date-first so logs/ lists chronologically
        with open(os.path.join("logs", fname), "a", encoding="utf-8") as f:
            f.write(f"\n==== voice log {datetime.now().astimezone().isoformat()} · {name or rid} "
                    f"({len(entries)} entries{(' · ' + reason) if reason else ''}) ====\n")
            for e in entries[-500:]:
                t = str(e.get("t") or "")
                kind = str(e.get("kind") or "")
                text = str(e.get("text") or "").replace("\n", " ")
                f.write(f"  [{t}] {kind:9} {text}\n")
        return {"ok": True, "written": len(entries), "file": f"/logs/{fname}"}
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] /cook/voice-log: {e}")
        return {"ok": False, "error": str(e)}


# Fetch one recipe by recipe_id. Same shape as list_recipes() rows so the
# form's existing loadForm path can consume it directly.
#
# user_id dispatches to the right table (0 = master_recipes, else =
# recipes). Default 1 preserves prior behavior for any external callers.
# This is also a security boundary: a cross-table fetch (e.g. requesting
# a master row with user_id=1) returns 404 — the caller has no way to
# discover someone else's recipes by guessing recipe_ids.
@app.get("/recipes/{recipe_id}/memberships")
def recipe_memberships_endpoint(recipe_id: str, user_id: int = PLACEHOLDER_USER_ID):
    """All collections this recipe belongs to — dish winners (from the scoring
    ledger) + publisher/other collections (the collection_members junction),
    keyed on the recipe's url_normalized. Powers the form's 'Member of' chips."""
    from input.pipeline import collections_lib
    table = _recipes_table_for(user_id)
    try:
        with _db() as conn:
            row = conn.execute(
                f"SELECT url_normalized FROM {table} WHERE recipe_id = ?", (recipe_id,)
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Recipe not found")
            url_norm = row[0] or ""
            out: list = []
            if url_norm:
                for (dn,) in conn.execute(
                    "SELECT DISTINCT dish_name FROM dish_run_data_points "
                    "WHERE url = ? AND selected = 1", (url_norm,)):
                    if dn:
                        out.append({"type": "dish", "key": dn, "selected": True})
                out += collections_lib.get_memberships_for_url(conn, url_norm)
            return {"recipe_id": recipe_id, "memberships": out}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] recipe_memberships({recipe_id!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# NOTE ON PLACEMENT: this route MUST be declared before /recipes/{recipe_id}
# below. FastAPI matches in declaration order, so a later /recipes/search would
# be swallowed by the {recipe_id} pattern and arrive as a lookup for a recipe
# whose id is the literal string "search". The implementation lives beside
# list_recipes and _recipe_list_data (search for _recipes_search_impl) where the
# rest of the list machinery is; only the decorator has to be up here.
@app.get("/recipes/search")
def search_recipes(
    request: Request,
    user_id: int = PLACEHOLDER_USER_ID,
    q: str = "",
    cuisine: str = "",
    ethnicity: str = "",
    chapter: str = "",
    domain: str = "",
    source: str = "",
    sort: str = "",
    limit: int = 200,
    offset: int = 0,
    facets: int = 1,
):
    """Faceted recipe search: one page of rows PLUS the counts every dropdown
    needs, in a single round trip. See _recipes_search_impl for the why.
    `source` = web | video | social (the lane tab)."""
    if user_id != 0:                      # a member's store is theirs to search
        _require_owner(request, user_id)
    else:
        limit = _curated_allowance(request, limit)
    return _recipes_search_impl(
        user_id=user_id, q=q, cuisine=cuisine, ethnicity=ethnicity,
        chapter=chapter, domain=domain, source=source, sort=sort, limit=limit,
        offset=offset, facets=facets,
    )


@app.get("/recipes/{recipe_id}")
def get_recipe(recipe_id: str, user_id: int = PLACEHOLDER_USER_ID):
    table = _recipes_table_for(user_id)
    try:
        with _db() as conn:
            row = conn.execute(
                f"SELECT id, recipe_id, user_id, data, source_changed_at, created_at, updated_at "
                f"FROM {table} WHERE recipe_id = ?",
                (recipe_id,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Recipe not found")
            _data = json.loads(row[3])
            # Stamp the paywall DA-adjustment for gated publishers, DERIVED from
            # the live calibration rather than read from storage. Both SELECTORS
            # already adjust (dish: _apply_paywall_remap; publisher:
            # domain_scoring.score_members) but the form showed the raw DA bar
            # and an ouScore computed from it — so an ATK page displayed OU -5.0
            # while selection had scored the same page well above zero. The
            # curator, and scoreCommentary, were reading the un-corrected number.
            # Absent when the publisher carries no adjustment
            # (memory/feedback_absent_not_zero).
            #
            # Resolved from the ORIGINAL URL first: `_scoring.rootDomain` holds
            # the apex while `domains` is keyed at full-host grain, and matching
            # on the apex found 0 of cooking.nytimes.com's 89 rows.
            # Rows saved before the adjustment shipped (or before the publisher
            # was calibrated) carry no stamp, so refresh it on read too. The
            # stamper is the SAME one the save path uses, so a read can never
            # show a different adjustment than the one that was stored.
            try:
                _sc = _data.get("_scoring") or {}
                if _sc:
                    from input.pipeline.url_scoring import stamp_paywall_adjustment
                    _url = (_data.get("_source") or {}).get("originalUrl") or ""
                    if stamp_paywall_adjustment(_sc, _url):
                        _data["_scoring"] = _sc
            except Exception as _e:
                print(f"[WARN] paywall DA-adjustment stamp skipped: {_e}")
            # user_id is returned at the top level (it's a column, not part of
            # the recipe blob) so the form's loadForm hydration can refresh
            # the admin band input to match the loaded row's actual owner —
            # prevents accidental "click master row, save to personal" forks
            # when the user has stale sidebar state.
            return {
                "id": row[0],
                "recipe_id": row[1],
                "user_id": row[2],
                "data": _data,
                "source_changed_at": row[4],
                "created_at": row[5],
                "updated_at": row[6],
                "bccUrl": _bcc_permalink(row[1]),
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error in get_recipe({recipe_id}): {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


def _master_result_row(d: dict, rid: str, *, dish=None, rank_score=None, distance=None) -> dict:
    """Shared result shape for the recommender (dish-anchored + vector paths)."""
    m = d.get("_master") or {}
    exc = m.get("exceptionalism") or {}
    src = d.get("_source") or {}
    img = d.get("image")
    s = d.get("_scoring") or {}
    return {
        "recipe_id": rid,
        "name": d.get("name") or "(no title)",
        "dish": dish if dish is not None else m.get("dish"),
        "grade": exc.get("grade"),
        # Raw signals for blend.rank_by_blend (it derives power = da + pa
        # itself; the stored _scoring.power is unreliable). Absent stays
        # None — percentile_ranks excludes the unmeasured from the
        # denominator rather than scoring them 0.
        "ou": s.get("ouScore"),
        "da": s.get("domainAuthority"),
        "pa": s.get("pageAuthority"),
        "rank_score": (round(rank_score, 1) if rank_score is not None else None),
        "distance": (round(distance, 4) if distance is not None else None),
        "preview_image": src.get("previewImage")
                         or (img[0] if isinstance(img, list) and img else None),
        "bcc_url": _bcc_link_permalink(rid),
        "source_url": src.get("originalUrl") or "",
        # Where the recipe comes from, for the "top recipes like this" rows.
        # og:site_name when the capture had one ("BBC Food"), else the bare
        # host; the form prints this per row instead of repeating the dish.
        "site_name": (src.get("siteName") or "").strip(),
        "source_host": _source_host_of(src.get("originalUrl") or ""),
    }


def _source_host_of(url: str) -> str:
    """Bare host for display: scheme and leading www. dropped, lower-cased."""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    return host[4:] if host.startswith("www.") else host


def _dish_cohort_ranked(conn, dish_name: str, want: int, exclude_recipe_id=None) -> list[dict]:
    """The dish's curated cohort, ordered by quality (rank_score desc, unscored
    last). Exact membership — the right answer to 'show me better <dish>s', with
    no vector cutoff to drop legitimate same-dish recipes."""
    rows = conn.execute(db_lib.sql(
        """
        SELECT m.recipe_id, m.data, dp.rank_score
        FROM master_recipes m
        LEFT JOIN dish_run_data_points dp
          ON dp.dish_name = :dish AND dp.url = m.url_normalized
        WHERE json_extract(m.data, '$._master.dish') = :dish
        -- Tiebreak on TRAFFIC when we have it, else insertion order. The authority
        -- score ties constantly (PA saturates), and `m.id` alone is only
        -- traffic-ordered WITHIN one harvest run — across runs each appends its
        -- own descending sequence, so 99 tied groups contradicted traffic order.
        -- NULLs last: SERP-sourced rows have no traffic and keep insertion order.
        ORDER BY dp.rank_score IS NULL, dp.rank_score DESC,
                 m.traffic IS NULL, m.traffic DESC, m.id
        """,
        # dish_key is the generated column for _master.dish (indexed).
        """
        SELECT m.recipe_id, m.data, dp.rank_score
        FROM master_recipes m
        LEFT JOIN dish_run_data_points dp
          ON dp.dish_name = %(dish)s AND dp.url = m.url_normalized
        WHERE m.dish_key = %(dish)s
        ORDER BY dp.rank_score DESC NULLS LAST, m.traffic DESC NULLS LAST, m.id
        """), {"dish": dish_name}).fetchall()
    out: list[dict] = []
    for rid, dj, rank_score in rows:
        if exclude_recipe_id and rid == exclude_recipe_id:
            continue
        try:
            d = json.loads(dj)
        except Exception:
            continue
        out.append(_master_result_row(d, rid, dish=dish_name, rank_score=rank_score))
        if len(out) >= want:
            break
    return out


@app.post("/recipes/similar-master")
def similar_master_recipes(request: Request, payload: dict = Body(...)):
    """Recommender: given a recipe (the one on screen — may be unsaved), return
    the curated MASTER recipes most like it. Two tiers:

      1. DISH-ANCHORED (preferred): if the recipe confidently matches a dish,
         return that dish's COHORT ordered by quality (rank_score). Exact
         membership answers 'show me better risottos' — no vector cutoff to drop
         legitimate same-dish recipes (the bug: a risotto query landed 0.894
         from the cluster and got dropped though 8 risottos sat right there).
      2. VECTOR fallback: no confident dish match → recipe→recipe KNN over
         recipes_master_vec, cutoff from config `similar_max_distance`.

    Body: {"recipe": {...}, "k": <optional int, default 8>}. Each result:
    recipe_id, name, dish, grade, rank_score, distance (null in dish mode),
    preview_image, bcc_url, source_url."""
    _require_signed_in(request)   # a paid model call; no check before 2026-12-19
    recipe = (payload or {}).get("recipe") or {}
    want = max(1, min(int((payload or {}).get("k") or 8), 25))
    from input.pipeline.embeddings import (
        compose_recipe_text, embed_text, find_best_dish_match, _l2_to_cosine_sim,
    )
    from input.pipeline import vector_store
    # Tier 2 cutoff. 0.95 admitted 0.7-1.4% of the corpus — always more than
    # `want`, so it never trimmed and the window padded to k with whatever was
    # next (a mussel query reached out to fries and moussaka at d~0.90). 0.86
    # is inert for a typical recipe (median 26 neighbours inside it) and only
    # bites in sparse regions, which is exactly where the padding was reaching.
    try:
        from input.pipeline import system_config as _cfg
        similar_max = float(_cfg.get_setting("similar_max_distance", 0.86))
    except Exception:
        similar_max = 0.86
    # Tier 1 confidence bar. The SAVE path rejects a dish match at L2 >
    # `dish_match_max_distance` (0.8 -> cosine 0.68) and stamps `_match.dish =
    # None`; this endpoint was using the looser DEFAULT_MATCH_THRESHOLD (cosine
    # 0.55 ~ L2 0.95) and so ANCHORED to dishes the save path had already
    # thrown out — three mussel recipes anchored to Moussaka / Coquilles Saint
    # Jacques at 0.55-0.59 and returned those cohorts whole (Tier 1 applies no
    # distance cutoff by design). One question, one bar: derive it from the
    # same setting so the two paths cannot drift apart again.
    try:
        from input.pipeline import system_config as _cfg2
        _dish_max_l2 = float(_cfg2.get_setting("dish_match_max_distance", 0.8))
    except Exception:
        _dish_max_l2 = 0.8
    dish_min_conf = _l2_to_cosine_sim(_dish_max_l2)

    try:
        with _db() as conn:
            vector_store.enable_vec(conn)

            # --- Tier 1: dish-anchored -------------------------------------
            dish_match = None
            try:
                dish_match = find_best_dish_match(conn, recipe,
                                                  threshold=dish_min_conf)
            except Exception as e:
                print(f"[SIMILAR] dish-match skipped: {e}")
            if dish_match and dish_match.get("dish_name"):
                cohort = _dish_cohort_ranked(conn, dish_match["dish_name"], want,
                                             exclude_recipe_id=recipe.get("recipe_id"))
                if cohort:
                    print(f"[SIMILAR] {recipe.get('name','')!r} -> dish-anchored "
                          f"{dish_match['dish_name']!r} ({len(cohort)} cohort, "
                          f"conf={dish_match.get('confidence'):.3f})")
                    return {
                        "query_name": recipe.get("name") or "",
                        "mode": "dish",
                        "dish": dish_match["dish_name"],
                        "match_confidence": round(dish_match.get("confidence") or 0, 3),
                        "considered": len(cohort), "shown": len(cohort),
                        "results": cohort,
                    }

            # --- Tier 2: vector fallback -----------------------------------
            txt = compose_recipe_text(recipe)
            if not txt.strip():
                return {"query_name": recipe.get("name") or "", "mode": "vector",
                        "results": [], "considered": 0, "shown": 0}
            qvec = embed_text(txt)
            raw = vector_store.find_similar_master_recipes(conn, qvec, k=max(want * 4, 20))
            near = [r for r in raw if r["distance"] <= similar_max]
            # Drop the query recipe itself. Once a recipe is promoted to master
            # it sits in the index, and "recipes like this" would spend its top
            # slot recommending you the thing you are looking at. recipe_id does
            # NOT catch it — the master copy is a separate row with its own uuid
            # — so match on the source URL, which both carry.
            self_url = ""
            try:
                from input.pipeline.url_utils import normalize_url
                self_url = normalize_url(
                    ((recipe.get("_source") or {}).get("originalUrl") or "").strip())
            except Exception:
                self_url = ""
            results: list[dict] = []
            for r in near:
                row = conn.execute(
                    "SELECT recipe_id, data, url_normalized FROM master_recipes WHERE id = ?",
                    (r["id"],)).fetchone()
                if not row:
                    continue
                rid, dj, urln = row
                if self_url and urln and urln == self_url:
                    continue
                try:
                    d = json.loads(dj)
                except Exception:
                    continue
                dish = (d.get("_master") or {}).get("dish")
                rs = conn.execute(
                    "SELECT rank_score FROM dish_run_data_points WHERE dish_name = ? AND url = ?",
                    (dish, urln)).fetchone() if dish else None
                results.append(_master_result_row(
                    d, rid, dish=dish,
                    rank_score=(rs[0] if rs and rs[0] is not None else None),
                    distance=r["distance"]))
            # Two-stage, same shape as the harvest: SIMILARITY SELECTS the pool
            # (the <= similar_max cutoff above), the OU/power BLEND RANKS within
            # it — "show me the BEST recipes like this", not the most
            # numerically adjacent. Sorting by distance first is the tie-break:
            # rank_by_blend's sort is stable, so candidates that share a blend
            # score (notably the unmeasured, which all land on 0.0) stay in
            # closest-first order.
            # ORDER BY SIMILARITY. Deliberately NOT by quality, after two tries
            # that were wrong in the same way (curator, 2026-08-06).
            #
            # MASTER MEMBERSHIP IS ALREADY THE QUALITY STAGE. Every row here
            # survived harvest selection and curation, so re-ranking them on
            # authority charges a second toll on a signal the pool has already
            # applied — and it demotes whatever is merely unscored (5.3% carry
            # no grade, 0.5% no ouScore) for a missing measurement rather than
            # a bad one ([[feedback_absent_not_zero]]). Ranking on the blend put
            # Sole Meuniere above a near-identical moules mariniere at d=0.26;
            # blend*cosine fixed that case but kept the same flaw underneath.
            # Curator: "i'd rather see mussel recipes than sole regardless of
            # rank".
            #
            # So similarity is the only ordering the pool has not already
            # expressed. Quality is SHOWN, not sorted on: `grade` (94.7%
            # populated, A+..D-) rides in the response and the form renders it,
            # letting the reader judge instead of the ranker deciding for them.
            for r in results:
                dist = r.get("distance")
                r["similarity"] = round(
                    _l2_to_cosine_sim(dist), 4) if isinstance(dist, (int, float)) else None
            results.sort(key=lambda x: x["distance"])
            results = results[:want]
            print(f"[SIMILAR] {recipe.get('name','')!r} -> vector {len(results)} shown "
                  f"(of {len(near)} within {similar_max}, {len(raw)} scanned)")
            return {
                "query_name": recipe.get("name") or "", "mode": "vector",
                "considered": len(near), "shown": len(results), "results": results,
            }
    except Exception as e:
        print(f"[ERROR] similar_master_recipes failed: {e}")
        raise HTTPException(status_code=500, detail=f"Similar lookup failed: {e}") from e


# --- Ingredient synonym dictionary (ACD) -------------------------------------
@app.get("/ingredient-synonyms")
def list_ingredient_synonyms():
    """All synonym groups for the a/c/d editor, plus the alias-type vocab."""
    from input.pipeline import ingredients_lib
    with _db() as conn:
        ingredients_lib.ensure_ingredient_synonyms_table(conn)
        return {"groups": ingredients_lib.list_groups(conn),
                "alias_types": list(ingredients_lib.ALIAS_TYPES)}


@app.post("/ingredient-synonyms")
def upsert_ingredient_synonym(payload: dict = Body(...)):
    """Create/replace a canonical group. Body: {canonical, synonyms:[{alias,type}|str],
    category?, note?}. Reloads the cached map so embed-time normalize() is live."""
    from input.pipeline import ingredients_lib
    canon = (payload or {}).get("canonical")
    if not canon or not str(canon).strip():
        raise HTTPException(status_code=400, detail="canonical is required")
    with _db() as conn:
        ingredients_lib.ensure_ingredient_synonyms_table(conn)
        try:
            g = ingredients_lib.upsert_group(
                conn, canon, payload.get("synonyms") or [],
                payload.get("category"), payload.get("note"))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        ingredients_lib.load_map(conn)  # refresh the in-process cache
    return g


@app.delete("/ingredient-synonyms/{canonical}")
def delete_ingredient_synonym(canonical: str):
    from input.pipeline import ingredients_lib
    with _db() as conn:
        ingredients_lib.ensure_ingredient_synonyms_table(conn)
        ok = ingredients_lib.delete_group(conn, canonical)
        ingredients_lib.load_map(conn)
    if not ok:
        raise HTTPException(status_code=404, detail="canonical not found")
    return {"deleted": canonical}


@app.post("/ingredient-synonyms/normalize")
def normalize_ingredient_preview(payload: dict = Body(...)):
    """Preview: what does a term normalize to right now? (editor test box)."""
    from input.pipeline import ingredients_lib
    term = (payload or {}).get("term") or ""
    return {"term": term, "canonical": ingredients_lib.normalize(term)}


# Claim a recipe — fast in-DB copy from wherever it lives (master or
# another user) into the target user's personal collection. Pure SQL,
# no LLM, no re-extract. Use cases:
#   - User browses /r/<master-id>, wants their own editable copy.
#   - Eventually: user-to-user sharing.
#
# Security stub: target_user_id must be non-zero (can't claim INTO master
# — that's a curator-only operation). Source must exist somewhere. No
# per-user ACL yet — same "knowing the UUID == access" model the GET
# endpoint uses. When the users layer lands, this is one of the places
# that needs a real check ("can target_user_id see source?").
@app.post("/recipes/{recipe_id}/claim")
def claim_recipe(recipe_id: str, request: Request, target_user_id: int = Form(...)):
    if target_user_id == 0:
        raise HTTPException(status_code=403,
                            detail="Cannot claim into master collection")
    _require_owner(request, target_user_id)   # copies INTO that account
    if target_user_id < 0:
        raise HTTPException(status_code=400, detail="target_user_id must be positive")

    source_owner = _find_recipe_owner(recipe_id)
    if source_owner is None:
        raise HTTPException(status_code=404, detail="Source recipe not found")

    source_table = _recipes_table_for(source_owner)
    target_table = _recipes_table_for(target_user_id)

    new_recipe_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _db() as conn:
            row = conn.execute(
                f"SELECT data, url_normalized FROM {source_table} WHERE recipe_id = ?",
                (recipe_id,),
            ).fetchone()
            if not row:
                # Should not happen (we just found the owner) but be defensive.
                raise HTTPException(status_code=404, detail="Source recipe vanished")

            source_data = json.loads(row[0])
            # Use static_subset to filter to platonic fields only — drops
            # the source row's id/user_id/_access/current_status/claim-
            # provenance/affiliateUrl/etc. The static subset INCLUDES the
            # LLM enrichment (provenance/classification/editorial) so the
            # claimer inherits "pay-once" enrichment from master. See
            # recipe_model.STATIC_TOP_LEVEL_FIELDS for the full split.
            data = static_subset(source_data)
            # Mint fresh per-row identity for the target user.
            data["id"] = new_recipe_id
            # Stamp claim provenance INSIDE _source so the UI can show
            # "claimed from master / from user N at <time>" without a
            # separate join. Layered on top of the static subset's
            # _source (which kept originalUrl/origin/type).
            source_block = data.get("_source") or {}
            source_block["claimedFrom"] = (
                "master" if source_owner == 0 else f"user:{source_owner}"
            )
            source_block["claimedAt"] = now
            source_block["claimedFromRecipeId"] = recipe_id
            data["_source"] = source_block

            # "Copy not subscription" — claimed rows are detached from
            # the source URL. We INTENTIONALLY leave url_normalized
            # blank so:
            #   - the daily cache-refresh's drift-stamp query (which
            #     scopes to url_normalized) cannot touch claimed rows;
            #   - the save endpoint's (url_normalized, user_id) dedup
            #     cannot adopt the claimed row when the user later does
            #     a fresh re-extract of the same URL — preserving the
            #     claimer's edits.
            # `_source.originalUrl` stays inside the data blob for
            # display ("claimed from allrecipes.com/..."); it's just no
            # longer the row's identity hook.

            # Re-claim short-circuit: if this user already claimed this
            # exact source recipe before, return their existing copy
            # rather than minting a parallel row. Keyed on the source
            # recipe_id (not URL) so it works under the no-url-link
            # model. JSON-extract on `_source.claimedFromRecipeId`.
            existing = conn.execute(db_lib.sql(
                f"SELECT recipe_id FROM {target_table} "
                f"WHERE user_id = ? "
                f"AND json_extract(data, '$._source.claimedFromRecipeId') = ? "
                f"LIMIT 1",
                # ->> yields text; the id is compared as text either way.
                f"SELECT recipe_id FROM {target_table} "
                f"WHERE user_id = %s "
                f"AND data #>> '{{_source,claimedFromRecipeId}}' = %s::text "
                f"LIMIT 1"),
                (target_user_id, recipe_id),
            ).fetchone()
            if existing:
                print(f"[CLAIM] Re-claim short-circuit: user {target_user_id} "
                      f"already has {existing[0]} from source {recipe_id}")
                return {
                    "recipe_id": existing[0],
                    "url": f"/r/{existing[0]}",
                    "adopted_existing": True,
                }

            conn.execute(
                f"INSERT INTO {target_table} "
                f"(recipe_id, user_id, data, url_normalized, source_changed_at, created_at, updated_at) "
                f"VALUES (?, ?, ?, ?, NULL, ?, ?)",
                (new_recipe_id, target_user_id, json.dumps(data, indent=2),
                 "", now, now),  # url_normalized="" — detached, see comment above
            )
            print(f"[CLAIM] {source_table}/{recipe_id} -> "
                  f"{target_table}/{new_recipe_id} (user {target_user_id})")
            return {
                "recipe_id": new_recipe_id,
                "url": f"/r/{new_recipe_id}",
                "adopted_existing": False,
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] claim_recipe({recipe_id} -> user {target_user_id}) failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Claim failed: {e}") from e
# === Image generation ===
# Per-recipe dish image generation (image_gen_openai -> llm.images). Live form path:
#   POST /recipes/<id>/generate-image  (optional ?quality=hd&size=...)
# Loads recipe, calls generate_dish_image, saves to forms/generated/
# <recipe_id>.jpg, returns the served URL. The form's "Generate dish
# image" button posts here and stores the returned URL in the recipe's
# image[0] on the next save.
# Fetch an image from an external URL and save it locally — "co-opt
# the source image" so the recipe is permanently independent of
# whether the source site changes / deletes the image. Same target
# directory as /images uploads (forms/generated/upload_<uuid>.<ext>).
#
# Protections:
#   - URL scheme must be http(s); other schemes rejected
#   - Refuses obvious internal-network hostnames (SSRF mitigation)
#   - Content-Type must be image/*
#   - Max size 50 MB (streaming download checks as bytes arrive)
#   - 30s total timeout
@app.post("/images/fetch")
async def fetch_image_from_url(request: Request):
    """Body: {url: "https://..."}. Returns {url, bytes, source_url}."""
    _require_signed_in(request)
    try:
        body = await request.json()
    except Exception:
        # `from None` deliberately: the JSON decode error names a byte offset the
        # caller cannot act on, and "JSON body required" is the whole message.
        raise HTTPException(status_code=400, detail="JSON body required") from None
    source_url = ((body or {}).get("url") or "").strip()
    if not source_url:
        raise HTTPException(status_code=400, detail="`url` is required")
    if not (source_url.startswith("http://") or source_url.startswith("https://")):
        raise HTTPException(status_code=400,
                            detail="URL must be http(s)://")
    # THE SERVER FETCHES AN ADDRESS A PERSON TYPED, so it goes through linkkit's
    # Fetcher: every address a name resolves to is checked, the connection is
    # made to the checked address, and each redirect hop is checked again.
    # Until 2026-12-19 this was a list of hostname prefixes checked once, which
    # a redirect, a name resolving to 127.0.0.1, or a decimal IP walked past.
    MAX_BYTES = 50 * 1024 * 1024  # 50 MB
    # PREFER THE FULL-SIZE ORIGINAL. Publishers routinely advertise a resize
    # derivative as their canonical image — m.xiachufang.com puts
    # `..._1080w_1920h.jpg?imageView2/1/w/300/h/200/q/75` in its own JSON-LD
    # Recipe.image, so taking the URL at face value banks a 300x200 postage
    # stamp of a picture whose filename states the real dimensions. The strip
    # lives HERE rather than in the bookmarklet so there is one implementation,
    # on the machine with the good connection.
    _fetch_url = source_url
    try:
        from input.pipeline.image_pipeline import _full_size_variant
        _full = _full_size_variant(source_url)
    except Exception:
        _full = None

    from linkkit.fetch import Fetcher, FetchRefused

    def _get(u):
        f = Fetcher(deadline_s=30.0, read_timeout=30.0, wayback=False)
        try:
            got = f.get(u, cap=MAX_BYTES + 1, accept="image/*,*/*;q=0.5")
        finally:
            f.close()
        if not (200 <= got.status < 300):
            raise RuntimeError(f"HTTP {got.status}")
        return got

    def _fetch_both():
        if _full and _full != source_url:
            try:
                got = _get(_full)
                print(f"[IMAGES] full-size original used: {_full[:90]}")
                return got, _full
            except FetchRefused:
                raise
            except Exception as e:
                print(f"[IMAGES] full-size probe failed ({type(e).__name__}); "
                      f"using the URL as given")
        return _get(source_url), source_url

    from starlette.concurrency import run_in_threadpool
    try:
        resp, _fetch_url = await run_in_threadpool(_fetch_both)
    except FetchRefused as e:
        raise HTTPException(status_code=400, detail=f"That address can't be fetched: {e}") from None
    except Exception as e:
        # linkkit refuses a private address at connect time (after DNS), which
        # arrives as a ConnectError: still the caller's address, so a 400.
        if "is not a public address" in str(e):
            raise HTTPException(status_code=400,
                                detail="That address can't be fetched: it is not a public address.") from None
        raise HTTPException(status_code=502,
                            detail=f"Source fetch failed: {type(e).__name__}: {e}") from None

    content_type = resp.content_type
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=400,
                            detail=f"Source URL didn't return an image (content-type: {content_type or 'unknown'})")
    # Map content-type to file extension. Same vocabulary as /images.
    ext_by_mime = {
        "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/pjpeg": ".jpg",
        "image/png":  ".png", "image/webp": ".webp", "image/gif": ".gif",
        "image/heic": ".heic", "image/heif": ".heif",
    }
    ext = ext_by_mime.get(content_type, ".jpg")

    # The Fetcher caps the body as it arrives (one byte over the cap = too big).
    buf = resp.body
    if len(buf) > MAX_BYTES or resp.truncated:
        raise HTTPException(status_code=413,
                            detail=f"Source image exceeds {MAX_BYTES // (1024*1024)} MB cap"
                                   if len(buf) > MAX_BYTES else
                                   "Source image did not arrive in time")
    if not buf:
        raise HTTPException(status_code=502, detail="Source returned 0 bytes")

    # Phase 1: standardize the fetched bytes (config-driven resize/format/EXIF
    # strip) + capture imageMeta + log. Localizing here is the coopt-to-local
    # step — a pasted/typed URL becomes a permanent, right-sized local JPEG we
    # own (no hotlink). Pillow failure → fall back to storing the raw bytes.
    from input.pipeline.image_pipeline import standardize_and_meta
    processed, meta = standardize_and_meta(bytes(buf), source_url=source_url, localized=True)
    # Through the store (2026-10-01): the bucket when S3 is on, generated/ when
    # it is not. These routes wrote straight to GENERATED_DIR before, so a hero
    # uploaded from the form stayed on this disk whatever the store said.
    from input.pipeline.image_store import get_image_store as _store
    if processed:
        # The extension follows what was actually encoded (WebP since 2026-09-30).
        filename = f"upload_{uuid.uuid4()}.{meta.get('format') or 'webp'}"
        url = _store().put(f"heroes/{filename}", processed,
                           content_type=f"image/{meta.get('format') or 'webp'}")
    else:
        filename = f"upload_{uuid.uuid4()}{ext}"
        url = _store().put(f"heroes/{filename}", bytes(buf))
    print(f"[IMGFETCH] {source_url} -> {url} | imageMeta={meta}")
    return {"url": url, "bytes": meta.get("bytes", len(buf)),
            "source_url": source_url, "imageMeta": meta}


# Upload a user-supplied image (drag/drop/paste/picker from the form's
# hero-image area). Saves to forms/generated/upload_<uuid>.<ext> and
# returns the URL. The same `/generated/` mount serves both AI-generated
# and uploaded images — single static directory, single mount point.
# User-uploaded files are prefixed `upload_` to keep them visually
# distinct from the AI-generated `<recipe_id>.jpg` files in the directory
# listing.
@app.post("/images")
async def upload_image(request: Request, image: UploadFile = File(...)):
    _require_signed_in(request)           # storage is spent for someone
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")
    # Map content_type to a reasonable extension. Pillow could sniff
    # this from bytes but the content_type the browser provides is
    # accurate enough for the common cases (jpeg, png, webp, gif).
    ext_by_mime = {
        "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/pjpeg": ".jpg",
        "image/png":  ".png", "image/webp": ".webp", "image/gif": ".gif",
        "image/heic": ".heic", "image/heif": ".heif",
    }
    ext = ext_by_mime.get(image.content_type.lower())
    if not ext:
        # Fall back to whatever extension the browser claimed; refuse
        # anything that didn't come with an extension we recognize.
        from pathlib import PurePosixPath
        suffix = PurePosixPath(image.filename or "").suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}:
            ext = suffix
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported image type: {image.content_type}",
            )
    content = await image.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty image upload")
    # Phase 1: standardize (config-driven resize/format/EXIF strip) + imageMeta
    # + log. Pillow failure → fall back to storing the raw upload unchanged.
    from input.pipeline.image_pipeline import standardize_and_meta
    processed, meta = standardize_and_meta(content, source_url=None, localized=True)
    from input.pipeline.image_store import get_image_store as _store
    if processed:
        filename = f"upload_{uuid.uuid4()}.{meta.get('format') or 'webp'}"
        url = _store().put(f"heroes/{filename}", processed,
                           content_type=f"image/{meta.get('format') or 'webp'}")
    else:
        filename = f"upload_{uuid.uuid4()}{ext}"
        url = _store().put(f"heroes/{filename}", content)
    print(f"[IMGUP] {url} | imageMeta={meta}")
    return {"url": url, "bytes": meta.get("bytes", len(content)), "imageMeta": meta}


@app.post("/recipes/{recipe_id}/generate-image")
async def generate_recipe_image_endpoint(
    recipe_id: str,
    request: Request,
    quality: Optional[str] = None,
    size: Optional[str] = None,
    orientation: Optional[str] = None,
):
    # Lazy import — pulls openai client construction only when used.
    from image_gen_openai import (
        generate_dish_image, _build_dish_prompt, moderate_text, TWEAK_MAX_CHARS,
    )

    # Optional JSON body: {extra_prompt?: str}. User-supplied override
    # text appended to the auto-built prompt before generation.
    extra_prompt = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            extra_prompt = (body.get("extra_prompt") or "").strip()
    except Exception:
        pass  # no body, or malformed — treat as empty

    # Guard the ONLY user-controlled text in the prompt (the auto-built body is
    # derived from the recipe, which is trusted). (1) length cap, (2) OpenAI
    # moderation pre-check — reject before we pay for generation. The image model
    # also moderates the final prompt as a backstop.
    if extra_prompt:
        if len(extra_prompt) > TWEAK_MAX_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"Tweak is too long ({len(extra_prompt)} chars; max {TWEAK_MAX_CHARS}). "
                       f"Keep it to a short styling note.",
            )
        flagged, cats = moderate_text(extra_prompt)
        if flagged:
            print(f"[IMGGEN] tweak rejected by moderation ({cats}): {extra_prompt!r}")
            raise HTTPException(
                status_code=400,
                detail="That tweak was flagged by the content filter. "
                       "Keep it to dish-styling notes (ingredients, plating, lighting).",
            )

    owner = _find_recipe_owner(recipe_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Recipe not found")
    # It writes the picture onto the recipe and pays for it: the owner (or a
    # curator for the curated collection) only. No check before 2026-12-19.
    if owner == 0:
        _require_perm(request, "edit_master")
    else:
        _require_owner(request, owner)
    table = _recipes_table_for(owner)
    with _db() as conn:
        row = conn.execute(
            f"SELECT data FROM {table} WHERE recipe_id = ?",
            (recipe_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Recipe not found")

    try:
        recipe_dict = json.loads(row[0])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Recipe data unreadable: {e}") from e
    name = (recipe_dict.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400,
                            detail="Recipe needs a name before generating an image")

    # Pre-build the prompt so we can log + return it for transparency.
    # generate_dish_image internally calls _build_dish_prompt with the
    # same recipe dict + extra_prompt, so this is purely so the response
    # includes it.
    prompt = _build_dish_prompt(recipe_dict, extra_prompt=extra_prompt)
    print(f"[IMGGEN] {recipe_id} ({owner=}, {quality=}, {size=}, {orientation=}, "
          f"extra_prompt={extra_prompt!r}) name={name!r}")
    print(f"[IMGGEN] prompt: {prompt}")

    try:
        t0 = time.perf_counter()
        img_bytes = generate_dish_image(
            recipe_dict,
            quality=quality, size=size, orientation=orientation,
            extra_prompt=extra_prompt,
        )
        dt_ms = int((time.perf_counter() - t0) * 1000)
    except Exception as e:
        msg = str(e)
        print(f"[IMGGEN] FAILED {recipe_id}: {type(e).__name__}: {e}")
        # The image model's OWN safety system can reject a prompt — including at the
        # OUTPUT stage, after our text pre-check passes. Surface that as a clean
        # 400 with a friendly message, NOT a 5xx: Cloudflare replaces an origin
        # 5xx with its own HTML error page, which the form can't parse → the
        # "Generate failed: {}" the user saw.
        if any(s in msg for s in ("moderation_blocked", "safety system",
                                  "safety_violations", "content_policy")):
            raise HTTPException(
                status_code=400,
                detail="That image request was blocked by the content filter. "
                       "Keep the tweak to dish-styling notes (ingredients, plating, lighting).",
            ) from e
        # A retired model id (gpt-image-1 died 2026-10-23 and nobody heard for two
        # weeks). Same 400-not-5xx reasoning as above so the words reach the form,
        # and the words say WHERE the fix is: a setting, not code.
        if ("does not exist" in msg or "model_not_found" in msg
                or ("invalid_value" in msg and "'model'" in msg)):
            from image_gen_openai import image_model as _img_model
            raise HTTPException(
                status_code=400,
                detail=f"The image model '{_img_model()}' is no longer available. An admin can "
                       f"change it under System settings → Images → Image generation model.",
            ) from e
        raise HTTPException(status_code=500,
                            detail=f"Image generation failed: {type(e).__name__}: {e}") from e

    # process_thumbnail (inside generate_*) encodes WebP since 2026-09-30; the
    # raw fallback is PNG from the image model. Name the file by what it holds.
    from input.pipeline.image_pipeline import THUMB_EXT as _text
    _ext = _text if img_bytes[:4] == b"RIFF" else (".png" if img_bytes[:8] == bytes.fromhex("89504e470d0a1a0a") else ".jpg")
    from input.pipeline.image_store import get_image_store as _store
    _ctype = {".webp": "image/webp", ".png": "image/png"}.get(_ext, "image/jpeg")
    # The key carries a stamp: the same recipe can be regenerated, and an
    # immutable-cached address must not quietly hold different bytes.
    url = _store().put(f"ai/{recipe_id}-{int(time.time())}{_ext}", img_bytes, content_type=_ctype)
    print(f"[IMGGEN] OK {recipe_id} -> {url} ({len(img_bytes)} bytes, {dt_ms}ms)")
    return {
        "url": url,
        "bytes": len(img_bytes),
        "elapsed_ms": dt_ms,
        "prompt": prompt,
    }


# === Users (test scaffold) ===
# Stub login surface. Backs the /forms/users.html picker page. Returns
# everything in the users table — the UI is the place to filter, not
# the API (so a future admin view can use the same endpoint). Ghost
# integration replaces these with a wrapper around the Members API;
# the column shape is already Ghost-compatible (see init_db users
# section), so callers don't have to change.
# ---- The recipe list's search defaults ----------------------------------
# What Clear in the editor's search box resets every field to. Two records:
# the user's own (users.search_defaults) over the system's (system_config
# search_default_sort / search_default_source); fields the user never set
# fall through. The box reads the MERGED record and nothing else.
SEARCH_DEFAULT_FIELDS = ("sort", "source", "chapter", "cuisine", "ethnicity", "domain")


def _system_search_defaults() -> dict:
    from input.pipeline.system_config import get_setting
    d = {k: "" for k in SEARCH_DEFAULT_FIELDS}
    sort = str(get_setting("search_default_sort", DEFAULT_SORT) or DEFAULT_SORT)
    d["sort"] = sort if sort in SORT_SQL else DEFAULT_SORT
    src = str(get_setting("search_default_source", "") or "")
    d["source"] = src if src in SOURCE_CLASSES else ""
    return d


def _clean_search_defaults(raw) -> Optional[dict]:
    """Validate a user's search defaults. None (or an object with nothing set)
    means nothing stored: the user inherits the system's."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="search_defaults must be an object or null")
    out: dict = {}
    for k, v in raw.items():
        if k not in SEARCH_DEFAULT_FIELDS:
            raise HTTPException(status_code=400,
                                detail=f"unknown search default {k!r}; allowed: {list(SEARCH_DEFAULT_FIELDS)}")
        v = ("" if v is None else str(v)).strip()
        if k == "sort" and v and v not in SORT_SQL:
            raise HTTPException(status_code=400, detail=f"unknown sort {v!r}; allowed: {list(SORT_SQL)}")
        if k == "source" and v and v not in SOURCE_CLASSES:
            raise HTTPException(status_code=400, detail=f"unknown source {v!r}; allowed: {list(SOURCE_CLASSES)}")
        if v:
            out[k] = v
    return out or None


def _parse_search_defaults_col(raw) -> Optional[dict]:
    if not raw:
        return None
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) and d else None
    except (TypeError, ValueError):
        return None


def _user_search_defaults(conn, user_id: int) -> Optional[dict]:
    row = conn.execute("SELECT search_defaults FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        d = json.loads(row[0])
        return d if isinstance(d, dict) and d else None
    except (TypeError, ValueError):
        return None


@app.get("/search-defaults")
def get_search_defaults(request: Request, user_id: int = PLACEHOLDER_USER_ID):
    """The merged defaults the recipe editor's Clear resets to, plus both
    records it was merged from and the keys a default may take. Someone else's
    record is not read: a caller who is not that user gets the system defaults."""
    system = _system_search_defaults()
    user = None
    caller = _resolve_caller(request)
    if not caller or (int(caller.get("user_id", -1)) != int(user_id)
                      and not auth_lib.can(caller, "admin_ui")):
        user_id = -1                      # matches no record
    try:
        with _db() as conn:
            user = _user_search_defaults(conn, user_id)
    except Exception as e:
        print(f"[SEARCH] search-defaults: user record unreadable for {user_id}: {e}")
    effective = dict(system)
    effective.update({k: v for k, v in (user or {}).items() if k in SEARCH_DEFAULT_FIELDS and v})
    effective["q"] = ""
    return {"user_id": user_id, "user": user, "system": system, "effective": effective,
            "sorts": list(SORT_SQL.keys()), "sources": list(SOURCE_CLASSES)}


@app.get("/users")
def list_users(request: Request):
    """Accounts. manage_users sees every account; anyone else signed in sees only
    their own record (the store picker then offers just themselves). Until
    2026-12-19 this had no check at all and listed every member's email address
    to anyone on the internet."""
    caller = _resolve_caller(request)
    if caller is None:
        raise HTTPException(status_code=401,
                            detail="Your session has expired or you are not signed in. "
                                   "Sign in again to continue.")
    only = None if auth_lib.can(caller, "manage_users") else int(caller["user_id"])
    try:
        with _db() as conn:
            auth_lib.ensure_password_column(conn)
            auth_lib.ensure_email_verification_columns(conn)
            rows = conn.execute(
                "SELECT user_id, ghost_uuid, email, name, status, "
                "subscription_tier, role, created_at, updated_at, password_hash, "
                "COALESCE(email_verified, 0), email_verified_at, search_defaults "
                "FROM users " + ("WHERE user_id = ? " if only is not None else "")
                + "ORDER BY user_id", ((only,) if only is not None else ())
            ).fetchall()
            return [
                {
                    "user_id": r[0],
                    "ghost_uuid": r[1],
                    "email": r[2],
                    "name": r[3],
                    "status": r[4],
                    "subscription_tier": r[5],
                    "role": r[6] or "member",
                    "created_at": r[7],
                    "updated_at": r[8],
                    # Presence flag only — never the hash. Device keys live in
                    # user_api_keys and are read via /users/{id}/api-keys.
                    "has_password": bool(r[9]),
                    # Claimed vs proven. Every account predating mail reads
                    # false, which is accurate rather than a problem to fix.
                    "email_verified": bool(r[10]),
                    "email_verified_at": r[11],
                    "search_defaults": _parse_search_defaults_col(r[12]),
                }
                for r in rows
            ]
    except Exception as e:
        print(f"[ERROR] list_users failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# === Auth (pre-Ghost stub) ===
# Identifies the caller via the X-Self-User-Id header that
# library-shell.js auto-attaches from localStorage's app:self_user_id.
# Pre-Ghost this trusts the client header; post-Ghost the resolver
# swaps to validating a session JWT. Either way, callers get back the
# same shape: {user, permissions, is_staff}.
from input.pipeline import auth as auth_lib  # noqa: E402
from input.pipeline import mailer  # noqa: E402
from input.pipeline import mail_messages  # noqa: E402
from html import escape as html_escape  # noqa: E402


def _resolve_caller(request: Request) -> Optional[dict]:
    """Return the user dict for the caller, or None if no/invalid
    self-user-id header. Helper for endpoints that need to know who's
    calling.

    uid 0 (Master/curator) ALSO requires a valid X-Master-Token — see
    input/pipeline/auth.py. The header by itself used to be enough, which on a
    public hostname was a complete admin bypass."""
    header = request.headers.get("x-self-user-id")
    master_token = request.headers.get("x-master-token")
    # Bookmarklets run on a publisher's page with no session, so they carry a
    # per-user API key instead. A valid key outranks the self-id header — it is
    # authentication rather than a claim.
    api_key = (request.headers.get("x-bcc-key")
               or _bearer_key(request.headers.get("authorization")))
    session_token = request.headers.get("x-session-token")
    with _db() as conn:
        return auth_lib.resolve_user(conn, header, master_token, api_key,
                                     session_token)


def _bearer_key(authorization: Optional[str]) -> Optional[str]:
    """Accept `Authorization: Bearer bcc_…` as well as X-BCC-Key — some fetch
    wrappers and proxies strip unknown X- headers."""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _require_self_or_perm(request: Request, user_id: int, perm: str) -> dict:
    """Allow a caller acting on their OWN record, else demand `perm`.

    Customers can see their own user record and mint their own bookmarklet key
    from it; only staff with `perm` may touch anyone else's. Without the
    self-clause this would be manage_users-only and no customer could ever
    generate a bookmarklet."""
    user = _resolve_caller(request)
    if user and int(user.get("user_id", -1)) == int(user_id):
        return user
    return _require_perm(request, perm)


def _require_owner(request: Request, user_id: int) -> dict:
    """The caller may act on `user_id`'s own data: it is them, or unlocked staff
    with admin_ui (the store picker lets a curator open a member's recipes).

    Until 2026-12-19 these endpoints trusted `?user_id=` outright, so anyone on
    the internet could list, save into or delete any member's recipes and menus
    by changing one number. user_id 0 (the curated collection) resolves only
    with the master token, so "it is them" covers it too."""
    caller = _resolve_caller(request)
    if caller is None:
        raise HTTPException(
            status_code=401,
            detail="Your session has expired or you are not signed in. "
                   "Sign in again to continue.")
    if int(caller.get("user_id", -1)) == int(user_id) or auth_lib.can(caller, "admin_ui"):
        return caller
    raise HTTPException(status_code=403,
                        detail="That belongs to another account.")


def _require_signed_in(request: Request) -> dict:
    """Any signed-in caller. For endpoints that spend storage or money on the
    caller's behalf and have no owner of their own."""
    caller = _resolve_caller(request)
    if caller is None:
        raise HTTPException(
            status_code=401,
            detail="Your session has expired or you are not signed in. "
                   "Sign in again to continue.")
    return caller


# Guessing limits for every password / code check (2026-12-19). Was one
# per-address list shared by all auth endpoints: 8 failures from an address
# locked that whole address out for 15 minutes - the office is one address.
# Now authkit.SigninThrottle with two counters (OWASP/NIST: slow down, never
# hard-lock an account, or anyone who knows an email can lock its owner out):
#   per ACCOUNT  `signin_free_tries` failures (5), then each try waits longer:
#                `signin_backoff_base_s` (60 s) doubling to `signin_backoff_cap_s`
#                (15 min); failures older than an hour are forgotten; a success
#                clears it. Admin unlock and two-factor have their own account
#                keys ('unlock:5', '2fa:5'), so signing in again does not reset
#                guesses at the curator password.
#   per ADDRESS  `signin_per_address` failures (30) in 15 min across all
#                accounts - catches one machine spraying a password over many
#                accounts; high enough that the office never trips it.
# Every attempt is logged to auth_attempts and the last hour is replayed on
# startup, so a restart no longer resets the counters.
_SIGNIN_THROTTLE = None
_SIGNIN_LOCK = threading.Lock()
# A real scrypt hash of a random string: an unknown email is checked against it
# so that answer costs the same ~100 ms as a wrong password.
_DUMMY_HASH = auth_lib.hash_password(os.urandom(16).hex())


def _signin_throttle():
    global _SIGNIN_THROTTLE
    if _SIGNIN_THROTTLE is not None:
        return _SIGNIN_THROTTLE
    with _SIGNIN_LOCK:
        if _SIGNIN_THROTTLE is None:
            from authkit.throttle import SigninThrottle
            from input.pipeline.system_config import get_setting

            def _int(key, default):
                try:
                    return max(1, int(get_setting(key, default)))
                except Exception:
                    return default
            th = SigninThrottle(window_s=15 * 60,
                                max_per_address=_int("signin_per_address", 30),
                                email_free=_int("signin_free_tries", 5),
                                email_base_s=_int("signin_backoff_base_s", 60),
                                email_cap_s=_int("signin_backoff_cap_s", 15 * 60),
                                email_window_s=60 * 60)
            try:
                with _db() as conn:
                    auth_lib.ensure_auth_attempts(conn)
                    rows = auth_lib.recent_auth_attempts(conn, time.time() - 60 * 60)
                th.seed((r[0], r[1], r[2], bool(r[3])) for r in rows)
                print(f"[AUTH] sign-in limits loaded; replayed {len(rows)} attempts from the last hour")
            except Exception as e:
                print(f"[AUTH] WARNING: could not replay sign-in attempts ({e}); counters start empty")
            _SIGNIN_THROTTLE = th
    return _SIGNIN_THROTTLE


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "?") or "?"


def _attempt_gate(request: Request, account: str | None = None) -> None:
    """429 if this address or account must wait. Call BEFORE checking the
    password, so a blocked guess is never evaluated."""
    wait = _signin_throttle().retry_after(_client_ip(request), account)
    if wait:
        mins = max(1, -(-int(wait) // 60))
        print(f"[AUTH] throttled {account or '-'} from {_client_ip(request)} ({wait}s)")
        raise HTTPException(status_code=429,
                            detail=f"Too many attempts. Try again in {mins} minute{'s' if mins != 1 else ''}.",
                            headers={"Retry-After": str(int(wait))})


def _attempt_record(request: Request, kind: str, account: str | None,
                    user_id: int | None, ok: bool, detail: str = "") -> None:
    ip = _client_ip(request)
    th = _signin_throttle()
    if ok:
        th.succeeded(account)
    else:
        th.failed(ip, account)
    try:
        with _db() as conn:
            auth_lib.log_auth_attempt(conn, kind=kind, account=account, user_id=user_id,
                                      address=ip, ok=ok, detail=detail)
    except Exception as e:
        print(f"[AUTH] WARNING: attempt log write failed: {e}")


@app.post("/auth/master")
async def auth_master(request: Request):
    """Exchange the master password for a short-lived curator token.

    Body: {password}. Returns {token, expires_in} on success. The client stores
    the token and sends it as X-Master-Token alongside X-Self-User-Id: 0.

    Returns 503 when no password is configured — that is the fail-closed state,
    not an error to route around. Set one with: python set_master_password.py"""
    ip = _client_ip(request)
    _attempt_gate(request)
    if not auth_lib.master_password_configured():
        raise HTTPException(
            status_code=503,
            detail="No master password is configured on this instance. "
                   "Run: python set_master_password.py")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    password = (payload or {}).get("password") or ""
    code = str((payload or {}).get("code") or "").strip()
    # TWO-FACTOR (2026-12-19). The curator password is one factor; the second is
    # the code from the signed-in staff member's own authenticator app. So the
    # unlock needs a signed-in STAFF account with two-factor set up, and the log
    # names who unlocked. No fallback: without it, admin stays locked.
    caller = _resolve_caller(request)
    staff = caller is not None and caller.get("user_id") not in (None, 0) and \
        (caller.get("actual_role") or "member") in auth_lib.STAFF_ROLES
    if not staff:
        raise HTTPException(
            status_code=403,
            detail="Sign in with your own staff account first, then unlock admin. "
                   "(Unlocking needs your two-factor code.)")
    uid = int(caller["user_id"])
    acct = f"unlock:{uid}"
    _attempt_gate(request, acct)
    with _db() as conn:
        enrolled = auth_lib.totp_status(conn, uid)["enabled"]
    if not enrolled:
        raise HTTPException(
            status_code=403,
            detail="Set up two-factor sign-in first: menu → Two-factor sign-in. "
                   "Admin can't be unlocked without it.")
    if not auth_lib.verify_master_password(password):
        _attempt_record(request, "unlock", acct, uid, False, "password")
        print(f"[AUTH] master login FAILED (password) for user {uid} from {ip}")
        raise HTTPException(status_code=401, detail="Incorrect password or code.")
    with _db() as conn:
        how = auth_lib.totp_check(conn, uid, code)
    if not how:
        _attempt_record(request, "unlock", acct, uid, False, "code")
        print(f"[AUTH] master login FAILED (two-factor code) for user {uid} from {ip}")
        raise HTTPException(status_code=401, detail="Incorrect password or code.")
    token = auth_lib.mint_master_token()
    if not token:
        raise HTTPException(status_code=503, detail="Master token secret unavailable.")
    _attempt_record(request, "unlock", acct, uid, True, how)
    print(f"[AUTH] master login OK for user {uid} ({how}) from {ip}")
    if how == "recovery":
        with _db() as conn:
            left = auth_lib.totp_status(conn, uid)["recovery_left"]
        print(f"[AUTH] user {uid} used a recovery code; {left} left")
    resp = JSONResponse({"token": token, "expires_in": auth_lib.master_token_ttl()})
    # For page navigations on the admin host (log links, job streams), which
    # cannot carry the header. GET only; see _admin_host_staff_gate.
    resp.set_cookie(MASTER_COOKIE, token, max_age=auth_lib.master_token_ttl(),
                    httponly=True, samesite="strict",
                    secure=(request.url.scheme == "https"
                            or request.headers.get("x-forwarded-proto") == "https"))
    return resp


# --- Slowdown (tarpit) for heavy readers (2026-12-19) ---------------------------
# A person browsing makes a few data requests a minute; a script makes hundreds.
# Past `slowdown_free_per_min` data requests in the last 60 s, each further
# request from that account (or address, when anonymous) waits a little longer:
# `slowdown_step_ms` per request over, capped at `slowdown_max_ms`. A human never
# notices; a scraper slows to a crawl without being told it was caught. Staff
# are exempt. Registered BEFORE the members gate, so it runs just inside it and
# reads the caller that gate resolved (request.state.bcc_caller). The office
# addresses are on Cloudflare's IP Allow list, which skips Cloudflare's own rate
# limit; this one applies to everyone.
import asyncio as _asyncio
from collections import deque as _deque

_SLOW_PATHS = re.compile(r"^/(recipes|r/|dishes|book|chapters|cookbooks|collections|chefs|search)")
_SLOW_SKIP_EXT = re.compile(r"\.(jpe?g|png|webp|gif|svg|avif|ico)$", re.I)
_SLOW_HITS: dict = {}
_SLOW_CFG = {"at": 0.0, "free": 60, "step": 250, "max": 8000}
_SLOW_LOGGED: dict = {}


def _slow_cfg() -> dict:
    now = time.time()
    if now - _SLOW_CFG["at"] > 60:
        try:
            from input.pipeline.system_config import get_setting
            _SLOW_CFG.update(free=int(get_setting("slowdown_free_per_min", 60)),
                             step=int(get_setting("slowdown_step_ms", 250)),
                             max=int(get_setting("slowdown_max_ms", 8000)))
        except Exception as e:
            print(f"[SLOW] settings unreadable, keeping {_SLOW_CFG}: {e}")
        _SLOW_CFG["at"] = now
    return _SLOW_CFG


@app.middleware("http")
async def _slowdown(request: Request, call_next):
    path = request.url.path
    if (request.method == "OPTIONS" or not _SLOW_PATHS.match(path)
            or "/media/" in path or _SLOW_SKIP_EXT.search(path)):   # pictures in a grid are not reads
        return await call_next(request)
    caller = getattr(request.state, "bcc_caller", None)
    if caller is not None and auth_lib.is_staff(caller):
        return await call_next(request)
    key = (f"u{caller.get('user_id')}" if caller else
           "ip" + ((request.client.host if request.client else "?") or "?"))
    now = time.time()
    hits = _SLOW_HITS.setdefault(key, _deque())
    while hits and now - hits[0] > 60:
        hits.popleft()
    hits.append(now)
    if len(_SLOW_HITS) > 5000:                      # forget idle keys
        for k in [k for k, d in _SLOW_HITS.items() if not d or now - d[-1] > 60]:
            _SLOW_HITS.pop(k, None)
    cfg = _slow_cfg()
    over = len(hits) - cfg["free"]
    if over > 0:
        delay_ms = min(cfg["max"], over * cfg["step"])
        if now - _SLOW_LOGGED.get(key, 0) > 60:
            _SLOW_LOGGED[key] = now
            print(f"[SLOW] {key} at {len(hits)} data requests/min — delaying {delay_ms} ms ({request.url.path})")
        await _asyncio.sleep(delay_ms / 1000)
    return await call_next(request)


@app.middleware("http")
async def _members_only_gate(request: Request, call_next):
    """Controlled beta: a caller who is not signed in gets the members-only page
    (or a 401 for an API call), except for what signing in itself needs. See
    host_gate.anonymous_ok. Runs right after _served_host_gate (registered after it)."""
    if _host_gate.anonymous_ok(request.url.path, request.method):
        return await call_next(request)
    from starlette.concurrency import run_in_threadpool
    try:
        caller = await run_in_threadpool(_caller_or_cookie, request)
    except Exception as e:                # fail closed, and say why in the log
        print(f"[MEMBERGATE] caller lookup failed: {type(e).__name__}: {e}")
        caller = None
    if caller is not None:
        request.state.bcc_caller = caller     # the slowdown reads it; no second lookup
        return await call_next(request)
    ip = (request.client.host if request.client else "?") or "?"
    print(f"[MEMBERGATE] anonymous refused {request.method} {request.url.path} from {ip}")
    if "text/html" in (request.headers.get("accept") or ""):
        return HTMLResponse(_MEMBERS_ONLY_HTML, status_code=401)
    return JSONResponse({"detail": "Members only. Sign in to continue."}, status_code=401)


_HOST_OFF_HTML = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>Not in use</title>"
                  "<meta name='robots' content='noindex'></head><body style='font-family:system-ui;"
                  "max-width:32rem;margin:4rem auto;padding:0 1rem'><h1>This address is not in use</h1>"
                  "<p>Best Cooks Club lives at <a href='https://bestcooksclub.com/'>bestcooksclub.com</a>.</p>"
                  "</body></html>")


@app.middleware("http")
async def _served_host_gate(request: Request, call_next):
    """Only the hosts in host_gate.served_hosts answer; www.bestcooksclub.com
    redirects to the apex. Registered after the members gate, so it runs before
    it: a switched-off name never reaches any other check."""
    host = request.headers.get("host", "")
    target = _host_gate.redirect_target(host)
    if target:
        from starlette.responses import RedirectResponse
        q = ("?" + request.url.query) if request.url.query else ""
        return RedirectResponse(f"https://{target}{request.url.path}{q}", status_code=301)
    if _host_gate.host_served(host):
        return await call_next(request)
    print(f"[HOSTOFF] {host or '(no host)'} {request.method} {request.url.path}")
    if "text/html" in (request.headers.get("accept") or ""):
        return HTMLResponse(_HOST_OFF_HTML, status_code=404)
    return JSONResponse({"detail": "Not Found"}, status_code=404)


@app.post("/auth/session")
def auth_session(request: Request):
    """Trade header credentials for the navigation cookies (members signed in
    before the cookies existed; the shell calls this once per tab)."""
    caller = _resolve_caller(request)
    if caller is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    resp = JSONResponse({"ok": True, "user_id": caller.get("user_id")})
    tok = request.headers.get("x-session-token")
    if tok and auth_lib.verify_user_token(tok, int(caller.get("user_id", -1))):
        _set_session_cookie(resp, request, tok)
    mtok = request.headers.get("x-master-token")
    if auth_lib.verify_master_token(mtok):
        resp.set_cookie(MASTER_COOKIE, mtok, max_age=auth_lib.master_token_ttl(),
                        httponly=True, samesite="strict", secure=_cookie_secure(request))
    return resp


@app.delete("/auth/session")
def auth_session_end():
    """Sign out: drop both cookies (script cannot clear HttpOnly ones)."""
    resp = JSONResponse({"signed_out": True})
    resp.delete_cookie(SESSION_COOKIE)
    resp.delete_cookie(MASTER_COOKIE)
    return resp


# === Two-factor setup (any signed-in account; required for admin unlock) =====

def _require_own_session(request: Request) -> dict:
    """Signed in as a real account (not the master persona)."""
    caller = _resolve_caller(request)
    if caller is None or not caller.get("user_id"):
        raise HTTPException(status_code=401,
                            detail="Sign in with your own account to manage two-factor.")
    return caller


@app.get("/auth/2fa")
def two_factor_status(request: Request):
    caller = _require_own_session(request)
    with _db() as conn:
        return auth_lib.totp_status(conn, int(caller["user_id"]))


@app.post("/auth/2fa/setup")
async def two_factor_setup(request: Request):
    """Step 1: re-enter your account password (a borrowed session must not be
    able to bind its own phone), get a new secret for your authenticator app."""
    ip = _client_ip(request)
    caller = _require_own_session(request)
    uid = int(caller["user_id"])
    _attempt_gate(request, f"2fa:{uid}")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    with _db() as conn:
        if not auth_lib.verify_password((payload or {}).get("password") or "",
                                        auth_lib.user_password_hash(conn, uid)):
            _attempt_record(request, "2fa_setup", f"2fa:{uid}", uid, False, "password")
            print(f"[AUTH] two-factor setup: wrong password for user {uid} from {ip}")
            raise HTTPException(status_code=401, detail="Incorrect password.")
        out = auth_lib.totp_begin(conn, uid, caller.get("email") or f"user {uid}")
    if not out:
        raise HTTPException(status_code=503, detail="Token secret unavailable.")
    print(f"[AUTH] two-factor setup started for user {uid}")
    return out


@app.post("/auth/2fa/confirm")
async def two_factor_confirm(request: Request):
    """Step 2: the first code from the app turns it on. Returns the recovery
    codes - the only time they are ever shown."""
    caller = _require_own_session(request)
    uid = int(caller["user_id"])
    _attempt_gate(request, f"2fa:{uid}")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    with _db() as conn:
        codes = auth_lib.totp_confirm(conn, uid, str((payload or {}).get("code") or ""))
    if not codes:
        _attempt_record(request, "2fa_confirm", f"2fa:{uid}", uid, False, "code")
        raise HTTPException(status_code=401,
                            detail="That code didn't match. Check the phone's clock and try the newest code.")
    _attempt_record(request, "2fa_confirm", f"2fa:{uid}", uid, True)
    print(f"[AUTH] two-factor turned ON for user {uid}")
    return {"enabled": True, "recovery_codes": codes}


@app.delete("/auth/master")
def auth_master_lock():
    """Lock admin: drop the navigation cookie. The client drops its own copy of
    the token from localStorage."""
    resp = JSONResponse({"locked": True})
    resp.delete_cookie(MASTER_COOKIE)
    return resp


def _require_perm(request: Request, perm: str) -> dict:
    """Raise 403 unless the caller has `perm`. Returns the caller's
    user dict on success — useful for downstream logging / audit."""
    user = _resolve_caller(request)
    # 401 vs 403 is the difference between "who are you?" and "not you". They
    # need different UI: a lapsed session should offer a re-login, not tell you
    # your permissions are wrong. Reporting both as 403 read as a contradiction
    # — an owner account being told its role was 'anonymous'.
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Your session has expired or you are not signed in. "
                   "Sign in again to continue.")
    if not auth_lib.can(user, perm):
        role = user.get("role", "member")
        extra = ""
        if user.get("staff_locked"):
            extra = (f" This account is '{user.get('actual_role')}' but staff "
                     f"permissions are locked — unlock admin to use them.")
        raise HTTPException(
            status_code=403,
            detail=f"This action requires the '{perm}' permission "
                   f"(your role: '{role}').{extra}"
        )
    return user


@app.get("/auth/me")
def auth_me(request: Request):
    """Identify the caller and return their role + permission list. The
    frontend hits this on page load to decide what UI to render. Returns
    {user: null, role: 'anonymous', permissions: []} when no valid
    self-user-id is supplied — the caller is treated as anonymous."""
    user = _resolve_caller(request)
    if user is None:
        return {
            "user": None,
            "role": "anonymous",
            "permissions": [],
            "is_staff": False,
            # Present and false rather than absent. A field that only sometimes
            # appears is how the client ends up guessing, which is the drift this
            # endpoint now exists to prevent.
            "enrich_available": False,
            "signup_open": _signup_open(),
        }
    role = user.get("role") or "member"
    return {
        "user": user,
        "role": role,
        "permissions": auth_lib.permissions_for(role),
        "is_staff": auth_lib.is_staff(user),
        # Whether the UI should OFFER the Enrich control. Computed here so the
        # policy lives in one place: the form used to carry its own tier list
        # (['premium','admin']) while _AUTO_ENRICH_TIERS was empty, and the two
        # drifted — the button vanished for four of six accounts to protect a
        # feature that is not sold. Note /enrich-recipe itself only requires
        # own_recipes, which every role holds, so hiding the button never gated
        # anything; it only decided what our own UI does.
        "enrich_available": _enrich_available(user),
        # True when this account HAS a staff role but hasn't presented the
        # curator password, so `role` above has been locked down to 'member'.
        # The UI can offer an unlock prompt rather than pretending the account
        # was never staff.
        "staff_locked": bool(user.get("staff_locked")),
        "actual_role": user.get("actual_role") or role,
    }


@app.post("/auth/login")
async def auth_login(request: Request):
    """Exchange {user_id|email, password} for a session token.

    The token is returned and sent back as X-Session-Token. It is bound to the
    uid it was minted for, so it cannot be replayed as another account."""
    ip = _client_ip(request)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    payload = payload or {}
    password = payload.get("password") or ""
    email = str(payload.get("email") or "").strip().lower()
    wrong = "Incorrect password." if payload.get("user_id") is not None else "Incorrect email or password."
    with _db() as conn:
        auth_lib.ensure_password_column(conn)
        uid = payload.get("user_id")
        if uid is None and email:
            row = conn.execute("SELECT user_id FROM users WHERE lower(email) = lower(?)",
                               (email,)).fetchone()
            uid = row[0] if row else None
            if uid is None:
                # Unknown address: count it, and answer exactly like a wrong
                # password (same text, same scrypt cost) so the form can't be
                # used to find out who has an account.
                _attempt_gate(request, f"email:{email}")
                auth_lib.verify_password(password, _DUMMY_HASH)
                _attempt_record(request, "login", f"email:{email}", None, False, "unknown")
                print(f"[AUTH] login FAILED (unknown email) from {ip}")
                raise HTTPException(status_code=401, detail=wrong)
        if uid is None:
            raise HTTPException(status_code=400, detail="user_id or email required.")
        uid = int(uid)
        acct = f"uid:{uid}"
        _attempt_gate(request, acct)
        stored = auth_lib.user_password_hash(conn, uid)
    if not stored:
        raise HTTPException(
            status_code=409,
            detail="This account doesn't have a password yet, so there is nothing "
                   "to sign in with. Accounts created before passwords existed "
                   "still work from the user picker — sign in there and set one "
                   "on your own record.")
    if not auth_lib.verify_password(password, stored):
        _attempt_record(request, "login", acct, uid, False, "password")
        print(f"[AUTH] login FAILED for user {uid} from {ip}")
        raise HTTPException(status_code=401, detail=wrong)
    token = auth_lib.mint_user_token(uid)
    if not token:
        raise HTTPException(status_code=503, detail="Token secret unavailable — "
                                                    "run set_master_password.py.")
    _attempt_record(request, "login", acct, uid, True)
    print(f"[AUTH] login OK user {uid} from {ip}")
    resp = JSONResponse({"user_id": uid, "token": token, "expires_in": auth_lib.USER_TOKEN_TTL})
    _set_session_cookie(resp, request, token)
    return resp


@app.get("/admin/home-summary")
def admin_home_summary(request: Request):
    """The admin home's alert tiles. Staff only.

    Deliberately the four things that had to be dug out by hand during the
    2026-07-29/30 session: whether the backup actually verified (one was silently
    truncated), which jobs failed, which accounts are still spoofable because
    they have no password, and what the month costs. Each returns a `level` so
    the page can rank by what is wrong rather than by section order."""
    _require_perm(request, "admin_ui")
    out = {}

    with _db() as conn:
        auth_lib.ensure_password_column(conn)

        # --- jobs -----------------------------------------------------------
        # jobs.created_at is ISO text with a 'T' ('2026-12-04T16:18:46+00:00'),
        # compared as text against 'YYYY-MM-DD HH:MM:SS' exactly as before.
        rows = conn.execute(db_lib.sql(
            "SELECT status, COUNT(*) FROM jobs "
            "WHERE created_at >= datetime('now','-7 day') GROUP BY status",
            "SELECT status, COUNT(*) FROM jobs "
            f"WHERE created_at >= {db_lib.pg_utc_text_ago('7 days')} GROUP BY status")).fetchall()
        counts = {r[0]: r[1] for r in rows}
        fail = conn.execute(
            "SELECT id, type, finished_at, error_detail FROM jobs "
            "WHERE status NOT IN ('success','running','queued') "
            "ORDER BY id DESC LIMIT 1").fetchone()
        out["jobs"] = {
            "counts_7d": counts,
            "failed_7d": sum(v for k, v in counts.items()
                             if k not in ("success", "running", "queued")),
            "running": counts.get("running", 0),
            "last_failure": ({"id": fail[0], "type": fail[1], "at": fail[2],
                              "error": (fail[3] or "")[:200]} if fail else None),
            "level": "warn" if any(k not in ("success", "running", "queued")
                                   for k in counts) else "ok",
        }

        # --- accounts without a password (still header-spoofable) ------------
        open_accts = conn.execute(
            "SELECT user_id, name FROM users WHERE password_hash IS NULL "
            "ORDER BY user_id").fetchall()
        out["accounts"] = {
            "total": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "without_password": [{"user_id": r[0], "name": r[1]} for r in open_accts],
            "level": "warn" if open_accts else "ok",
        }

        # --- spend, 30d ------------------------------------------------------
        spend = conn.execute(db_lib.sql(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*) "
            "FROM bcc_token_journal WHERE created_at >= datetime('now','-30 day')",
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*) "
            f"FROM bcc_token_journal WHERE created_at >= {db_lib.pg_utc_text_ago('30 days')}")).fetchone()
        out["spend_30d"] = {
            "input_tokens": spend[0], "output_tokens": spend[1], "calls": spend[2],
            # Sonnet-class blended estimate — indicative, not an invoice.
            "est_usd": round(spend[0] / 1e6 * 3 + spend[1] / 1e6 * 15, 2),
            "level": "ok",
        }

    # --- backup: did the last run actually verify? ---------------------------
    # backup.log is the record; a truncated dump once looked exactly like a good
    # one, so report the dump's real size and mtime rather than trusting "ran".
    backup = {"level": "warn", "last_line": None, "dump_bytes": None, "dump_mtime": None}
    try:
        log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup.log")
        if os.path.exists(log_path):
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                tail = [ln.strip() for ln in f.readlines()[-12:] if ln.strip()]
            backup["last_line"] = tail[-1] if tail else None
            backup["level"] = "ok" if any("exit code: 0" in ln for ln in tail[-3:]) else "warn"
        dump = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recipes.sql.gz")
        if os.path.exists(dump):
            backup["dump_bytes"] = os.path.getsize(dump)
            backup["dump_mtime"] = datetime.fromtimestamp(
                os.path.getmtime(dump), timezone.utc).isoformat()
    except Exception as e:
        backup["error"] = str(e)
    out["backup"] = backup

    return out


def _signup_open() -> bool:
    """Self-signup is OFF unless system_config says otherwise (closed beta)."""
    try:
        from input.pipeline.system_config import get_setting
        return str(get_setting("signup_open", False)).strip().lower() in ("1", "true", "yes", "on")
    except Exception as e:                # fail closed
        print(f"[AUTH] signup_open unreadable, treating as closed: {e}")
        return False


@app.post("/auth/signup")
async def auth_signup(request: Request):
    """Public self-signup: {email, password, name?} -> a member account + token.

    DELIBERATELY SEPARATE FROM POST /users. That one is the admin create and
    accepts `role`, because staff legitimately need to make an editor or an
    author. A public endpoint must be *structurally* unable to do that — not
    "validates the role", but has no role parameter at all. Same for status and
    subscription_tier: sent, they are ignored.

    New accounts are role='member', status='free'. Email is NOT verified yet —
    there is no mail infrastructure — so an address here is claimed, not proven.
    Worth wiring before the site is promoted."""
    ip = (request.client.host if request.client else "?") or "?"
    # CONTROLLED BETA (2026-12-19): no new accounts unless system_config
    # signup_open is true. Staff still create accounts through POST /users.
    if not _signup_open():
        print(f"[AUTH] signup refused (beta closed) from {ip}")
        raise HTTPException(status_code=403,
                            detail="Best Cooks Club is in a private beta and isn't taking "
                                   "new members right now.")
    _attempt_gate(request)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    payload = payload or {}
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""
    name = (payload.get("name") or "").strip()

    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="A valid email address is required.")
    if len(password) < 8:
        raise HTTPException(status_code=400,
                            detail="Password must be at least 8 characters.")
    if not name:
        name = email.split("@")[0].replace(".", " ").replace("_", " ").title()

    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        auth_lib.ensure_password_column(conn)
        auth_lib.ensure_api_key_columns(conn)
        if conn.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone():
            # Same wording whether or not the address exists would be better for
            # privacy, but a signup form that silently does nothing is worse —
            # and the address is one the person just typed as their own.
            raise HTTPException(status_code=409,
                                detail="An account with that email already exists. Sign in instead.")
        # subscription_tier is set EXPLICITLY. Leaving it out wrote NULL, and a
        # NULL tier is not the same thing as the Free tier — it is "we never
        # decided", which then reads as no-entitlement everywhere by accident
        # rather than by policy ([[absent is not zero]]). Every self-signup is a
        # Free member; say so in the row.
        cur = conn.execute(
            "INSERT INTO users (email, name, status, subscription_tier, role, "
            "                   created_at, updated_at) "
            "VALUES (?, ?, 'free', 'Free', 'member', ?, ?)", (email, name, now, now))
        uid = cur.lastrowid
        auth_lib.set_user_password(conn, uid, password)   # commits
        auth_lib.ensure_email_verification_columns(conn)
    token = auth_lib.mint_user_token(uid)
    _attempt_record(request, "signup", None, uid, True)
    print(f"[AUTH] signup: user {uid} <{email}> from {ip}")

    # Send the confirmation, but do NOT fail the signup if mail is down. The
    # account exists and the person is already signed in; a mail outage should
    # cost them a confirmation they can request again, not the account they just
    # made. The result is reported so the UI can say "check your email" or
    # "we couldn't send that — try again later" honestly.
    from starlette.concurrency import run_in_threadpool
    sent = await run_in_threadpool(_send_verification_email, uid, email, name)
    if not sent.get("ok"):
        print(f"[AUTH] signup verification mail FAILED for {uid}: {sent.get('error')}")

    resp = JSONResponse({"user_id": uid, "email": email, "name": name, "role": "member",
                         "token": token, "expires_in": auth_lib.USER_TOKEN_TTL,
                         "verification_sent": bool(sent.get("ok"))})
    if token:
        _set_session_cookie(resp, request, token)
    return resp


# === Email verification ======================================================
# The address on a signup is CLAIMED, not proven. Verification is what turns it
# into something we can send a password reset to — which is why it comes first:
# a reset link mailed to an unproven address is an account takeover with extra
# steps.
#
# Not enforced anywhere yet, on purpose. See auth_lib.ensure_email_verification_
# columns: six real accounts predate mail entirely and a flag day would lock
# them out of a public site. Record first, enforce later, one surface at a time.

def _send_verification_email(user_id: int, email: str, name: str) -> dict:
    """Mint a token bound to THIS address and mail the link. Sync — callers in
    the request path must wrap it in run_in_threadpool."""
    token = auth_lib.mint_purpose_token("verify", user_id, email.strip().lower(),
                                        auth_lib.VERIFY_TOKEN_TTL)
    if not token:
        return {"ok": False, "error": "No token secret configured "
                                      "(BCC_MASTER_TOKEN_SECRET)."}
    subject, text, html = mail_messages.verification(name, token)
    return mailer.send_mail(email, subject, text, html=html,
                            stream=mailer.TRANSACTIONAL)


@app.post("/auth/send-verification")
async def auth_send_verification(request: Request):
    """(Re)send the confirmation link for an account's own address.

    Self-service or manage_users — the same rule as setting a password. Rate
    limited on the shared per-IP ceiling, because an unauthenticated-feeling
    endpoint that sends mail is a way to use us to spam a third party."""
    _attempt_gate(request)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    uid = (payload or {}).get("user_id")
    if uid is None:
        raise HTTPException(status_code=400, detail="user_id required.")
    uid = int(uid)
    _require_self_or_perm(request, uid, "manage_users")

    with _db() as conn:
        auth_lib.ensure_email_verification_columns(conn)
        row = conn.execute(
            "SELECT email, name, COALESCE(email_verified, 0) FROM users WHERE user_id = ?",
            (uid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"No user {uid}.")
    email, name, verified = row[0], row[1], bool(row[2])
    if not email:
        raise HTTPException(status_code=400, detail="That account has no email address.")
    if verified:
        return {"user_id": uid, "sent": False, "already_verified": True}

    from starlette.concurrency import run_in_threadpool
    result = await run_in_threadpool(_send_verification_email, uid, email, name)
    if not result.get("ok"):
        # Surfaced, not swallowed: someone is waiting on this mail, and a silent
        # zero reads as "sent" to every caller upstream.
        raise HTTPException(status_code=502,
                            detail=f"Could not send the email: {result.get('error')}")
    return {"user_id": uid, "sent": True}


@app.get("/auth/verify")
def auth_verify(request: Request, token: str = ""):
    """Redeem a verification link. GET because it is clicked in a mail client.

    Returns a PAGE, not JSON — the only thing that ever calls this is a browser
    following a link out of an email."""
    def page(title: str, message: str, ok: bool) -> HTMLResponse:
        colour = "#2f7a3a" if ok else "#a3382b"
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html_escape(title)}</title>"
            "<div style=\"font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
            "max-width:32rem;margin:14vh auto;padding:0 20px;line-height:1.55;color:#2a211b\">"
            f"<h1 style='font-size:1.4rem;color:{colour};margin:0 0 12px'>{html_escape(title)}</h1>"
            f"<p>{html_escape(message)}</p>"
            "<p style='margin-top:26px'><a href='/' "
            "style=\"background:#b8602a;color:#fff;text-decoration:none;padding:11px 20px;"
            "border-radius:8px;display:inline-block\">Go to Best Cooks Club</a></p></div>",
            status_code=200 if ok else 400)

    parsed = auth_lib.read_purpose_token(token)
    if not parsed:
        # One message for malformed AND expired: a link that tells a stranger
        # whether a token was ever real is a link that helps them guess.
        return page("That link has expired",
                    "Verification links last 24 hours. Sign in and ask for a new "
                    "one — it takes a moment.", False)
    uid, _exp = parsed
    with _db() as conn:
        auth_lib.ensure_email_verification_columns(conn)
        row = conn.execute(
            "SELECT email, COALESCE(email_verified, 0) FROM users WHERE user_id = ?",
            (uid,)).fetchone()
        if not row or not row[0]:
            return page("That link has expired",
                        "Verification links last 24 hours. Sign in and ask for a "
                        "new one — it takes a moment.", False)
        email, already = row[0], bool(row[1])
        # Signed over the address CURRENTLY on the row, so a token minted for a
        # previous address stops working the moment the address changes.
        if not auth_lib.verify_purpose_token(token, "verify", uid,
                                             email.strip().lower()):
            return page("That link has expired",
                        "Verification links last 24 hours. Sign in and ask for a "
                        "new one — it takes a moment.", False)
        if already:
            return page("Already confirmed",
                        f"{email} was confirmed earlier. Nothing else to do.", True)
        auth_lib.mark_email_verified(conn, uid)
    print(f"[AUTH] email verified for user {uid} <{email}>")
    return page("Email confirmed",
                f"Thanks — {email} is confirmed.", True)


@app.post("/users/{user_id}/password")
async def set_user_password_endpoint(request: Request, user_id: int):
    """Set (or change) this user's password. Self-service, or manage_users for
    anyone else. Setting a password HARDENS the account: from then on the
    X-Self-User-Id header alone stops being accepted for it."""
    _require_self_or_perm(request, user_id, "manage_users")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    password = (payload or {}).get("password") or ""
    if len(password) < 8:
        raise HTTPException(status_code=400,
                            detail="Password must be at least 8 characters.")
    with _db() as conn:
        if not auth_lib.set_user_password(conn, user_id, password):
            raise HTTPException(status_code=404, detail=f"No user {user_id}.")
    print(f"[AUTH] password set for user {user_id}")
    return {"user_id": user_id, "password_set": True,
            "note": "This account now requires a login token; the header alone "
                    "is no longer accepted for it."}


@app.get("/users/{user_id}/api-keys")
def list_user_api_keys(request: Request, user_id: int):
    """This user's device keys — metadata only, never a hash."""
    _require_self_or_perm(request, user_id, "manage_users")
    with _db() as conn:
        return {"user_id": user_id, "keys": auth_lib.list_api_keys(conn, user_id)}


@app.post("/users/{user_id}/api-keys")
async def create_user_api_key(request: Request, user_id: int):
    """Mint a key for ONE device. Body: {label}.

    Other devices are untouched — that is the whole reason this is a table
    rather than a column. Returned in full exactly once; only the hash is kept,
    so a lost key is replaced rather than recovered.

    Self-service: a customer opens their own record and adds their phone.
    Touching anyone else's needs manage_users."""
    _require_self_or_perm(request, user_id, "manage_users")
    if user_id == 0:
        raise HTTPException(
            status_code=400,
            detail="Master (user 0) has no bookmarklet key — it authenticates "
                   "with the curator password instead.")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    label = ((payload or {}).get("label") or "").strip()
    with _db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone():
            raise HTTPException(status_code=404, detail=f"No user {user_id}.")
        plain = auth_lib.create_api_key(conn, user_id, label)
        keys = auth_lib.list_api_keys(conn, user_id)
    print(f"[AUTH] bookmarklet key minted for user {user_id} ({label or 'unnamed'})")
    return {"user_id": user_id, "api_key": plain, "label": label, "keys": keys,
            "note": "Shown once. Install it now; it cannot be retrieved again."}


@app.delete("/users/{user_id}/api-keys/{key_id}")
def revoke_user_api_key(request: Request, user_id: int, key_id: int):
    """Revoke ONE device. The others keep working — this is how you kill the key
    on a phone you no longer have without re-installing everywhere else."""
    _require_self_or_perm(request, user_id, "manage_users")
    with _db() as conn:
        if not auth_lib.revoke_api_key(conn, user_id, key_id):
            raise HTTPException(status_code=404, detail="No such key for this user.")
        keys = auth_lib.list_api_keys(conn, user_id)
    print(f"[AUTH] bookmarklet key {key_id} revoked for user {user_id}")
    return {"user_id": user_id, "revoked": key_id, "keys": keys}


@app.post("/users")
async def create_user(request: Request):
    """Create a test user. Body: {name, email?, status?, subscription_tier?}.
    user_id is auto-assigned by SQLite (AUTOINCREMENT). Returns the full
    row including the assigned user_id so the picker UI can navigate the
    user straight to the form as that user. Email uniqueness is enforced
    by a partial index — duplicate email returns 409.

    STAFF ONLY. This is the ADMIN create — it accepts `role` from the payload,
    so an open version lets a caller mint themselves an owner. It was reachable
    unauthenticated until 2026-07-30; the host gate kept it off the customer
    domain, but nothing guarded it on the admin host.

    Public self-signup must NOT reuse this. It needs its own endpoint that
    forces role='member' and cannot be talked into anything else."""
    _require_perm(request, "manage_users")
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    email = (payload.get("email") or "").strip() or None
    status = (payload.get("status") or "test").strip()
    tier = (payload.get("subscription_tier") or "").strip() or None
    # Role defaults to 'member' (the vast majority of accounts). Caller
    # supplies a staff role explicitly. Validated against the allowed set.
    role = (payload.get("role") or "member").strip().lower()
    if role not in auth_lib.ROLE_PERMISSIONS:
        raise HTTPException(status_code=400,
                            detail=f"invalid role {role!r}; allowed: "
                                   f"{sorted(auth_lib.ROLE_PERMISSIONS.keys())}")
    now = datetime.now(timezone.utc).isoformat()
    try:
        with _db() as conn:
            cur = conn.execute(
                "INSERT INTO users (email, name, status, subscription_tier, role, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (email, name, status, tier, role, now, now),
            )
            user_id = cur.lastrowid
        return {
            "user_id": user_id,
            "email": email,
            "name": name,
            "status": status,
            "subscription_tier": tier,
            "role": role,
            "created_at": now,
            "updated_at": now,
        }
    except sqlite3.IntegrityError as e:
        # uniq_users_email collision is the only expected IntegrityError
        # here — surface as 409 so the UI can show a useful message.
        raise HTTPException(status_code=409, detail=f"User already exists: {e}") from e
    except Exception as e:
        print(f"[ERROR] create_user failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.patch("/users/{user_id}")
async def update_user(user_id: int, request: Request):
    """Partial-update a user. Body: any subset of {name, email, status,
    subscription_tier, ghost_uuid}. user_id is NOT mutable (it's our
    surrogate key; every recipes.user_id row out there references it).
    Empty string for email/tier → NULL in the DB. 409 on email/ghost_uuid
    collision."""
    if user_id == 0:
        raise HTTPException(status_code=403,
                            detail="user_id 0 is reserved for master_recipes")
    # Your own name, email and search defaults are yours to change; anything that
    # decides what an account may do (role, status, tier, ghost link), and anyone
    # else's record, needs manage_users. Until 2026-12-19 there was no check here.
    caller = _require_self_or_perm(request, user_id, "manage_users")
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e

    allowed = {"name", "email", "status", "subscription_tier", "ghost_uuid", "role", "search_defaults"}
    if not auth_lib.can(caller, "manage_users"):
        privileged = sorted(k for k in payload if k in allowed - {"name", "email", "search_defaults"})
        if privileged:
            raise HTTPException(status_code=403,
                                detail=f"Changing {', '.join(privileged)} needs the "
                                       f"'manage_users' permission.")
    sets = []
    params: list = []
    for k in allowed:
        if k not in payload:
            continue
        v = payload[k]
        if k == "search_defaults":
            cleaned = _clean_search_defaults(v)
            sets.append("search_defaults = ?")
            params.append(json.dumps(cleaned) if cleaned else None)
            continue
        if isinstance(v, str):
            v = v.strip()
            if v == "" and k in ("email", "subscription_tier", "ghost_uuid"):
                v = None
        if k == "name" and (v is None or v == ""):
            raise HTTPException(status_code=400, detail="name cannot be empty")
        if k == "role":
            role_norm = (v or "member").lower()
            if role_norm not in auth_lib.ROLE_PERMISSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"invalid role {role_norm!r}; allowed: "
                           f"{sorted(auth_lib.ROLE_PERMISSIONS.keys())}",
                )
            v = role_norm
        sets.append(f"{k} = ?")
        params.append(v)
        if k == "email":
            # A different address is unproven until its own link is clicked. SET
            # expressions read the OLD row, so an unchanged address keeps its flag.
            sets.append("email_verified = CASE WHEN lower(COALESCE(email, '')) = "
                        "lower(COALESCE(?, '')) THEN email_verified ELSE 0 END")
            params.append(v)
    if not sets:
        raise HTTPException(status_code=400, detail="no updatable fields in body")
    now = datetime.now(timezone.utc).isoformat()
    sets.append("updated_at = ?")
    params.append(now)
    params.append(user_id)
    try:
        with _db() as conn:
            cur = conn.execute(
                f"UPDATE users SET {', '.join(sets)} WHERE user_id = ?",
                params,
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="User not found")
            row = conn.execute(
                "SELECT user_id, ghost_uuid, email, name, status, "
                "subscription_tier, role, created_at, updated_at, search_defaults "
                "FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return {
            "user_id": row[0], "ghost_uuid": row[1], "email": row[2],
            "name": row[3], "status": row[4], "subscription_tier": row[5],
            "role": row[6] or "member",
            "created_at": row[7], "updated_at": row[8],
            "search_defaults": _parse_search_defaults_col(row[9]),
        }
    except HTTPException:
        raise
    except sqlite3.IntegrityError as e:
        raise HTTPException(status_code=409, detail=f"Conflict: {e}") from e
    except Exception as e:
        print(f"[ERROR] update_user({user_id}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.delete("/users/{user_id}")
def delete_user(user_id: int, request: Request):
    """manage_users only (until 2026-12-19 there was no check). Refuse to delete a user that still owns recipes — orphans break
    referential expectations elsewhere (token journal, claim provenance,
    sidebar lookups). Caller must reassign or delete those recipes first.
    user_id 0 is master, never deletable from here."""
    if user_id == 0:
        raise HTTPException(status_code=403,
                            detail="user_id 0 is reserved for master_recipes")
    _require_perm(request, "manage_users")
    try:
        with _db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM recipes WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if count > 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"User has {count} recipe(s) — delete or reassign them first",
                )
            cur = conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="User not found")
        return {"deleted": True, "user_id": user_id}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_user({user_id}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# === Dishes (the dish library) ===
# A dish is the unit of curated top-recipe collection. Each row maps a
# canonical dish name to a set of SerpAPI queries + tuning + refresh
# metadata. The dish name is the IMMUTABLE primary key — every
# master_recipes row from a batch refresh will stamp _master.dish with
# this name (#3 in the implementation plan; not wired yet). See
# memory/project_dish_library.md for the full design.
#
# Endpoints:
#   GET    /dishes              list all
#   POST   /dishes              create (name + queries required)
#   GET    /dishes/{name}       fetch one
#   PATCH  /dishes/{name}       update (NOT name — that's the join key)
#   DELETE /dishes/{name}       delete (cascade-to-master added in #3)
#
# The /dishes/{name}/refresh endpoint lives separately (next implementation
# step) — it imports build_query_batch in-process to do the actual work.


@app.get("/dishes/name-check")
def dish_name_check_endpoint(request: Request, name: str = ""):
    """Is this NAME already in the catalog under another name? The Add-a-dish form
    asks as soon as the name is typed, so the curator hears it before filling in the
    rest - the same recipe evidence the create gate uses (dish_match.coverage_evidence).
    Declared BEFORE /dishes/{name} so it is not read as a dish called 'name-check'."""
    _require_perm(request, "manage_dishes")
    name = (name or "").strip()
    if not name:
        return {"name": name, "exists": False, "similar": None, "typo": None}
    from input.pipeline import dish_match as _dmn
    with _db() as conn:
        exists = dishes_lib.get_dish(conn, name) is not None
        ev = None if exists else _dmn.coverage_evidence(conn, name)
    # TYPO GUARD (input/pipeline/dish_name_check.py): the name is an immutable
    # key, so a misspelling is caught here, before it is created.
    typo = None
    if not exists:
        from input.pipeline import dish_name_check as _dnc
        if _dnc.enabled():
            typo = _dnc.check(name)
    return {"name": name, "exists": exists,
            "similar": ev if (ev and ev.get("tier")) else None, "typo": typo}


@app.post("/dishes/translate-query")
async def dish_translate_query_endpoint(request: Request):
    """Translate ONE search line's English text into its line language, for the
    row editor: the curator picks Italian on 'Pizza Sauce' and the box fills with
    'salsa per pizza' — reviewed on the form, stored verbatim as the row's `q` with
    the English kept in `q_src`. Nothing is saved here (the form fills, the curator
    Saves). Body {q, hl}. Declared BEFORE /dishes/{name} like name-check."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    q = (body.get("q") or "").strip()
    hl = (body.get("hl") or "").strip().lower()
    if not q:
        raise HTTPException(status_code=400, detail="q is required")
    if not hl or not dishes_lib._CODE_RE.match(hl):
        raise HTTPException(status_code=400, detail="hl must be a two-letter language code")
    from intake import translate as _tr
    if not _tr.is_non_english(hl):
        return {"q": q, "q_src": None, "hl": hl, "changed": False}
    try:
        out = await asyncio.to_thread(_tr.translate_query, q, hl)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"translation failed: {e}") from e
    changed = out.strip().lower() != q.lower()
    return {"q": out, "q_src": q if changed else None, "hl": hl,
            "language": _tr.language_name(hl), "changed": changed}


@app.post("/dishes/run-check")
def dish_run_check_endpoint(request: Request):
    """The curator's ON-DEMAND dish check (2026-11-24): the full rematch, then the
    holes report, each with its email - what the two nightly jobs do, now, as one
    job with one log. Free (no model or search calls). Refused while a rematch is
    already in flight, like every other rematch door."""
    _require_perm(request, "manage_dishes")
    with _db() as conn:
        existing = jobs_lib.find_in_flight_for_entity(conn, "dish-rematch:all")
        if existing:
            return JSONResponse(status_code=409, content={
                "error": "a dish rematch is already running", "job_id": existing["id"],
                "status": existing["status"], "status_url": f"/jobs/{existing['id']}"})
        job_id = jobs_lib.enqueue_job(
            conn, type="dish_rematch",
            params={"notify": True, "gap_report": True, "log_label": "dish-check"},
            entity_ref="dish-rematch:all")
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued", "status_url": f"/jobs/{job_id}",
            "stream_url": f"/jobs/{job_id}/stream"}


@app.get("/dishes/gap-report")
def dish_gap_report_endpoint(request: Request, min_group: int = 3, limit: int = 100):
    """The weakest-link holes (input/pipeline/dish_gaps.py) for the coverage
    page's 'Catalog holes' section: unconfident rows clustered by likelyDish
    with no catalog dish behind them, each row ready for the same ➕ create
    flow the coverage table uses. Computed live — one corpus scan, seconds.
    Same gate as /dish-coverage: corpus internals are staff-only."""
    _require_perm(request, "admin_ui")
    from input.pipeline import dish_gaps, dish_match
    try:
        with _db() as conn:
            rep = dish_gaps.build_report(
                conn, limit=limit, min_group=min_group,
                max_dist=dish_match.max_distance(DB_PATH))
        return {"holes": rep["holes"], "weak_total": rep["weak_total"],
                "unmatched": rep["unmatched"], "max_dist": rep["max_dist"]}
    except Exception as e:
        print(f"[ERROR] gap-report failed: {e}")
        raise HTTPException(status_code=500, detail=f"Report error: {e}") from e


@app.get("/dish-coverage")
def dish_coverage_endpoint(request: Request, min_recipes: int = 2):
    """Dishes the CORPUS holds that the CATALOG has no record of.

    `_match.dish` is a CLOSED set — it is a KNN over dishes_vec, built from the
    dishes table, so it can only ever return a dish that already exists, and the
    nearest neighbour always exists. `_identity.likelyDish` is the opposite:
    free LLM text written at extraction with no knowledge of the catalog. The
    gap between the two is the coverage gap, and this endpoint is that gap.

    Each row also carries `alias_of` — the existing dish sharing most of its
    words. Sometimes that is only a naming variant (Mac and Cheese against
    Macaroni and Cheese), but often it is the generic-bucket problem, where a
    broad dish is absorbing a specific one (Cobbler holding peach cobblers).
    Those need reading, not bulk action, so it is reported, never applied.

    Curator surface: it names the corpus's own gaps and joins keyword demand.
    """
    _require_perm(request, "admin_ui")
    import unicodedata as _ud
    from input.pipeline.url_word_lists import name_tokens as _nt
    STOP = {"and", "the", "with", "a", "of", "in", "recipe", "recipes", "style"}

    def _sing(w):
        # Crude singulariser so elote/elotes and ball/balls read as one word.
        return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w

    def _toks(t):
        # name_tokens folds accents, so Sautéed and Fricassée tokenise whole.
        return {_sing(w) for w in _nt(t) if w not in STOP}

    def _ed1(a, b):
        """True when a and b differ by at most one edit — catches Yung/Young."""
        if abs(len(a) - len(b)) > 1:
            return False
        if a == b:
            return True
        if len(a) > len(b):
            a, b = b, a
        i = j = diff = 0
        while i < len(a) and j < len(b):
            if a[i] != b[j]:
                diff += 1
                if diff > 1:
                    return False
                if len(a) == len(b):
                    i += 1
                j += 1
            else:
                i += 1
                j += 1
        return True

    def _relation(uncovered, existing):
        """What KIND of overlap is this? The three cases want different actions,
        and calling them all "possible split" implied they wanted the same one.

        alias   — the same dish under another spelling (Coquilles Saint-Jacques
                  against Coquilles Saint Jacques, Elote/Elotes, Yung/Young).
                  Not a dish at all: a synonym.
        variant — one name is the other plus a qualifier (Peach Cobbler against
                  Cobbler). Same identity, narrower. docs/collections.md §11 is
                  explicit that variants are NOT the M2M case: you want one
                  winner per identity, because pooling the cohorts mis-grades
                  the minority (a Trapanese loses to Genovese on traffic every
                  time). So this is a judgement call, never an automatic split.
        split   — genuinely different dishes that happen to share a word
                  (Pasta alla Gricia against Pasta alla Norma, Chocolate Chip
                  Muffins against Chocolate Chip Cookies). Create the dish.
        """
        U, E = _toks(uncovered), _toks(existing)
        if not U or not E:
            return "split"
        if U == E:
            return "alias"
        if U < E or E < U:
            return "variant"
        ou, oe = U - E, E - U
        if (U & E) and len(ou) == len(oe) == 1:
            a, b = next(iter(ou)), next(iter(oe))
            if a.startswith(b) or b.startswith(a) or _ed1(a, b):
                return "alias"
        return "split"

    with _db() as conn:
        have = {r[0] for r in conn.execute("SELECT name FROM dishes")}

        def _fold(t):
            """Case- AND accent-insensitive key for 'does this dish exist?'.
            Plain lower() left `Tiramisù` on the uncovered list after `Tiramisu`
            had been created and refreshed to a full cohort — the same
            accent-blindness that made the URL pre-filter tokenise Fricassée as
            `fricass`. Cheap now, and it only spreads as more accented dishes
            are added (Ragù, Fricassée)."""
            d = _ud.normalize("NFD", t or "")
            return "".join(ch for ch in d if not _ud.combining(ch)).strip().lower()

        have_l = {_fold(n) for n in have}

        # THE COVERED SURFACE IS MORE THAN dish.name (curator, 2026-08-26:
        # "if a phrase appears in there that loosely matches an outstanding
        # dish... it's covered since we're searching for it"). A dish's
        # display_name, its aliases, and — decisively — its SEARCH PHRASES
        # (dishes.queries, the exact SERP text its cohort is collected with)
        # all define what the catalog already covers. A likelyDish equal to
        # any of them (folded, or by decoration-stripped token set) is not a
        # gap. Search decorations (recipe/best/easy/...) are stripped from
        # query phrases before comparison — they describe the SEARCH, not
        # the dish.
        _SEARCH_DECOR = {"best", "easy", "authentic", "homemade", "traditional",
                         "classic", "perfect", "simple", "quick", "ultimate",
                         "how", "make", "making"}

        def _query_phrases(qjson):
            out = []
            try:
                items = json.loads(qjson or "[]")
            except Exception:
                return out
            for it in (items if isinstance(items, list) else []):
                q = (it.get("q") if isinstance(it, dict) else it) or ""
                for part in str(q).split("|"):
                    part = part.replace("“", " ").replace("”", " ")
                    part = part.replace('“', ' ').replace('”', ' ').replace('"', ' ')
                    words = [w for w in part.split()
                             if not w.startswith("-") and ":" not in w]
                    if words:
                        out.append(" ".join(words))
            return out

        covered_toksets: dict = {}   # frozenset(tokens) -> (dish, phrase)
        query_toksets: list = []     # (frozenset, dish, phrase) — for the loose badge
        for _nm, _dn, _al, _qs in conn.execute(
                "SELECT name, display_name, aliases, queries FROM dishes"):
            surfaces = [(_nm, _nm)]
            if _dn:
                surfaces.append((_dn, _nm))
            try:
                for a in json.loads(_al or "[]"):
                    if a:
                        surfaces.append((str(a), _nm))
            except Exception:
                pass
            for ph in _query_phrases(_qs):
                surfaces.append((ph, _nm))
            for text, owner in surfaces:
                have_l.add(_fold(text))
                ts = frozenset(w for w in _toks(text) if w not in _SEARCH_DECOR)
                if ts:
                    covered_toksets.setdefault(ts, (owner, text))
            for ph in _query_phrases(_qs):
                ts = frozenset(w for w in _toks(ph) if w not in _SEARCH_DECOR)
                if ts:
                    query_toksets.append((ts, _nm, ph))

        counts: dict = {}
        chapters: dict = {}
        # Indexed by idx_mr_likelydish.
        # RECIPE EVIDENCE (2026-09-19): where do this name's recipes already
        # point? `_match.candidates[0]` is each recipe's stored nearest dish; an
        # uncovered name is by definition not a dish, so the nearest IS "another
        # dish". Accumulated in this one scan - no vectors loaded, no extra pass.
        near: dict = {}
        for ld, ch, nd, ndist in conn.execute(db_lib.sql(
                "SELECT json_extract(data,'$._identity.likelyDish'), "
                "       json_extract(data,'$.classification.chapter'), "
                "       json_extract(data,'$._match.candidates[0].dish'), "
                "       json_extract(data,'$._match.candidates[0].distance') "
                "  FROM master_recipes "
                " WHERE json_extract(data,'$._identity.likelyDish') IS NOT NULL",
                # Columns only, no JSON opened: the stored generated columns
                # likely_dish, nearest_dish, nearest_distance (pgmigrate
                # PG_EXTRA_GENERATED) and the generated chapter (blank -> NULL;
                # `if ch` drops blanks anyway). 4.2 s from the JSON, 2026-12-04.
                "SELECT likely_dish, chapter, nearest_dish, nearest_distance "
                "  FROM master_recipes "
                " WHERE likely_dish IS NOT NULL")):
            k = (ld or "").strip()
            if not k or _fold(k) in have_l:
                continue
            _kt = frozenset(w for w in _toks(k) if w not in _SEARCH_DECOR)
            if _kt and _kt in covered_toksets:
                continue   # same dish by token set — covered, title spelling aside
            counts[k] = counts.get(k, 0) + 1
            if nd and isinstance(ndist, (int, float)):
                near.setdefault(k, {}).setdefault(nd, []).append(float(ndist))
            if ch:
                chapters.setdefault(k, {})
                chapters[k][ch] = chapters[k].get(ch, 0) + 1

        # Keyword demand: ONE scan of dish_keywords into a word-posting
        # index instead of two LIKE '%name%' table scans PER uncovered name.
        # The old shape was 568 names x 2 scans x 171k rows ~= 68s of serving
        # time, which rendered as an empty page (found 2026-08-22, the day
        # after the page shipped). Candidates come from the name's rarest
        # token (exact-word match), then the full name is substring-verified
        # against the keyword — same matches as the LIKE, minus only keywords
        # where that token never appears as its own word ('chili' inside
        # 'chilis'), which for a demand HINT is noise.
        kw_rows = conn.execute(
            "SELECT keyword, traffic FROM dish_keywords").fetchall()
        kw_l = [(kw or "").lower() for kw, _ in kw_rows]
        posting: dict = {}
        for i, k in enumerate(kw_l):
            for w in set(re.findall(r"[a-z]+", k)):
                posting.setdefault(w, []).append(i)

        def _kw_demand(name: str):
            nl = name.lower()
            toks = re.findall(r"[a-z]+", nl)
            if not toks:
                return 0, None
            cands = min((posting.get(t, []) for t in toks), key=len)
            total, top_kw, top_tr = 0, None, -1
            for i in cands:
                if nl in kw_l[i]:
                    tr = kw_rows[i][1] or 0
                    total += tr
                    if tr > top_tr:
                        top_tr, top_kw = tr, kw_rows[i][0]
            return total, top_kw

        dish_toks = [(d, _toks(d)) for d in have]
        out = []
        for name, n in counts.items():
            if n < max(1, min_recipes):
                continue
            traffic, top_kw = _kw_demand(name)
            t = _toks(name)
            best, score = None, 0.0
            for d, dt in dish_toks:
                if not (t and dt):
                    continue
                j = len(t & dt) / len(t | dt)
                if j > score:
                    score, best = j, d
            ch_map = chapters.get(name) or {}
            # LOOSE query overlap: this name's tokens all appear inside some
            # dish's search phrase (subset, not equality). Not auto-covered —
            # the Boston Cream Pie ⊂ "boston cream pie" trap cuts the other
            # way (Cream Pie ⊂ it too) — but the curator should SEE that a
            # search is already pulling these words before creating a dish.
            _nt2 = frozenset(w for w in t if w not in _SEARCH_DECOR)
            queried_by = None
            for _qts, _qdish, _qph in query_toksets:
                if _nt2 and _nt2 < _qts:
                    queried_by = {"dish": _qdish, "phrase": _qph}
                    break
            covered = None
            _votes = near.get(name) or {}
            if _votes:
                from input.pipeline.dish_match import evidence_tier as _tier
                _top = max(_votes, key=lambda d_: len(_votes[d_]))
                _tot = sum(len(v_) for v_ in _votes.values())
                _ds = sorted(_votes[_top])
                _med = _ds[len(_ds) // 2]
                _sh = len(_ds) / _tot
                _t = _tier(_sh, _med, _tot)
                if _t:
                    covered = {"dish": _top, "share": round(_sh, 2),
                               "median": round(_med, 3), "n": _tot, "tier": _t}
            out.append({
                "covered_by": covered,
                "queried_by": queried_by,
                "dish": name,
                "recipes": n,
                "traffic": int(traffic or 0),
                "top_keyword": top_kw,
                "chapter": max(ch_map, key=ch_map.get) if ch_map else None,
                # 0.34 keeps one shared significant word out of it while still
                # catching Cobbler/Peach Cobbler.
                "alias_of": best if score >= 0.34 else None,
                "alias_score": round(score, 2),
                "relation": _relation(name, best) if (best and score >= 0.34) else None,
            })
    out.sort(key=lambda r: (-r["traffic"], -r["recipes"]))
    return {
        "rows": out,
        "uncovered_names": len(counts),
        "catalog_size": len(have),
        "min_recipes": min_recipes,
    }


@app.get("/dishes")
def list_dishes_endpoint():
    """SLIM list projection (2026-09-03, the iPad wait): exactly the fields the
    sidebar renders + the client-side sorters/attention count read. The old
    shape returned every editor field for every dish — 500KB, plus a 275ms
    thumbnail derivation per load (preview_image is now a STORED column,
    refreshed by refresh_preview_images at write time). The detail pane
    fetches the full shape per-dish via GET /dishes/{name} on select."""
    try:
        with _db() as conn:
            dishes = dishes_lib.list_dishes(conn)
            # Commerce-pipeline standing per dish (the sidebar dot + status
            # text + "incomplete" sort): one GROUP BY over the proposals
            # junction — {dish: {'proposed': n, 'approved': n}}.
            cls_counts: dict = {}
            try:
                for dn, st, n in conn.execute(
                        "SELECT dish_name, status, COUNT(*) FROM dish_product_classes "
                        "WHERE status IN ('proposed','approved') GROUP BY dish_name, status"):
                    cls_counts.setdefault(dn, {})[st] = n
            except sqlite3.OperationalError:
                pass  # junction not created yet on a fresh install
        out = []
        for d in dishes:
            cc = cls_counts.get(d.get("name")) or {}
            out.append({
                "classes_proposed": cc.get("proposed", 0),
                "classes_approved": cc.get("approved", 0),
                "name": d.get("name"),
                "display_name": d.get("display_name"),
                "chapter": d.get("chapter"),
                # The family (dish form Family panel, breadcrumb, "parent of N" pill,
                # the parent/child pickers' guards) is worked out from the list.
                "parent": d.get("parent"),
                "last_refreshed": d.get("last_refreshed"),
                "last_run_status": d.get("last_run_status"),
                "last_run_count": d.get("last_run_count"),
                "is_due": d.get("is_due"),
                "next_run_at": d.get("next_run_at"),
                "preview_image": d.get("preview_image"),
                # Presence flags only — bodies come with the detail fetch.
                "identity_card_present": d.get("identity_card") is not None,
                "last_ou_fit": {"used": (d.get("last_ou_fit") or {}).get("used")}
                               if d.get("last_ou_fit") else None,
            })
        return out
    except Exception as e:
        print(f"[ERROR] list_dishes failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/suggestions")
def suggested_dishes_endpoint(min_count: int = 3):
    """Suggested new dishes — clusters of carded recipes whose
    `_identity.likelyDish` doesn't match any existing dish row.

    Returns the LLM's canonical-dish phrase ranked by how many recipes
    are waiting on it. Pass `min_count=N` to override the threshold
    (default 3 — keeps idiosyncratic LLM outputs out).

    Each entry:
      {
        suggested: "Spaghetti and Meatballs",
        waiting:   10,
        chapters:  ["Pasta & Noodles"],
        cuisines:  ["Italian-American", "American"],
        example_recipe_ids: [42, 81, 117],  # first few, for curator preview
      }

    No persistence — query runs on every call. At 300-row scale this
    is microseconds. If the table grows past ~50K rows and the query
    starts costing real time, materialize after each dish refresh job
    completes (the timing the user suggested 2026-05-28).
    """
    try:
        with _db() as conn:
            sql = """
                WITH carded AS (
                    SELECT
                        json_extract(data, '$._identity.likelyDish') AS suggested,
                        json_extract(data, '$.classification.chapter') AS chapter,
                        json_extract(data, '$._identity.cuisine')      AS cuisine,
                        id
                    FROM master_recipes
                    WHERE json_extract(data, '$._identity.likelyDish') IS NOT NULL
                    UNION ALL
                    SELECT
                        json_extract(data, '$._identity.likelyDish'),
                        json_extract(data, '$.classification.chapter'),
                        json_extract(data, '$._identity.cuisine'),
                        id
                    FROM recipes
                    WHERE json_extract(data, '$._identity.likelyDish') IS NOT NULL
                )
                SELECT
                    suggested,
                    COUNT(*) AS waiting,
                    GROUP_CONCAT(DISTINCT chapter) AS chapters,
                    GROUP_CONCAT(DISTINCT cuisine) AS cuisines,
                    GROUP_CONCAT(id) AS example_ids
                FROM carded
                WHERE LOWER(suggested) NOT IN (
                    SELECT LOWER(name) FROM dishes
                )
                GROUP BY suggested
                HAVING waiting >= ?
                ORDER BY waiting DESC, suggested
            """
            # Native: arrays come back as lists, not comma-joined text.
            pg_sql = """
                -- Columns only, so no row's JSON is opened: likely_dish is the
                -- stored generated column (pgmigrate PG_EXTRA_GENERATED);
                -- chapter / cuisine are the generated ones, which differ from the
                -- raw JSON only by blank -> NULL (none differ otherwise,
                -- 2026-12-04), and blanks are dropped below either way.
                WITH carded AS (
                    SELECT likely_dish AS suggested, chapter, cuisine, id
                      FROM master_recipes WHERE likely_dish IS NOT NULL
                    UNION ALL
                    SELECT likely_dish, chapter, cuisine, id
                      FROM recipes WHERE likely_dish IS NOT NULL
                )
                SELECT suggested,
                       count(*) AS waiting,
                       array_agg(DISTINCT chapter ORDER BY chapter) FILTER (WHERE chapter IS NOT NULL),
                       array_agg(DISTINCT cuisine ORDER BY cuisine) FILTER (WHERE cuisine IS NOT NULL),
                       (array_agg(id ORDER BY id))[1:5]
                  FROM carded c
                 WHERE NOT EXISTS (SELECT 1 FROM dishes d WHERE lower(d.name) = lower(c.suggested))
                 GROUP BY suggested
                HAVING count(*) >= %s
                 ORDER BY waiting DESC, suggested
            """
            rows = conn.execute(db_lib.sql(sql, pg_sql), (min_count,)).fetchall()

            def _items(v):
                if isinstance(v, list):
                    return [x for x in v if x not in (None, "")]
                return [x for x in (v or "").split(",") if x.strip()]
            out = []
            for suggested, waiting, chapters, cuisines, example_ids in rows:
                ids = [int(x) for x in _items(example_ids)][:5]
                out.append({
                    "suggested": suggested,
                    "waiting": int(waiting),
                    "chapters": [str(c) for c in _items(chapters)],
                    "cuisines": [str(c) for c in _items(cuisines)],
                    "example_recipe_ids": ids,
                })
            return out
    except Exception as e:
        print(f"[ERROR] suggested_dishes failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}")
def get_dish_endpoint(name: str):
    try:
        with _db() as conn:
            d = dishes_lib.get_dish(conn, name)
            if d is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            # An open "this description disagrees with its recipes" suggestion
            # from the after-refresh check, for the editor to show.
            try:
                from input.pipeline import dish_describe
                d["description_suggestion"] = dish_describe.get_suggestion(conn, d)
            except Exception:
                d["description_suggestion"] = None
            # Where the dish is from, off the controlled place list (may be empty).
            try:
                from input.pipeline import places as places_lib
                d["places"] = places_lib.places_for_dish(conn, d["name"])
            except Exception:
                d["places"] = []
            return d
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] get_dish({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# ---- Open problems, shown across the top of every admin page (input/pipeline/alerts.py).
# A condition that stays true, such as "last night's backup is damaged", is kept under
# a key until a later check clears it. Staff only: an ordinary member is told nothing.
@app.get("/alerts/open")
def open_alerts_endpoint(request: Request):
    user = _resolve_caller(request)
    if user is None or not auth_lib.can(user, "admin_ui"):
        return {"alerts": []}
    from input.pipeline import alerts as alerts_lib
    return {"alerts": alerts_lib.open_alerts()}


@app.post("/alerts/{key}/dismiss")
def dismiss_alert_endpoint(key: str, request: Request):
    """Hide an open problem from the bar. It returns by itself if its wording changes
    (the problem moved on), and it is gone for good once a check clears it."""
    user = _require_perm(request, "admin_ui")
    from input.pipeline import alerts as alerts_lib
    if not alerts_lib.dismiss_alert(key, str(user.get("name") or user.get("email") or user.get("id") or "")):
        raise HTTPException(status_code=404, detail="No open alert by that name")
    return {"dismissed": key}


# ---- Authors: the cooks recipes are credited to (input/pipeline/chefs.py), their
# biographies and photos. Read by anyone; changed by a dish manager. forms/chefs.html.
def _chef_or_404(conn, name: str) -> dict:
    from input.pipeline import chefs as chefs_lib
    chefs_lib.ensure_chefs_table(conn)
    chef = chefs_lib.get_chef(conn, (name or "").strip())
    if chef is None:
        raise HTTPException(status_code=404, detail="Author not found")
    return chef


def _chef_fields(body: dict) -> dict:
    """The editable fields of an author from a request body. Only the keys present
    are returned, so a PATCH changes nothing it was not sent. Raises ValueError."""
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    out = {}
    for k in ("display_name", "home_domain", "about_url", "bio_short", "bio", "notes"):
        if k in body:
            out[k] = (str(body.get(k) or "").strip() or None)
    if "kind" in body:
        out["kind"] = str(body.get("kind") or "").strip().lower()
    if "aliases" in body:
        a = body.get("aliases")
        if isinstance(a, str):
            a = a.replace("\n", ",").split(",")
        if a is not None and not isinstance(a, list):
            raise ValueError("other spellings must be a list, or text separated by commas")
        out["aliases"] = list(dict.fromkeys(str(x).strip() for x in (a or []) if str(x).strip()))
    return out


def _chef_guard(conn, f: dict, body: dict, chef: Optional[dict]) -> dict:
    """Shared by create and update: no spelling may belong to another author; the
    curator's own biography text is released by saving it (bio_status 'ok'), an
    emptied one is no biography, and either way the old check's findings go."""
    from input.pipeline import chefs as chefs_lib
    index = chefs_lib.author_index(conn)
    own = chefs_lib.credit_key(chef["name"]) if chef else None
    for a in f.get("aliases", []):
        owner = index.get(chefs_lib.credit_key(a))
        if owner and chefs_lib.credit_key(owner) != own:
            raise ValueError(f"{a!r} is already {owner!r}, or one of their spellings. Merge the two authors instead.")
    bio = f.get("bio", (chef or {}).get("bio"))
    short = f.get("bio_short", (chef or {}).get("bio_short"))
    if "bio_status" in (body or {}):
        status = str(body.get("bio_status") or "").strip()
        if status == "ok" and not (bio or short):
            raise ValueError("there is no biography to approve")
        f["bio_status"] = status
        if status == "ok":
            f["bio_method"] = "curator"
            f["bio_check"] = None
    if ("bio" in f or "bio_short" in f) and not (bio or short):
        f["bio_status"] = "none"
        f["bio_check"] = None
    return f


@app.get("/chefs")
def list_chefs_endpoint():
    """Every author, most recipes first, with the flags the editor's search filters
    on: photo_to_confirm, bio_held, bio_missing."""
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chefs_lib.ensure_chefs_table(conn)
        return {"chefs": chefs_lib.list_chefs(conn)}


@app.get("/chefs/{name:path}")
def get_chef_endpoint(name: str):
    """One author: every field, the recipes credited to them, and whether they can
    be deleted (not while recipes credit them)."""
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        counts = chefs_lib.credit_counts(conn)
        recipes = chefs_lib.recipes_for_chef(conn, chef["name"])
        try:
            chef["bio_check"] = json.loads(chef.get("bio_check") or "{}")
        except Exception:
            chef["bio_check"] = {}
        return {"chef": chef, "recipes": recipes, "recipe_count": chefs_lib.count_recipes(conn, chef["name"], counts)}


@app.post("/chefs")
async def create_chef_endpoint(request: Request):
    """Add an author. Body: {name, display_name?, kind?, aliases?, home_domain?, ...}.
    `name` is the credit as it appears on recipes and never changes afterwards."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chefs_lib.ensure_chefs_table(conn)
        try:
            f = _chef_fields(body)
            name = str((body or {}).get("name") or "").strip()
            if not name:
                raise ValueError("an author needs a name: the credit as it appears on their recipes")
            taken = chefs_lib.author_index(conn).get(chefs_lib.credit_key(name))
            if taken:
                raise ValueError(f"{name!r} is already an author, or another spelling of {taken!r}")
            f = _chef_guard(conn, f, body, None)
            return chefs_lib.upsert_chef(conn, name, **f)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/chefs/{name:path}")
async def update_chef_endpoint(name: str, request: Request):
    """Change an author's fields. A biography edited here by the curator is the
    curator's own text: send bio_status 'ok' with it to release it."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        try:
            f = _chef_guard(conn, _chef_fields(body), body, chef)
            return chefs_lib.upsert_chef(conn, chef["name"], **f)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/chefs/{name:path}")
def delete_chef_endpoint(name: str, request: Request):
    """Remove an author. 409 with the reason while recipes are credited to them."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        try:
            chefs_lib.delete_chef(conn, chef["name"])
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return {"deleted": chef["name"]}


@app.post("/chefs/{name:path}/merge")
async def merge_chef_endpoint(name: str, request: Request):
    """Fold this author into another. Body: {into}. This author's name and
    spellings become spellings of the other, which keeps its own biography."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        try:
            return chefs_lib.merge_chef(conn, chef["name"], str((body or {}).get("into") or "").strip())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/chefs/{name:path}/photo")
async def chef_photo_endpoint(name: str, request: Request):
    """The curator's look at a collected photo. Body: {confirm: true|false}, or
    {url, source?} to take a photo from an address (copied into our image store)."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import chefs as chefs_lib
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        try:
            if isinstance(body, dict) and str(body.get("url") or "").strip():
                url = str(body["url"]).strip()
                if not chefs_lib.is_public_http_url(url):
                    raise ValueError("a photo address must be a public http:// or https:// address")
                got = chefs_lib.set_photo(conn, chef["name"], url, str(body.get("source") or url).strip(),
                                          replace_confirmed=True)
                if got is None:
                    raise ValueError("that picture could not be fetched and stored, or it is a generic avatar")
                return got
            if not isinstance(body, dict) or "confirm" not in body:
                raise ValueError("send {confirm: true|false} or {url}")
            if not isinstance(body["confirm"], bool):
                raise ValueError("confirm must be true or false")
            return chefs_lib.confirm_photo(conn, chef["name"], body["confirm"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/chefs/{name:path}/write-bio")
def chef_write_bio_endpoint(name: str, request: Request):
    """Write the biography again from the author's sources (their own pages,
    Wikipedia, our site record) and check it. Takes up to a minute."""
    _require_perm(request, "manage_dishes")
    from intake import chef_bios
    with _db() as conn:
        chef = _chef_or_404(conn, name)
        try:
            return chef_bios.write_bio(conn, chef["name"], force=True, strict=True)
        except Exception as e:
            print(f"[ERROR] write-bio({name!r}) failed: {e}")
            raise HTTPException(status_code=502, detail=f"The biography could not be written: {e}") from e


# ---- Places: the controlled list of where food comes from, and dish links to it
# (input/pipeline/places.py). Read by anyone; a link is changed by a dish manager.
@app.get("/places")
def list_places_endpoint():
    """Every place, parents before children, with how many dishes sit at each and
    beneath each, and how many of those links are still unconfirmed proposals."""
    from input.pipeline import places as places_lib
    try:
        with _db() as conn:
            return {"places": places_lib.list_places(conn)}
    except Exception as e:
        print(f"[ERROR] list_places failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/places/{key}")
def get_place_endpoint(key: str, confirmed_only: int = 0, here_only: int = 0):
    """One place and the dishes linked to it (and, unless here_only=1, to every
    place beneath it). confirmed_only=1 leaves out proposals."""
    from input.pipeline import places as places_lib
    with _db() as conn:
        place = places_lib.get_place(conn, (key or "").strip().lower())
        if place is None:
            raise HTTPException(status_code=404, detail="Place not found")
        return {"place": place, "path": places_lib.path_name(conn, place["key"]),
                "ancestors": places_lib.ancestors(conn, place["key"]),
                "blockers": places_lib.blockers(conn, place["key"]),
                "dishes": places_lib.dishes_for_place(
                    conn, place["key"], include_descendants=not bool(int(here_only or 0)),
                    confirmed_only=bool(int(confirmed_only or 0)))}


def _place_fields(body: dict) -> dict:
    """The editable fields of a place from a request body (forms/places.html).
    Raises ValueError on a body that is not an object or a position that is not
    a whole number, so the endpoints answer 400 and not 500."""
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    aka = body.get("also_known")
    if isinstance(aka, str):
        aka = [a.strip() for a in aka.replace("\n", ",").split(",")]
    order = body.get("sort_order")
    if order is None or str(order).strip() == "":
        order = None
    else:
        try:
            order = int(str(order).strip())
        except (TypeError, ValueError):
            raise ValueError("position must be a whole number, or empty") from None
    return {"name": str(body.get("name") or "").strip(),
            "kind": str(body.get("kind") or "").strip().lower(),
            "parent_key": (str(body.get("parent_key") or "").strip().lower() or None),
            "also_known": [str(a).strip() for a in (aka or []) if str(a).strip()],
            "notes": (str(body.get("notes") or "").strip() or None),
            "sort_order": order}


@app.post("/places")
async def create_place_endpoint(request: Request):
    """Add a place. Body: {name, kind: country|region|locality|diaspora, parent_key?,
    also_known?: [..] or "a, b", notes?, sort_order?}. The key is made here from the
    parent and the name; the curator never types one."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import places as places_lib
    with _db() as conn:
        try:
            f = _place_fields(body)
            key = places_lib.make_key(conn, f["name"], f["parent_key"])
            return places_lib.upsert_place(conn, key=key, **f)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/places/{key}")
async def update_place_endpoint(key: str, request: Request):
    """Change a place's name, level, parent, other names, notes or order. The key
    stays as it is, so every dish link stays attached."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import places as places_lib
    key = (key or "").strip().lower()
    with _db() as conn:
        cur = places_lib.get_place(conn, key)
        if cur is None:
            raise HTTPException(status_code=404, detail="Place not found")
        try:
            if not isinstance(body, dict):
                raise ValueError("the request body must be a JSON object")
            f = _place_fields({**cur, **body})
            if f["parent_key"] and f["parent_key"] in places_lib.descendants(conn, key):
                raise ValueError("a place cannot be moved inside itself")
            return places_lib.upsert_place(conn, key=key, **f)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/places/{key}")
def delete_place_endpoint(key: str, request: Request):
    """Remove a place nothing depends on. 409 with the reason when it still has
    places inside it or dishes linked to it."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import places as places_lib
    with _db() as conn:
        try:
            if not places_lib.delete_place(conn, (key or "").strip().lower()):
                raise HTTPException(status_code=404, detail="Place not found")
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
    return {"deleted": True, "key": key}


@app.post("/places/{key}/merge")
async def merge_place_endpoint(key: str, request: Request):
    """Fold this place into another. Body: {into: <place key>}. Its dish links and
    the places inside it move across; a dish linked to both keeps one link."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import places as places_lib
    with _db() as conn:
        try:
            return places_lib.merge_place(conn, (key or "").strip().lower(),
                                          str(body.get("into") or "").strip().lower())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/places/{key}/confirm")
async def confirm_place_links_endpoint(key: str, request: Request):
    """Accept every proposed link at this place and beneath it. Body (optional):
    {here_only?: bool, basis?: curator|articles|model|field}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception:
        body = {}
    from input.pipeline import places as places_lib
    with _db() as conn:
        try:
            n = places_lib.confirm_links(conn, (key or "").strip().lower(),
                                         include_descendants=not bool(body.get("here_only")),
                                         basis=(str(body["basis"]).strip().lower() if body.get("basis") else None))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    return {"accepted": n}


@app.patch("/dishes/{name}/places/{place_key}")
async def update_dish_place_endpoint(name: str, place_key: str, request: Request):
    """Change one link: {role?, confirmed?, note?}. Accepting a proposal sets
    confirmed and leaves what it rested on as it was."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import places as places_lib
    with _db() as conn:
        try:
            link = places_lib.update_link(
                conn, name, (place_key or "").strip().lower(),
                role=(str(body["role"]) if body.get("role") else None),
                confirmed=(bool(body["confirmed"]) if "confirmed" in body else None),
                note=(str(body["note"]) if "note" in body and body["note"] is not None else None))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if link is None:
            raise HTTPException(status_code=404, detail="No such link")
        return {"link": link}


@app.post("/dishes/{name}/places")
async def link_dish_place_endpoint(name: str, request: Request):
    """Attach the dish to a place, or change/confirm an existing link. Body:
    {place_key, role?: origin|signature|also, note?: str, evidence?: str}. A link
    made here is the curator's, so it is stored confirmed."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import places as places_lib
    with _db() as conn:
        dish = dishes_lib.get_dish(conn, name)
        if dish is None:
            raise HTTPException(status_code=404, detail="Dish not found")
        try:
            link = places_lib.link_dish(
                conn, dish["name"], str(body.get("place_key") or "").strip().lower(),
                role=str(body.get("role") or "origin"), basis="curator",
                evidence=(str(body["evidence"]).strip() or None) if body.get("evidence") else None,
                note=(str(body["note"]).strip() or None) if body.get("note") else None)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"dish": dish["name"], "link": link, "places": places_lib.places_for_dish(conn, dish["name"])}


@app.delete("/dishes/{name}/places/{place_key}")
def unlink_dish_place_endpoint(name: str, place_key: str, request: Request):
    """Remove one link between a dish and a place. The place itself stays."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import places as places_lib
    with _db() as conn:
        # No dish lookup: a link whose dish has since been deleted must still be
        # removable, or it would be counted under its place for ever.
        removed = places_lib.unlink_dish(conn, name, (place_key or "").strip().lower())
        if not removed:
            raise HTTPException(status_code=404, detail="No such link")
        return {"dish": name, "removed": removed, "places": places_lib.places_for_dish(conn, name)}


# ---- Cuisines: the controlled list of cooking traditions, shared by dishes, domains,
# recipes and authors (input/pipeline/cuisines.py; details drafted from Wikipedia by
# input/pipeline/cuisine_details.py). Read by anyone; changed by a dish manager.
@app.get("/cuisines")
def list_cuisines_endpoint():
    """Every cuisine as a tree along main parents (groups first), with link counts."""
    from input.pipeline import cuisines as cuisines_lib
    try:
        with _db() as conn:
            return {"cuisines": cuisines_lib.list_all(conn)}
    except Exception as e:
        print(f"[ERROR] list_cuisines failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/cuisines/{key}")
def get_cuisine_endpoint(key: str, descendants: int = 0):
    """One cuisine: its record and details, parents, children, places, what stands in
    the way of deleting it, and the content linked to it (descendants=1 adds content
    linked to the cuisines beneath it)."""
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        c = cuisines_lib.get(conn, key)
        if c is None:
            raise HTTPException(status_code=404, detail="Cuisine not found")
        return {"cuisine": c, "path": cuisines_lib.primary_path(conn, c["key"]),
                "parents": cuisines_lib.parents(conn, c["key"]),
                "children": cuisines_lib.children(conn, c["key"]),
                "places": cuisines_lib.places_for(conn, c["key"]),
                "blockers": cuisines_lib.blockers(conn, c["key"]),
                "links": cuisines_lib.links_for(conn, c["key"], include_descendants=bool(int(descendants or 0)))}


def _cuisine_fields(body: dict) -> dict:
    """The editable record fields of a cuisine from a request body (forms/cuisines.html)."""
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    aka = body.get("also_known")
    if isinstance(aka, str):
        aka = [a.strip() for a in aka.replace("\n", ",").split(",")]
    order = body.get("sort_order")
    if order is None or str(order).strip() == "":
        order = None
    else:
        try:
            order = int(str(order).strip())
        except (TypeError, ValueError):
            raise ValueError("position must be a whole number, or empty") from None
    s = lambda k: (str(body.get(k) or "").strip() or None)  # noqa: E731
    return {"name": str(body.get("name") or "").strip(), "kind": (s("kind") or "cuisine").lower(),
            "continent": s("continent"), "world_region": s("world_region"),
            "wikipedia_title": s("wikipedia_title"),
            "also_known": [str(a).strip() for a in (aka or []) if str(a).strip()],
            "notes": s("notes"), "sort_order": order}


def _cuisine_details(body: dict):
    from input.pipeline import cuisines as cuisines_lib
    d = body.get("details") if isinstance(body, dict) else None
    if not isinstance(d, dict):
        return None
    return {k: d[k] for k in cuisines_lib.DETAIL_FIELDS if k in d}


@app.post("/cuisines")
async def create_cuisine_endpoint(request: Request):
    """Add a cuisine. Body: {name, kind?: cuisine|group, parent_key?, continent?, world_region?,
    wikipedia_title?, also_known?, notes?, sort_order?, details?}. The key is made from the name."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            f = _cuisine_fields(body)
            key = cuisines_lib.make_key(conn, f["name"])
            c = cuisines_lib.upsert(conn, key=key, details=_cuisine_details(body), **f)
            pk = str(body.get("parent_key") or "").strip().lower()
            if pk:
                cuisines_lib.add_parent(conn, key, pk)
            return c
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/cuisines/{key}")
async def update_cuisine_endpoint(key: str, request: Request):
    """Change a cuisine's record and/or its details ({details: {...}} - saved details are
    the curator's from then on). The key never changes, so every link stays attached."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        cur = cuisines_lib.get(conn, key)
        if cur is None:
            raise HTTPException(status_code=404, detail="Cuisine not found")
        try:
            if not isinstance(body, dict):
                raise ValueError("the request body must be a JSON object")
            f = _cuisine_fields({**cur, **{k: v for k, v in body.items() if k != "details"}})
            return cuisines_lib.upsert(conn, key=cur["key"], details=_cuisine_details(body),
                                       details_source="curator", **f)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/cuisines/{key}")
def delete_cuisine_endpoint(key: str, request: Request):
    """Remove a cuisine nothing depends on; 409 with the reason otherwise."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            if not cuisines_lib.delete(conn, (key or "").strip().lower()):
                raise HTTPException(status_code=404, detail="Cuisine not found")
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
    return {"deleted": True, "key": key}


@app.post("/cuisines/{key}/merge")
async def merge_cuisine_endpoint(key: str, request: Request):
    """Fold this cuisine into another. Body: {into: <cuisine key>}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            return cuisines_lib.merge(conn, (key or "").strip().lower(), str(body.get("into") or "").strip().lower())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/cuisines/{key}/parents")
async def add_cuisine_parent_endpoint(key: str, request: Request):
    """Put the cuisine under another, or in a group. Body: {parent_key, primary?: bool}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            return {"parents": cuisines_lib.add_parent(
                conn, (key or "").strip().lower(), str(body.get("parent_key") or "").strip().lower(),
                primary=(bool(body["primary"]) if "primary" in body else None))}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/cuisines/{key}/parents/{parent_key}")
def remove_cuisine_parent_endpoint(key: str, parent_key: str, request: Request):
    _require_perm(request, "manage_dishes")
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        return {"parents": cuisines_lib.remove_parent(conn, (key or "").strip().lower(),
                                                      (parent_key or "").strip().lower())}


@app.post("/cuisines/{key}/places")
async def link_cuisine_place_endpoint(key: str, request: Request):
    """Link the cuisine to a place. Body: {place_key}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            return {"places": cuisines_lib.link_place(conn, (key or "").strip().lower(),
                                                      str(body.get("place_key") or "").strip().lower())}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/cuisines/{key}/places/{place_key}")
def unlink_cuisine_place_endpoint(key: str, place_key: str, request: Request):
    _require_perm(request, "manage_dishes")
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        return {"places": cuisines_lib.unlink_place(conn, (key or "").strip().lower(),
                                                    (place_key or "").strip().lower())}


@app.post("/cuisines/{key}/links")
async def link_cuisine_content_endpoint(key: str, request: Request):
    """Link content to the cuisine. Body: {entity_type: dish|domain|recipe|chef, entity_key,
    role?: main|also, note?}. A link made here is the curator's, so it is stored confirmed."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            return {"link": cuisines_lib.link(
                conn, str(body.get("entity_type") or "").strip(), str(body.get("entity_key") or "").strip(),
                (key or "").strip().lower(), role=str(body.get("role") or "main"), basis="curator",
                note=(str(body["note"]).strip() or None) if body.get("note") else None)}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/cuisines/{key}/links/{entity_type}/{entity_key:path}")
async def update_cuisine_link_endpoint(key: str, entity_type: str, entity_key: str, request: Request):
    """Change one link: {role?, confirmed?, note?}. Accepting keeps what it rested on."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        try:
            ok = cuisines_lib.update_link(
                conn, entity_type, entity_key, (key or "").strip().lower(),
                role=(str(body["role"]) if body.get("role") else None),
                confirmed=(bool(body["confirmed"]) if "confirmed" in body else None),
                note=(str(body["note"]) if "note" in body and body["note"] is not None else None))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="No such link")
        return {"ok": True}


@app.delete("/cuisines/{key}/links/{entity_type}/{entity_key:path}")
def unlink_cuisine_content_endpoint(key: str, entity_type: str, entity_key: str, request: Request):
    """Remove one link; the content and the cuisine both stay."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        if not cuisines_lib.unlink(conn, entity_type, entity_key, (key or "").strip().lower()):
            raise HTTPException(status_code=404, detail="No such link")
    return {"removed": True}


@app.post("/cuisines/{key}/confirm")
async def confirm_cuisine_links_endpoint(key: str, request: Request):
    """Accept every proposed link at this cuisine. Body (optional): {entity_type?}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception:
        body = {}
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        return {"accepted": cuisines_lib.confirm_links(conn, (key or "").strip().lower(),
                                                       etype=(body or {}).get("entity_type") or None)}


@app.post("/cuisines/{key}/in-use")
async def cuisine_in_use_endpoint(key: str, request: Request):
    """Switch a cuisine in or out of use. Body: {on: bool}. Hidden cuisines stay stored
    (with their Wikipedia link and tree) but leave pickers, lists and books; switching one
    on also switches on its main parents."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        if cuisines_lib.get(conn, key) is None:
            raise HTTPException(status_code=404, detail="Cuisine not found")
        n = cuisines_lib.set_in_use(conn, [key], bool((body or {}).get("on")))
        return {"changed": n, "cuisine": cuisines_lib.get(conn, key)}


@app.post("/cuisines/{key}/draft")
def draft_cuisine_details_endpoint(key: str, request: Request):
    """Draft the cuisine's details from its Wikipedia article, in our own words (one model
    call). Saves NOTHING: the editor fills its form and the curator saves."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import cuisine_details
    try:
        with _db() as conn:
            return cuisine_details.draft(conn, (key or "").strip().lower())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


# ---- Interludes: standalone, reusable cookbook features ("A Taste of Crete"), about a
# cuisine, a place, an occasion or a theme; a cookbook will point to them
# (input/pipeline/interludes.py; drafted by input/pipeline/interlude_writer.py).
def _interlude_fields(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    keep = ("title", "subtitle", "subject_kind", "cuisine_key", "place_key", "subject_text", "intro",
            "sidebar_title", "sidebar", "image_url", "notes")
    f = {k: body.get(k) for k in keep}
    f["title"] = str(f.get("title") or "").strip()
    f["subject_kind"] = str(f.get("subject_kind") or "").strip().lower()
    if "dishes" in body:
        f["dishes_list"] = [{"dish": str((d or {}).get("dish") or "").strip(), "blurb": (d or {}).get("blurb")}
                            for d in (body.get("dishes") or []) if isinstance(d, dict)]
    if body.get("model"):
        f["model"] = str(body["model"])
    return f


@app.get("/interludes")
def list_interludes_endpoint():
    from input.pipeline import interludes as il
    with _db() as conn:
        return {"interludes": il.list_all(conn)}


@app.get("/interludes/{key}")
def get_interlude_endpoint(key: str):
    """One interlude with its dishes, plus the dishes its subject reaches (candidates)."""
    from input.pipeline import interludes as il
    with _db() as conn:
        d = il.get(conn, key)
        if d is None:
            raise HTTPException(status_code=404, detail="Interlude not found")
        d["candidates"] = il.candidates(conn, subject_kind=d["subject_kind"], cuisine_key=d.get("cuisine_key"),
                                        place_key=d.get("place_key"))
        return d


@app.get("/interlude-candidates")
def interlude_candidates_endpoint(subject_kind: str, cuisine_key: str = "", place_key: str = ""):
    from input.pipeline import interludes as il
    with _db() as conn:
        return {"candidates": il.candidates(conn, subject_kind=subject_kind, cuisine_key=cuisine_key or None,
                                            place_key=place_key or None)}


@app.post("/interludes")
async def create_interlude_endpoint(request: Request):
    """Create an interlude. Body: {title, subject_kind, cuisine_key|place_key|subject_text, subtitle?,
    intro?, sidebar_title?, sidebar?, image_url?, notes?, dishes?: [{dish, blurb}], model?}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import interludes as il
    with _db() as conn:
        try:
            return il.upsert(conn, key=None, source="curator", **_interlude_fields(body))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.patch("/interludes/{key}")
async def update_interlude_endpoint(key: str, request: Request):
    """Save an interlude (the whole form; a saved interlude is the curator's). The key never changes."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import interludes as il
    with _db() as conn:
        if il.get(conn, key) is None:
            raise HTTPException(status_code=404, detail="Interlude not found")
        try:
            return il.upsert(conn, key=key, source="curator", **_interlude_fields(body))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/interludes/{key}")
def delete_interlude_endpoint(key: str, request: Request):
    _require_perm(request, "manage_dishes")
    from input.pipeline import interludes as il
    with _db() as conn:
        if not il.delete(conn, key):
            raise HTTPException(status_code=404, detail="Interlude not found")
    return {"deleted": True, "key": key}


@app.post("/interlude-draft")
async def draft_interlude_endpoint(request: Request):
    """Draft an interlude from its subject (one model call). Body: {subject_kind, cuisine_key?,
    place_key?, subject_text?}. Saves NOTHING: the editor fills its form."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    from input.pipeline import interlude_writer
    try:
        with _db() as conn:
            return interlude_writer.draft(conn, subject=body if isinstance(body, dict) else {})
    except (LookupError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.get("/content-cuisines/{entity_type}/{entity_key:path}")
def content_cuisines_endpoint(entity_type: str, entity_key: str):
    """The cuisines one dish, domain, recipe or author is linked to (for the other editors)."""
    from input.pipeline import cuisines as cuisines_lib
    with _db() as conn:
        return {"cuisines": cuisines_lib.cuisines_for(conn, entity_type, entity_key)}


@app.post("/dishes")
async def create_dish_endpoint(request: Request):
    _require_perm(request, "manage_dishes")
    """Create a new dish. Body:
        {
          "name": "Spaghetti and Meat Sauce",       (required, unique, immutable)
          "queries": ["spaghetti with meat sauce",  (required, non-empty)
                      "spaghetti and meat sauce"],
          "top_n_serpapi": 25,                       (optional, default 25)
          "top_n_final": 10,                         (optional, default 10)
          "refresh_ttl_days": 30,                    (optional; null = manual-only)
          "notes": "..."                             (optional)
        }
    """
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    try:
        name, queries, top_serp, top_final, ttl, notes, description = \
            dishes_lib.validate_create_payload(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    # TYPO GUARD (2026-11-27): a dish name is an immutable join key, so a
    # misspelling cannot be cleanly renamed later ("Seared Scallope"). One small
    # model call; a hit stops the create with a 409 the editor turns into "use
    # the suggestion / create as typed". `spelling_ok` (or force) overrides.
    # Never blocks on a failure to check.
    if not payload.get("force") and not payload.get("spelling_ok"):
        try:
            from input.pipeline import dish_name_check as _dnc
            _typo = (await asyncio.to_thread(_dnc.check, name)) if _dnc.enabled() else None
        except Exception as _te:
            _typo = None
            print(f"[CREATE-DISH] typo guard skipped: {type(_te).__name__}: {_te}")
        if _typo:
            raise HTTPException(status_code=409, detail={
                "message": (f"{name!r} looks misspelled. Did you mean {_typo['suggestion']!r}? "
                            "A dish's name cannot be changed after it is created."),
                "typo": _typo})
    # DUPLICATE GATE (2026-09-19): does the catalog already hold this dish under
    # another name? Asked of the recipes' own vectors (dish_match.coverage_evidence),
    # because names cannot tell "Boeuf" from "Beef". A hit stops the create with a
    # 409 the editor turns into "add an alias instead / create anyway"; the curator
    # overrides with force=true. Never blocks on a failure to measure.
    if not payload.get("force"):
        try:
            from input.pipeline import dish_match as _dmc
            with _db() as _gc:
                _ev = _dmc.coverage_evidence(_gc, name)
        except Exception as _ge:
            _ev = None
            print(f"[CREATE-DISH] duplicate gate skipped: {type(_ge).__name__}: {_ge}")
        if _ev and _ev.get("tier"):
            _k = round(_ev["share"] * _ev["n"])
            _msg = (f"{name!r} looks like the existing dish {_ev['dish']!r}: {_k} of "
                    f"{_ev['n']} recipes that call themselves {name!r} sit closest to it "
                    f"(typical distance {_ev['median']}). "
                    + ("Add it as an alias on that dish instead" if _ev["tier"] == "same"
                       else "Check that dish first")
                    + ", or create it anyway.")
            raise HTTPException(status_code=409, detail={"message": _msg, "similar": _ev})
    try:
        with _db() as conn:
            created = dishes_lib.create_dish(
                conn,
                name=name, queries=queries,
                top_n_serpapi=top_serp, top_n_final=top_final,
                refresh_ttl_days=ttl, notes=notes,
                description=description,
            )
            # create_dish now auto-describes + embeds inside the write itself,
            # so every caller gets it and not just this endpoint. Re-read so the
            # response reflects the auto-filled description + chapter.
            created = dishes_lib.get_dish(conn, name) or created
            # AUTO-REMATCH on create (2026-08-31): a hole-born dish stays at
            # cohort ZERO until a rematch re-aims the loose rows the holes
            # report counted — 'Baked Chicken Breast' measured empty, the
            # curator hunted a bug, one rematch later it held 43 rows. The
            # sweep is free (~20s) and entity-skipped if one is in flight.
            try:
                existing = jobs_lib.find_in_flight_for_entity(conn, "dish-rematch:all")
                if not existing:
                    # notify=False: this run's flagged moves go to its log, not to
                    # the curator's inbox. Ten dishes created the morning of
                    # 2026-11-24 sent ten emails, each repeating the same three
                    # held moves. The nightly run and the Dishes page's "Run dish
                    # check" still email.
                    job_id = jobs_lib.enqueue_job(conn, type="dish_rematch",
                                                  params={"notify": False},
                                                  entity_ref="dish-rematch:all")
                    _spawn_job_runner(job_id)
                    created["rematch_job_id"] = job_id
            except Exception as e:
                print(f"[CREATE-DISH] auto-rematch enqueue skipped: {e}")
            return created
    except sqlite3.IntegrityError:
        # PRIMARY KEY COLLATE NOCASE — duplicate (case-insensitive) name.
        # `from None`: the handler is already specific to this one integrity
        # error, so the chained IntegrityError restates what the comment says.
        raise HTTPException(status_code=409,
                            detail=f"Dish {name!r} already exists") from None
    except Exception as e:
        print(f"[ERROR] create_dish failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/dishes/{name}/describe")
async def describe_dish_endpoint(name: str, request: Request):
    """The dish editor's Retry button: PROPOSE a new description, written from
    evidence (a web search for the dish, the recipes filed under it, the
    curator's notes) by input.pipeline.dish_describe. Saves NOTHING: the editor
    puts the text in the Description box and the curator Saves, which is what
    rebuilds the matching profile. Body (all optional):
    {"previous": the text now in the box, "notes": the curator notes box}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception:
        body = {}
    from input.pipeline import dish_describe
    with _db() as conn:
        dish = dishes_lib.get_dish(conn, name)
        if dish is None:
            raise HTTPException(status_code=404, detail="Dish not found")
        recipes = dish_describe.recipes_evidence(conn, dish["name"])
    out = await asyncio.to_thread(
        dish_describe.describe, dish, recipes=recipes,
        notes=str(body["notes"]) if "notes" in body else None,
        previous=str(body["previous"]) if "previous" in body else None)
    if not out.get("description"):
        raise HTTPException(status_code=502, detail="The description could not be written just now. Try again.")
    return out


@app.post("/dishes/{name}/describe-suggestion/dismiss")
def dismiss_dish_description_suggestion(name: str, request: Request):
    """The curator read the after-refresh suggestion and kept their description.
    It is not raised again for this wording."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import dish_describe
    with _db() as conn:
        return {"dismissed": dish_describe.dismiss(conn, name)}


@app.patch("/dishes/{name}")
async def update_dish_endpoint(name: str, request: Request):
    _require_perm(request, "manage_dishes")
    """Partial update. Body may include any subset of {queries,
    top_n_serpapi, top_n_final, refresh_ttl_days, notes}. The name
    field is intentionally not updatable — it's the join key into
    master_recipes._master.dish; renaming would orphan recipe rows.
    To rename, delete + recreate."""
    try:
        patch = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    if "name" in patch:
        raise HTTPException(
            status_code=400,
            detail="Dish name is immutable (join key into master_recipes). "
                   "Delete + recreate to rename.",
        )
    try:
        with _db() as conn:
            try:
                updated = dishes_lib.update_dish(conn, name, patch)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            if updated is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            # update_dish re-embeds inside the write, so an edit made by a
            # script or a job cannot leave the vector describing old queries.
            # Re-read to pick up anything that refresh auto-filled.
            updated = dishes_lib.get_dish(conn, name) or updated
            return updated
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] update_dish({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.put("/dishes/{name}/parent")
async def set_dish_parent(name: str, request: Request):
    """Set or clear a dish's PARENT from the dish form (2026-12-17). Body
    {"parent": "<dish name>"} links it (dish_parents.decide: both dishes exist,
    no self-link, no cycle, family depth <= 3); {"parent": null} takes it out
    of its family (dish_parents.unlink). Adding a CHILD from the parent's form
    is the same call made on the child. Returns the dish as GET /dishes/{name}."""
    _require_perm(request, "manage_dishes")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    if not isinstance(body, dict) or "parent" not in body:
        raise HTTPException(status_code=400, detail='Send {"parent": "<dish name>"} or {"parent": null}.')
    parent = body.get("parent")
    note = str(body.get("note") or "").strip()[:300]
    from input.pipeline import dish_parents
    try:
        with _db() as conn:
            if dishes_lib.get_dish(conn, name) is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            try:
                if parent in (None, ""):
                    dish_parents.unlink(conn, name, note=note)
                else:
                    dish_parents.decide(conn, name, str(parent), True, note=note or "linked in the dish form")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            return dishes_lib.get_dish(conn, name)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] set_dish_parent({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.patch("/dishes/{name}/rejects/{reject_id}")
async def update_dish_reject_status(name: str, reject_id: int, request: Request):
    """Update a reject's user-status + notes. Body:
        {status: 'new'|'recovered'|'skipped'|'unreachable', notes?: str}

    Staff-only (manage_dishes) since user marks affect what surfaces
    on subsequent refreshes. 'name' in the path is the dish name; the
    reject_id selects the specific row."""
    _require_perm(request, "manage_dishes")
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    status = (payload.get("status") or "").strip().lower()
    notes_raw = payload.get("notes")
    notes = notes_raw.strip() if isinstance(notes_raw, str) else None
    if notes == "":
        notes = None
    try:
        with _db() as conn:
            updated = dishes_lib.update_reject_status(
                conn, reject_id, status=status, notes=notes,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail="Reject not found")
            # Defensive: confirm the reject belongs to the named dish
            # (caller might have constructed a URL with a mismatched
            # name; the unique key is the id, but the dish_name in the
            # URL should match for sanity).
            if (updated.get("dish_name") or "").lower() != name.lower():
                raise HTTPException(
                    status_code=404,
                    detail=f"Reject {reject_id} is not under dish {name!r}",
                )
            return updated
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] update_dish_reject_status({name!r},{reject_id}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/extract-product")
async def extract_product_endpoint(request: Request):
    """Mine one retailer product page's staged markdown into a Product, AND return everything
    the product form needs in one shot: the extracted `product`, the reverse-table ATK `facts`
    for its URL/ASIN, and existing-product `matches` (for the 'add as a vendor to X?' prompt)."""
    # GATED 2026-07-30. Was open to any caller — a customer bookmarklet key,
    # or no credential at all, could drive it. Curator surface: the product
    # and review grabbers are the ADMIN bookmarklets. Which bookmarklet can do
    # what now falls out of the owner's permissions rather than needing a
    # separate scope system on the key.
    _require_perm(request, "edit_master")
    from extract.markdown_to_product import markdown_to_product
    from intake.products import catalog_store, review_facts
    body = await request.json()
    md = (body.get("markdown") or "").strip()
    source_url = body.get("source_url") or ""
    title = body.get("title") or ""
    if not md:
        raise HTTPException(status_code=400, detail="markdown required")
    product = markdown_to_product(md, source_url=source_url, title=title)
    if product is None:
        raise HTTPException(status_code=422, detail="could not extract a product from this page")
    offers = product.get("retailer_offers") or []
    asin = (offers[0].get("asin") if offers else "") or ""
    try:
        with _db() as conn:
            facts = review_facts.lookup(conn, asin=asin, url=source_url)
            matches = catalog_store.find_matches(conn, product)
    except Exception as e:
        print(f"[EXTRACT-PRODUCT] facts/matches lookup failed: {e}")
        facts, matches = [], {"exact": None, "candidates": []}
    return {"product": product, "facts": facts, "matches": matches}


@app.post("/products")
async def save_product_endpoint(request: Request):
    """Match-or-create save. Body: {product, merge_into?}. `merge_into` (a product_id) appends
    this vendor's offer to that product; omit it to auto-merge on the manufacturer key or create."""
    from intake.products import catalog_store
    body = await request.json()
    product = body.get("product")
    if not isinstance(product, dict):
        raise HTTPException(status_code=400, detail="product object required")
    try:
        with _db() as conn:
            return catalog_store.save_product(conn, product, merge_into=body.get("merge_into"))
    except Exception as e:
        print(f"[SAVE-PRODUCT] failed: {e}")
        raise HTTPException(status_code=500, detail=f"Save error: {e}") from e


@app.post("/product-fact-voice")
async def product_fact_voice_endpoint(request: Request):
    """Paraphrase one review fact into BCC's voice (brand-safe attribution) for the form."""
    from intake.products import review_facts
    body = await request.json()
    return {"text": review_facts.our_voice(body.get("fact") or {})}


@app.get("/product-facts")
def product_facts_endpoint(url: str = "", asin: str = ""):
    """Reverse-table lookup: ATK verdict facts for a product URL/ASIN (used by the form)."""
    from intake.products import review_facts
    with _db() as conn:
        return {"facts": review_facts.lookup(conn, asin=asin, url=url)}


@app.get("/product-catalog")
def product_catalog_endpoint():
    """Read-only product catalog (categories -> classes -> ranked products) for the demo
    viewer at /forms/products.html. Reads the existing product_categories/classes/products
    tables (the ATK-extracted catalog)."""
    from intake.products import catalog_store
    try:
        with _db() as conn:
            return catalog_store.list_catalog(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Catalog error: {e}") from e


@app.get("/products/list")
def products_list_endpoint():
    """Flat admin roster for the product ACDV editor (forms/products.html): every product +
    the distinct classes/categories present (used as datalist sources for the edit form).
    Separate from /product-catalog (the read-only category->class tree). See
    intake/products/catalog_store.list_products."""
    from intake.products import catalog_store
    with _db() as conn:
        products = catalog_store.list_products(conn)
        classes = [{"name": n, "category": c} for n, c in catalog_store.distinct_classes(conn)]
    categories = sorted({c["category"] for c in classes if c["category"]})
    return {"products": products, "classes": classes, "categories": categories}


@app.get("/products/{product_id}")
def product_get_endpoint(product_id: str):
    """One product's full data blob for the editor detail pane."""
    from intake.products import catalog_store
    with _db() as conn:
        p = catalog_store.get_product(conn, product_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    return p


@app.put("/products/{product_id}")
async def product_update_endpoint(product_id: str, request: Request):
    """Curator in-place edit of one product (merges a partial patch into the stored blob,
    re-normalizes + re-embeds, keeps columns + vec index in lockstep)."""
    from intake.products import catalog_store
    patch = await request.json()
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="patch object required")
    with _db() as conn:
        p = catalog_store.update_product(conn, product_id, patch)
    if p is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    return p


@app.delete("/products/{product_id}")
def product_delete_endpoint(product_id: str):
    """Delete one product. Loads sqlite-vec first so the AFTER DELETE trigger can clean
    products_vec (project_vec_delete_triggers)."""
    from intake.products import catalog_store
    with _db() as conn:
        _enable_vec_for_delete(conn)   # trg keeps products_vec (vec0) clean on delete
        ok = catalog_store.delete_product(conn, product_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Product not found.")
    return {"deleted": product_id}


@app.post("/products/{product_id}/realrank")
def product_realrank_endpoint(product_id: str, payload: dict = Body(default={})):
    """Kick off a RealRank analysis FOR this product and attach the result to its row.

    Enqueues the `realrank_research` job and returns {job_id} immediately — a full run is
    minutes (8 SERP + 8 unblocker fetches + a research call), so the form polls /jobs/{id}
    and tails the log rather than holding a request open. entity_ref locks the product, so
    a second click can't double-run it.

    The search identity comes from the DB ROW (brand + name) and, when we have one, the
    ASIN — never a string typed into the form (§3.1, the --dish rule). A known ASIN also
    lets Rainforest skip its search step.
    """
    from intake.products import catalog_store
    with _db() as conn:
        p = catalog_store.get_product(conn, product_id)
        if p is None:
            raise HTTPException(status_code=404, detail="Product not found.")
        # Most stored names already lead with the brand, so a naive brand + name gave
        # "Le Creuset Le Creuset Enameled Cast Iron..." — a worse search string and a worse
        # output filename. Only prepend when it isn't already there.
        brand = (p.get("brand") or "").strip()
        pname = (p.get("name") or "").strip()
        name = pname if (not brand or pname.lower().startswith(brand.lower())) \
            else f"{brand} {pname}".strip()
        if not name:
            raise HTTPException(status_code=400, detail="Product has no brand/name to research.")
        asin = next((o.get("asin") for o in (p.get("retailer_offers") or [])
                     if (o.get("asin") or "").strip()), "")
        entity_ref = f"product:{product_id}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "status": existing["status"], "already_running": True}
        params = {"product": name, "product_id": product_id}
        if brand:
            params["brand"] = brand
        if asin:
            params["asin"] = asin
        if payload.get("owner_sources"):
            params["owner_sources"] = payload["owner_sources"]
        job_id = jobs_lib.enqueue_job(conn, type="realrank_research", params=params,
                                      entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued", "product": name, "asin": asin}


@app.post("/products/{product_id}/curation/approve")
def product_curation_approve_endpoint(product_id: str, payload: dict = Body(default={})):
    """Staff sign-off on the PLACEMENT — where this product came in against its rivals.

    Separate from the RealStory gate on purpose: that approves what we said about the product
    on its own, this approves where we ranked it, and a curator can agree with one and not the
    other. Both reset on a re-run.
    """
    from intake.products import catalog_store
    who = (payload.get("who") or "").strip() or "staff"
    with _db() as conn:
        p = catalog_store.approve_curation(conn, product_id, who)
    if p is None:
        raise HTTPException(status_code=404, detail="Product or curation not found.")
    return {"product_id": product_id, "approved_by": who,
            "approved_at": (p.get("curation") or {}).get("approved_at")}


@app.post("/products/{product_id}/realstory/approve")
def product_realstory_approve_endpoint(product_id: str, payload: dict = Body(default={})):
    """Staff sign-off on the WRITE-UP. The gate between an automated assessment and anything
    that earns affiliate revenue off it. The score half needs no sign-off — it's arithmetic."""
    from intake.products import catalog_store
    who = (payload.get("who") or "").strip() or "staff"
    with _db() as conn:
        p = catalog_store.approve_realstory(conn, product_id, who)
    if p is None:
        raise HTTPException(status_code=404, detail="Product or RealStory assessment not found.")
    return {"product_id": product_id, "approved_by": who,
            "approved_at": (p.get("realstory") or {}).get("approved_at")}


# ---- Product collections ACDV editor (forms/product_collections.html) --------------
# A collection = a NAMED saved Amazon search URL. The curator builds the search by hand in
# Amazon's own UI until the result set is right; the URL carries every criterion, so the URL
# IS the query. A run keeps the WHOLE cohort (winners + also-rans) so selection is auditable.
# See intake/products/collections_store + memory/project_amazon_collection_selection.

@app.get("/product-collections")
def collections_list_endpoint():
    """Roster for the sidebar + the WS taxonomy options the form's category picker uses."""
    from intake.products import collections_store as cst
    with _db() as conn:
        rows = cst.list_collections(conn)
        try:
            cats = [{"id": r[0], "path": r[1]} for r in conn.execute(
                "SELECT id, ws_path FROM ws_categories ORDER BY ws_path")]
        except sqlite3.OperationalError:
            cats = []
    return {"collections": rows, "ws_categories": cats}


@app.get("/product-collections/{name}")
def collection_get_endpoint(name: str, order: str = "wilson"):
    """One collection + its full cohort (NOT just the winners — that's the point)."""
    from intake.products import collections_store as cst
    with _db() as conn:
        c = cst.get_collection(conn, name)
        if c is None:
            raise HTTPException(status_code=404, detail="Collection not found.")
        c["candidates"] = cst.list_candidates(conn, name, order=order)
    return c


@app.post("/product-collections")
async def collection_create_endpoint(request: Request):
    """Create a collection. Auto-classifies it against the WS taxonomy from its name+keyword
    (the same matcher the commerce join uses) unless the curator pinned a category."""
    from intake.products import collections_store as cst, easyparser as ep  # params_from_url only (no API call)
    body = await request.json()
    try:
        with _db() as conn:
            c = cst.create_collection(conn, body)
            if not c.get("ws_category_id"):
                params, _ = ep.params_from_url(c["url"])
                term = params.get("keyword") or c["name"]
                try:
                    from intake.products.equipment_match import classify_term
                    hit = classify_term(term, conn)
                    if hit.get("ws_category_id"):
                        c = cst.update_collection(conn, c["name"], {
                            "ws_category_id": hit["ws_category_id"],
                            "ws_path": hit.get("ws_path") or ""})
                except Exception as e:      # best-effort — never block creation
                    print(f"[COLLECTION] taxonomy match skipped: {e}")
        return c
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/product-collections/{name}")
async def collection_update_endpoint(name: str, request: Request):
    from intake.products import collections_store as cst
    body = await request.json()
    with _db() as conn:
        c = cst.update_collection(conn, name, body)
    if c is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    return c


@app.delete("/product-collections/{name}")
def collection_delete_endpoint(name: str):
    from intake.products import collections_store as cst
    with _db() as conn:
        ok = cst.delete_collection(conn, name)
    if not ok:
        raise HTTPException(status_code=404, detail="Collection not found.")
    return {"deleted": name}


@app.post("/product-collections/{name}/refresh")
def collection_refresh_endpoint(name: str):
    """Run the collection. Entity-locked, out-of-process, tailable — the URL never rides on
    argv (identity only, §3.1); the handler reads it from the DB."""
    from intake.products import collections_store as cst
    with _db() as conn:
        if cst.get_collection(conn, name) is None:
            raise HTTPException(status_code=404, detail="Collection not found.")
        entity_ref = f"collection:{name}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "status": existing["status"],
                    "already_running": True}
        job_id = jobs_lib.enqueue_job(conn, type="collection_refresh",
                                      params={"collection": name}, entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued", "stream_url": f"/jobs/{job_id}/stream"}


@app.post("/product-collections/{name}/medal")
async def collection_medal_endpoint(name: str, request: Request):
    """Curator-confirmed gold/silver/bronze on one candidate. Survives a refresh."""
    from intake.products import collections_store as cst
    body = await request.json()
    try:
        with _db() as conn:
            ok = cst.set_medal(conn, name, (body.get("asin") or "").strip(),
                               body.get("medal") or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    return {"collection": name, "asin": body.get("asin"), "medal": body.get("medal")}


def _screen_offclass_sync(name: str) -> dict:
    """Post-harvest relevance screen (curator ask, 2026-09-05: 'sweet paprika'
    returned smoked paprikas): ONE cheap haiku call over the candidate titles;
    candidates judged off-class get the standard per-ASIN exclusion (restorable,
    reason in the UI via the exclusion state). Deterministic guards stay in the
    page (the off-form chip); this is the judgment layer on top.

    Shared by the endpoint (curator button) AND the collection refresh job
    (2026-09-09): as a button only, it was never pressed for 'Alpine Cookbooks',
    whose quoted Amazon search came back padded with ten Filipino cookbooks
    that out-RealRanked the six Alpine ones and led the book run's evidence
    fetch. A pool is screened BEFORE it is measured or ranked."""
    from intake.products import collections_store as cst
    import llm
    with _db() as conn:
        coll = cst.get_collection(conn, name)
        if not coll:
            raise HTTPException(status_code=404, detail="Collection not found.")
        cands = [c for c in cst.list_candidates(conn, name)
                 if not c.get("excluded")] if hasattr(cst, "list_candidates") else []
        if not cands:
            rows = conn.execute(
                "SELECT asin, title FROM product_collection_candidates "
                "WHERE collection = ? AND (excluded IS NULL OR excluded = 0)", (name,)).fetchall()
            cands = [{"asin": a, "title": t} for a, t in rows]
    if not cands:
        return {"screened": 0, "excluded": []}
    listing = "\n".join(f"- {c['asin']}: {c['title']}" for c in cands if c.get("asin"))
    prompt = (
        f"A shopper searched for exactly: {coll['name']!r} (the product class). Below are "
        f"Amazon results. List ONLY the ASINs that are NOT that class — a different form "
        f"(smoked vs sweet, ground vs whole), a different product, an accessory, or a "
        f"bundle of something else. When unsure, keep it (do NOT list it). Reply as JSON: "
        f'{{"off_class": [{{"asin": "...", "reason": "three words"}}]}}\n\n{listing}')
    resp = llm.create(operation="collection_screen", model="claude-haiku-4-5",
                      max_tokens=1000, messages=[{"role": "user", "content": prompt}])
    text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
    import re as _re
    m = _re.search(r"\{.*\}", text, _re.S)
    out = []
    if m:
        try:
            for o in (json.loads(m.group(0)).get("off_class") or []):
                asin = (o.get("asin") or "").strip().upper()
                if asin:
                    with _db() as conn:
                        cst.set_excluded(conn, name, asin, True)
                    out.append({"asin": asin, "reason": o.get("reason") or "off-class"})
        except Exception as e:
            print(f"[SCREEN] parse failed: {e}")
    print(f"[SCREEN] {name}: {len(out)} candidate(s) excluded as off-class")
    return {"screened": len(cands), "excluded": out}


@app.post("/product-collections/{name}/screen-offclass")
async def collection_screen_offclass_endpoint(name: str):
    """Curator's button: re-run the off-class screen on demand (the refresh
    job already runs it once per harvest)."""
    return await asyncio.to_thread(_screen_offclass_sync, name)


@app.delete("/product-collections/{name}/candidates/{asin}")
def collection_candidate_exclude_endpoint(name: str, asin: str):
    """Curator removes one candidate from the cohort. A persistent per-ASIN
    exclusion, not a row delete — the cohort is delete-and-replace per
    refresh, so a bare delete would resurrect the junk on the next run.
    Clears any medal/shortlist flag; restorable."""
    from intake.products import collections_store as cst
    with _db() as conn:
        ok = cst.set_excluded(conn, name, asin.strip(), True)
    if not ok:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    return {"collection": name, "asin": asin, "excluded": True}


@app.post("/product-collections/{name}/candidates/{asin}/restore")
def collection_candidate_restore_endpoint(name: str, asin: str):
    """Undo an exclusion — the row rejoins the cohort with its stored scores."""
    from intake.products import collections_store as cst
    with _db() as conn:
        ok = cst.set_excluded(conn, name, asin.strip(), False)
    if not ok:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    return {"collection": name, "asin": asin, "excluded": False}


@app.post("/product-collections/{name}/materialize")
def collection_materialize_endpoint(name: str):
    """Medaled candidates -> catalog product rows (find-or-create, idempotent).
    In-process — three-ish rows and one embed each, not a job."""
    from intake.products import collections_store as cst
    try:
        with _db() as conn:
            return cst.materialize_medals(conn, name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        print(f"[MATERIALIZE] {name!r} failed: {e}")
        raise HTTPException(status_code=500, detail=f"Materialize failed: {e}") from e


# ---- Curated collections ACDV editor (forms/curated_collections.html) --------------
# The SECOND selection technique, beside the Amazon-search one above. A curated collection is
# a product CLASS ("Loaf pans"); the run reads what the named authorities published about it,
# ranks it, verifies the picks against our own data, and materializes product records.
# See intake/products/curated_collections + intake/products/curate/.

@app.get("/curated-collections")
def curated_list_endpoint():
    """Roster for the sidebar + the WS taxonomy options the form's category picker uses."""
    from intake.products import curated_collections as ccs
    with _db() as conn:
        rows = ccs.list_collections(conn)
        try:
            cats = [{"id": r[0], "path": r[1]} for r in conn.execute(
                "SELECT id, ws_path FROM ws_categories ORDER BY ws_path")]
        except sqlite3.OperationalError:
            cats = []
    return {"collections": rows, "ws_categories": cats}


@app.get("/curated-collections/{name}")
def curated_get_endpoint(name: str):
    """One collection + every placement it produced, with the reasoning attached."""
    from intake.products import curated_collections as ccs
    with _db() as conn:
        c = ccs.get_collection(conn, name)
        if c is None:
            raise HTTPException(status_code=404, detail="Curated collection not found.")
        c["picks"] = ccs.list_picks(conn, name)
    return c


@app.post("/curated-collections")
async def curated_create_endpoint(request: Request):
    """Create one. Auto-classifies against the WS taxonomy from the class name (the same
    matcher the commerce join uses) unless the curator pinned a category."""
    from intake.products import curated_collections as ccs
    body = await request.json()
    try:
        with _db() as conn:
            c = ccs.create_collection(conn, body)
            if not c.get("ws_category_id"):
                try:
                    from intake.products.equipment_match import classify_term
                    hit = classify_term(c["product_class"], conn)
                    if hit.get("ws_category_id"):
                        c = ccs.update_collection(conn, c["name"], {
                            "ws_category_id": hit["ws_category_id"],
                            "ws_path": hit.get("ws_path") or ""})
                except Exception as e:      # best-effort — never block creation
                    print(f"[CURATE] taxonomy match skipped: {e}")
        return c
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/curated-collections/{name}")
async def curated_update_endpoint(name: str, request: Request):
    from intake.products import curated_collections as ccs
    body = await request.json()
    try:
        with _db() as conn:
            c = ccs.update_collection(conn, name, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if c is None:
        raise HTTPException(status_code=404, detail="Curated collection not found.")
    return c


@app.delete("/curated-collections/{name}")
def curated_delete_endpoint(name: str):
    from intake.products import curated_collections as ccs
    with _db() as conn:
        ok = ccs.delete_collection(conn, name)
    if not ok:
        raise HTTPException(status_code=404, detail="Curated collection not found.")
    return {"deleted": name}


@app.delete("/curated-collections/{name}/picks/{slot}")
def curated_pick_exclude_endpoint(name: str, slot: str):
    """Curator rejects ONE pick. A persistent per-product ban (by ASIN, then
    brand+title) — not a row delete, because the authorities keep recommending
    it and the next run would just place it again. The row stays, flagged,
    with its reasoning kept for the record; restorable."""
    from intake.products import curated_collections as ccs
    with _db() as conn:
        ok = ccs.set_pick_excluded(conn, name, slot, True)
    if not ok:
        raise HTTPException(status_code=404, detail="Pick not found.")
    return {"collection": name, "slot": slot, "excluded": True}


@app.post("/curated-collections/{name}/picks/{slot}/restore")
def curated_pick_restore_endpoint(name: str, slot: str):
    """Lift the ban. Does not re-rank — the next run decides placements."""
    from intake.products import curated_collections as ccs
    with _db() as conn:
        ok = ccs.set_pick_excluded(conn, name, slot, False)
    if not ok:
        raise HTTPException(status_code=404, detail="Pick not found.")
    return {"collection": name, "slot": slot, "excluded": False}


@app.get("/curated-collections/{name}/captured-reviews")
def curated_captured_reviews_endpoint(name: str):
    """Which bookmarklet captures will join this collection's next run — the
    visibility half of the capture↔class linkage (the matching is fuzzy string
    logic on the capture's product_class; this line lets the curator SEE it and
    fix a miss by editing the review's product class in the Reviews editor)."""
    from intake.products import curated_collections as ccs
    from intake.products.curate.pipeline import matched_captures
    with _db() as conn:
        coll = ccs.get_collection(conn, name)
    if not coll:
        raise HTTPException(status_code=404, detail="Collection not found.")
    caps = matched_captures(coll["product_class"], coll.get("search_terms") or [])
    return [{"review_id": c["review_id"], "reviewer": c["reviewer"],
             "product_class": c["product_class"], "title": c["title"],
             "url": c["url"], "captured_at": c["captured_at"],
             "chars": len(c["markdown"]), "digest": c["digest"]} for c in caps]


@app.post("/curated-collections/{name}/picks/{slot}/ack-warning")
def curated_pick_ack_warning_endpoint(name: str, slot: str, payload: dict = Body(default={})):
    """Curator marks a pick's identity_warning as reviewed-and-fine (or un-marks
    with {"ack": false}). The cheap human intervention for a title-gate flag —
    the warning text stays for the audit trail, the alarm styling goes."""
    from intake.products import curated_collections as ccs
    ack = bool(payload.get("ack", True))
    with _db() as conn:
        ok = ccs.set_pick_warning_ack(conn, name, slot, ack)
    if not ok:
        raise HTTPException(status_code=404, detail="Pick not found.")
    return {"collection": name, "slot": slot, "warning_ack": ack}


@app.post("/curated-collections/{name}/picks/{slot}/set-asin")
def curated_pick_set_asin_endpoint(name: str, slot: str, payload: dict = Body(default={})):
    """Curator supplies the RIGHT ASIN for one pick — the Cheese Knife case
    (2026-09-05): the corpus blank-filler matched 'OXO … Good Grips' tokens to
    a loaf-pan review's buy link, and the only remedy was a whole paid re-run.
    Re-verifies identity against the new listing and re-pulls image/model/
    offers/owner evidence for that row alone — verify's own step-2/3 code, one
    row instead of all. A mismatched listing stamps a FRESH identity_warning
    rather than failing, so a wrong entry stays visible, not silent."""
    from intake.products import curated_collections as ccs
    from intake.products.curate import verify as cvf
    asin = (payload.get("asin") or "").strip().upper()
    if not cvf.ASIN_RE.match(asin):
        raise HTTPException(status_code=400, detail="ASIN must be 10 letters/digits.")
    with _db() as conn:
        pick = next((p for p in ccs.list_picks(conn, name) if p.get("slot") == slot), None)
        if pick is None:
            raise HTTPException(status_code=404, detail="Pick not found.")
        r = {"manufacturer": pick.get("manufacturer") or "",
             "product_title": pick.get("product_title") or "",
             "capacity": pick.get("capacity") or "",
             "buy_link": pick.get("buy_link") or "",
             "model_number": pick.get("model_number") or "",
             "amazon_asin": asin,
             "amazon_link": f"https://www.amazon.com/dp/{asin}",
             "asin_source": "curator",
             "product_class": (ccs.get_collection(conn, name) or {}).get("product_class") or ""}
        report = cvf.enrich_one(conn, r, label=slot)
        ccs.apply_pick_asin(conn, name, slot, r)
        # Propagate to the catalog row the pick materialized — until 2026-09-08
        # the product record kept the OLD or withheld ASIN after a fix.
        try:
            from intake.products.curate import to_products
            report["materialize"] = to_products.rematerialize(conn, name)
        except Exception as e:
            report["materialize"] = {"error": str(e)}
    print(f"[CURATE] {name}/{slot}: curator set ASIN {asin} — "
          + ("verified" if r.get("verified_title") else
             (r.get("identity_warning") or "no listing data")))
    return {"collection": name, "slot": slot, "asin": asin,
            "verified": bool(r.get("verified_title")),
            "identity_warning": r.get("identity_warning") or "", "report": report}


@app.post("/curated-collections/{name}/run")
def curated_run_endpoint(name: str, payload: dict = Body(default={})):
    """THE BUTTON. Research -> verify -> picks -> product records, as one tracked job.

    Entity-locked so a second click can't double-run it, out-of-process and tailable because
    a full run is minutes. The class never rides on argv — the handler reads it from the DB.
    """
    from intake.products import curated_collections as ccs
    with _db() as conn:
        if ccs.get_collection(conn, name) is None:
            raise HTTPException(status_code=404, detail="Curated collection not found.")
        entity_ref = f"curated_collection:{name}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "status": existing["status"],
                    "already_running": True}
        params = {"collection": name}
        if payload.get("refresh"):
            params["refresh"] = True
        job_id = jobs_lib.enqueue_job(conn, type="curated_collection_run", params=params,
                                      entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued", "stream_url": f"/jobs/{job_id}/stream"}


@app.post("/curated-collections/{name}/approve")
async def curated_approve_endpoint(name: str, request: Request):
    """Staff sign-off on the brief — the gate before an automated ranking earns anything."""
    from intake.products import curated_collections as ccs
    body = await request.json() if await request.body() else {}
    who = (body.get("who") or "").strip() or "staff"
    with _db() as conn:
        c = ccs.approve(conn, name, who)
    if c is None:
        raise HTTPException(status_code=404, detail="Curated collection not found.")
    return {"collection": name, "approved_by": who, "approved_at": c.get("approved_at")}


# ---- Menus (forms/menus.html) -----------------------------------------------------
# Dated, per-user groups of the user's own recipes + a persisted shopping list —
# Option A of docs/meal-planning-research.md (the dinner-party flag). Membership
# is a small personal junction on the possess side; the corpus is never involved.

@app.get("/menus")
def menus_list_endpoint(request: Request, user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        return {"menus": ms.list_menus(conn, user_id), "categories": ms.CATEGORIES}


@app.post("/menus")
def menus_create_endpoint(request: Request, payload: dict = Body(default={}),
                          user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    try:
        with _db() as conn:
            return ms.create_menu(conn, user_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/menus/{menu_id}")
def menus_get_endpoint(request: Request, menu_id: int, user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        m = ms.get_menu(conn, user_id, menu_id,
                        recipes_table=_recipes_table_for(user_id))
    if m is None:
        raise HTTPException(status_code=404, detail="Menu not found.")
    return m


@app.put("/menus/{menu_id}")
def menus_update_endpoint(request: Request, menu_id: int, payload: dict = Body(default={}),
                          user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    try:
        with _db() as conn:
            m = ms.update_menu(conn, user_id, menu_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if m is None:
        raise HTTPException(status_code=404, detail="Menu not found.")
    return m


@app.delete("/menus/{menu_id}")
def menus_delete_endpoint(request: Request, menu_id: int, user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        ok = ms.delete_menu(conn, user_id, menu_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Menu not found.")
    return {"deleted": menu_id}


@app.post("/menus/{menu_id}/recipes")
def menus_add_recipe_endpoint(request: Request, menu_id: int, payload: dict = Body(default={}),
                              user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    rid = (payload.get("recipe_id") or "").strip()
    if not rid:
        raise HTTPException(status_code=400, detail="recipe_id required")
    try:
        with _db() as conn:
            ok = ms.add_recipe(conn, user_id, menu_id, rid,
                               recipes_table=_recipes_table_for(user_id))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Menu not found.")
    return {"menu_id": menu_id, "recipe_id": rid, "added": True}


@app.delete("/menus/{menu_id}/recipes/{recipe_id}")
def menus_remove_recipe_endpoint(request: Request, menu_id: int, recipe_id: str,
                                 user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        ok = ms.remove_recipe(conn, user_id, menu_id, recipe_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Menu or recipe not found.")
    return {"menu_id": menu_id, "recipe_id": recipe_id, "removed": True}


@app.put("/menus/{menu_id}/recipes/{recipe_id}")
def menus_multiplier_endpoint(request: Request, menu_id: int, recipe_id: str,
                              payload: dict = Body(default={}),
                              user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        ok = ms.set_multiplier(conn, user_id, menu_id, recipe_id,
                               payload.get("multiplier", 1))
    if not ok:
        raise HTTPException(status_code=404, detail="Menu or recipe not found.")
    return {"menu_id": menu_id, "recipe_id": recipe_id,
            "multiplier": payload.get("multiplier", 1)}


@app.post("/menus/{menu_id}/shopping/build")
def menus_build_list_endpoint(request: Request, menu_id: int, user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    """Parse (cached per recipe) -> scale -> conservative merge -> persisted
    checklist. In-process: one cheap haiku call at most, seconds."""
    import menus_store as ms
    try:
        with _db() as conn:
            return ms.build_shopping_list(conn, user_id, menu_id,
                                          recipes_table=_recipes_table_for(user_id))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        print(f"[MENU] shopping build failed for menu {menu_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Build failed: {e}") from e


@app.post("/menus/{menu_id}/shopping/items")
def menus_add_item_endpoint(request: Request, menu_id: int, payload: dict = Body(default={}),
                            user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    try:
        with _db() as conn:
            r = ms.add_item(conn, user_id, menu_id, payload.get("display") or "",
                            payload.get("category") or "other")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if r is None:
        raise HTTPException(status_code=404, detail="Menu not found.")
    return r


@app.put("/menus/{menu_id}/shopping/items/{item_id}")
def menus_item_state_endpoint(request: Request, menu_id: int, item_id: int,
                              payload: dict = Body(default={}),
                              user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        ok = ms.set_item_state(conn, user_id, menu_id, item_id, payload)
    if not ok:
        raise HTTPException(status_code=404, detail="Menu or item not found.")
    return {"menu_id": menu_id, "item_id": item_id, **{k: payload[k]
            for k in ("have", "checked") if k in payload}}


@app.delete("/menus/{menu_id}/shopping/items/{item_id}")
def menus_delete_item_endpoint(request: Request, menu_id: int, item_id: int,
                               user_id: int = PLACEHOLDER_USER_ID):
    _require_owner(request, user_id)
    import menus_store as ms
    with _db() as conn:
        ok = ms.delete_item(conn, user_id, menu_id, item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Menu or item not found.")
    return {"menu_id": menu_id, "item_id": item_id, "deleted": True}


# ---- Reviews ACDV editor (forms/reviews.html) -------------------------------------
# Reviews as a first-class, curator-editable object: the AUTHORITY layer of the
# monetization pipeline (memory/project_monetization_pipeline) — reviews SUPPORT product
# selection (rank-within-class + trust copy), they don't drive it. A review = one reviewer's
# roundup of one product_class; its products are DERIVED from the products table's verdicts.
# See intake/products/review_store.

@app.get("/reviews/list")
def reviews_list_endpoint():
    """Flat roster for the reviews editor sidebar + datalist sources (reviewers / classes /
    categories). Registered BEFORE /reviews/{id} so the static route isn't shadowed."""
    from intake.products import review_store, catalog_store
    with _db() as conn:
        reviews = review_store.list_reviews(conn)
        reviewers = review_store.distinct_reviewers(conn)
        classes = [{"name": n, "category": c} for n, c in catalog_store.distinct_classes(conn)]
    categories = sorted({c["category"] for c in classes if c["category"]})
    return {"reviews": reviews, "reviewers": reviewers, "classes": classes,
            "categories": categories, "tiers": review_store.TIERS}


@app.post("/reviews/find")
async def reviews_find_endpoint(request: Request):
    """SERP for candidate review pages covering a product. Body: {product, extra_terms?, want?}.

    Discovery ONLY — one SERP call, no target site is fetched and nothing is written. The
    curator approves a subset from the returned list and those URLs come back through
    /reviews/ingest-url. Registered BEFORE /reviews/{id} alongside the other static routes.
    See intake/products/review_finder.
    """
    from intake.products import review_finder
    body = await request.json()
    product = (body.get("product") or "").strip() if isinstance(body, dict) else ""
    if not product:
        raise HTTPException(status_code=400, detail="product required")
    try:
        with _db() as conn:
            return review_finder.find_candidates(
                conn, product,
                want=int(body.get("want") or 12),
                extra_terms=(body.get("extra_terms") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] /reviews/find({product!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Search error: {e}") from e


@app.post("/reviews/ingest-url")
async def reviews_ingest_url_endpoint(request: Request):
    """Enqueue + spawn ONE review-URL ingest as a real job (type review_ingest_url)
    and return immediately with {job_id}. The finder's multi-select enqueues each
    approved URL as its own job — they run in parallel out-of-process, show in the
    jobs list, and are cancellable, instead of serially blocking server workers
    (the pre-2026-09-04 shape). A page we can't fetch or decode fails as itself;
    we never substitute another source for it. Entity-locked per URL so a
    double-click can't ingest the same page twice concurrently."""
    body = await request.json()
    url = (body.get("url") or "").strip() if isinstance(body, dict) else ""
    if not url:
        raise HTTPException(status_code=400, detail="url required")
    entity_ref = f"review-url:{url[:180]}"
    with _db() as conn:
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "already_running": True}
        job_id = jobs_lib.enqueue_job(conn, type="review_ingest_url",
                                      params={"url": url}, entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "stream_url": f"/jobs/{job_id}/stream"}


@app.get("/reviews/{review_id}")
def review_get_endpoint(review_id: str):
    """One review's metadata + its derived product roster (each with this reviewer's verdict)."""
    from intake.products import review_store
    with _db() as conn:
        r = review_store.get_review(conn, review_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Review not found.")
    return r


@app.post("/reviews")
async def review_create_endpoint(request: Request):
    """Create a review metadata record. Body: {review: {reviewer, product_class, ...}} (or the
    fields flat). reviewer + product_class are required (the identity/join key)."""
    from intake.products import review_store
    body = await request.json()
    patch = body.get("review") if isinstance(body, dict) and "review" in body else body
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="review object required")
    try:
        with _db() as conn:
            r = review_store.create_review(conn, patch)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return r


@app.put("/reviews/{review_id}")
async def review_update_endpoint(review_id: str, request: Request):
    """Edit a review header's metadata + (optional) `product_verdicts` — a list of per-item
    edits [{review_product_id, tier?, summary?, price_at_test?, …}] written into review_products
    (which reproject to the linked catalog products)."""
    from intake.products import review_store
    patch = await request.json()
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="patch object required")
    with _db() as conn:
        r = review_store.update_review(conn, review_id, patch)
    if r is None:
        raise HTTPException(status_code=404, detail="Review not found.")
    return r


@app.delete("/reviews/{review_id}")
def review_delete_endpoint(review_id: str):
    """Delete a review + its review_products + provenance link, then reproject the affected
    catalog products (empties their verdicts if nothing else links). The catalog products are
    NOT deleted (facts are never silently dropped — memory/feedback_no_silent_removal)."""
    from intake.products import review_store
    with _db() as conn:
        ok = review_store.delete_review(conn, review_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Review not found.")
    return {"deleted": review_id}


@app.post("/reviews/{review_id}/products")
async def review_add_product_endpoint(review_id: str, request: Request):
    """Add one reviewed item to a review (auto-resolves its dynamic link to a catalog product)."""
    from intake.products import review_store
    body = await request.json()
    item = body.get("item") if isinstance(body, dict) and "item" in body else body
    if not isinstance(item, dict):
        raise HTTPException(status_code=400, detail="item object required")
    with _db() as conn:
        r = review_store.add_review_product(conn, review_id, item)
    if r is None:
        raise HTTPException(status_code=404, detail="Review not found.")
    return r


@app.post("/reviews/{review_id}/resolve-links")
def review_resolve_links_endpoint(review_id: str, force: bool = False):
    """(Re)compute the dynamic review_product -> catalog product links for this review."""
    from intake.products import review_store
    with _db() as conn:
        res = review_store.resolve_links(conn, review_id, force=force)
        r = review_store.get_review(conn, review_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Review not found.")
    return {"result": res, "review": r}


@app.delete("/review-products/{rpid}")
def review_product_delete_endpoint(rpid: str):
    """Delete one reviewed item; reprojects the product it was linked to."""
    from intake.products import review_store
    with _db() as conn:
        ok = review_store.delete_review_product(conn, rpid)
    if not ok:
        raise HTTPException(status_code=404, detail="Reviewed item not found.")
    return {"deleted": rpid}


@app.post("/review-products/{rpid}/link")
async def review_product_link_endpoint(rpid: str, request: Request):
    """(Re)link one reviewed item to a catalog product. Body {product_id}: a product_id sets a
    manual link; null/absent auto-resolves by identity."""
    from intake.products import review_store
    body = await request.json() if await request.body() else {}
    product_id = body.get("product_id") if isinstance(body, dict) else None
    with _db() as conn:
        ok = review_store.link_review_product(conn, rpid, product_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Reviewed item or product not found.")
    return {"linked": rpid, "product_id": product_id}


@app.post("/extract-review")
async def extract_review_endpoint(request: Request):
    """Bookmarklet entry: a captured review page (markdown + url) -> a tracked `review_ingest`
    JOB that decodes it and writes the review header + its review_products.

    Returns {job_id, stream_url} immediately; the caller polls /jobs/{id} and reads
    `result.review_id`. It ran inline until 2026-07-27, which left the only ingestion path in
    the system with no job record — a 30s LLM call whose failures existed nowhere but the raw
    stdout log, and which could not be retried. Pass `sync: true` to force the old blocking
    behaviour (useful for scripts and fixtures).
    """
    # GATED 2026-07-30. Was open to any caller — a customer bookmarklet key,
    # or no credential at all, could drive it. Curator surface: the product
    # and review grabbers are the ADMIN bookmarklets. Which bookmarklet can do
    # what now falls out of the owner's permissions rather than needing a
    # separate scope system on the key.
    _require_perm(request, "edit_master")
    from intake.products import review_sources
    body = await request.json()
    md = (body.get("markdown") or body.get("md") or "") if isinstance(body, dict) else ""
    url = (body.get("url") or "") if isinstance(body, dict) else ""
    captured_at = (body.get("captured_at") or "") if isinstance(body, dict) else ""
    if not md.strip():
        raise HTTPException(status_code=400, detail="markdown required")

    if body.get("sync"):
        try:
            with _db() as conn:
                return review_sources.ingest_review(conn, md, url=url, captured_at=captured_at)
        except (ValueError, NotImplementedError) as e:
            raise HTTPException(status_code=422, detail=str(e)) from e

    # Entity-locked on the page: re-tapping the bookmarklet on a page already being
    # ingested joins the run in flight rather than paying for a second extraction.
    entity_ref = f"review:{url}" if url else None
    with _db() as conn:
        if entity_ref:
            existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
            if existing:
                return {"job_id": existing["id"], "status": existing["status"],
                        "already_running": True,
                        "stream_url": f"/jobs/{existing['id']}/stream"}
        job_id = jobs_lib.enqueue_job(
            conn, type="review_ingest",
            params={"markdown": md, "url": url, "captured_at": captured_at},
            entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued", "stream_url": f"/jobs/{job_id}/stream"}


@app.get("/review-sources")
def review_sources_endpoint():
    """Which review-source decoders exist + whether each is implemented (for the bookmarklet /
    editor to show 'we recognize this source')."""
    from intake.products import review_sources
    return {"sources": review_sources.supported()}


@app.get("/dishes/{name}/top-recipes")
def list_dish_top_recipes(name: str):
    """Return the top-N recipes for this dish, DERIVED from the scoring ledger —
    `dish_run_data_points` rows with `selected = 1` at the latest `model_version`,
    ordered by `rank_score`, JOINed to their `master_recipes` content.

    The ledger is the source of truth for ranking. We deliberately DO NOT trust the
    denormalized `_master.kind='top'` label: a later re-save of a winner (open it
    in the editor, tweak, save) re-grades via embedding-match and overwrites
    `_master`, silently dropping `kind`/`dish`/`rank` — which once demoted a 100/100
    NYT recipe out of the top-10 (2026-06-14) even though the ledger still had it
    `selected`. The batch still STAMPS the label (used for its delete-and-replace
    cleanup), but display no longer depends on it.

    Falls back to the legacy `kind='top'` label query for any dish whose latest run
    predates the `selected` column. Cheap — a single JOIN, ~10-25 rows.
    """
    from input.pipeline.config import POWER_BLEND_WEIGHT
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            dish = existing["name"]
            rows = conn.execute(db_lib.sql(
                """
                SELECT m.id, m.recipe_id, m.data,
                       dp.rank_score, dp.ou_percentile, dp.power_percentile, dp.ou
                FROM dish_run_data_points dp
                JOIN master_recipes m
                  ON m.url_normalized = dp.url AND m.user_id = 0
                WHERE dp.dish_name = :dish
                  AND dp.selected = 1
                  AND dp.model_version = (
                      SELECT MAX(model_version) FROM dish_run_data_points
                      WHERE dish_name = :dish)
                ORDER BY dp.rank_score DESC, m.traffic IS NULL, m.traffic DESC, m.id
                """,
                # NULLS LAST spelled out: SQLite puts NULLs last under DESC,
                # Postgres puts them first.
                """
                SELECT m.id, m.recipe_id, m.card,
                       dp.rank_score, dp.ou_percentile, dp.power_percentile, dp.ou
                FROM dish_run_data_points dp
                JOIN master_recipes m
                  ON m.url_normalized = dp.url AND m.user_id = 0
                WHERE dp.dish_name = %(dish)s
                  AND dp.selected = 1
                  AND dp.model_version = (
                      SELECT MAX(model_version) FROM dish_run_data_points
                      WHERE dish_name = %(dish)s)
                ORDER BY dp.rank_score DESC NULLS LAST, m.traffic DESC NULLS LAST, m.id
                """),
                {"dish": dish},
            ).fetchall()
            if not rows:   # legacy fallback — latest run predates the `selected` column
                rows = conn.execute(db_lib.sql(
                    """
                    SELECT m.id, m.recipe_id, m.data,
                           dp.rank_score, dp.ou_percentile, dp.power_percentile, dp.ou
                    FROM master_recipes m
                    LEFT JOIN dish_run_data_points dp
                      ON dp.dish_name = :dish AND dp.url = m.url_normalized
                    WHERE json_extract(m.data, '$._master.dish') = :dish
                      AND json_extract(m.data, '$._master.kind') = 'top'
                    -- _master.rank stays primary: it IS the curated harvest order,
                    -- and the harvest already applied traffic as ITS tiebreak. Traffic
                    -- here only settles rows whose stored rank is equal or missing.
                    ORDER BY dp.rank_score IS NULL, dp.rank_score DESC,
                             CAST(json_extract(m.data, '$._master.rank') AS INTEGER) ASC,
                             m.traffic IS NULL, m.traffic DESC, m.id
                    """,
                    # A missing rank sorts first, as SQLite's ASC put its NULL.
                    """
                    SELECT m.id, m.recipe_id, m.card,
                           dp.rank_score, dp.ou_percentile, dp.power_percentile, dp.ou
                    FROM master_recipes m
                    LEFT JOIN dish_run_data_points dp
                      ON dp.dish_name = %(dish)s AND dp.url = m.url_normalized
                    WHERE m.dish_key = %(dish)s
                      AND m.master_kind = 'top'
                    ORDER BY dp.rank_score DESC NULLS LAST,
                             m.master_rank ASC NULLS FIRST,
                             m.traffic DESC NULLS LAST, m.id
                    """),
                    {"dish": dish},
                ).fetchall()
            out: list[dict] = []
            for seq, (seq_id, recipe_uuid, dj, rank_score, ou_pct, pwr_pct, ou_run) in enumerate(rows, start=1):
                try:
                    d = json.loads(dj)
                except Exception:
                    continue
                out.append({
                    "id": seq_id,
                    "recipe_id": recipe_uuid,
                    **_dish_top_fields(d),
                    "rank": seq,   # position in canonical rank_score order (1 = top)
                    "bcc_url": _bcc_link_permalink(recipe_uuid),
                    # Final SQL-computed blend score + percentiles from the
                    # scoring ledger (null if this dish hasn't been scored yet).
                    "rank_score": rank_score,
                    "ou_percentile": ou_pct,
                    "power_percentile": pwr_pct,
                    # The OU this run's ledger computed for the page (the dish's
                    # own fit) - the number ou_percentile and rank_score are
                    # derived from. NOT the same as "ou" above (_scoring.ouScore,
                    # stamped on the recipe): the two agree on 16 of 11,672
                    # winners (measured 2026-11-28). None when unscored.
                    "ou_run": ou_run,
                })
            # Editor's Choice awards — a SEPARATE band, not merged into the ranked
            # list. They carry no ledger row (they never entered a run), so the
            # query above cannot surface them; that separation is the design, not
            # an omission. Their scores ride along so the UI can DESCRIBE them —
            # an award is exempt from ranking, not from measurement.
            awards: list[dict] = []
            try:
                for (aid, a_uuid, adj) in conn.execute(db_lib.sql(
                    """SELECT id, recipe_id, data FROM master_recipes
                       WHERE json_extract(data,'$._master.dish') = :dish
                         AND json_extract(data,'$._master.kind') = 'editors_choice'
                       ORDER BY json_extract(data,'$._master.awarded_at') DESC, id""",
                    """SELECT id, recipe_id, card FROM master_recipes
                       WHERE dish_key = %(dish)s AND master_kind = 'editors_choice'
                       ORDER BY card #>> '{_master,awarded_at}' DESC NULLS LAST, id"""),
                    {"dish": dish},
                ).fetchall():
                    awards.append({
                        "id": aid,
                        "recipe_id": a_uuid,
                        **_dish_award_fields(json.loads(adj)),
                        "bcc_url": _bcc_link_permalink(a_uuid),
                    })
            except Exception as e:
                print(f"[WARN] editors-choice band for {dish!r} skipped: {e}")
            return {
                "dish": existing["name"],
                "refreshed_at": existing.get("last_refreshed"),
                "count": len(out),
                "recipes": out,
                "editors_choice": awards,
                # The blend weight rank_score was computed with, so the UI can
                # SAY what the score is ("70% OU pct + 30% power pct") instead
                # of presenting an unexplained number.
                "power_blend_weight": POWER_BLEND_WEIGHT,
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_dish_top_recipes({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/book/dishes/{name}")
def book_dish_page(name: str, request: Request, view: str = "", layout: str = ""):
    """The data for one dish page of the book (forms/book-dish.html).

    The ranking is list_dish_top_recipes' own, called rather than copied (one
    ranking, never two). Subscribers and staff get the whole page; everyone else
    gets the teaser, cut HERE on the server by book_page.build (what is in each
    is written at the top of input/pipeline/book_page.py).

    `view=teaser` lets a full reader see exactly what a visitor receives. It
    can only narrow, never widen, so it needs no permission of its own."""
    from input.pipeline import book_page
    user = _resolve_caller(request)
    staff = auth_lib.is_staff(user or {})
    full = book_page.can_read_full(user, auth_lib.is_staff) and view != "teaser"
    ranked = list_dish_top_recipes(name)          # 404s for an unknown dish
    try:
        with _db() as conn:
            dish = dishes_lib.get_dish(conn, ranked["dish"])
            payload = book_page.build(conn, dish, ranked["recipes"], full=full)
    except Exception as e:
        print(f"[ERROR] book_dish_page({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail="The page could not be built.") from e
    payload["viewer"] = {
        "signed_in": bool(user),
        "staff": staff,
        "can_read_full": book_page.can_read_full(user, auth_lib.is_staff),
    }
    if full:   # the whole ranked list, drawn by the same template as the page's
        from input.pipeline import book_render
        payload["list_html"] = book_render.list_html(payload["recipes"], panes=(layout == "panes"))
    return payload


@app.get("/book/media/{key:path}")
def book_media_file(key: str):
    """The book's pictures on our own origin (input/pipeline/book_media.py): a
    disk copy of the store object, fetched from the bucket once. Keys only,
    our prefixes only - not a proxy."""
    from input.pipeline import book_media
    if not book_media.allowed(key):
        raise HTTPException(status_code=404, detail="No such picture.")
    data = book_media.read(key)
    if not data:
        raise HTTPException(status_code=404, detail="No such picture.")
    return Response(content=data, media_type=book_media.content_type(key),
                    headers={"Cache-Control": book_media.CACHE_CONTROL})


@app.get("/book/{key}", response_class=HTMLResponse)
def book_dish_html(key: str, request: Request):
    """The book's dish page, server-rendered (input/pipeline/book_render.py).

    Everyone receives the VISITOR cut in the HTML: it is what search engines and
    assistants read, and auth here is in request headers, so the server cannot
    know the reader at render time. forms/book.js upgrades a signed-in member
    from /book/dishes/{name}. `key` is a dish name or its slug; anything but the
    canonical slug is redirected there (301), so each dish has ONE address."""
    from urllib.parse import quote
    from input.pipeline import book_page, book_render
    from input.pipeline.config import BRAND_NAME
    with _db() as conn:
        name = book_render.resolve(conn, key)
    if not name:
        raise HTTPException(status_code=404, detail="We have no page for that dish yet.")
    canon = book_render.slug(name)
    if key != canon:
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/book/{quote(canon)}{q}", status_code=301)
    ranked = list_dish_top_recipes(name)
    # ?layout=panes: the two-panel trial (book_render.render). The canonical URL
    # stays the plain page; the dish-to-dish links keep the reader in panes.
    layout = "panes" if request.query_params.get("layout") == "panes" else "classic"
    keep = "?layout=panes" if layout == "panes" else ""
    try:
        with _db() as conn:
            dish = dishes_lib.get_dish(conn, name)
            payload = book_page.build(conn, dish, ranked["recipes"], full=False)
        html = book_render.render(
            payload,
            canonical_url=f"{str(request.base_url).rstrip('/')}/book/{quote(canon)}",
            brand=BRAND_NAME,
            dish_url=lambda n: f"/book/{quote(book_render.slug(n))}{keep}",
            layout=layout,
        )
    except Exception as e:
        print(f"[ERROR] book_dish_html({key!r}) failed: {e}")
        raise HTTPException(status_code=500, detail="The page could not be built.") from e
    return HTMLResponse(html)


# Editor's Choice — a curator AWARD over a (dish, url) membership. Ingested to
# master_recipes at pin time as kind='editors_choice': exempt from the min-OU gate,
# never ranked against the algorithmic winners, preserved across refreshes (which
# delete kind='top' only), and excluded from the OU regression baseline.
#
# It used to be a NOMINATION — injected into the next run's candidate pool, scored,
# and shown "if it ranks". That made the award meaningless in exactly the case it
# existed for: a curator rescuing a recipe the statistics had dropped handed it back
# to the gate that dropped it (Adam Liaw's ramen school, ou -1.04, could be pinned
# and would still never appear). Changed 2026-08-12.
#
# Still the first concrete brick of the many-to-many 'collections' model (membership
# is a junction row, not a stamp on the recipe). See list_dish_top_recipes for how
# the ranked list reads the ledger, not a label — and returns awards as a separate
# band beside it.
@app.get("/dishes/{name}/videos")
def list_dish_videos(name: str):
    """The dish's VIDEO winners (`_master.kind = 'video'`, the refresh's video
    lane), in seat order, with what let each in and how it scored: views a day
    against the run's bar, the score against its own channel
    (input/pipeline/video_score.py), the class and the method check. Added
    2026-12-17: until then the video winners showed on no admin page."""
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            dish = existing["name"]
            rows = conn.execute(db_lib.sql(
                "SELECT id, recipe_id, data FROM master_recipes WHERE user_id = 0 "
                "AND json_extract(data,'$._master.kind') = 'video' "
                "AND json_extract(data,'$._master.dish') = :dish",
                "SELECT id, recipe_id, data FROM master_recipes WHERE user_id = 0 "
                "AND master_kind = 'video' AND dish_key = %(dish)s"),
                {"dish": dish}).fetchall()
        out = []
        for rid, ruuid, dj in rows:
            d = dj if isinstance(dj, dict) else json.loads(dj)
            m = d.get("_master") or {}
            v = m.get("video") or {}
            src = d.get("_source") or {}
            out.append({
                "id": rid, "recipe_id": ruuid, "name": d.get("name"),
                "url": src.get("originalUrl") or src.get("url") or d.get("url"),
                "rank": m.get("rank"), "refreshed_at": m.get("refreshed_at"),
                "channel": v.get("channel"), "channel_id": v.get("channel_id"),
                "class": v.get("class"), "views_per_day": v.get("views_per_day"),
                "bar": v.get("bar"), "score": v.get("score"),
                "method_from": v.get("method_from"), "recipe_from": v.get("recipe_from"),
                "method_check": ({k: (v.get("method_check") or {}).get(k) for k in ("verdict", "reason", "method")}
                                 if v.get("method_check") else None),
            })
        out.sort(key=lambda r: (r["rank"] is None, int(r["rank"] or 0)))
        return {"dish": dish, "count": len(out), "videos": out}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_dish_videos({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/editors-choice")
def list_dish_editors_choice(name: str):
    """Curator pins for a dish (newest first)."""
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            pins = dishes_lib.list_editors_choice(conn, existing["name"])
        return {"dish": existing["name"], "count": len(pins), "pins": pins}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_dish_editors_choice({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/candidates")
def list_run_candidates(collection_type: str = "dish", collection_key: str = "",
                        job_id: int = 0, limit: int = 500):
    """The candidate ledger for one run — every URL considered and what was decided.

    Defaults to the LATEST run for (collection_type, collection_key) so a caller
    that only knows "the Ramen dish" does not have to hunt for a job id first.
    `mediatable` splits it the way the AI editor will read it: kept, what may be
    reconsidered, and a count of what is excluded as fact.
    """
    try:
        from input.pipeline import candidate_ledger
        with _db() as conn:
            candidate_ledger.ensure_candidate_ledger_table(conn)
            jid = int(job_id or 0)
            if not jid:
                key = (collection_key or "").strip()
                if not key:
                    raise HTTPException(
                        status_code=400,
                        detail="collection_key or job_id is required")
                row = conn.execute(
                    "SELECT job_id FROM run_candidates WHERE collection_type = ? "
                    "AND collection_key = ? ORDER BY run_started_at DESC, id DESC "
                    "LIMIT 1", (collection_type, key)).fetchone()
                if not row:
                    # No run ledgered yet — an empty ledger is a legitimate state
                    # (nothing has run since this shipped), not an error.
                    return {"job_id": None, "kept": [], "reconsider": [],
                            "excluded_as_fact": 0, "summary": {}}
                jid = row[0]
            packet = candidate_ledger.mediatable_for_run(conn, jid)
            packet["job_id"] = jid
            packet["summary"] = candidate_ledger.run_summary(conn, jid)
            # The editor's shadow verdicts, joined onto the rows they judged, so the
            # form shows the arithmetic and the disagreement in one place rather than
            # asking the curator to hold two screens in their head.
            try:
                from input.pipeline import ai_editor
                ai_editor.ensure_mediation_table(conn)
                med = {m["url_normalized"]: m for m in ai_editor.list_for_run(conn, jid)}
                for r in packet["kept"] + packet["reconsider"]:
                    m = med.get(r["url_normalized"])
                    if m:
                        r["mediation"] = {
                            "verdict": m["verdict"], "band": m["band"],
                            "ordinal_rank": m["ordinal_rank"],
                            "evidence": m["evidence"], "rationale": m["rationale"],
                            "applied": bool(m["applied"]),
                        }
                packet["mediated"] = bool(med)
            except Exception as e:
                print(f"[candidates] mediation join skipped: {e}")
                packet["mediated"] = False
            lim = max(1, min(int(limit or 500), 2000))
            packet["reconsider"] = packet["reconsider"][:lim]
            return packet
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_run_candidates failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/dishes/{name}/editors-choice")
async def add_dish_editors_choice(name: str, request: Request, payload: dict = Body(...)):
    """Award a URL Editor's Choice for a dish (admin only). Body: {url, note?}.
    Idempotent on the normalized URL.

    An AWARD, not a nomination. It is ingested to master_recipes immediately as
    `kind='editors_choice'` and never competes: it does not pass through the
    min-OU gate, it is not ranked against the algorithmic winners, and it keeps
    its place across refreshes.

    Why it changed (2026-08-12): a pin used to be injected into the next run as
    an extra candidate, scored, and shown "if it ranks" — so a curator rescuing a
    recipe the statistics had dropped handed it straight back to the gate that
    dropped it. Adam Liaw's ramen school (ou -1.04) could be pinned and would
    still never appear. An award that the algorithm can veto is not an award.

    The rest of the machinery already assumed this shape and only needed the
    ingest to write the kind: a dish refresh deletes `kind='top'` rows ONLY, so
    an award survives it, and the OU regression already excludes
    editors_choice/legacy so an award cannot skew the baseline it is exempt from.
    """
    _require_perm(request, "manage_dishes")
    url = (payload.get("url") or "").strip()
    note = (payload.get("note") or "").strip() or None
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            pin = dishes_lib.add_editors_choice(conn, existing["name"], url, note)
            dish_name = existing["name"]
        # Ingest NOW so the award is visible immediately rather than at the next
        # refresh. Best-effort: the pin is already recorded, so a fetch failure
        # leaves a re-ingestable award rather than losing the curator's decision.
        ingested = False
        try:
            ingested = await _extract_url_to_master_as_editors_choice(
                url, dish_name, note=note)
        except Exception as e:
            print(f"[EDITORS-CHOICE] ingest failed for {url}: {type(e).__name__}: {e}")
        return {"ok": True, "pin": pin, "ingested": ingested}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] add_dish_editors_choice({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.delete("/dishes/{name}/editors-choice")
def remove_dish_editors_choice(name: str, request: Request, url_normalized: str = ""):
    """Revoke an Editor's Choice award by url_normalized (query param; admin only).

    Removes the master row too. The award IS the row's reason for existing —
    nothing else would ever have admitted it, and a refresh will not clean it up
    because refreshes only delete `kind='top'`. Leaving it would strand an
    un-earned recipe in the cohort permanently.
    """
    _require_perm(request, "manage_dishes")
    if not url_normalized:
        raise HTTPException(status_code=400, detail="url_normalized is required")
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            n = dishes_lib.remove_editors_choice(conn, existing["name"], url_normalized)
            # Reuse the shared retire path rather than a raw DELETE: it clears the
            # dish block, keeps the row when a publisher block still needs it, and
            # goes through the vec0 cleanup triggers. Scoped to kind
            # 'editors_choice' so revoking an award can never remove an
            # algorithmically-earned row for the same URL.
            removed_rows = dishes_lib.retire_master_membership(
                conn, marker="dish", value=existing["name"],
                other_marker="publisher", remove_fields=["dish", "exceptionalism"],
                also_match=("kind", "editors_choice"),
                url_normalized=url_normalized)[1]
        return {"ok": True, "removed": n, "rows_removed": removed_rows}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] remove_dish_editors_choice({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/cohort")
def list_dish_cohort(name: str):
    """The full SCORED cohort for a dish, straight from dish_run_data_points
    — every candidate the last batch fit saw, with its SQL-computed
    ou / power / percentiles / rank_score and the `selected` winner flag.
    Winners (rows whose normalized url has a saved master_recipe) are joined
    to pull name / thumbnail / grade; non-winners (never extracted) carry
    only url + scores. Ordered by rank_score desc, unscored last.

    A diagnostic / validation view — lets you see whether rank_score's
    top-N matches the `selected` winners (the check we want before making
    SQL the selector). Distinct from /top-recipes (winners-only, full
    presentation). Direct read of the ledger; no per-row recompute."""
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            dish = existing["name"]
            rows = conn.execute(db_lib.sql(
                """
                SELECT p.url, p.da, p.pa, p.ou, p.power,
                       p.ou_percentile, p.power_percentile, p.rank_score,
                       p.selected, p.model_version, p.cohort_status,
                       m.name, m.preview_image, m.grade
                FROM dish_run_data_points p
                LEFT JOIN (
                    SELECT url_normalized,
                           json_extract(data, '$.name') AS name,
                           COALESCE(json_extract(data, '$._source.previewImage'),
                                    json_extract(data, '$.image[0]')) AS preview_image,
                           json_extract(data, '$._master.exceptionalism.grade') AS grade,
                           MAX(traffic) AS traffic
                    FROM master_recipes
                    WHERE user_id = 0
                      AND json_extract(data, '$._master.dish') = :dish
                    GROUP BY url_normalized
                ) m ON m.url_normalized = p.url
                WHERE p.dish_name = :dish
                -- Same tiebreak as the top-N list, so the Considered panel and the
                -- selected list agree about order among equal scores. p.url was
                -- alphabetical, which is not a signal at all.
                ORDER BY p.rank_score IS NULL, p.rank_score DESC,
                         m.traffic IS NULL, m.traffic DESC, p.url
                """,
                # SQLite took the bare columns from the MAX(traffic) row of each
                # URL; DISTINCT ON ... ORDER BY traffic DESC says that outright.
                """
                SELECT p.url, p.da, p.pa, p.ou, p.power,
                       p.ou_percentile, p.power_percentile, p.rank_score,
                       p.selected, p.model_version, p.cohort_status,
                       m.name, m.preview_image, m.grade
                FROM dish_run_data_points p
                LEFT JOIN (
                    SELECT DISTINCT ON (url_normalized)
                           url_normalized,
                           card #>> '{name}' AS name,
                           COALESCE(card #>> '{_source,previewImage}',
                                    card #>> '{image,0}') AS preview_image,
                           card #>> '{_master,exceptionalism,grade}' AS grade,
                           traffic
                    FROM master_recipes
                    WHERE user_id = 0 AND dish_key = %(dish)s
                    ORDER BY url_normalized, traffic DESC NULLS LAST
                ) m ON m.url_normalized = p.url
                WHERE p.dish_name = %(dish)s
                ORDER BY p.rank_score DESC NULLS LAST, m.traffic DESC NULLS LAST, p.url
                """),
                {"dish": dish},
            ).fetchall()
            cols = ["url", "da", "pa", "ou", "power", "ou_percentile",
                    "power_percentile", "rank_score", "selected",
                    "model_version", "cohort_status", "name", "preview_image", "grade"]
            cohort = [dict(zip(cols, r)) for r in rows]
            return {
                "dish": dish,
                "count": len(cohort),
                "scored": sum(1 for c in cohort if c["rank_score"] is not None),
                "selected": sum(1 for c in cohort if c["selected"]),
                "cohort": cohort,
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_dish_cohort({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/rejects")
def list_dish_rejects(name: str):
    """Return the URLs from the dish's last refresh that made it past
    the batch front-end (filter_disallowed + is_recipe + Moz scoring)
    but then failed extract / save / save-gate. Each row carries the
    original DA / PA / OU and the rejection reason so the dish form
    can render "would have qualified" against last_run_bottom_ou and
    surface a manual-recovery affordance (open the URL in browser,
    use the bookmarklet, save to master normally).
    Returns [] when the dish hasn't been refreshed yet or had no
    rejects on its last run. No staff gate — read-only diagnostic."""
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            return {
                "dish": existing["name"],
                "bottom_ou": existing.get("last_run_bottom_ou"),
                "ou_fit": existing.get("last_ou_fit"),
                "rejects": dishes_lib.list_rejects_for_dish(conn, existing["name"]),
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] list_dish_rejects({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/delete-preflight")
def dish_delete_preflight_endpoint(name: str):
    """What deleting this dish would actually do to its recipes — so the
    confirm dialog can say the truth instead of one fixed warning. Three
    fates, none of them deletion (2026-08-30): stamped dish-only rows are
    RELEASED (whole _master block stripped, row kept, re-homed by the next
    rematch); stamped rows a publisher also claims are KEPT (dish fields
    cleared); matcher-resolved rows are never touched — they re-match to the
    nearest surviving dish on the next sweep."""
    try:
        with _db() as conn:
            if dishes_lib.get_dish(conn, name) is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            will_delete = kept = 0
            for (dj,) in conn.execute(db_lib.sql(
                    "SELECT data FROM master_recipes WHERE "
                    "json_extract(data,'$._master.dish') = ? AND "
                    "json_extract(data,'$._master.kind') = 'top'",
                    "SELECT data FROM master_recipes WHERE "
                    "dish_key = %s AND data #>> '{_master,kind}' = 'top'"), (name,)):
                try:
                    m = (json.loads(dj).get("_master") or {})
                except Exception:
                    continue
                if m.get("publisher"):
                    kept += 1
                else:
                    will_delete += 1
            will_rematch = conn.execute(db_lib.sql(
                "SELECT COUNT(*) FROM master_recipes WHERE dish_effective = ? "
                "AND json_extract(data,'$._master.dish') IS NULL",
                "SELECT COUNT(*) FROM master_recipes WHERE dish_effective = %s "
                "AND dish_key IS NULL"),
                (name,)).fetchone()[0]
        return {"dish": name, "will_release": will_delete,
                "kept_publisher": kept, "will_rematch": will_rematch}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.delete("/dishes/{name}")
def delete_dish_endpoint(name: str, request: Request):
    _require_perm(request, "manage_dishes")
    """Delete a dish; its top-kind master rows are RELEASED, not deleted
    (2026-08-30): dish-only rows lose their _master block and re-home to the
    nearest surviving dish on the next rematch, publisher-claimed rows just
    lose the dish stamp. editors_choice/legacy rows untouched. The dish
    REFRESH keeps delete-and-replace — this change is only for deleting the
    dish itself (the harvested recipes are paid-for corpus assets)."""
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            _enable_vec_for_delete(conn)  # trg_dish_vec_cleanup deletes from dishes_vec (vec0)
            kept, orphaned = dishes_lib.orphan_master_rows_for_dish(conn, name, kind="top")
            dishes_lib.delete_dish(conn, name)
            return {
                "deleted": True,
                "name": name,
                "orphaned_master_rows": orphaned,
                "kept_publisher_rows": kept,
            }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_dish({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/fit-data")
def get_dish_fit_data_endpoint(name: str):
    """Return the (URL, DA, PA) cohort the dish's last refresh fit
    against, joined with a tiny status label per row:

        - saved:        URL is in master_recipes for this dish (kept)
        - rejected:     URL is in dish_rejects (post-Moz, failed
                        extract / save / save-gate)
        - dropped:      URL is in dish_run_data_points but neither
                        of the above — it was dropped at the OU
                        floor in this run

    Used by the dish form to render an expandable "regression data"
    table below the OU fit panel.
    """
    try:
        with _db() as conn:
            existing = dishes_lib.get_dish(conn, name)
            if existing is None:
                raise HTTPException(status_code=404, detail=f"Dish not found: {name}")
            rows = conn.execute(
                "SELECT url, da, pa FROM dish_run_data_points "
                "WHERE dish_name = ? ORDER BY pa DESC NULLS LAST, da DESC",
                (name,),
            ).fetchall()
            # dish_run_data_points stores the RAW SerpAPI URL (www., trailing
            # slash, tracking params intact), while master_recipes and
            # dish_rejects store the normalize_url'd form. Compare on the
            # canonical form on BOTH sides or every saved/rejected row falls
            # through to "dropped" (see the agnolotti run: 7 saved showed as
            # dropped because honest-food.net/...-meat/ != ...-meat).
            #
            # A saved row's originalUrl can also be a Wayback snapshot when
            # extraction fell back to archive.org (live site down at save
            # time): https://web.archive.org/web/<ts>id_/https://real...
            # Unwrap to the embedded live URL so it matches the cohort's
            # live URL (agnolotti's mosthungry.com row).
            # scoring_url = unwrap_wayback + normalize_url, the same pair the
            # metabase key uses. Was a hand-rolled find("/http") scan here — the
            # third independent copy of this unwrap. One canonical form or the
            # comparison above silently fails again.
            def _canon(u):
                return scoring_url(u) if u else ""
            saved_urls = {
                _canon(r[0]) for r in conn.execute(db_lib.sql(
                    "SELECT json_extract(data, '$._source.originalUrl') "
                    "FROM master_recipes "
                    "WHERE json_extract(data, '$._master.dish') = ?",
                    "SELECT data #>> '{_source,originalUrl}' "
                    "FROM master_recipes WHERE dish_key = %s"),
                    (name,),
                ).fetchall() if r[0]
            }
            rejected_urls = {
                _canon(r[0]) for r in conn.execute(
                    "SELECT url FROM dish_rejects WHERE dish_name = ?",
                    (name,),
                ).fetchall() if r[0]
            }
            out = []
            for url, da, pa in rows:
                norm = _canon(url)
                if norm in saved_urls:
                    status = "saved"
                elif norm in rejected_urls:
                    status = "rejected"
                else:
                    status = "dropped"
                out.append({"url": url, "da": da, "pa": pa, "status": status})
            return out
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] get_dish_fit_data({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# =========================================================================
# Chapters admin — list + detail + refresh-fit endpoints. The chapters
# table holds the chapter-level OU regression fit used as the
# grading fallback when per-dish cohorts are below_min_n. The form
# (forms/chapters.html) is read-mostly: list every chapter, show its
# fit status, allow recompute + curator notes. No add/delete — the
# canonical chapter set is the CHAPTERS list in extract.chapter_classifier.
# =========================================================================
@app.get("/branding")
def branding_config():
    """Public app-shell branding (site name, logo, home link) for the
    library-shell header. Sourced from bcc_config.json so swapping the
    brand is a config edit, not a code change.

    `bookmarklet_api_base` is the externally-reachable origin the bookmarklets
    POST to (they run on a retailer/recipe page, so they can't read our host
    from location). DB-resident (system_config.public_base_url, seeded from
    bcc_link_domain) so a self-hoster's install page bakes THEIR host into the
    loader with no code change (portable-package)."""
    from input.pipeline.config import BRAND_NAME, BRAND_LOGO_URL, BRAND_HOME_URL
    from input.pipeline.system_config import public_base_url, get_setting
    return {
        "name": BRAND_NAME, "logo_url": BRAND_LOGO_URL, "home_url": BRAND_HOME_URL,
        "bookmarklet_api_base": public_base_url(),
        # The iOS share-sheet Shortcut, once built on a phone and shared as an
        # iCloud link (system_config.share_shortcut_url; empty until then). The
        # install page shows a one-tap "Get the shortcut" when it is set.
        "share_shortcut_url": str(get_setting("share_shortcut_url", "") or ""),
    }


@app.get("/chapters")
def list_chapters_endpoint():
    try:
        from input.pipeline.chapters import list_chapters_with_status
        from extract.chapter_classifier import CHAPTERS
        with _db() as conn:
            rows = list_chapters_with_status(conn, CHAPTERS)
        # Flag built-in taxonomy chapters so the editor hides Delete on them
        # (only curator-created chapters can be deleted — see delete endpoint).
        builtin = set(CHAPTERS)
        for r in rows:
            r["is_builtin"] = r.get("name") in builtin
        return rows
    except Exception as e:
        print(f"[ERROR] list_chapters failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


def _chapter_known(name: str) -> bool:
    """Valid if in the classifier taxonomy OR present as a chapters-table row
    (curator-created). The table is the source of truth; the code constant is
    a bootstrap seed — see memory/feedback_no_data_in_code.md."""
    from extract.chapter_classifier import CHAPTERS
    if name in CHAPTERS:
        return True
    from input.pipeline.chapters import ensure_chapters_table, chapter_exists
    with _db() as conn:
        ensure_chapters_table(conn)
        return chapter_exists(conn, name)


@app.post("/chapters")
def create_chapter_endpoint(payload: dict = Body(...)):
    """Create a curator-defined chapter (a row in the chapters table). A fresh
    chapter starts unfit until recipes are classified into it + a refresh runs."""
    from input.pipeline.chapters import (
        ensure_chapters_table, create_chapter, get_chapter_detail,
    )
    name = (payload.get("name") or "").strip()
    notes = payload.get("notes")
    if not name:
        raise HTTPException(status_code=400, detail="Chapter name is required")
    if notes is not None and not isinstance(notes, str):
        raise HTTPException(status_code=400, detail="notes must be a string")
    try:
        with _db() as conn:
            ensure_chapters_table(conn)
            create_chapter(conn, name, (notes or "").strip() or None)
            return get_chapter_detail(conn, name)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] create_chapter failed: {e}")
        raise HTTPException(status_code=500, detail=f"Create error: {e}") from e


@app.delete("/chapters/{name}")
def delete_chapter_endpoint(name: str):
    """Delete a curator-created chapter. Refused if any dish still points to it
    (reassign/delete those first — which in turn frees their recipes), or if it's
    a built-in taxonomy chapter (those live in code and would stay 'known' after
    the row is gone, so they can't be retired here)."""
    from extract.chapter_classifier import CHAPTERS
    if name in CHAPTERS:
        raise HTTPException(status_code=409,
                            detail="Built-in taxonomy chapter — can't be deleted "
                                   "here (it's defined in code, not curator-created).")
    from input.pipeline.chapters import ensure_chapters_table, delete_chapter
    try:
        with _db() as conn:
            ensure_chapters_table(conn)
            delete_chapter(conn, name)
        return {"ok": True, "deleted": name}
    except ValueError as e:
        msg = str(e)
        raise HTTPException(status_code=(404 if "not found" in msg else 409), detail=msg) from e
    except Exception as e:
        print(f"[ERROR] delete_chapter({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Delete error: {e}") from e


@app.get("/chapters/{name}")
def get_chapter_endpoint(name: str):
    try:
        from input.pipeline.chapters import get_chapter_detail
        from extract.chapter_classifier import CHAPTERS
        if not _chapter_known(name):
            raise HTTPException(status_code=404, detail=f"Unknown chapter: {name}")
        with _db() as conn:
            detail = get_chapter_detail(conn, name)
            # The chapter's dishes ranked by competitiveness (nightly rollup) —
            # which dishes in this chapter are hotly-covered vs niche.
            rows = conn.execute(
                "SELECT name, competitiveness_pct, field_clout, last_run_count, "
                "last_refreshed, display_name "
                "FROM dishes WHERE chapter = ? "
                "ORDER BY CASE WHEN field_clout IS NULL THEN 1 ELSE 0 END, "
                "field_clout DESC, name",
                (name,),
            ).fetchall()
            detail["dishes"] = [
                {"name": r[0], "competitiveness_pct": r[1], "field_clout": r[2],
                 "last_run_count": r[3], "last_refreshed": r[4],
                 "display_name": (r[5] or "").strip() or r[0]}
                for r in rows
            ]
            return detail
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] get_chapter({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/chapters/{name}/recipes")
def chapter_recipes_endpoint(name: str):
    """The chapter's OU-fit COHORT: every (url, DA, PA) record from the
    chapter's underlying dishes' refreshes — the FULL pre-Moz-trim set the
    formula is fit on, not just the saved winners. Editorial/curated picks
    live only in master_recipes and are never in this cohort, so the fit
    excludes them by construction."""
    if not _chapter_known(name):
        raise HTTPException(status_code=404, detail=f"Unknown chapter: {name}")
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT dp.url, dp.da, dp.pa "
                "FROM dish_run_data_points dp "
                "JOIN dishes d ON d.name = dp.dish_name "
                "WHERE d.chapter = ? "
                # Only records the regression actually consumes (both DA & PA
                # present) — so this list's count == last_ou_fit.n, the number
                # checked against the 25-record minimum. No apples-vs-oranges.
                "AND dp.da IS NOT NULL AND dp.pa IS NOT NULL "
                "ORDER BY dp.da DESC, dp.pa DESC",
                (name,),
            ).fetchall()
        return [{"url": u, "da": da, "pa": pa} for u, da, pa in rows]
    except Exception as e:
        print(f"[ERROR] chapter_recipes({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/chapters/{name}/top-recipes")
def chapter_top_recipes_endpoint(name: str):
    """The chapter's top-10 recipes by OU (snapshot stored on the chapter
    row at fit time), decorated with the BCC permalink."""
    if not _chapter_known(name):
        raise HTTPException(status_code=404, detail=f"Unknown chapter: {name}")
    try:
        from input.pipeline.chapters import get_chapter_top_recipes
        with _db() as conn:
            recs = get_chapter_top_recipes(conn, name)
        for r in recs:
            if r.get("recipe_id"):
                r["bcc_url"] = _bcc_link_permalink(r["recipe_id"])
        return {"chapter": name, "count": len(recs), "recipes": recs}
    except Exception as e:
        print(f"[ERROR] chapter_top_recipes({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/chapters/{name}/refresh")
def refresh_chapter_endpoint(name: str):
    """Recompute the OU fit for a single chapter from the current
    master_recipes corpus. Returns the new fit + detail blob."""
    try:
        from input.pipeline.chapters import (
            compute_and_store_chapter_fit, get_chapter_detail,
        )
        from extract.chapter_classifier import CHAPTERS
        if not _chapter_known(name):
            raise HTTPException(status_code=404, detail=f"Unknown chapter: {name}")
        with _db() as conn:
            fit = compute_and_store_chapter_fit(conn, name)
            detail = get_chapter_detail(conn, name)
        print(f"[CHAPTER-FIT] {name!r}: n={fit.get('n')} used={fit.get('used')} model={fit.get('model')}")
        return detail
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] refresh_chapter({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Refresh error: {e}") from e


@app.post("/chapters/refresh-all")
def refresh_all_chapters_endpoint():
    """One-pass recompute of every chapter's fit. Returns the summary
    dict from backfill_all_chapters."""
    try:
        from input.pipeline.chapters import backfill_all_chapters
        from extract.chapter_classifier import CHAPTERS
        with _db() as conn:
            return backfill_all_chapters(
                conn, [c for c in CHAPTERS if c != "Uncertain"],
            )
    except Exception as e:
        print(f"[ERROR] refresh_all_chapters failed: {e}")
        raise HTTPException(status_code=500, detail=f"Refresh error: {e}") from e


@app.patch("/chapters/{name}")
def patch_chapter_endpoint(name: str, payload: dict = Body(...)):
    """Update curator notes on a chapter row."""
    try:
        from input.pipeline.chapters import update_chapter_notes, get_chapter_detail
        from extract.chapter_classifier import CHAPTERS
        if not _chapter_known(name):
            raise HTTPException(status_code=404, detail=f"Unknown chapter: {name}")
        if "notes" in payload:
            notes = payload["notes"]
            if notes is not None and not isinstance(notes, str):
                raise HTTPException(status_code=400, detail="notes must be a string or null")
            notes = (notes.strip() or None) if isinstance(notes, str) else None
            with _db() as conn:
                update_chapter_notes(conn, name, notes)
        with _db() as conn:
            return get_chapter_detail(conn, name)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] patch_chapter({name!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


# =========================================================================
# System config — the DB-resident "config file" (the system record). Backs the
# System admin editor. `system_config` table is canonical; bcc_config.json is
# its bootstrap seed (migrating in incrementally). See
# memory/project_system_config.md. First consumer: the dish scheduler.
# =========================================================================

# Keys the admin UI must NOT write — system-maintained (e.g. the scheduler
# stamps its own last-pass time). The editor renders these read-only too.
_SYSCONFIG_READONLY = {"scheduler_last_tick_at"}


@app.get("/system-config")
def list_system_config_endpoint():
    """All settings, decoded + grouped-ready (ordered by category, key)."""
    from input.pipeline.system_config import ensure_system_config_table, list_settings
    try:
        with _db() as conn:
            ensure_system_config_table(conn)
            return list_settings(conn)
    except Exception as e:
        print(f"[ERROR] list_system_config failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/system-config")
def update_system_config_endpoint(request: Request, payload: dict = Body(...)):
    """Update setting value(s). Accepts either a single {key, value} or a bulk
    {updates: {key: value, ...}}. Unknown keys are rejected; read-only keys are
    refused. Returns the full settings list so the UI re-renders fresh."""
    # GATED 2026-07-29 (was a TODO while this was dev-only). `configure_system`
    # rather than the TODO's `edit_master`: this writes the instance record —
    # including the Amazon Associates tracking IDs — which is owner-level, not
    # curator-level. See input/pipeline/auth.py ROLE_PERMISSIONS.
    _require_perm(request, "configure_system")
    from input.pipeline.system_config import (
        ensure_system_config_table, set_setting, list_settings,
    )
    if "updates" in payload and isinstance(payload["updates"], dict):
        updates = payload["updates"]
    elif "key" in payload:
        updates = {payload["key"]: payload.get("value")}
    else:
        raise HTTPException(status_code=400,
                            detail="Body must be {key, value} or {updates: {...}}")
    try:
        with _db() as conn:
            ensure_system_config_table(conn)
            known = {r["key"] for r in list_settings(conn)}
            for key, value in updates.items():
                if key in _SYSCONFIG_READONLY:
                    raise HTTPException(status_code=400,
                                        detail=f"{key!r} is read-only (system-maintained)")
                if key not in known:
                    raise HTTPException(status_code=400, detail=f"Unknown setting {key!r}")
                set_setting(conn, key, value)
            return list_settings(conn)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] update_system_config failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


# =========================================================================
# Scheduled jobs — the DB-resident registry of recurring jobs (purpose,
# cadence, on/off), editable via the a/c/d Jobs editor and obeyed by the
# scheduler. Distinct from /jobs (the run queue). See scheduled_jobs.py.
# =========================================================================

@app.get("/scheduled-jobs")
def list_scheduled_jobs_endpoint():
    """All scheduled-job definitions + their last run, plus the registered
    handler types so the editor can offer a job_type picker."""
    from input.pipeline import scheduled_jobs as sched
    try:
        with _db() as conn:
            sched.ensure_scheduled_jobs_table(conn)
            jobs = sched.list_scheduled_jobs(conn)
            # attach the last run's log url for each row
            for j in jobs:
                j["last_log_url"] = None
                if j.get("last_job_id"):
                    run = jobs_lib.get_job(conn, j["last_job_id"])
                    if run and run.get("log_filename"):
                        j["last_log_url"] = f"/logs/{run['log_filename']}"
        return {"jobs": jobs, "handler_types": sorted(jobs_lib.list_handler_types())}
    except Exception as e:
        print(f"[ERROR] list_scheduled_jobs failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/scheduled-jobs/{name}")
def upsert_scheduled_job_endpoint(name: str, payload: dict = Body(...)):
    """Create or update a scheduled job (job_type/purpose/interval_hours/params/
    enabled). Rejects an unknown job_type so the schedule can't reference a
    handler that doesn't exist."""
    from input.pipeline import scheduled_jobs as sched
    try:
        with _db() as conn:
            sched.ensure_scheduled_jobs_table(conn)
            jt = payload.get("job_type")
            if jt and jt not in jobs_lib.list_handler_types():
                raise HTTPException(status_code=400,
                                    detail=f"Unknown job_type {jt!r}")
            return sched.upsert_scheduled_job(conn, name, payload)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] upsert_scheduled_job failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


@app.delete("/scheduled-jobs/{name}")
def delete_scheduled_job_endpoint(name: str):
    from input.pipeline import scheduled_jobs as sched
    try:
        with _db() as conn:
            sched.ensure_scheduled_jobs_table(conn)
            if not sched.delete_scheduled_job(conn, name):
                raise HTTPException(status_code=404, detail="Scheduled job not found")
        return {"ok": True, "deleted": name}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_scheduled_job failed: {e}")
        raise HTTPException(status_code=500, detail=f"Delete error: {e}") from e


@app.post("/scheduled-jobs/{name}/run")
def run_scheduled_job_now_endpoint(name: str, request: Request):
    """Run a scheduled job NOW, out-of-process (Popen `python -m jobs run`), so
    the admin can trigger it on demand from the editor. Returns the spawned job."""
    _require_perm(request, "refresh_dishes")
    from input.pipeline import scheduled_jobs as sched
    with _db() as conn:
        sched.ensure_scheduled_jobs_table(conn)
        row = sched.get_scheduled_job(conn, name)
        if not row:
            raise HTTPException(status_code=404, detail="Scheduled job not found")
        job_id = jobs_lib.enqueue_job(
            conn, type=row["job_type"], params=row.get("params") or {},
            entity_ref=f"scheduled:{name}")
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags(),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn runner: {e}") from e
    return {"name": name, "job_id": job_id, "spawned": True,
            "stream_url": f"/jobs/{job_id}/stream"}


# =========================================================================
# Cook tips/checks KNOWLEDGE BASE — the curated, owned moat. Entries authored in
# OUR words, curated as drafts + published; the augment pass (3c-b) may only
# SELECT from PUBLISHED entries (provenance by id). See cook_kb.py.
# =========================================================================

@app.get("/cook-kb")
def list_cook_kb_endpoint(status: Optional[str] = None):
    """All KB entries (or filter by status=draft|published), + the controlled
    technique vocab for the editor's tag picker."""
    from input.pipeline import cook_kb
    try:
        with _db() as conn:
            cook_kb.ensure_cook_kb_table(conn)
            return {"entries": cook_kb.list_kb(conn, status=status),
                    "vocab": cook_kb.TECHNIQUE_VOCAB,
                    "kinds": list(cook_kb.KINDS), "scopes": list(cook_kb.SCOPES),
                    "confidences": list(cook_kb.CONFIDENCES)}
    except Exception as e:
        print(f"[ERROR] list_cook_kb failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/cook-kb/import")
def import_cook_kb_endpoint(payload: dict = Body(...), overwrite: bool = False):
    """Bulk-import authored entries (e.g. the 100 ATK-topic drafts) as DRAFTS for
    review. Body: {entries: [...]} (+ optional "overwrite": true). Never
    auto-publishes. Default SKIPS existing ids; ?overwrite=true UPDATES them in
    place (keeping their status) — use to backfill a corrected file. Defined
    BEFORE /cook-kb/{kb_id} so the literal 'import' path isn't captured as an id."""
    from input.pipeline import cook_kb
    entries = payload.get("entries") if isinstance(payload, dict) else payload
    ow = overwrite or (isinstance(payload, dict) and bool(payload.get("overwrite")))
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="Body must be {entries:[...]} or a JSON list")
    try:
        with _db() as conn:
            cook_kb.ensure_cook_kb_table(conn)
            return cook_kb.import_drafts(conn, entries, overwrite=ow)
    except Exception as e:
        print(f"[ERROR] import_cook_kb failed: {e}")
        raise HTTPException(status_code=500, detail=f"Import error: {e}") from e


@app.post("/cook-kb/{kb_id}")
def upsert_cook_kb_endpoint(kb_id: str, payload: dict = Body(...)):
    """Create or update a KB entry (curate). New entries default to draft."""
    from input.pipeline import cook_kb
    try:
        with _db() as conn:
            cook_kb.ensure_cook_kb_table(conn)
            return cook_kb.upsert_kb(conn, kb_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] upsert_cook_kb failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


@app.post("/cook-kb/{kb_id}/status")
def set_cook_kb_status_endpoint(kb_id: str, payload: dict = Body(...)):
    """Publish or unpublish an entry (status=published|draft). Publishing is the
    gate — only published entries reach the augment pass."""
    from input.pipeline import cook_kb
    try:
        with _db() as conn:
            cook_kb.ensure_cook_kb_table(conn)
            updated = cook_kb.set_status(conn, kb_id, payload.get("status", ""))
            if not updated:
                raise HTTPException(status_code=404, detail="Entry not found")
            return updated
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] set_cook_kb_status failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


@app.delete("/cook-kb/{kb_id}")
def delete_cook_kb_endpoint(kb_id: str):
    from input.pipeline import cook_kb
    try:
        with _db() as conn:
            cook_kb.ensure_cook_kb_table(conn)
            if not cook_kb.delete_kb(conn, kb_id):
                raise HTTPException(status_code=404, detail="Entry not found")
        return {"ok": True, "deleted": kb_id}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_cook_kb failed: {e}")
        raise HTTPException(status_code=500, detail=f"Delete error: {e}") from e


# =========================================================================
# Domain master — the canonical per-publisher record (display name, story,
# extraction tips, country/language provenance, allow/deny, DA). Backs the
# friendly-site-name resolver and the a/c/d Domains editor. The `domains`
# table is the source of truth; domain_display_names.json is its seed.
# =========================================================================
# --- channels: the video-platform counterpart of domains -----------------
# Video lane step 2 (docs/video-recipes-lane.md §5). Rows appear on the first
# SAVE of a video recipe from a channel (the save chokepoint calls
# channels_lib.touch_channel) or by hand here; the editor is forms/channels.html.

@app.get("/channels")
def list_channels_endpoint():
    """Every channel row, with live recipe counts from both recipe tables."""
    try:
        from input.pipeline import channels_lib
        with _db() as conn:
            return channels_lib.list_channels(conn)
    except Exception as e:
        print(f"[ERROR] list_channels failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/channels")
def create_channel_endpoint(request: Request, payload: dict = Body(...)):
    """Create a channel row by hand. `channel_id` (UC…) is the key; a pasted
    channel URL or @handle in `ref` is resolved to it from the channel page."""
    _require_perm(request, "edit_master")
    from input.pipeline import channels_lib
    cid = (payload.get("channel_id") or "").strip()
    ref = (payload.get("ref") or "").strip()
    if not cid and ref:
        found = channels_lib.resolve_youtube_channel(ref)
        if not found:
            raise HTTPException(status_code=400,
                                detail=f"Could not read a channel id from {ref!r} — paste the channel URL, @handle or UC… id")
        cid = found["channel_id"]
        for k in ("handle", "display_name"):
            if not (payload.get(k) or "").strip() and found.get(k):
                payload[k] = found[k]
    if not cid:
        raise HTTPException(status_code=400, detail="channel_id (or a channel URL / @handle in ref) is required")
    try:
        with _db() as conn:
            return channels_lib.create_channel(conn, cid, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] create_channel failed: {e}")
        raise HTTPException(status_code=500, detail=f"Create error: {e}") from e


@app.get("/channels/{channel_id}")
def get_channel_endpoint(channel_id: str):
    try:
        from input.pipeline import channels_lib
        with _db() as conn:
            row = channels_lib.get_channel(conn, channel_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown channel: {channel_id}")
        return row
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] get_channel({channel_id!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/channels/{channel_id}/recipes")
def channel_recipes_endpoint(channel_id: str):
    """Recipes saved from this channel, master vs user, for the editor's
    browse pickers; stores the two counts back on the row (refresh-on-open)."""
    try:
        from input.pipeline import channels_lib
        with _db() as conn:
            return channels_lib.recipes_for_channel(conn, channel_id)
    except Exception as e:
        print(f"[ERROR] channel_recipes({channel_id!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.patch("/channels/{channel_id}")
def patch_channel_endpoint(request: Request, channel_id: str, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    try:
        from input.pipeline import channels_lib
        with _db() as conn:
            return channels_lib.update_channel(conn, channel_id, payload)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] patch_channel({channel_id!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


@app.delete("/channels/{channel_id}")
def delete_channel_endpoint(request: Request, channel_id: str):
    """Removes the channel's master record only; its recipes keep their
    capture stamp and the row returns on the next save from the channel."""
    _require_perm(request, "edit_master")
    try:
        from input.pipeline import channels_lib
        with _db() as conn:
            ok = channels_lib.delete_channel(conn, channel_id)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Unknown channel: {channel_id}")
        return {"deleted": channel_id}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_channel({channel_id!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Delete error: {e}") from e


@app.get("/domains")
def list_domains_endpoint(include: str = "publishers"):
    """Domain-master rows, seeded from the JSON bootstrap on first call.
    `include`: 'publishers' (default; leaves out the candidates the
    poor-publisher signal minted), 'candidates' (only those) or 'all'."""
    try:
        from input.pipeline import domains_lib
        with _db() as conn:
            domains_lib.ensure_domains_table(conn)
            if conn.execute("SELECT COUNT(*) FROM domains").fetchone()[0] == 0:
                domains_lib.seed_domains(conn)
            return domains_lib.list_domains(conn, include=include)
    except Exception as e:
        print(f"[ERROR] list_domains failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


def _pub_unblocker(payload: dict, row: dict) -> bool:
    """Resolve a publisher run's unblocker flag. Explicit payload value wins
    (the form's visible checkbox); otherwise the domain's fetch policy for a
    publisher run decides (domains_lib.fetch_policy: an 'unblocker' strategy
    opts in, a never-fetch strategy never pays, anything else follows
    publisher_unblocker_fallback). The paid tier is a FALLBACK either way — the
    ladder still fetches direct first."""
    if "unblocker" in (payload or {}):
        return bool(payload["unblocker"])
    from input.pipeline import domains_lib
    return domains_lib.fetch_policy(row.get("domain") or "", run="publisher").unblocker


@app.post("/domains")
def create_domain_endpoint(request: Request, payload: dict = Body(...)):
    """Create a curator-defined domain row (host is the key)."""
    # GATED 2026-07-29. The "when exposed publicly" condition in the old TODO
    # was already true — the app has been on recipes.tbotb.com.
    _require_perm(request, "edit_master")
    from input.pipeline import domains_lib
    host = (payload.get("domain") or "").strip()
    if not host:
        raise HTTPException(status_code=400, detail="domain (host) is required")
    try:
        with _db() as conn:
            row = domains_lib.create_domain(conn, host, payload)
        # FIRST-SAVE AUTO-RESEARCH (curator, 2026-08-26): a brand-new row has
        # nothing hand-curated to protect, so run the deep enrich (Moz facts +
        # grounded profile + known_for) and STAMP it — no review round-trip.
        # Subsequent runs stay button-triggered from the form. Best-effort:
        # a Moz/LLM failure must never fail the create itself (~15s happy path).
        try:
            from extract.domain_enrich import deep_enrich_domain
            import llm
            llm.enter(recipe_id=f"domain:{host.strip().lower()}", user_id=0)
            result = deep_enrich_domain(host, display_name=(payload.get("display_name") or ""))
            if result:
                sets = {}
                for f in ("profile", "story", "language", "country", "cuisine_focus",
                          "ethnicity", "logo_url", "brand_authority", "referring_domains",
                          "domain_authority"):
                    v = result.get(f)
                    if v not in (None, "", []):
                        sets[f] = v
                for f in ("ranking_keywords", "known_for"):
                    v = result.get(f)
                    if v:
                        sets[f] = json.dumps(v)
                # SIZE THE NEW RECORD BY THE DA RULE (curator, 2026-09-10): keep =
                # (DA−30) to a 10, records = 5×keep, TTL = default — from System →
                # Limits. Only where the create left the column at its table
                # default; a keep/records the curator typed on the create form wins.
                _da = sets.get("domain_authority", (row or {}).get("domain_authority"))
                for _k, _v in domains_lib.rule_defaults_for_da(_da).items():
                    if _k in payload and payload.get(_k):
                        continue
                    sets[_k] = _v
                if sets:
                    sets["enriched_at"] = datetime.now(timezone.utc).isoformat()
                    with _db() as conn:
                        row = domains_lib.update_domain(conn, host, sets) or row
        except Exception as _e:
            print(f"[CREATE-DOMAIN] auto deep-enrich failed (create stands): {_e}")
        return row
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] create_domain failed: {e}")
        raise HTTPException(status_code=500, detail=f"Create error: {e}") from e


@app.get("/domains/{domain}/backlinks-file")
def domain_backlinks_file_endpoint(domain: str):
    """Whether a local SEMrush page export exists for this publisher (drives the
    'SEMrush backlinks file' source on the domain form). Returns the detected filename
    or the expected name so the form can show it."""
    from input.pipeline import domains_lib, collections_lib
    import os
    host = domains_lib._canon_host(domain)
    with _db() as conn:
        row = domains_lib.get_domain(conn, host) or {}
    override = (row.get("backlinks_dir") or "").strip() or None
    paths = collections_lib.backlinks_file_paths(host, extra_dir=override)
    path = paths[0] if paths else None
    searched = collections_lib.backlinks_search_dirs(override)
    return {"present": bool(path),
            # every export the harvest reads (several = one per market, e.g. US + Greek)
            "files": [{"filename": os.path.basename(p), "folder": os.path.dirname(p),
                       "path": p, "market": collections_lib.export_market(p)} for p in paths],
            "filename": os.path.basename(path) if path else None,
            "path": path,                       # full path so the admin sees WHERE it read from
            "folder": os.path.dirname(path) if path else None,
            "searched": searched,               # every folder checked (in priority order)
            "expected": collections_lib.expected_export_name(host)}


@app.post("/domains/{domain}/upload-export")
async def domain_upload_export_endpoint(domain: str, file: UploadFile = File(...)):
    """Accept a SEMrush export uploaded FROM THE BROWSER and write it onto the SERVER's
    disk where the harvest reads it — the cross-machine fix for "the .xlsx downloaded on
    the client machine never reaches the server." Lands the file in the configured inbox
    (semrush_inbox_dir → Downloads default) under its own name, then PINS the domain's
    backlinks_dir override to the exact saved path so resolution is deterministic (an
    existing exact path is returned directly by backlinks_file_path). A later upload
    overwrites the pin with the new path — so there's never a stale override to chase."""
    from input.pipeline import domains_lib, collections_lib
    import os, re
    host = domains_lib._canon_host(domain)
    # basename only (strip any client path / traversal), then a conservative sanitize.
    fname = os.path.basename((file.filename or "").replace("\\", "/")).strip()
    if not fname.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400,
                            detail="Upload a SEMrush .xlsx export (Organic Research → Pages → Export).")
    fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400,
                            detail=f"File too large ({len(data) // (1024 * 1024)} MB > 25 MB).")
    if data[:2] != b"PK":   # .xlsx is a zip container — cheap sanity check
        raise HTTPException(status_code=400, detail="That doesn't look like a valid .xlsx (Excel) file.")
    # Save into the project's own input/ folder — it's a harvest SEARCH dir AND it's
    # writable by the SERVICE account (LocalSystem). The default inbox (~/Downloads) is a
    # HUMAN profile folder the service can't necessarily write, which is the whole reason
    # a client-downloaded export can't just be dropped there. Pinning the exact path below
    # makes resolution work regardless; landing it in input/ keeps it found even if the
    # pin is later cleared.
    folder = collections_lib._input_dir()
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, fname)

    def _write(path):
        with open(path, "wb") as f:
            f.write(data)
    try:
        _write(dest)
    except PermissionError:
        # An identically-named file exists and is owned by another account (can't
        # overwrite) → fall back to the browser-style "(n)" de-dup suffix the glob tolerates.
        base, ext = os.path.splitext(fname)
        for n in range(1, 100):
            alt = os.path.join(folder, f"{base} ({n}){ext}")
            if not os.path.exists(alt):
                _write(alt)
                dest = alt
                break
        else:
            raise
    # Pin it. Other markets' pinned FILES stay pinned (Akis reads his US and his
    # Greek export together); a pin for this market, a stale pin or a folder goes.
    with _db() as conn:
        old = (domains_lib.get_domain(conn, host) or {}).get("backlinks_dir") or ""
        mkt = collections_lib.export_market(dest)
        keep = [p for p in collections_lib.split_export_pins(old)
                if p.lower().endswith(".xlsx") and os.path.isfile(os.path.expanduser(p))
                and collections_lib.export_market(p) != mkt
                and os.path.realpath(p) != os.path.realpath(dest)]
        pins = "; ".join([dest] + keep)
        domains_lib.update_domain(conn, host,
                                  {"backlinks_dir": pins, "harvest_source": "backlinks_file"})
    return {"saved": True, "filename": fname, "folder": folder, "path": dest, "pins": pins}


@app.get("/domains/harvest-worklist")
def harvest_worklist_endpoint():
    """The SEMrush human-workflow "Due today" worklist: every SEMrush-managed,
    allowed domain that is NEW or DUE/overdue, each with its deep-link + schedule
    fields. A view over the domains rows — the curator clicks each link, runs the
    SEMrush export, saves it where the harvest looks (Downloads / the configured
    export folder), then runs the domain's Refresh, which reads it directly.
    (The old inbox auto-scan was removed 2026-08-30 — never used.)
    See docs/semrush-harvest-scheduling.md."""
    try:
        from input.pipeline import domains_lib, collections_lib
        with _db() as conn:
            domains_lib.ensure_domains_table(conn)
            items = domains_lib.harvest_worklist(conn)
        return {"count": len(items), "today": domains_lib._today(),
                "items": [{
                    "domain": d["domain"],
                    "display_name": d.get("display_name") or d["domain"],
                    "status": d.get("harvest_status"),
                    "last_harvested_at": d.get("last_harvested_at"),
                    "next_harvest_at": d.get("next_harvest_at"),
                    "harvest_ttl_days": d.get("harvest_ttl_days"),
                    "semrush_report_url": (d.get("semrush_report_url") or "").strip(),
                    "expected_file": collections_lib.expected_export_name(d['domain']),
                } for d in items]}
    except Exception as e:
        print(f"[ERROR] harvest_worklist failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dish-keywords")
def dish_keywords_status_endpoint(limit: int = 50):
    """The demand-side dish-keyword corpus captured from SEMrush Top-Pages exports —
    traffic-ranked, self-classifying dish names (capture-now; normalize-to-catalog later)."""
    from input.pipeline import dish_keywords
    with _db() as conn:
        dish_keywords.ensure_table(conn)
        total = conn.execute("SELECT COUNT(*) FROM dish_keywords").fetchone()[0]
        by_domain = dict(conn.execute(
            "SELECT domain, COUNT(*) FROM dish_keywords GROUP BY domain "
            "ORDER BY COUNT(*) DESC").fetchall())
        rows = [dict(zip(("keyword", "traffic", "intent", "domain", "url"), r))
                for r in conn.execute(
                    "SELECT keyword, traffic, intent, domain, url FROM dish_keywords "
                    "ORDER BY traffic DESC LIMIT ?", (int(limit),))]
    return {"total": total, "by_domain": by_domain, "top_by_traffic": rows}


@app.get("/dish-keywords/list")
def dish_keywords_list_endpoint(search: str = "", domain: str = "", intent: str = "",
                                sort: str = "traffic", limit: int = 100, offset: int = 0):
    """Searchable/sortable page of the dish-keyword corpus for the browse UI."""
    from input.pipeline import dish_keywords
    where, params = [], []
    if search:
        where.append("(keyword LIKE ? OR url LIKE ?)"); like = f"%{search}%"; params += [like, like]
    if domain:
        where.append("domain = ?"); params.append(domain)
    if intent:
        where.append("intent = ?"); params.append(intent)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    order = {"traffic": "traffic DESC", "traffic_pct": "traffic_pct DESC",
             "keyword": "keyword ASC", "domain": "domain ASC, traffic DESC",
             "recent": "captured_at DESC"}.get(sort, "traffic DESC")
    cols = ("url_normalized", "keyword", "traffic", "traffic_pct", "intent",
            "answer_engines", "domain", "url", "captured_at")
    with _db() as conn:
        dish_keywords.ensure_table(conn)
        total = conn.execute(f"SELECT COUNT(*) FROM dish_keywords {clause}", params).fetchone()[0]
        rows = [dict(zip(cols, r)) for r in conn.execute(
            f"SELECT {','.join(cols)} FROM dish_keywords {clause} "
            f"ORDER BY {order} LIMIT ? OFFSET ?", [*params, int(limit), int(offset)])]
        domains = [d for (d,) in conn.execute(
            "SELECT DISTINCT domain FROM dish_keywords ORDER BY domain")]
        intents = [i for (i,) in conn.execute(
            "SELECT DISTINCT intent FROM dish_keywords WHERE intent != '' ORDER BY intent")]
    return {"total": total, "rows": rows, "domains": domains, "intents": intents}


@app.post("/dish-keywords/delete")
def dish_keywords_delete_endpoint(payload: dict = Body(...)):
    """Prune row(s) from the dish-keyword corpus by url_normalized (string or list)."""
    from input.pipeline import dish_keywords
    keys = payload.get("url_normalized")
    keys = [keys] if isinstance(keys, str) else (keys or [])
    keys = [k for k in keys if k]
    if not keys:
        raise HTTPException(status_code=400, detail="url_normalized required")
    with _db() as conn:
        dish_keywords.ensure_table(conn)
        conn.executemany("DELETE FROM dish_keywords WHERE url_normalized = ?", [(k,) for k in keys])
        conn.commit()
    return {"deleted": len(keys)}


@app.get("/url-words")
def url_words_status_endpoint():
    """Counts for the self-learning URL-word lists (the recipe-URL pre-filter vocab)."""
    from input.pipeline import url_word_lists
    with _db() as conn:
        url_word_lists.seed_if_empty(conn)
        rows = conn.execute(
            "SELECT kind, source, COUNT(*) FROM url_word_class GROUP BY kind, source"
        ).fetchall()
        recent = [r[0] for r in conn.execute(
            "SELECT word FROM url_word_class WHERE source='ai' AND kind='food' "
            "ORDER BY created_at DESC LIMIT 25")]
    counts: dict = {}
    for kind, source, n in rows:
        counts.setdefault(kind, {})[source] = n
    return {"counts": counts, "recent_food_learned": recent}


@app.post("/url-words/sweep")
def url_words_sweep_endpoint():
    """Sweep the master corpus' URLs for unknown path tokens, classify the batch in ONE
    Haiku call, and INSERT the results into the two word lists (incremental). The utility
    behind the self-learning recipe-URL pre-filter. Synchronous (one model call)."""
    from input.pipeline import url_word_lists
    import llm  # gateway: journal the classify call. Was missing, so this endpoint
                # raised NameError on every call and returned a 500 — caught by the
                # except below, which made a permanent breakage look like a runtime
                # failure. Every other llm.enter() caller imports it locally the same way.
    try:
        llm.enter(recipe_id=None, user_id=0)   # journal the classify call
        res = url_word_lists.sweep_master_urls(db_path=DB_PATH)
        _journal_usage(None, user_id=0)
        return res
    except Exception as e:
        print(f"[ERROR] url_words_sweep failed: {e}")
        raise HTTPException(status_code=500, detail=f"Sweep error: {e}") from e


@app.get("/domains/{domain}")
def get_domain_endpoint(domain: str):
    try:
        from input.pipeline import domains_lib
        with _db() as conn:
            row = domains_lib.get_domain(conn, domain)
            if row is None:
                raise HTTPException(status_code=404, detail=f"Unknown domain: {domain}")
            return row
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] get_domain({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/domains/{domain}/recipes")
def domain_recipes_endpoint(domain: str):
    """Recipes sourced from this domain, split master vs user, for the
    editor's browse dropdowns. Computed live and stores the two counts back
    on the domain row (refresh-on-open); the lists themselves are not stored."""
    try:
        from input.pipeline import domains_lib
        with _db() as conn:
            return domains_lib.recipes_for_domain(conn, domain)
    except Exception as e:
        print(f"[ERROR] domain_recipes({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


async def _extract_url_to_master_as_editors_choice(url: str, dish_name: str,
                                                   *, note: str = None) -> bool:
    """Ingest ONE curator-awarded URL into master_recipes as `kind='editors_choice'`.

    Deliberately bypasses the whole selection apparatus. There is no Moz score to
    clear, no min-OU filter, no rank: the curator's judgement IS the admission
    criterion, which is the entire point of an award. Scores are still computed
    and stored by the normal save path, so the recipe can be *described* by its
    numbers on screen — it just cannot be excluded by them.

    Sibling of _extract_publisher_url_to_master; kept separate rather than
    parameterised because the two differ in the thing that matters (one competes,
    one does not) and collapsing them invites a later edit that re-applies a gate
    to both.
    """
    from input.pipeline import page_cache
    log_prefix = "[EDITORS-CHOICE]"
    try:
        with page_cache.enabled():
            extract_result = await asyncio.to_thread(
                extract_recipe_from_url, url, user_id=0, force_refresh=True)
    except Exception as e:
        print(f"{log_prefix} EXTRACT-FAIL {url}: {type(e).__name__}: {e}")
        return False
    recipe_dict = (extract_result or {}).get("recipe") or {}
    if not recipe_dict:
        print(f"{log_prefix} EXTRACT-EMPTY {url}")
        return False
    # NON-EMPTY check only — deliberately NOT the normal save gate.
    #
    # The standard gate wants >=3 ingredients and >=3 instructions. That is a
    # reasonable admission test for an algorithmic candidate and the wrong test
    # for an award. Found by testing this feature on the exact recipe it was
    # built for: Adam Liaw's Basic Clear Ramen Broth extracts 11 ingredients
    # (whole old chicken, chicken feet, pork trotters, 9L water) and 2
    # paragraph-length steps carrying more technique than eight one-liners —
    # and the gate rejected it for having 2 instructions instead of 3. Step
    # COUNT is not a quality signal; it measures how an author paragraphs.
    #
    # So we check only that an extraction actually happened. Zero ingredients or
    # zero steps means we read a paywall stub or a failed render — a fetch
    # problem, which is a real reason to refuse. Anything above that is the
    # curator's call, which is what an award means.
    def _non_empty(rec):
        ings = rec.get("recipeIngredient") or []
        steps = rec.get("recipeInstructions") or []
        if not ings:
            return False, "no ingredients extracted (likely a paywall stub or failed render)"
        if not steps:
            return False, "no instructions extracted (likely a paywall stub or failed render)"
        return True, ""
    ok, reason = _non_empty(recipe_dict)
    if not ok:
        _worth, _why_not = _render_retry_would_help(url)
        if not _worth:
            print(f"{log_prefix} EMPTY ({reason}) — SKIPPING render-retry: {_why_not}  {url}")
            print(f"{log_prefix} SKIP-EMPTY {reason}  {url}")
            return False
        print(f"{log_prefix} EMPTY ({reason}) — render-retry {url}")
        try:
            with page_cache.enabled():
                extract_result = await asyncio.to_thread(
                    extract_recipe_from_url, url, user_id=0,
                    force_refresh=True, fetch_render=True)
            recipe_dict = (extract_result or {}).get("recipe") or {}
            ok, reason = _non_empty(recipe_dict) if recipe_dict else (False, "empty recipe")
        except Exception as e:
            print(f"{log_prefix} render-retry failed {url}: {type(e).__name__}: {e}")
    if not ok:
        print(f"{log_prefix} SKIP-EMPTY {reason}  {url}")
        return False
    payload = dict(recipe_dict)
    payload["recipe_id"] = extract_result.get("recipe_id") or recipe_dict.get("id")
    payload["user_id"] = 0
    payload["_master"] = {
        "kind": "editors_choice",
        "dish": dish_name,          # belongs to the cohort; exempt from its ranking
        "awarded_at": datetime.now(timezone.utc).isoformat(),
        "note": note,
        "batch_source": "editors-choice",
    }
    payload["_skip_auto_enrich"] = True
    # The save-quality gate has a documented bypass — the same `force_save` the
    # form's "Save anyway" dialog sends when a curator overrides it by hand. An
    # award IS that override, made deliberately and recorded, so it sets the flag
    # rather than being refused by a floor it is exempt from by definition.
    # Without this, Adam Liaw's broth (11 ingredients, 2 dense steps) is rejected
    # at 422 — the gate counts steps, and he writes paragraphs.
    payload["force_save"] = True
    try:
        await asyncio.to_thread(_save_recipe_core, payload)
        print(f"{log_prefix} AWARDED {dish_name!r} <- {url}")
        return True
    except HTTPException as e:
        print(f"{log_prefix} SAVE-FAIL {url}: {e.status_code} {e.detail}")
    except Exception as e:
        print(f"{log_prefix} SAVE-FAIL {url}: {type(e).__name__}: {e}")
    return False


async def _extract_publisher_url_to_master(url: str, host: str, rank: int,
                                           batch_source: str, log_prefix: str = "[INGEST]",
                                           *, traffic=None, traffic_pct=None) -> bool:
    """Extract ONE publisher URL and save it to master_recipes as a kind='top' member.
    SHARED by the harvest's winner auto-extract AND the score-only 'process selected' path
    so the two never drift: extract (force-refresh) → save-gate → render-retry-on-thin →
    `_save_recipe_core` with the `_master` top/publisher block. Honors the domain's
    fetch policy (unblocker/render) via extract_recipe_from_url. Returns True iff saved.
    Ledger lifecycle (retire / re-flag selected) stays with the caller."""
    from input.pipeline import page_cache
    try:
        # REVALIDATE: reuse the cached FINISHED recipe only when the SOURCE is unchanged
        # (raw-source fingerprint compare) — so a re-harvest of an unchanged URL costs NO
        # LLM and NO fetch, while a URL whose recipe actually changed at the source gets a
        # fresh extract. The page_cache (enabled here) shares the one fetch with the
        # is-recipe filter, so the compare is ~free. The thin→render retry below still
        # forces a fresh render to get past a thin/partial cached extract.
        with page_cache.enabled():
            extract_result = await asyncio.to_thread(
                extract_recipe_from_url, url, user_id=0, revalidate=True)
    except Exception as e:
        print(f"{log_prefix} EXTRACT-MISS {url}: {type(e).__name__}: {e}")
        return False
    recipe_dict = (extract_result or {}).get("recipe") or {}
    ok, reason = _is_cacheable(recipe_dict, min_ings=SAVE_GATE_MIN_INGREDIENTS,
                               min_steps=SAVE_GATE_MIN_INSTRUCTIONS) if recipe_dict else (False, "empty recipe")
    # RENDER-RETRY-ON-THIN: a JS publisher can render PARTIALLY (the recipe card loads
    # late → empty/thin extract). Retry ONCE forcing a full-browser render before giving up.
    if not ok:
        _worth, _why_not = _render_retry_would_help(url)
        if not _worth:
            print(f"{log_prefix} THIN ({reason}) — SKIPPING render-retry: {_why_not}  {url}")
            print(f"{log_prefix} SKIP-THIN {reason}  {url}")
            return False
        print(f"{log_prefix} THIN ({reason}) — render-retry {url}")
        try:
            with page_cache.enabled():
                extract_result = await asyncio.to_thread(
                    extract_recipe_from_url, url, user_id=0, force_refresh=True, fetch_render=True)
            recipe_dict = (extract_result or {}).get("recipe") or {}
            ok, reason = _is_cacheable(recipe_dict, min_ings=SAVE_GATE_MIN_INGREDIENTS,
                                       min_steps=SAVE_GATE_MIN_INSTRUCTIONS) if recipe_dict else (False, "empty recipe")
        except Exception as e:
            print(f"{log_prefix} render-retry failed {url}: {type(e).__name__}: {e}")
    if not ok:
        print(f"{log_prefix} SKIP-THIN {reason}  {url}")
        return False
    payload = dict(recipe_dict)
    payload["recipe_id"] = extract_result.get("recipe_id") or recipe_dict.get("id")
    payload["user_id"] = 0
    # publisher recipes carry no _master.dish, so they never leak into a dish's top-N.
    payload["_master"] = {
        "kind": "top", "publisher": host,
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "rank": rank, "batch_source": batch_source,
    }
    payload["_skip_auto_enrich"] = True   # fast/cheap; enrich later
    # Stamp SEMrush per-page traffic into _scoring so the recipe editor's scoring strip shows
    # it alongside PA/DA/OU. Passed by the harvest (the scored member carries it); for the
    # process-selected path it's looked up from the just-persisted ledger.
    if traffic is None and traffic_pct is None:
        try:
            from input.pipeline.url_utils import normalize_url as _norm
            with _db() as _c:
                _row = _c.execute(
                    "SELECT traffic, traffic_pct FROM collection_members WHERE "
                    "collection_type='publisher' AND collection_key=? AND url_normalized=?",
                    (host, _norm(url) or url)).fetchone()
            if _row:
                traffic, traffic_pct = _row[0], _row[1]
        except Exception:
            pass
    if traffic is not None or traffic_pct is not None:
        _sc = dict(payload.get("_scoring") or {})
        if traffic is not None:
            _sc["traffic"] = traffic
        if traffic_pct is not None:
            _sc["trafficPct"] = traffic_pct
        payload["_scoring"] = _sc
    try:
        await asyncio.to_thread(_save_recipe_core, payload)
        print(f"{log_prefix} SAVED master {url}")
        return True
    except HTTPException as e:
        print(f"{log_prefix} SAVE-FAIL {url}: {e.status_code} {e.detail}")
    except Exception as e:
        print(f"{log_prefix} SAVE-FAIL {url}: {type(e).__name__}: {e}")
    return False


async def _handle_publisher_refresh_job(job: dict) -> dict:
    """Publisher refresh, OUT-OF-PROCESS: run the verbatim query, verify recipes,
    Moz-score, keep top-N, store as publisher collection membership + persist the
    publisher's harvest config. The fetch-each-candidate recipe check makes this a
    1-2 min job (too slow inline), so it's the dish-refresh class of work. Logs each
    candidate (KEEP/DROP) via print → the job log → the form's live stream."""
    from input.pipeline import domains_lib, collections_lib
    p = job.get("params") or {}
    host = p["host"]
    keep = int(p.get("keep") or 10)
    pages = max(1, int(p.get("pages") or 4))
    query = (p.get("query") or "").strip() or None
    recipe_path = (p.get("recipe_path") or "").strip() or None
    check_recipe = bool(p.get("check_recipe", True))
    source = (p.get("source") or "serp").strip() or "serp"
    records = int(p.get("records") or 0) or None   # file-source extract count
    backlinks_dir = (p.get("backlinks_dir") or "").strip() or None  # per-domain export folder override
    exclude_words = p.get("exclude_words") or ""   # per-domain exclusionary section words
    unblocker = bool(p.get("unblocker"))           # fetch_strategy='unblocker' → live paid fetch
    score_only = bool(p.get("score_only"))         # Moz-rank only, no fetch/verify/ingest (curation)
    # Seconds between page requests. None = not sent: the harvest then reads the
    # publisher's stored fetch_wait_seconds.
    _fw = p.get("fetch_wait")
    fetch_wait = None if _fw in (None, "") else max(0.0, min(float(_fw), 600.0))
    job_id = job.get("id")
    print(f"[PUBLISHER-REFRESH] {host} | source={source} query={query!r} pages={pages} "
          f"records={records} keep={keep} check_recipe={check_recipe} unblocker={unblocker} "
          f"score_only={score_only} fetch_wait={fetch_wait}")

    def _should_cancel():
        # Cross-process poll: the server sets cancel_requested; we (the out-of-process
        # job) see it via WAL between candidates and abort gracefully.
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    def _work():
        from input.pipeline import page_cache
        # Cache each candidate's fetched page so the winner-extract below reuses it
        # (shared via page_cache.db) instead of fetching every page a second time.
        with page_cache.enabled():
            res = collections_lib.harvest_publisher_top(
                host, keep=keep, discover_n=pages * 10,
                recipe_path=recipe_path, query=query, check_recipe=check_recipe,
                source=source, records=records, unblocker=unblocker,
                backlinks_dir=backlinks_dir, fetch_wait=fetch_wait,
                exclude_words=exclude_words, should_cancel=_should_cancel, score_only=score_only)
        with _db() as conn:
            from input.pipeline import domains_lib
            domains_lib.ensure_domains_table(conn)  # self-heal: guarantee harvest_source col exists
            collections_lib.replace_members(conn, "publisher", host, res["members"])
            # Candidate ledger — the pre-scoring drops, which replace_members above
            # never sees (it only ever receives what reached Moz).
            try:
                from input.pipeline import candidate_ledger
                _led = candidate_ledger.build_publisher_rows(
                    res, collection_key=host, job_id=job.get("id"),
                    run_started_at=(job.get("started_at")
                                    or datetime.now(timezone.utc).isoformat()))
                _n = candidate_ledger.record_run(conn, _led)
                _nm = sum(1 for r in _led if r["outcome"] == "dropped" and r["overturnable"])
                print(f"[PUBLISHER-REFRESH] candidate ledger: {_n} row(s) "
                      f"{candidate_ledger.run_summary(conn, job.get('id'))} "
                      f"— {_nm} reconsiderable by the editor")
            except Exception as e:
                print(f"[PUBLISHER-REFRESH] candidate ledger failed (non-fatal): {e}")
            # SERP page losses (retries exhausted) — alert LOUDLY + email
            # (input.pipeline.alerts), instead of a mid-log line nobody sees.
            try:
                from input.pipeline.serp_search import pop_page_losses as _ppl
                _losses = _ppl()
                if _losses:
                    from input.pipeline.alerts import alert_curator as _ac
                    _ac(f"SERP pages lost during '{host}' publisher refresh",
                        f"{len(_losses)} search page(s) exhausted their retries.\n" +
                        "\n".join(f"- {l['query']!r} page {l['page']}: {l['error']}"
                                  for l in _losses))
            except Exception as _e:
                print(f"[PUBLISHER-REFRESH] loss-alert failed (non-fatal): {_e}")
            # A LEARNED recipe_path is only trustworthy if the run it was learned
            # from actually found recipes. When recipe_pass is 0, the auto-detect
            # inferred the path from a sample in which NOTHING was a recipe — it is
            # inferring from the failure itself.
            #
            # 2026-08-03: three publishers were harvested off SERP with no
            # serp_query set. Discovery returned only the sites' archive pages, and
            # the run persisted recipegirl.com -> 'set', marionskitchen.com ->
            # 'category', paleogrubs.com -> 'tag'. `category` and `tag` are
            # WordPress taxonomy prefixes; those domains would have scoped every
            # future harvest to their own archives forever. The recipes are at the
            # root (recipegirl.com/pastitsio-greek-lasagna). Keep whatever the
            # curator had rather than overwrite it with a guess from a failed run.
            _learned_path = res.get("recipe_path") or ""
            if res["recipe_pass"]:
                conn.execute(
                    "UPDATE domains SET recipe_path = ?, keep_top_n = ?, serp_query = ?, "
                    "search_pages = ?, harvest_source = ? WHERE domain = ?",
                    (_learned_path, keep, query or "", pages, source, host))
            else:
                if _learned_path:
                    print(f"[PUBLISHER-REFRESH] NOT learning recipe_path={_learned_path!r} — "
                          f"0 of {res['discovered']} discovered URLs were recipes")
                conn.execute(
                    "UPDATE domains SET keep_top_n = ?, serp_query = ?, "
                    "search_pages = ?, harvest_source = ? WHERE domain = ?",
                    (keep, query or "", pages, source, host))
            conn.commit()
            # SEMrush human-workflow loop: a successful backlinks_file ingest is a
            # completed harvest → stamp it so the derived next_harvest_at rolls
            # forward and the domain drops off the "Due today" worklist. Only the
            # file source counts as a scheduled harvest (the SERP refresh is a
            # different, ad-hoc mechanism). See docs/semrush-harvest-scheduling.md.
            if source == "backlinks_file":
                domains_lib.mark_harvested(conn, host)
            # Roll the LLM cascade's fresh poor_quality verdicts up per domain and
            # (re)flag poor publishers, so future harvests stop paying the per-page LLM
            # cascade for a known messy source. Best-effort; scans training.db.
            try:
                pp = domains_lib.refresh_poor_publisher_flags(conn)
                if pp.get("flagged"):
                    print(f"[PUBLISHER-REFRESH] poor-publisher flags: {pp['flagged']}")
            except Exception as _ex:
                print(f"[PUBLISHER-REFRESH] poor-publisher refresh skipped: "
                      f"{type(_ex).__name__}: {_ex}")
        return res

    res = await asyncio.to_thread(_work)
    print(f"[PUBLISHER-REFRESH] done — discovered={res['discovered']} "
          f"recipe_pass={res['recipe_pass']} scored={res['scored']} stored={len(res['members'])}")

    # SCORE-ONLY: stop here — no fetch-verify happened and we deliberately ingest NOTHING.
    # The scored candidates are now in the ledger (selected=0); the curator picks winners
    # in the cohort view and ingests just those via POST /domains/{host}/process-selected.
    if score_only:
        print(f"[PUBLISHER-REFRESH] score-only — {len(res['members'])} candidates scored & "
              f"stored, 0 fetched/ingested. Select winners → Process selected.")
        return {"discovered": res["discovered"], "recipe_pass": res["recipe_pass"],
                "scored": res["scored"], "stored": len(res["members"]),
                "extracted": 0, "score_only": True, "recipe_path": res.get("recipe_path")}

    # ---- ledger -> master: AUTO-EXTRACT the selected winners (mirrors dish refresh) ----
    # The harvest above only built the ranked LEDGER (collection_members). This is the
    # step the dish batch has but the publisher harvest lacked: extract the top-N winners
    # into master_recipes (+ the extract cache, as a byproduct), backfilling from the
    # next-ranked also-rans when a winner fails extract/save-gate ("ensure keep if
    # available"). The 73 also-rans stay index-only in the ledger. The extract fetch is
    # now domain-fetch-policy-aware, so JS-rendered/anti-bot winners render correctly.
    members = res.get("members") or []
    winners = sorted([m for m in members if m.get("selected")], key=lambda m: m.get("rank") or 9999)
    reserve = sorted([m for m in members if not m.get("selected")], key=lambda m: m.get("rank") or 9999)
    pool = winners + reserve
    now_iso = datetime.now(timezone.utc).isoformat()
    # Typed-block delete-and-replace: clear THIS publisher's domain block up front
    # (drop the row only if it has no dish block — the inline refcount). The extract
    # loop below re-adds the block for the current winners; a dropped-out winner that
    # is ALSO a dish winner is kept (dish-only). No orphans, no GC.
    try:
        with _db() as _pc:
            try:
                from input.pipeline import vector_store as _vs
                _vs.enable_vec(_pc)   # so the AFTER DELETE trigger can clean vectors
            except Exception:
                pass
            from input.pipeline import dishes as _dishes_lib
            cl, dl = _dishes_lib.retire_master_membership(
                _pc, marker="publisher", value=host, other_marker="dish",
                remove_fields=["publisher", "refreshed_at"])
        if cl or dl:
            print(f"[PUBLISHER-REFRESH] retired prior domain block: cleared {cl} (kept as dish), deleted {dl}")
    except Exception as e:
        print(f"[PUBLISHER-REFRESH] domain-block retire failed: {type(e).__name__}: {e}")
    extracted = 0
    attempted = 0        # R3: extractions TRIED — the denominator obtainability is judged on
    saved_urls: list[str] = []
    for m in pool:
        if extracted >= keep:
            break
        if _should_cancel():
            print("[PUBLISHER-REFRESH] cancel requested — stopping winner extraction")
            break
        url = m.get("url")
        if not url:
            continue
        # Seq tag on the winner-extract log lines — [winner-slot / top-N kept], mirroring
        # the candidate loop's [N/120] format so the log shows which selected winner is
        # being processed and how many were selected.
        seq_prefix = f"[PUBLISHER-REFRESH] [{extracted + 1}/{keep}]"
        attempted += 1
        if await _extract_publisher_url_to_master(
                url, host, extracted + 1, "/domains/refresh-top", seq_prefix,
                traffic=m.get("traffic"), traffic_pct=m.get("traffic_pct")):
            extracted += 1
            saved_urls.append(url)
    print(f"[PUBLISHER-REFRESH] extracted {extracted} winner(s) into master (+cache)")

    # Re-flag the ledger so selected=1 matches the ACTUALLY-saved winners: backfill
    # may have swapped a failed top-N winner (roundup / thin / paywalled) for a
    # lower-ranked reserve, so the pre-extract selection can be stale. Mirrors the
    # dish refresh re-flagging dish_run_data_points after backfill — keeps the form's
    # ★ winners ⟺ the recipes actually in master.
    if saved_urls:
        try:
            from input.pipeline.url_utils import normalize_url as _norm
            keys = {(_norm(u) or u) for u in saved_urls}
            with _db() as _rc:
                _rc.execute("UPDATE collection_members SET selected = 0 "
                            "WHERE collection_type='publisher' AND collection_key = ?", (host,))
                for k in keys:
                    _rc.execute("UPDATE collection_members SET selected = 1 "
                                "WHERE collection_type='publisher' AND collection_key = ? "
                                "AND url_normalized = ?", (host, k))
                _rc.commit()
            print(f"[PUBLISHER-REFRESH] re-flagged {len(keys)} ledger winner(s) to match master")
        except Exception as e:
            print(f"[PUBLISHER-REFRESH] re-flag selected failed: {type(e).__name__}: {e}")

    # R3: learn whether this publisher's recipes can actually be OBTAINED, from
    # what this run just did. `paywall` says whether it is gated (a business
    # fact); this says whether we can get the content (a technical one). They are
    # orthogonal — cooking.nytimes.com and 177milkstreet.com are both gated and
    # cost 1.1 vs 54 unblocker calls per save — and only the second should drive
    # spending. Measured, so ATK and Milk Street differ by evidence rather than by
    # a hand-written exception.
    try:
        with _db() as _oc:
            _rr = bool((domains_lib.get_domain(_oc, host) or {}).get("render_required"))
            # THE TRANSPORT ACTUALLY USED, not the one we configured. This was
            # derived from the `unblocker` flag alone, so a run that failed every
            # live fetch and survived entirely on archive.org still recorded
            # `direct` — memoriediangelina.com was stamped "direct, 30 of 30,
            # 100% yield" while zero direct fetches had succeeded, which reads as
            # "this publisher is easy" when it is the opposite.
            #
            # `_source.archiveUrl` is set at save time exactly when the page came
            # from Wayback, so the saved rows already carry the truth; no new
            # plumbing needed. Majority rules — a run mostly rescued by the
            # archive IS a wayback run, whatever we asked for.
            _wb = 0
            if saved_urls:
                # Match on url_normalized, NOT on originalUrl: the saved URL has
                # been through Wayback unwrapping and trailing-slash handling by
                # this point, so the two strings legitimately differ. The
                # generated column is the canonical key and is what every other
                # join in the pipeline uses.
                from input.pipeline.url_utils import normalize_url as _nu
                _keys = [(_nu(u) or u) for u in saved_urls]
                _marks = ",".join("?" * len(_keys))
                _wb = _oc.execute(db_lib.sql(
                    f"SELECT COUNT(*) FROM master_recipes "
                    f"WHERE url_normalized IN ({_marks}) "
                    f"  AND json_extract(data, '$._source.archiveUrl') IS NOT NULL",
                    # one array parameter, however many URLs
                    "SELECT COUNT(*) FROM master_recipes "
                    "WHERE url_normalized = ANY(%s) "
                    "  AND data #>> '{_source,archiveUrl}' IS NOT NULL"),
                    [_keys] if db_lib.is_pg() else _keys,
                ).fetchone()[0]
            # The paid fetch counts the same way: by what DELIVERED the saved
            # pages, not by the run's `unblocker` checkbox (maggicooking.gr,
            # 2026-12-07: "unblocker, 10 of 10" with zero paid fetches).
            from to_markdown.fetch import was_paid_fetch as _wpf
            _paid = sum(1 for u in saved_urls if _wpf(u))
            if extracted and _wb * 2 > extracted:
                _method = "wayback"
            elif unblocker and extracted and _paid * 2 > extracted:
                _method = "unblocker_render" if _rr else "unblocker"
            else:
                _method = "direct"
            _obt = domains_lib.record_acquisition_outcome(
                _oc, host, attempted=attempted, saved=extracted, method=_method)
        print(f"[PUBLISHER-REFRESH] obtainability: {host} -> "
              f"{_obt['content_obtainable']} ({_obt['note']})")
        if _obt.get("changed") and _obt["content_obtainable"] == "never":
            print(f"[PUBLISHER-REFRESH] {host} marked NEVER — future runs will score "
                  f"without fetching. Capture its recipes with the bookmarklet.")
    except Exception as e:
        print(f"[PUBLISHER-REFRESH] obtainability record skipped: {type(e).__name__}: {e}")

    # Recalibrate the paywall DA-adjustment when a GATED publisher just gained
    # rows. The refresh is the event that changes the evidence — a monthly timer
    # is the wrong trigger, because a publisher can sit at `no_rows` or
    # `low_confidence` for weeks after the harvest that would have settled it.
    # Cheap enough to run inline: the corpus is the sample, so there is no Moz
    # or SERP spend, and restamp only rewrites rows whose value actually moved.
    _recal = None
    try:
        with _db() as _pc:
            if (_pc.execute("SELECT paywall FROM domains WHERE domain = ?",
                            (host,)).fetchone() or [0])[0]:
                from input.pipeline import paywall_calibration
                _out = paywall_calibration.calibrate(_pc, persist=True)
                _mine = next((r for r in _out["results"] if r.get("domain") == host), {})
                _recal = {"status": _mine.get("status"),
                          "discount_pct": _mine.get("discount_pct"),
                          "restamped": _out.get("restamped")}
                print(f"[PUBLISHER-REFRESH] paywall recalibrated: {host} -> "
                      f"{_mine.get('status')}"
                      + (f" ({_mine['discount_pct']}%)" if _mine.get("discount_pct") else "")
                      + f" | {_mine.get('note', '')}")
    except Exception as e:
        # Never fail a completed harvest over the calibration step.
        print(f"[PUBLISHER-REFRESH] paywall recalibration skipped: {type(e).__name__}: {e}")

    return {"discovered": res["discovered"], "recipe_pass": res["recipe_pass"],
            "scored": res["scored"], "stored": len(res["members"]),
            "extracted": extracted, "recipe_path": res.get("recipe_path"),
            "paywall_recalibration": _recal}


jobs_lib.register_handler("publisher_refresh", _handle_publisher_refresh_job)


async def _handle_process_selected_job(job: dict) -> dict:
    """Score-only path #1: ingest a curator-SELECTED set of this publisher's URLs into
    master (via the unblocker, per the domain's fetch policy), OUT-OF-PROCESS. Uses the
    SHARED per-URL extract→master helper (same as the harvest winner-extract), APPENDS
    (does NOT retire the publisher's existing block — this is incremental curation), and
    marks each saved URL selected=1 in the ledger so the worklist reflects it. The cheap
    half (Moz ranking) already ran in the score-only harvest; this pays a render only for
    the URLs the human chose. See docs/score-only-curation.md."""
    p = job.get("params") or {}
    host = (p.get("host") or "").strip()
    urls = [u for u in (p.get("urls") or []) if u]
    job_id = job.get("id")
    if not host or not urls:
        raise ValueError("process_selected requires params.host + non-empty params.urls")
    print(f"[PROCESS-SELECTED] {host} | {len(urls)} selected URL(s)")

    def _should_cancel():
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    from input.pipeline.url_utils import normalize_url as _norm
    saved_urls: list[str] = []
    for i, url in enumerate(urls, 1):
        if _should_cancel():
            print("[PROCESS-SELECTED] cancel requested — stopping")
            break
        print(f"[PROCESS-SELECTED] [{i}/{len(urls)}] {url}")
        if await _extract_publisher_url_to_master(
                url, host, i, "/domains/process-selected", "[PROCESS-SELECTED]"):
            saved_urls.append(url)
    # Mark the ACTUALLY-saved URLs selected=1 (append; leave the rest of the ledger as-is).
    if saved_urls:
        try:
            with _db() as conn:
                for u in saved_urls:
                    conn.execute(
                        "UPDATE collection_members SET selected = 1 WHERE "
                        "collection_type='publisher' AND collection_key=? AND url_normalized=?",
                        (host, _norm(u) or u))
                conn.commit()
        except Exception as e:
            print(f"[PROCESS-SELECTED] ledger re-flag failed: {type(e).__name__}: {e}")
    print(f"[PROCESS-SELECTED] done — ingested {len(saved_urls)}/{len(urls)} into master")
    return {"host": host, "requested": len(urls), "ingested": len(saved_urls)}


jobs_lib.register_handler("process_selected", _handle_process_selected_job)


@app.post("/domains/{domain}/process-selected")
def process_selected_endpoint(domain: str, payload: dict = Body(...)):
    """Score-only path #1 — ingest a curator-selected set of this publisher's URLs into
    master (via the unblocker), OUT-OF-PROCESS (renders are slow). payload {urls:[...]}.
    Returns job id + stream url; in-flight-deduped. See docs/score-only-curation.md."""
    from input.pipeline import domains_lib
    host = domains_lib._canon_host(domain)
    raw = payload.get("urls") or []
    urls = [u for u in (raw if isinstance(raw, list) else [raw]) if u]
    if not urls:
        raise HTTPException(status_code=400, detail="No URLs selected to process.")
    # R4 — refuse at the point money is spent. This endpoint drives ONE paid render
    # per URL; on a human-capture-only publisher every one of them buys a paywall
    # notice. The UI already steers away from the button, but a guard that lives
    # only in the UI is not a guard — it is a suggestion that a stale page, a
    # second tab or a direct POST walks straight past.
    with _db() as conn:
        if domains_lib.human_capture_only(conn, host):
            raise HTTPException(status_code=409, detail=(
                f"{host} is marked HUMAN CAPTURE ONLY: the server cannot obtain its "
                f"recipe bodies at any price, so this would spend {len(urls)} render(s) "
                f"to reach a paywall notice. Use 📋 Queue (manual) instead — open the "
                f"pages and click your bookmarklet; your browser is signed in and ours "
                f"is not. To override, "
                f"clear 'Human capture only' on the domain record."))
    with _db() as conn:
        entity_ref = f"process-selected:{host}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return JSONResponse(status_code=409, content={
                "error": "already in flight", "job_id": existing["id"],
                "status": existing["status"], "stream_url": f"/jobs/{existing['id']}/stream"})
        job_id = jobs_lib.enqueue_job(
            conn, type="process_selected",
            params={"host": host, "urls": urls, "log_label": f"{host} (selected ×{len(urls)})"},
            entity_ref=entity_ref)
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn process-selected job: {e}") from e
    return JSONResponse(status_code=202, content={
        "job_id": job_id, "status": "queued", "domain": host, "count": len(urls),
        "stream_url": f"/jobs/{job_id}/stream", "status_url": f"/jobs/{job_id}"})


# --------------------------------------------------------------------------- #
# REMOVED 2026-08-13 — the Tampermonkey "userscript capture queue" (score-only
# path #2): endpoints, job type, log helper and the browser-capture save path.
# Three runs over seven weeks (jobs 358, 825, 826) captured ZERO recipes; it
# never worked once. Worse than inert: it reported "Userscript launched" when
# the pop-up had been blocked, and left a 'running' job no process could cancel,
# holding the publisher's entity lock.
#
# The job is done by the MANUAL queue on the domains page (open the pages, click
# the bookmarklet), which works and now targets master explicitly via the
# `_bcc_master` hint. Gated publishers are a human workflow by design — R4 /
# domains.human_capture_only.
#
# Kept, because they earned their place elsewhere:
#   to_markdown.markdown_from_html    — HTML we already hold -> canonical markdown
#   to_markdown.jsonld_declares_gated + meta-tag JSON-LD reading (R8, in the harvest)
# --------------------------------------------------------------------------- #
_LOGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


@app.post("/domains/{domain}/refresh-top")
def refresh_domain_top_endpoint(domain: str, payload: dict = Body(default={})):
    """Publisher refresh — the domains-page analog of a dish refresh. Validates +
    enqueues a `publisher_refresh` job and spawns it OUT-OF-PROCESS (the recipe
    check fetches each candidate → 1-2 min, too slow inline + survives a restart),
    returning the job id + SSE stream url. The form tails the log and re-loads the
    stored top list (GET /domains/{domain}/top) on completion."""
    from input.pipeline import domains_lib, collections_lib
    host = domains_lib._canon_host(domain)
    with _db() as conn:
        row = domains_lib.get_domain(conn, host) or {}
        # Discovery source: 'serp' (Google) or 'backlinks_file' (a local SEMrush Top-Pages
        # export — name kept for back-compat; the reader auto-detects backlinks-pages too).
        # The file IS the mechanism, so it bypasses the harvestable/query gates; everything
        # downstream (incl. the recipe filter) is identical to the SERP path.
        # Default to the domain's STORED harvest_source (a bare API refresh shouldn't
        # silently run Google when the domain is configured for the file); the UI always
        # sends `source` explicitly. Final fallback is the SEMrush file (curator call
        # 2026-08-22): it's the configured default everywhere else, and a missing file
        # fails loudly below rather than silently spending SERP credits.
        source = (payload.get("source") or row.get("harvest_source")
                  or "backlinks_file").strip() or "backlinks_file"
        records = int(payload.get("records") or 0) or None
        # VERBATIM Google query (payload or stored serp_query) runs as-is, overrides path.
        query = (payload.get("query") or row.get("serp_query") or "").strip() or None
        backlinks_dir = (payload.get("backlinks_dir") or row.get("backlinks_dir") or "").strip() or None
        exclude_words = payload.get("exclude_words")
        if exclude_words is None:
            exclude_words = row.get("exclude_words") or ""
        if source == "backlinks_file":
            if not collections_lib.backlinks_file_path(host, extra_dir=backlinks_dir):
                searched = collections_lib.backlinks_search_dirs(backlinks_dir)
                raise HTTPException(
                    status_code=400,
                    detail=collections_lib.export_not_found_message(host, searched, override=backlinks_dir))
        else:
            harvestable = payload.get("harvestable")
            harvestable = int(row.get("harvestable", 1)) if harvestable is None else (1 if harvestable else 0)
            if not harvestable:
                raise HTTPException(status_code=400,
                                    detail="Publisher marked unharvestable (no mechanical recipe access). "
                                           "Uncheck 'skip' to refresh.")
        keep = int(payload.get("keep") or row.get("keep_top_n") or 10)
        recipe_path = (payload.get("recipe_path") or row.get("recipe_path") or "").strip() or None
        # Trusted publishers: a paywall=1 (gated premium) publisher's recipe pages
        # fetch as stubs with no recipe body / JSON-LD, so the fetch-VERIFY wrongly
        # rejects them. Treat them as TRUSTED — keep by URL/path, skip the verify.
        # The title-based archive + collection/listicle filters still run in the
        # harvest pre-filter, and og:image still captures from the public gate page.
        # An explicit payload check_recipe overrides (e.g. to spot-audit a paywall site).
        paywalled = bool(int(row.get("paywall", 0) or 0))
        check_recipe = bool(payload.get("check_recipe", not paywalled))
        # Score-only: Moz-rank the URLs (zero renders) and ingest NOTHING — the curator
        # selects winners from the scored list and processes just those. See
        # docs/score-only-curation.md.
        score_only = bool(payload.get("score_only"))
        # R4 again, at THIS money-spending door (mollybaz.com, 2026-09-08): a
        # human-capture-only publisher's refresh would fetch every candidate
        # through the unblocker and extract nothing. Score-only is fine (Moz
        # ranks, zero fetches); an ingesting refresh is refused here, not in
        # the harvest after the credits are gone.
        if not score_only and domains_lib.human_capture_only(conn, host):
            raise HTTPException(status_code=409, detail=(
                f"{host} is marked HUMAN CAPTURE ONLY: its recipe bodies sit behind a "
                f"login the server does not have, so a refresh would spend an unblocker "
                f"fetch per candidate to reach a membership notice. Run it score-only, "
                f"or use 📋 Queue + your bookmarklet (your browser is signed in). To "
                f"override, clear 'Human capture only' on the domain record."))
        if not score_only and domains_lib.is_aggregator(conn, host):
            raise HTTPException(status_code=409, detail=(
                f"{host} is marked AGGREGATOR: its recipe pages are thin wrappers that "
                f"point at the real publisher and never carry the directions (punchfork, "
                f"job 1911). An ingesting refresh would pay to fetch them and save "
                f"teasers under other publishers' URLs. Score-only is allowed. To "
                f"override, clear 'Aggregator' on the domain record."))
        # Depth = per-request → per-publisher (domains.search_pages) → system default
        # (system_config 'serp_default_pages', admin-editable). No hard 10 cap now
        # (Scale SERP page-loops); each page is 1 credit + (verify) 1 fetch.
        from input.pipeline import system_config as _cfg
        pages = max(1, int(payload.get("pages") or row.get("search_pages")
                           or _cfg.get_setting("serp_default_pages", 10)))
        entity_ref = f"publisher:{host}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return JSONResponse(status_code=409, content={
                "error": "already in flight", "job_id": existing["id"],
                "status": existing["status"], "stream_url": f"/jobs/{existing['id']}/stream"})
        job_id = jobs_lib.enqueue_job(
            conn, type="publisher_refresh",
            params={"host": host, "keep": keep, "pages": pages, "query": query,
                    "recipe_path": recipe_path, "check_recipe": check_recipe,
                    "source": source, "records": records, "log_label": host,
                    "backlinks_dir": backlinks_dir,
                    "exclude_words": exclude_words, "score_only": score_only,
                    # Seconds between page requests: the form's value, else the
                    # publisher's stored one (the harvest reads it when None).
                    "fetch_wait": payload.get("fetch_wait"),
                    # EXPLICIT beats implicit (curator 2026-08-26: two giallo runs
                    # launched with the flag silently False because the form's
                    # pre-run PATCH re-stamped a stale fetch_strategy). The form
                    # now sends `unblocker` from a visible checkbox; absent that,
                    # fall back: strategy opt-in, else config default-ON tier-1
                    # fallback (direct first — paid credit only on failures),
                    # except strategies that must never fetch.
                    "unblocker": _pub_unblocker(payload, row)},
            entity_ref=entity_ref)
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn refresh job: {e}") from e
    return JSONResponse(status_code=202, content={
        "job_id": job_id, "status": "queued", "domain": host,
        "stream_url": f"/jobs/{job_id}/stream", "status_url": f"/jobs/{job_id}"})


@app.delete("/domains/{domain}/top")
def clear_domain_top_endpoint(domain: str):
    """Wipe a publisher's stored top-N list (the junction members only) — for a
    botched harvest the curator wants to throw away and rebuild."""
    from input.pipeline import domains_lib, collections_lib
    try:
        host = domains_lib._canon_host(domain)
        with _db() as conn:
            n = collections_lib.clear_members(conn, "publisher", host)
        return {"domain": host, "cleared": n}
    except Exception as e:
        print(f"[ERROR] clear_domain_top({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Clear error: {e}") from e


@app.delete("/domains/{domain}/top/member")
def remove_domain_top_member_endpoint(domain: str, url: str):
    """Drop ONE row from the publisher's stored ledger (junction only; the
    recipe row, if ingested, is untouched). Spot-fix, not a ban — the next
    harvest re-ranks the pool. `url` is the member's url_normalized, passed
    as a query param (URLs don't belong in path segments)."""
    from input.pipeline import domains_lib, collections_lib
    try:
        host = domains_lib._canon_host(domain)
        with _db() as conn:
            ok = collections_lib.remove_member(conn, "publisher", host, url)
    except Exception as e:
        print(f"[ERROR] remove_domain_top_member({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Remove error: {e}") from e
    if not ok:
        raise HTTPException(status_code=404, detail="Ledger row not found.")
    return {"domain": host, "removed": url}


@app.get("/domains/{domain}/site-icon")
def domain_site_icon_endpoint(domain: str):
    """The icon the site declares for itself: free (its home page + the icon)
    unless the site refuses the direct request, then one paid home-page fetch.
    Returns it for the form to show; saves nothing - the curator saves the record."""
    from input.pipeline import domains_lib, site_icon
    host = domains_lib._canon_host(domain)
    return {"domain": host, "icon_url": site_icon.find(host, paid=True)}


@app.get("/domains/{domain}/top")
def domain_top_endpoint(domain: str, all: int = 0):
    """Stored publisher ledger (collection_members) for the domains page. Default =
    selected winners only; `?all=1` returns the FULL scored cohort (winners + also-rans,
    each with rank/score/selected) for the cohort panel — like the dishes scored cohort."""
    from input.pipeline import domains_lib, collections_lib
    try:
        host = domains_lib._canon_host(domain)
        want_all = bool(int(all or 0))
        with _db() as conn:
            top = collections_lib.get_collection_top(
                conn, "publisher", host,
                limit=400 if want_all else 100, selected_only=not want_all)
        return {"domain": host, "count": len(top),
                "selected_count": sum(1 for r in top if r.get("selected")), "top": top}
    except Exception as e:
        print(f"[ERROR] domain_top({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/dishes/{name}/signals")
def dish_signals_endpoint(name: str):
    """The dish's stamped cohort_signals JSON (dish_signals job), or {} when
    never measured. Served separately from /dishes — 25 terms x example lines
    per dish would bloat the list response for a panel most visits never open."""
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT cohort_signals FROM dishes WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Dish not found")
        return json.loads(row[0]) if row[0] else {}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/dishes/{name}/signals/run")
def dish_signals_run_endpoint(request: Request, name: str):
    """(Re-)measure this dish's cohort signals — out-of-process, entity-locked.
    No LLM, nothing billable: one corpus scan (seconds). The dish-editor analog
    of the corpus-wide dish_signals sweep."""
    _require_perm(request, "edit_master")
    with _db() as conn:
        if dishes_lib.get_dish(conn, name) is None:
            raise HTTPException(status_code=404, detail="Dish not found")
        entity_ref = f"dish-signals:{name}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "status": existing["status"],
                    "already_running": True}
        job_id = jobs_lib.enqueue_job(conn, type="dish_signals",
                                      params={"dish_name": name}, entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued"}


@app.get("/dishes/{name}/class-proposals")
def dish_class_proposals_endpoint(name: str):
    """The dish's product-class junction rows (proposed/approved/rejected),
    evidence decoded — the approve-chips surface reads this."""
    from intake.products import dish_class_proposals as dcp
    try:
        with _db() as conn:
            if dishes_lib.get_dish(conn, name) is None:
                raise HTTPException(status_code=404, detail="Dish not found")
            return {"dish": name, "rows": dcp.list_for_dish(conn, name)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/dishes/{name}/class-proposals/update")
def dish_class_proposal_update_endpoint(request: Request, name: str, payload: dict = Body(...)):
    """Curator action on ONE junction row: status (approve/reject/restore)
    and/or tier. The gate on the money join — approval is what lets a class
    ever render beside this dish's recipes."""
    _require_perm(request, "edit_master")
    from intake.products import dish_class_proposals as dcp
    cls = (payload.get("class_name") or "").strip()
    if not cls:
        raise HTTPException(status_code=400, detail="class_name is required")
    try:
        with _db() as conn:
            ok = True
            if payload.get("status"):
                who = getattr(request.state, "username", "") or "staff"
                ok = dcp.set_status(conn, name, cls, payload["status"], who=who)
            if ok and payload.get("tier"):
                ok = dcp.set_tier(conn, name, cls, int(payload["tier"]))
        if not ok:
            raise HTTPException(status_code=404, detail="Junction row not found")
        return {"dish": name, "class_name": cls, "status": payload.get("status"),
                "tier": payload.get("tier")}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/dishes/{name}/story-draft")
def dish_story_draft_endpoint(request: Request, name: str):
    """✨ Draft the dish's story + ethnicity/region + cook's notes (tips /
    techniques / landmines) — one Sonnet call GROUNDED in the dish's own cohort
    (signals + winner method text), returned as DRAFTS for the form. Saves
    NOTHING — the curator reviews and Saves (LLM fills the form, never the row).
    The same call fills BLANK fields on its own after a refresh / on save /
    in the dish_story_fill sweep — see input/pipeline/dish_story.py."""
    _require_perm(request, "manage_dishes")
    from input.pipeline import dish_story
    try:
        with _db() as conn:
            out = dish_story.draft(conn, name)
    except LookupError:
        raise HTTPException(status_code=404, detail="Dish not found") from None
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return {"dish": name, "draft": out}


@app.delete("/dishes/{name}/class-proposals")
def dish_class_proposal_delete_endpoint(request: Request, name: str, class_name: str):
    """Forget ONE rejected proposal (hard delete; rejected rows only — the
    audit found they accumulate forever with no removal path). Deleting the
    rejection lifts its standing ban: the next ✨ Propose may re-seat the
    class as a fresh proposal. `class_name` rides as a query param."""
    _require_perm(request, "edit_master")
    from intake.products import dish_class_proposals as dcp
    cls = (class_name or "").strip()
    if not cls:
        raise HTTPException(status_code=400, detail="class_name is required")
    with _db() as conn:
        ok = dcp.delete_rejected(conn, name, cls)
    if not ok:
        raise HTTPException(status_code=404,
                            detail="No REJECTED row by that class (revoke or reject first).")
    return {"dish": name, "class_name": cls, "deleted": True}


@app.post("/dishes/{name}/class-proposals/run")
def dish_class_proposal_run_endpoint(request: Request, name: str):
    """(Re-)run the proposal job for this dish — out-of-process, entity-locked,
    tailable. One Sonnet call; approved/rejected rows survive the re-run."""
    _require_perm(request, "edit_master")
    with _db() as conn:
        if dishes_lib.get_dish(conn, name) is None:
            raise HTTPException(status_code=404, detail="Dish not found")
        entity_ref = f"dish-classes:{name}"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return {"job_id": existing["id"], "status": existing["status"],
                    "already_running": True}
        job_id = jobs_lib.enqueue_job(conn, type="dish_class_propose",
                                      params={"dish_name": name}, entity_ref=entity_ref)
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "status": "queued"}


# ---- /go/ clickstream + impressions (docs/affiliate-programs-and-clicks.md) ----

@app.get("/go/{click_id}")
def go_redirect_endpoint(click_id: str, request: Request):
    """Outbound money link: verify, classify, record, mint, 302.
    NEVER auth-gated, NEVER bot-challenged (design §5.1) — this sits between
    a reader deciding to buy and the merchant. A forged/unsigned link 404s
    (the HMAC check), which is what keeps an open /go/ from being an open
    redirector."""
    from intake.products import clickstream
    sid = request.cookies.get("bcc_sid") or ""
    with _db() as conn:
        final = clickstream.record_click(
            conn, click_id, dict(request.query_params),
            method=request.method, headers=dict(request.headers),
            client_ip=(request.client.host if request.client else ""),
            session_id=sid)
    if not final:
        raise HTTPException(status_code=404, detail="unknown link")
    return RedirectResponse(final, status_code=302)


@app.post("/commerce/impressions")
async def commerce_impressions_endpoint(request: Request):
    """The EV denominator: what a product block actually showed, per item +
    position. Open (public pages post here); size-capped in the module."""
    from intake.products import clickstream
    body = await request.json()
    sid = request.cookies.get("bcc_sid") or (body.get("session_id") or "")
    with _db() as conn:
        n = clickstream.log_impressions(
            conn, surface=(body.get("surface") or "")[:32],
            page_url=(body.get("page_url") or "")[:500],
            session_id=sid, items=body.get("items") or [])
    return {"logged": n}


# ---- Affiliate programs ACDV (forms/affiliates.html) ----

@app.get("/affiliate-programs")
def affiliate_programs_list_endpoint():
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        return {"programs": ap.list_programs(conn)}


@app.get("/affiliate-programs/{name}")
def affiliate_program_get_endpoint(name: str):
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        p = ap.get_program(conn, name)
    if p is None:
        raise HTTPException(status_code=404, detail="Program not found")
    return p


@app.post("/affiliate-programs")
def affiliate_program_create_endpoint(request: Request, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    try:
        with _db() as conn:
            return ap.create_program(conn, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/affiliate-programs/{name}")
def affiliate_program_update_endpoint(request: Request, name: str, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    try:
        with _db() as conn:
            p = ap.update_program(conn, name, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if p is None:
        raise HTTPException(status_code=404, detail="Program not found")
    return p


@app.delete("/affiliate-programs/{name}")
def affiliate_program_delete_endpoint(request: Request, name: str):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        ok = ap.delete_program(conn, name)
    if not ok:
        raise HTTPException(status_code=404, detail="Program not found")
    return {"deleted": name}


# ---- Stores / networks / connections (five-entity model, design note §9) ----

@app.get("/affiliate-stores")
def affiliate_stores_list_endpoint():
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        return {"stores": ap.list_stores(conn)}


@app.post("/affiliate-stores")
def affiliate_store_create_endpoint(request: Request, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    try:
        with _db() as conn:
            return ap.create_store(conn, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.put("/affiliate-stores/{name}")
def affiliate_store_update_endpoint(request: Request, name: str, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        s = ap.update_store(conn, name, payload)
    if s is None:
        raise HTTPException(status_code=404, detail="Store not found")
    return s


@app.delete("/affiliate-stores/{name}")
def affiliate_store_delete_endpoint(request: Request, name: str):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    try:
        with _db() as conn:
            ok = ap.delete_store(conn, name)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if not ok:
        raise HTTPException(status_code=404, detail="Store not found")
    return {"deleted": name}


@app.get("/affiliate-networks")
def affiliate_networks_list_endpoint():
    from intake.products import affiliate_programs as ap
    with _db() as conn:
        return {"networks": ap.list_networks(conn)}


@app.post("/affiliate-connections")
def affiliate_connection_upsert_endpoint(request: Request, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products import affiliate_programs as ap
    try:
        with _db() as conn:
            return ap.upsert_connection(conn, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/semrush-ranks")
def semrush_ranks_status_endpoint():
    """Per-region summary of the imported SEMrush Rank reference data (rows, file
    date, last import) — for the domains-page ranks tools."""
    from input.pipeline import semrush_ranks
    try:
        with _db() as conn:
            return {"regions": semrush_ranks.region_stats(conn)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/semrush-ranks/refresh")
def refresh_semrush_ranks_endpoint(payload: dict = Body(default={})):
    """Re-import the newest SEMrush Rank export (input/ ∪ ~/Downloads) and re-stamp
    every domain's semrush_rank — OUT-OF-PROCESS (mirrors the publisher refresh).
    The export is MANUAL (no API), so this re-imports whatever fresh file the admin
    dropped; it never downloads. Same job the monthly scheduler runs. Optional
    payload: region (override the filename-detected region)."""
    region = (payload.get("region") or "").strip() or None
    with _db() as conn:
        entity_ref = "semrush_ranks_refresh"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return JSONResponse(status_code=409, content={
                "error": "already in flight", "job_id": existing["id"],
                "status": existing["status"], "stream_url": f"/jobs/{existing['id']}/stream"})
        params = {"log_label": "semrush_ranks"}
        if region:
            params["region"] = region
        job_id = jobs_lib.enqueue_job(conn, type="semrush_ranks_refresh",
                                      params=params, entity_ref=entity_ref)
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn ranks refresh job: {e}") from e
    return JSONResponse(status_code=202, content={
        "job_id": job_id, "status": "queued",
        "stream_url": f"/jobs/{job_id}/stream", "status_url": f"/jobs/{job_id}"})


@app.post("/domains/rescore")
def rescore_domains_endpoint(payload: dict = Body(default={})):
    """Recompute the SYSTEM-WIDE domain score — OUT-OF-PROCESS (mirrors the publisher
    refresh / ranks refresh). Refits one global PA~DA quadratic over the whole corpus
    and rescores every publisher member's rank_score against it (cross-publisher-
    comparable authority, not raw PA). Same job the weekly scheduler runs. No payload
    needed."""
    with _db() as conn:
        entity_ref = "domain_scoring"
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return JSONResponse(status_code=409, content={
                "error": "already in flight", "job_id": existing["id"],
                "status": existing["status"], "stream_url": f"/jobs/{existing['id']}/stream"})
        job_id = jobs_lib.enqueue_job(conn, type="domain_scoring",
                                      params={"log_label": "domain_scoring"},
                                      entity_ref=entity_ref)
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn domain scoring job: {e}") from e
    return JSONResponse(status_code=202, content={
        "job_id": job_id, "status": "queued",
        "stream_url": f"/jobs/{job_id}/stream", "status_url": f"/jobs/{job_id}"})


@app.get("/collections/leaderboard")
def collections_leaderboard_endpoint(limit: int = 50, selected_only: bool = True):
    """The 'best recipes anywhere' payoff of system-wide scoring: publisher members
    across ALL collections, ordered by the cross-publisher-comparable rank_score.
    `selected_only` (default) restricts to each publisher's kept top-N. LEFT-JOINs
    master_recipes so an ingested recipe shows its real name/grade/thumbnail."""
    limit = max(1, min(int(limit or 50), 500))
    sel = " AND cm.selected = 1" if selected_only else ""
    with _db() as conn:
        from input.pipeline import domain_scoring
        fit = domain_scoring.get_global_fit(conn)
        rows = conn.execute(db_lib.sql(
            f"""
            SELECT cm.collection_key, cm.url_normalized, cm.title, cm.da, cm.pa,
                   cm.adjusted_pa, cm.rank_score, cm.rank, cm.selected,
                   m.recipe_id, json_extract(m.data, '$.name'),
                   json_extract(m.data, '$._master.exceptionalism.grade'),
                   COALESCE(NULLIF(json_extract(m.data, '$._source.previewImage'), ''),
                            NULLIF(json_extract(m.data, '$.image[0]'), ''),
                            NULLIF(cm.image_url, ''))
            FROM collection_members cm
            LEFT JOIN master_recipes m
              ON m.url_normalized = cm.url_normalized AND m.user_id = 0
            WHERE cm.collection_type = 'publisher' AND cm.rank_score IS NOT NULL{sel}
            ORDER BY cm.rank_score DESC
            LIMIT ?
            """,
            f"""
            SELECT cm.collection_key, cm.url_normalized, cm.title, cm.da, cm.pa,
                   cm.adjusted_pa, cm.rank_score, cm.rank, cm.selected,
                   m.recipe_id, m.data #>> '{{name}}',
                   m.data #>> '{{_master,exceptionalism,grade}}',
                   COALESCE(NULLIF(m.data #>> '{{_source,previewImage}}', ''),
                            NULLIF(m.data #>> '{{image,0}}', ''),
                            NULLIF(cm.image_url, ''))
            FROM collection_members cm
            LEFT JOIN master_recipes m
              ON m.url_normalized = cm.url_normalized AND m.user_id = 0
            WHERE cm.collection_type = 'publisher' AND cm.rank_score IS NOT NULL{sel}
            ORDER BY cm.rank_score DESC
            LIMIT %s
            """),
            (limit,),
        ).fetchall()
    cols = ["publisher", "url", "ledger_title", "da", "pa", "adjusted_pa",
            "rank_score", "rank", "selected", "recipe_id", "name", "grade", "preview_image"]
    items = []
    for r in rows:
        d = dict(zip(cols, r))
        d["ingested"] = d["recipe_id"] is not None
        d["title"] = d.get("name") or d.get("ledger_title") or d["url"]
        items.append(d)
    return {"items": items, "count": len(items),
            "fit_computed_at": (fit or {}).get("computed_at"),
            "fit_used": bool(fit and fit.get("used"))}


@app.post("/jobs/{job_id}/cancel")
def cancel_job_endpoint(job_id: int):
    """Request COOPERATIVE cancellation of a queued/running job. Jobs run out-of-
    process so we can't kill them — this sets a flag the handler polls between work
    units (e.g. the publisher harvest checks between candidates) and aborts → status
    'cancelled'. 409 if the job isn't live."""
    with _db() as conn:
        job = jobs_lib.get_job(conn, job_id)
        # A 'running' row whose executor is GONE can never see the flag — the
        # only thing that closed such rows was the reaper at server startup, so
        # the curator saw "hung" jobs that "can't cancel" (2026-09-13: #1965 and
        # #1992, both processes dead for a day). Close it here, the same way the
        # startup reaper does; this process is the SYSTEM service, so pid_alive
        # is authoritative.
        if job and job["status"] == "running" and not jobs_lib.pid_alive(job.get("pid")):
            jobs_lib.mark_finished(conn, job_id, status="error",
                                   error_detail="interrupted — owning process is gone")
            return {"job_id": job_id, "cancel_requested": False, "closed": True,
                    "detail": "executor process was already gone — job marked interrupted"}
        ok = jobs_lib.request_cancel(conn, job_id)
    if not ok:
        raise HTTPException(status_code=409, detail="Job is not queued/running — nothing to cancel.")
    return {"job_id": job_id, "cancel_requested": True}


@app.post("/domains/{domain}/deep-enrich")
def deep_enrich_domain_endpoint(request: Request, domain: str):
    """Deep domain enrich: Moz V3 FACTS (brand authority, referring domains, ranking
    keywords) + a stronger LLM RESEARCH call grounded on them → a rich multi-paragraph
    `profile`. Returns the SUGGESTED fields (does not save); the editor populates them
    so the curator can review + Save. Token-journaled. ~16 Moz rows + one Sonnet call."""
    # GATED 2026-08-21 — this was missed when its sibling /domains/{d}/enrich was
    # gated on 2026-07-29. It took no `request` at all, so there was nothing to
    # check with. It is the MORE expensive of the two (~16 Moz rows AND a Sonnet
    # call, both billed to us) and it is a curator surface, so the reasoning that
    # gated the cheap one applies with more force here.
    _require_perm(request, "edit_master")
    from input.pipeline import domains_lib
    from extract.domain_enrich import deep_enrich_domain
    try:
        with _db() as conn:
            row = domains_lib.get_domain(conn, domain)
        display_name = (row or {}).get("display_name") or ""
        rid = f"domain:{domain.strip().lower()}"
        usage_log: list = []
        import llm  # gateway: attribute migrated-module usage to this domain
        llm.enter(recipe_id=rid, user_id=0)
        result = deep_enrich_domain(domain, display_name=display_name)
        _journal_usage(usage_log, recipe_id=rid, user_id=0)
        if result is None:
            raise HTTPException(status_code=502, detail="Deep enrich failed — the model returned nothing.")
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] deep_enrich_domain({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Deep enrich error: {e}") from e


@app.patch("/domains/{domain}")
def patch_domain_endpoint(request: Request, domain: str, payload: dict = Body(...)):
    """Update editable fields on a domain row."""
    # GATED 2026-07-29 (see POST /domains).
    _require_perm(request, "edit_master")
    # Candidate-filter rule: validate + normalize before it hits the row —
    # a malformed condition must fail the SAVE, never a harvest at 2am.
    if "candidate_filter" in payload:
        from input.pipeline import candidate_filter as cfilt
        raw = payload["candidate_filter"]
        if raw in (None, "", {}, []):
            payload["candidate_filter"] = ""
        else:
            rule = cfilt.parse_rule(raw)
            if not rule:
                raise HTTPException(status_code=400,
                                    detail="candidate_filter has no valid conditions "
                                           "(check field/criterion names)")
            payload["candidate_filter"] = json.dumps(rule)
    try:
        from input.pipeline import domains_lib
        with _db() as conn:
            return domains_lib.update_domain(conn, domain, payload)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] patch_domain({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Update error: {e}") from e


@app.post("/domains/{domain}/filter-compile")
def domain_filter_compile_endpoint(request: Request, domain: str, payload: dict = Body(...)):
    """Plain English -> compiled filter conditions (ONE model call, author=llm
    on every row). Returns a DRAFT for the editor — nothing is saved here;
    the curator reviews the rows and Saves the domain."""
    _require_perm(request, "edit_master")
    from input.pipeline import candidate_filter as cfilt, domains_lib, collections_lib
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    host = domains_lib._canon_host(domain)
    samples = []
    try:
        with _db() as conn:
            samples = [r.get("url") for r in collections_lib.get_collection_top(
                conn, "publisher", host, limit=15) if r.get("url")]
    except Exception:
        pass
    try:
        rule = cfilt.compile_rule(text, host, samples)
    except ValueError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return {"domain": host, "rule": rule}


# =========================================================================
# Training-data correction UI (is-recipe classifier). Curators review the
# samples captured as a byproduct of the harvest/batch is-recipe filter and
# correct the heuristic where it's wrong (the `human_label` gold signal that
# lets a classifier BEAT the heuristic). Reads the separate, git-ignored
# training.db. See docs/corpus-ml-strategy.md + intake/training_capture.py +
# forms/training.html.
# =========================================================================
@app.get("/training/is-recipe/stats")
def training_is_recipe_stats_endpoint():
    from intake import training_capture
    return training_capture.stats()


@app.get("/training/is-recipe/samples")
def training_is_recipe_samples_endpoint(limit: int = 50, offset: int = 0,
                                        search: str = "", decision: str = "",
                                        source: str = "", label: str = "",
                                        has_content: int = 0, sort: str = "recent",
                                        shadow: str = ""):
    from intake import training_capture
    return training_capture.list_samples(
        limit=max(1, min(int(limit), 200)),
        offset=max(0, int(offset)),
        search=(search or "").strip() or None,
        decision=(decision or "").strip() or None,
        source=(source or "").strip() or None,
        label=(label or "").strip() or None,
        has_content=bool(has_content),
        sort=(sort or "recent").strip() or "recent",
        shadow=(shadow or "").strip() or None,
    )


@app.post("/training/is-recipe/samples/{sample_id}/label")
def training_is_recipe_label_endpoint(sample_id: int, payload: dict = Body(...)):
    from intake import training_capture
    res = training_capture.set_human_label(
        sample_id, payload.get("label"), (payload.get("note") or None))
    if isinstance(res, dict) and res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.delete("/domains/{domain}")
def delete_domain_endpoint(domain: str, request: Request, cascade: int = 0):
    """Delete a domain's master record.

    DEFAULT (cascade=0): removes ONLY the `domains` row — its ingested recipes
    and cohort ledger are left intact (the historical, safe behavior; nothing
    can be mass-deleted by accident).

    cascade=1: ALSO removes the publisher's ingested master recipes and clears
    its `collection_members` cohort. Recipe removal goes through the typed-
    membership retire (`retire_master_membership`), so a row ALSO claimed by a
    dish is KEPT (only its publisher block is cleared) and sqlite-vec is loaded
    so the AFTER DELETE trigger cleans `recipes_master_vec`. SCOPED to this one
    publisher_key — it cannot touch another domain's rows. Gated on
    `delete_master` so only a curator can destroy corpus rows."""
    _require_perm(request, "delete_master")
    try:
        from input.pipeline import domains_lib
        host = domains_lib._canon_host(domain)
        result = {"deleted": host, "cascade": bool(cascade)}
        with _db() as conn:
            if cascade:
                from input.pipeline import dishes as _dishes_lib, collections_lib
                try:
                    from input.pipeline import vector_store as _vs
                    _vs.enable_vec(conn)   # so the AFTER DELETE vec trigger can fire
                except Exception:
                    pass
                # (1) Typed-block retire: drop rows whose _master.publisher == host,
                # KEEPING any also claimed by a dish (clears just the publisher block).
                kept_as_dish, by_publisher = _dishes_lib.retire_master_membership(
                    conn, marker="publisher", value=host, other_marker="dish",
                    remove_fields=["publisher", "refreshed_at"])
                # (2) Host sweep: legacy rows ingested BEFORE publisher attribution
                # carry NO _master.publisher, so (1) can't see them. Catch them by
                # URL host so "delete this publisher" is complete — still SPARING any
                # row with a dish block, and SCOPED to this exact host (canonical
                # compare, never a substring match). Vec trigger cleans each delete.
                from urllib.parse import urlparse as _urlparse
                by_host = 0
                for _rid, _data, _un in conn.execute(
                        "SELECT id, data, url_normalized FROM master_recipes").fetchall():
                    try:
                        _hn = _urlparse(_un or "").hostname or ""
                    except Exception:
                        continue
                    if not _hn or domains_lib._canon_host(_hn) != host:
                        continue
                    try:
                        _d = json.loads(_data)
                    except Exception:
                        continue
                    if (_d.get("_master") or {}).get("dish"):
                        continue   # dish-anchored → keep
                    conn.execute("DELETE FROM master_recipes WHERE id = ?", (_rid,))
                    by_host += 1
                conn.commit()
                cohort_cleared = collections_lib.clear_members(conn, "publisher", host)
                result.update({"master_deleted": by_publisher + by_host,
                               "master_by_publisher": by_publisher,
                               "master_by_host_orphan": by_host,
                               "master_kept_as_dish": kept_as_dish,
                               "cohort_cleared": cohort_cleared})
                print(f"[DOMAIN-DELETE] CASCADE {host}: master_deleted="
                      f"{by_publisher + by_host} (publisher={by_publisher}, "
                      f"host-orphan={by_host}), kept_as_dish={kept_as_dish}, "
                      f"cohort_cleared={cohort_cleared}")
            ok = domains_lib.delete_domain(conn, host)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Unknown domain: {domain}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] delete_domain({domain!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Delete error: {e}") from e


# =========================================================================
# Generic admin scaffold — list + Add/Change/Delete for any model registered
# in admin_models.ADMIN_MODELS, driven entirely by the model descriptor.
# View: forms/admin.html?model=<name>. Adding an admin-managed table is one
# edit (append an AdminModel) — no new endpoint, no new page. Writes are
# restricted to each model's whitelisted editable fields, so the generic SQL
# can't reach an arbitrary column/table. Unauthenticated like the rest of the
# app today — gate before exposing publicly.
# =========================================================================
import admin_models as _admin


def _admin_model_or_404(model: str):
    m = _admin.get_model(model)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Unknown admin model: {model}")
    return m


# The generic admin CRUD surface is gated on the `admin_ui` permission so
# only the master/curator identity (user 0 → owner) — or any future staff
# role granted admin_ui — can read or mutate the registered admin models
# (system config, message categories, …). Per-feature endpoints (dishes,
# master recipes) already gate on their own perms; this closes the generic
# registry hole. _require_perm raises 403 for anyone without it.
@app.get("/admin/models")
def admin_list_models(request: Request):
    """The registered models, for the view's model switcher."""
    _require_perm(request, "admin_ui")
    return [{"name": m.name, "label": m.label} for m in _admin.ADMIN_MODELS.values()]


@app.get("/admin/{model}/schema")
def admin_model_schema(model: str, request: Request):
    """Field descriptors so the generic view can render list + form."""
    _require_perm(request, "admin_ui")
    return _admin_model_or_404(model).schema_json()


@app.get("/admin/{model}")
def admin_list_rows(model: str, request: Request):
    _require_perm(request, "admin_ui")
    m = _admin_model_or_404(model)
    cols = [f.name for f in m.fields]
    try:
        with _db() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM {m.table} ORDER BY {m.order_by}"
            ).fetchall()
        return {"model": m.schema_json(),
                "rows": [dict(zip(cols, r)) for r in rows]}
    except Exception as e:
        print(f"[ERROR] admin_list({model!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.post("/admin/{model}")
def admin_create_row(request: Request, model: str, payload: dict = Body(...)):
    _require_perm(request, "admin_ui")
    m = _admin_model_or_404(model)
    try:
        for f in m.fields:  # required check first, clearest error
            if f.required and f.editable and (
                f.name not in payload or payload[f.name] in (None, "")
            ):
                raise HTTPException(status_code=400, detail=f"{f.label} is required")
        cols, vals = [], []
        for name in m.editable_names():
            if name in payload:
                cols.append(name)
                vals.append(m.coerce(name, payload[name]))
        if not cols:
            raise HTTPException(status_code=400, detail="no fields supplied")
        ts = datetime.now(timezone.utc).isoformat()
        if m.has_col("created_at"):
            cols.append("created_at"); vals.append(ts)
        if m.has_col("updated_at"):
            cols.append("updated_at"); vals.append(ts)
        ph = ", ".join("?" for _ in cols)
        with _db() as conn:
            cur = conn.execute(
                f"INSERT INTO {m.table} ({', '.join(cols)}) VALUES ({ph})", vals
            )
            new_id = cur.lastrowid
        return {"ok": True, "id": new_id}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] admin_create({model!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.patch("/admin/{model}/{row_id}")
def admin_update_row(request: Request, model: str, row_id: int, payload: dict = Body(...)):
    _require_perm(request, "admin_ui")
    m = _admin_model_or_404(model)
    try:
        sets, vals = [], []
        for name in m.editable_names():
            if name in payload:
                sets.append(f"{name} = ?")
                vals.append(m.coerce(name, payload[name]))
        if not sets:
            raise HTTPException(status_code=400, detail="no editable fields supplied")
        if m.has_col("updated_at"):
            sets.append("updated_at = ?")
            vals.append(datetime.now(timezone.utc).isoformat())
        vals.append(row_id)
        with _db() as conn:
            cur = conn.execute(
                f"UPDATE {m.table} SET {', '.join(sets)} WHERE {m.pk} = ?", vals
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="row not found")
        return {"ok": True}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] admin_update({model!r}, {row_id}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.delete("/admin/{model}/{row_id}")
def admin_delete_row(request: Request, model: str, row_id: int):
    _require_perm(request, "admin_ui")
    m = _admin_model_or_404(model)
    try:
        with _db() as conn:
            _enable_vec_for_delete(conn)  # vec-cleanup triggers need the module
            cur = conn.execute(
                f"DELETE FROM {m.table} WHERE {m.pk} = ?", (row_id,)
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="row not found")
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] admin_delete({model!r}, {row_id}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/status-messages/active")
def status_messages_active():
    """All categories, each PRESORTED per its order_mode — the recipe form fetches this
    once and rotates. Lean payload: ready strings per category (the new message_categories
    model: one record/category, order mode + a CRLF textarea)."""
    try:
        from admin_models import get_messages, STATUS_MESSAGE_CATEGORIES
        out: dict[str, list] = {}
        with _db() as conn:
            for cat in STATUS_MESSAGE_CATEGORIES:
                msgs = get_messages(conn, cat, fallback=None)
                if msgs:
                    out[cat] = msgs
        return out
    except Exception as e:
        print(f"[ERROR] status_messages_active failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


@app.get("/messages")
def messages_endpoint(category: str, order: str = "", count: int = 0, fallback: str = "general"):
    """The 'messages' subroutine as an endpoint: a READY, presorted message list for ONE
    category. `order` overrides the stored order_mode (top|alpha|random); `count` caps the
    list. Falls back to the 'general' bucket when the category is empty/disabled — pass
    `fallback=none` (or empty) to DISABLE that (e.g. the cook opener, which must never
    borrow the extraction-wait lines)."""
    try:
        from admin_models import get_messages
        fb = None if fallback.strip().lower() in ("", "none", "0", "false") else fallback
        with _db() as conn:
            msgs = get_messages(conn, category, order=(order or None), count=(count or None), fallback=fb)
        return {"category": category, "order": order or None, "messages": msgs}
    except Exception as e:
        print(f"[ERROR] messages({category!r}) failed: {e}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# =========================================================================
# Dish refresh — now a job handler, not a long-blocking endpoint.
# POST /dishes/<name>/refresh enqueues a `dish_refresh` job and returns 202.
# The runner picks it up, opens a per-job log file, calls
# _handle_dish_refresh_job below. The dishes form connects to the SSE
# stream at /jobs/<id>/stream to watch progress in real time.
# =========================================================================


def _video_caution_message(capture: dict, recipe_dict: dict) -> str:
    """The polite, specific warning for a hand save of a video recipe, or '' when
    there is nothing to warn about. `capture` is the recipe's _source.capture.

    spoken only (rung transcript)   always warned: nothing was written at all.
    ingredients written, method spoken (rung description+transcript)
                                    the method check runs once (its verdict is
                                    kept on the capture); warned when it fails
                                    or cannot be run, with what it found.
    Mutates `capture` to keep the verdict."""
    rung = capture.get("rung")
    if rung == "transcript":
        return ("This recipe was taken only from what is said in the video. Nothing is written under the "
                "video, so the ingredients, quantities and steps are our reading of the captions and may "
                "have gaps or misheard words. You are welcome to save it and fill in the blanks in the editor.")
    if rung != "description+transcript":
        return ""
    verdict = capture.get("method_check") if isinstance(capture.get("method_check"), dict) else None
    if verdict is None:
        try:
            from intake import youtube_source as _cys
            from input.pipeline import video_method_check as _cvmc
            from video_lookup import youtube_id as _cyid
            _url = ((recipe_dict.get("_source") or {}).get("originalUrl") or "")
            _vid = _cyid(_url) or ""
            _q = lambda *_a, **_k: None                                  # noqa: E731
            _tr = _cys.fetch_transcript(_vid, log=_q) if _vid else None
            _info = _cys.fetch_watch(_vid, log=_q) if _vid else None
            verdict = _cvmc.check(recipe_dict, _tr.text if _tr else "",
                                  (_info.description if _info else "") or "")
        except Exception as _e:
            verdict = {"verdict": "error", "checks": {},
                       "reason": f"the method check could not be run ({type(_e).__name__})"}
        capture["method_check"] = verdict
    if verdict.get("verdict") == "pass":
        return ""
    lead = ("The ingredients for this recipe were written by the video's creator, but the method is our "
            "reading of what is said in the video. ")
    if verdict.get("verdict") == "fail":
        return (lead + "A check of that method against the captions found a problem: "
                + (verdict.get("reason") or "it did not pass.").strip()
                + " You are welcome to save it and correct it in the editor.")
    return (lead + "We could not check it against the captions just now, so please read it through. "
            "You are welcome to save it and correct it in the editor.")


# Plain words for the reason a page left a dish refresh. Keyed by the PREFIX of the
# stored reason (`_dropped_reason`, the candidate ledger's `reason`, a save-loop
# reject): the stored strings are what code and the reject list read and are not
# changed; this is how the run log says them to a person. -> (step, words)
_PAGE_REASON_WORDS: tuple = (
    ("disallowed-domain", "2", "a site we never use"),
    ("disallowed-path", "2", "an address pattern we never use"),
    ("aggregator-host", "2", "a recipe index site; the recipe itself lives elsewhere"),
    ("off-dish-title", "2b", "the title is another dish or not a recipe"),
    ("domain-exclude", "3", "a section of its site the curator excluded"),
    ("collection-title", "3", "a list of recipes, not one recipe"),
    ("recipe-card-missing", "3", "the page is gone or has no recipe on it"),
    ("no-recipe-structure", "3", "no ingredient list and method found on the page"),
    ("recipe-score<", "3", "does not read like a recipe"),
    ("translation-suspect", "3", "its translation could not be trusted"),
    ("url-prefilter", "3", "the address does not look like a recipe page (not fetched)"),
    ("kw-prescreen", "3", "judged not a recipe from its address and title (not fetched)"),
    ("fetch-failed", "3", "the page could not be fetched"),
    ("off-path", "3", "not a recipe address on its site"),
    ("archive-url", "3", "a category or archive page"),
    ("filter-", "3", "ruled out by this site's page rules"),
    ("language-twin", "7", "the same recipe in another language is already among the pages"),
    ("moz-unavailable", "4", "no authority figures exist for the page"),
    ("ou<", "6", "weaker than its site predicts"),
    ("below top_n_final", "7", "ranked below the pages that were chosen"),
    ("extract-miss", "8", "its recipe could not be read from the page"),
    ("skip-thin", "8", "what was read is too thin to be a recipe"),
    ("qualifier-contradiction", "8", "its own words say it is a different version of the dish"),
    ("off-dish", "8", "the recipe reads as a different dish and never names this one"),
    ("save-fail", "8", "it could not be saved"),
)


def _page_reason_words(reason) -> tuple:
    """(step, plain words) for a stored reason; the raw text rides along in
    brackets when it carries a detail the words do not."""
    r = str(reason or "").strip()
    best = None
    for prefix, step, words in _PAGE_REASON_WORDS:
        if r.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, step, words)
    if not best:
        return "3", (r or "no reason recorded")
    detail = r[len(best[0]):].lstrip(":< ").strip()
    if best[0] == "ou<":
        _m = re.search(r"ou=([-\d.]+)", r)
        detail = f"OU {float(_m.group(1)):+.1f}" if _m else ""
    elif best[0] == "recipe-score<":
        detail = f"scored under {detail}" if detail else ""
    elif best[0] in ("disallowed-domain", "disallowed-path", "below top_n_final", "moz-unavailable",
                     "url-prefilter", "no-recipe-structure", "collection-title"):
        detail = ""
    return best[1], best[2] + (f" ({detail[:110]})" if detail else "")


def _print_page_report(dish_name: str, batch: dict, absent_pool: list, saved_urls: list,
                       rejects: list, seat_taken: dict, target: int) -> None:
    """WHAT HAPPENED TO EVERY PAGE - the end of the web part of a dish refresh's log
    (2026-11-28, curator: the log "should walk us through the gates ... and conclude
    accepted/rejected at the end and why"). One line per page the searches found:
    KEPT with its place, or the step it left at and why. Read-only: built from what
    the run already holds (the batch's kept / reserve / dropped lists, the save
    loop's saved urls and rejects). Nothing is decided here."""
    def _site(u):
        try:
            return (u.split("/")[2] or "").lower().removeprefix("www.")
        except Exception:
            return ""

    def _nums(e):
        bits = []
        if isinstance(e.get("ou"), (int, float)):
            bits.append(f"OU {float(e['ou']):+.1f}")
        if isinstance(e.get("pa"), (int, float)) and isinstance(e.get("da"), (int, float)):
            bits.append(f"page {float(e['pa']):.0f}, site {float(e['da']):.0f}")
        return ("  [" + "; ".join(bits) + "]") if bits else ""

    def _what(e):
        return f"{_site(e.get('url') or '')}  \"{(e.get('title') or '')[:70]}\"  {e.get('url')}"

    by_url: dict = {}
    order: list = []
    for key in ("entries", "reserve"):
        for e in batch.get(key) or []:
            if e.get("url") and e["url"] not in by_url:
                by_url[e["url"]] = e
                order.append(e["url"])
    for e in absent_pool or []:
        if e.get("url") and e["url"] not in by_url:
            by_url[e["url"]] = e
    rej = {r.get("url"): r.get("reason") for r in (rejects or []) if r.get("url")}
    saved = [u for u in saved_urls or []]
    saved_set = set(saved)

    left: dict = {}            # step -> [(words, entry)]
    def _leave(step, words, e):
        left.setdefault(step, []).append((words, e))

    for u in order:
        if u in saved_set:
            continue
        e = by_url[u]
        if u in rej:
            step, words = _page_reason_words(rej[u])
            _leave(step, words, e)
        elif e in (batch.get("entries") or []):
            _leave("7", "chosen, but every place was taken before its turn (reserved places filled first)", e)
        else:
            _leave("7", "ranked below the pages that were chosen, and not needed as a replacement", e)
    seen = set(order)
    for key in ("dropped_low_ou", "dropped_moz", "dropped_not_recipe", "dropped_disallowed"):
        for e in batch.get(key) or []:
            u = e.get("url")
            if not u or u in seen:
                continue
            seen.add(u)
            if u in saved_set:
                continue
            if u in rej:
                step, words = _page_reason_words(rej[u])
            else:
                step, words = _page_reason_words(e.get("_dropped_reason"))
            _leave(step, words, e)

    total = len(saved) + sum(len(v) for v in left.values())
    print(f"[REFRESH-DISH] WHAT HAPPENED TO EVERY PAGE for {dish_name!r}: {total} results in all "
          f"(pages, plus videos, which are listed under step 2 here and judged under VIDEOS below); "
          f"{len(saved)} of the {target} places are filled.")
    print(f"   KEPT ({len(saved)}), in the order they were saved:")
    for n, u in enumerate(saved, 1):
        e = by_url.get(u) or {"url": u}
        _seat = seat_taken.get(u)
        print(f"     {n:>2}. KEPT{_nums(e)}  {_what(e)}"
              + (f"  (in a place reserved for search line {_seat!r})" if _seat else ""))
    _titles = {"8": "NOT SAVED - chosen, but lost at step 8 (reading and saving the recipe)",
               "7": "NOT CHOSEN at step 7 (ranking)",
               "6": "REMOVED at step 6 (weaker than its site predicts)",
               "4": "REMOVED at step 4 (no authority figures)",
               "3": "REMOVED at step 3 (not a recipe page)",
               "2b": "REMOVED at step 2b (the title is not this dish)",
               "2": "REMOVED at step 2 (sites we never use)"}
    for step in ("8", "7", "6", "4", "3", "2b", "2"):
        rows = left.get(step) or []
        if not rows:
            continue
        print(f"   {_titles[step]} ({len(rows)}):")
        for words, e in rows:
            print(f"      NO - {words}{_nums(e)}  {_what(e)}")



async def _seat_video_lane(canonical_name: str, lane: dict, now_iso: str) -> dict:
    """The video lane's SEATS (docs/video-recipes-lane.md step 4, built 2026-11-24).
    Two classes are admitted: `description` (the whole recipe is written under
    the video) and `ingredients` (the ingredient list is written, the method is
    spoken and is read from the captions - the saved row's `_master.video.class`
    says which, and `method_from: "captions"` marks the second kind).

    BAR (2026-11-28): a video takes no seat when its views a day are under
    `video_min_views_pct_of_typical` (default 50%) of the dish's typical video
    (the median of every on-dish video read), or under the fixed minimum
    `video_min_views_per_day` (default 10), whichever is higher; neither does
    one whose page does not state its views. See the comment at the bar.

    Runs after the web winners are saved and never competes with them: up to
    `video_seats` (System -> Limits, default 3, cap 10) admitted videos are
    extracted and saved as master rows with `_master.kind = "video"` for this
    dish, in lane order (views per day, set by the batch). Each passes the same
    save gate and right-dish guard as a web winner; a failure backfills from the
    next admitted video. The dish's previous video rows are retired first, like
    the web lane's, but only when this run admitted at least one video - a run
    in which the video read found nothing over the floor leaves last time's
    videos alone.

    A video already in the library under other ownership (a curator's save,
    another dish) is left exactly as it is and takes no seat.
    -> {results, read, admitted, floor, below_floor, seats, seated, saved, dropped}"""
    lane = lane or {}
    admitted = list(lane.get("admitted") or [])
    out = {"results": lane.get("results", 0), "read": lane.get("read", 0),
           "admitted": len(admitted), "floor": 0.0, "below_floor": 0,
           "seats": 0, "seated": 0, "saved": [], "dropped": []}
    try:
        from input.pipeline import system_config as _vcfg
        seats = max(0, min(10, int(_vcfg.get_setting("video_seats", 3) or 0)))
        floor = max(0.0, float(_vcfg.get_setting("video_min_views_per_day", 10) or 0))
        check_mode = str(_vcfg.get_setting("video_method_check", "drop") or "drop").strip().lower()
    except Exception:
        seats, floor, check_mode = 3, 10.0, "drop"
    out["seats"], out["floor"] = seats, floor
    out["notes"] = []

    # THE LOG (2026-11-28, curator: "it should walk us through the gates the
    # video is going thru and conclude accepted/rejected at the end and why").
    # Every video is asked the same numbered questions in the same order and
    # stops at the first NO. A video that fails question 1 or 2 gets one line;
    # one that goes further gets its answers listed and a verdict line.
    # Only the wording of the log changed: the reasons stored on the dish's
    # reject list (out["dropped"], out["notes"]) are what they were.
    _Q = {0: "Is it a full video, not a Short?",
          1: "Is a recipe written under the video?",
          2: "Is it watched enough?",
          3: "Does the title say it is this dish?",
          4: "Is it new to the library?",
          5: "Could the recipe be read?",
          6: "Does the recipe itself fit the dish?",
          7: "Does the spoken method check out?"}
    _tally = {"a Short": 0, "nothing written under it": 0, "too few views": 0, "title is another dish": 0,
              "already in the library": 0,
              "recipe could not be read": 0, "not this dish": 0, "spoken method failed its check": 0}

    def _views(v):
        if v is None:
            return "views not stated"
        return f"{v:,.0f} views a day" if v >= 10 else f"{v:.1f} views a day"

    def _who(title, channel, vpd, url):
        return (f"\"{(title or 'untitled')[:70]}\"  "
                f"({channel or 'channel not stated'}, {_views(vpd)})  {url}")

    def _written(cls):
        if cls == "transcript":
            # admitted since 2026-12-17 (video_admit_spoken_only)
            return "nothing is written; the whole recipe is spoken and read from the captions"
        return ("the whole recipe is written" if cls == "description"
                else "the ingredients are written, the method is spoken")

    def _early(n, detail, bucket, title, channel, vpd, url):
        """One line for a video that stops at question 1 or 2."""
        _tally[bucket] += 1
        print(f"[REFRESH-DISH] VIDEO REJECTED at question {n} ({_Q[n]} NO - {detail})  "
              f"{_who(title, channel, vpd, url)}")

    def _block(a, trail, verdict):
        """The answers so far, then the verdict."""
        _bv = a.get("_video") or {}
        print(f"[REFRESH-DISH] VIDEO  {_who(a.get('title'), _bv.get('channel'), _bv.get('views_per_day'), a['url'])}")
        for n, ok, detail in trail:
            _ans = "yes" if ok is True else "NO" if ok is False else "not asked"
            print(f"      {n}. {_Q[n]:<39} {_ans}{' - ' + detail if detail else ''}")
        print(f"      => {verdict}")

    def _reject(a, trail, n, detail, bucket, stored):
        _tally[bucket] += 1
        out["dropped"].append({"url": a["url"], "reason": stored})
        _block(a, trail + [(n, False, detail)], f"REJECTED at question {n}: {detail}")

    # THE TITLE SCREEN, ONCE, OVER EVERY VIDEO READ (2026-11-28). The web pages
    # have their titles read by a model before anything is fetched ("is this
    # even the dish?"); videos were taken out of the results before that step
    # and were never asked. Measured that day: a different dish was clearly
    # nearer for 9% of saved videos against 5% of web recipes (a Kourabiedes
    # video under Kopenhagi, chicken gyro videos under Gyros). Same screen and
    # setting as the web pages (`dish_title_screen`: drop / report / off), one
    # model call per dish. It answers question 3, and it also says which videos
    # are ABOUT the dish, which the bar for question 2 is measured on. A failure
    # to run it rejects nothing.
    _all_read = list(admitted)
    for _x in (lane.get("link_pages") or []):
        _all_read.append({"title": _x.get("title") or "", "url": _x.get("video") or _x.get("url") or "",
                          "_vpd": _x.get("views_per_day")})
    for _x in (lane.get("not_considered") or []):
        _all_read.append({"title": _x.get("title") or "", "url": _x.get("url") or "",
                          "_vpd": _x.get("views_per_day")})
    if _all_read and seats > 0:
        try:
            from intake import dish_title_screen as _vts
            await asyncio.to_thread(_vts.screen, canonical_name, _all_read)
        except Exception as _tse:
            print(f"[REFRESH-DISH] VIDEOS: the titles could not be judged this run ({type(_tse).__name__}), "
                  f"so question 3 is not asked and no video is rejected on its title.")

    # THE BAR FOR QUESTION 2 (2026-11-28, curator: "it should be relative to the
    # popularity of the dish itself.. not absolute.. an esoteric dish won't have
    # the video appeal of say spanakopita"). Videos are taken most watched
    # first until the places are filled; the bar only decides where that descent
    # STOPS. It is a share (`video_min_views_pct_of_typical`, default 50%) of
    # the dish's TYPICAL video: the median views a day of every video read for
    # the dish whose title is not another dish - the ones with nothing written
    # under them count too, since they still show how much the dish is watched.
    # Median, not average: one viral video would move an average and nothing
    # could meet it. Never below the fixed minimum (`video_min_views_per_day`).
    # With fewer than 5 such videos the sample says too little and only the
    # fixed minimum applies. Value + method + inputs go on each saved row.
    _VIDEO_BAR_METHOD = "video_bar_v1"
    _MIN_FIELD = 5
    try:
        _rank_by_channel = bool(_vcfg.get_setting("video_rank_by_channel", True))
    except Exception:
        _rank_by_channel = True
    try:
        _pct = max(0.0, float(_vcfg.get_setting("video_min_views_pct_of_typical", 50) or 0))
    except Exception:
        _pct = 50.0
    _field = sorted(float(v) for v in (
        (e.get("_vpd") if "_vpd" in e else (e.get("_video") or {}).get("views_per_day"))
        for e in _all_read if e.get("_title_verdict") != "different") if v is not None)
    _typical = None
    bar = floor
    if _pct > 0 and len(_field) >= _MIN_FIELD:
        _mid = len(_field) // 2
        _typical = _field[_mid] if len(_field) % 2 else (_field[_mid - 1] + _field[_mid]) / 2.0
        bar = max(floor, _typical * _pct / 100.0)
    out["floor"] = bar
    out["bar"] = {"value": round(bar, 1), "method": _VIDEO_BAR_METHOD, "typical": _typical,
                  "videos_measured": len(_field), "pct_of_typical": _pct, "fixed_minimum": floor}
    if _typical is None:
        _bar_txt = (f"{bar:,.0f} a day (the fixed minimum; only {len(_field)} video(s) about this dish "
                    f"were found, too few to measure it)") if _pct > 0 else f"{bar:,.0f} a day (the fixed minimum)"
    elif bar > floor:
        _bar_txt = (f"{bar:,.0f} a day ({_pct:g}% of this dish's typical video, which gets "
                    f"{_typical:,.0f} a day across {len(_field)} videos)")
    else:
        _bar_txt = (f"{bar:,.0f} a day (the fixed minimum; {_pct:g}% of this dish's typical video, "
                    f"{_typical:,.0f} a day across {len(_field)} videos, would be lower)")

    _linked = len(lane.get("link_pages") or [])
    if lane.get("results"):
        print(f"[REFRESH-DISH] VIDEOS for {canonical_name!r}: {lane.get('results')} found by the searches, "
              f"{lane.get('read', 0)} read. Up to {seats} are kept, "
              f"{'the strongest against its own channel first' if _rank_by_channel else 'the most watched first'}. Each video is "
              f"asked the same questions in order and stops at the first NO.")
        print(f"[REFRESH-DISH] VIDEOS: to be watched enough for this dish a video needs {_bar_txt}.")
        if _linked:
            print(f"[REFRESH-DISH] VIDEOS: {_linked} of them only link to a recipe on another page. Those "
                  f"pages compete with the web pages; the videos themselves are not candidates here.")

    # Question 1 NO: nothing is written under the video (curator decision
    # 2026-11-24: a recipe that is only spoken is not considered). The polite
    # note goes on the dish's reject list for the ones that are watched enough.
    for nc in (lane.get("not_considered") or []):
        _nv = nc.get("views_per_day")
        if nc.get("short"):
            # Question 0 NO: a Short (curator 2026-12-17: "no shorts"); the lane
            # reader kept it out (setting `video_allow_shorts`).
            _early(0, f"it is a Short ({nc.get('length_s')} seconds); Shorts are not used", "a Short",
                   nc.get("title"), nc.get("channel"), _nv, nc.get("url"))
            continue
        _spoken_only = nc.get("class") == "transcript"
        _early(1, "the recipe is only spoken" if _spoken_only else "nothing is written and there are no captions",
               "nothing written under it", nc.get("title"), nc.get("channel"), _nv, nc.get("url"))
        if bar > 0 and (_nv is None or _nv < bar):
            continue
        _why = ("Video not considered: the recipe is only spoken. Nothing is written under the video, "
                "so it does not have the ingredients or instructions to warrant consideration."
                if _spoken_only else
                "Video not considered: no recipe is written under the video and it has no captions to read.")
        out["notes"].append({"url": nc.get("url"), "title": nc.get("title") or "", "reason": _why})

    # Question 2 NO: too few views a day.
    if bar > 0:
        _keep = []
        for a in admitted:
            _av = a.get("_video") or {}
            _fv = _av.get("views_per_day")
            if _fv is not None and _fv >= bar:
                _keep.append(a)
                continue
            out["below_floor"] += 1
            _why = (f"below the floor: {_fv:.1f} views/day (floor {bar:.1f})" if _fv is not None
                    else f"below the floor: views not stated (floor {bar:.1f})")
            out["dropped"].append({"url": a["url"], "reason": _why})
            _early(2, f"{_views(_fv)}; this dish needs {bar:,.0f} a day", "too few views",
                   a.get("title"), _av.get("channel"), _fv, a["url"])
        admitted = _keep

    def _summary(extra=""):
        _rej = ", ".join(f"{v} {k}" for k, v in _tally.items() if v)
        print(f"[REFRESH-DISH] VIDEOS for {canonical_name!r}: KEPT {out['seated']} of {seats}. "
              f"Rejected: {_rej or 'none'}.{extra}")

    if not admitted or seats <= 0:
        if lane.get("results"):
            _summary(" No video passed questions 1 and 2, so the videos kept last time stay.")
        return out

    # Question 3: the title verdicts were given above, in the one call that
    # read every video's title. In `drop` mode a title that reads as another
    # dish stops the video here.
    _tdropped = [a for a in admitted if a.get("_dropped_reason")]
    _tkept = [a for a in admitted if not a.get("_dropped_reason")]
    for a in _tdropped:
        _tv = a.get("_video") or {}
        _what = str(a.get("_dropped_reason") or "").split(": ", 1)[-1].strip() or "another dish"
        out["notes"].append({"url": a["url"], "title": a.get("title") or "",
                             "reason": f"Video not considered: its title reads as {_what}, not this dish."})
        _reject(a, [(1, True, _written(_tv.get("class"))),
                    (2, True, f"{_views(_tv.get('views_per_day'))}; this dish needs {bar:,.0f} a day")],
                3, f"the title reads as {_what}", "title is another dish",
                str(a.get("_dropped_reason") or f"off-dish title: {_what}"))
    admitted = _tkept
    if not admitted:
        _summary(" No video passed questions 1 to 3, so the videos kept last time stay.")
        return out
    # THE VIDEO SCORE (curator 2026-12-17: "yes build the video score"). Views a
    # day decided who cleared question 2; the ORDER among those is how each video
    # does against its own channel's typical video (input/pipeline/video_score.py)
    # - the video counterpart of OU: traffic selects, the score ranks. One free
    # read of each channel's Videos tab, cached 30 days. A channel that cannot be
    # measured leaves its video unscored (absent, not zero): it goes after the
    # scored ones, most watched first among themselves.
    try:
        from input.pipeline import video_score as _vsc
        # Every channel at once: cached ones from the table, the rest read a few
        # at a time (video_score.channel_typicals, the path the backfill uses).
        _typ_by_ch = await asyncio.to_thread(
            _vsc.channel_typicals, _db, [(a.get("_video") or {}).get("channel_id") for a in admitted])
        for a in admitted:
            _av = a.get("_video") or {}
            _ch = (_av.get("channel_id") or "").strip()
            _av["score"] = _vsc.score(_av.get("views_per_day"), _typ_by_ch.get(_ch) if _ch else None,
                                      _av.get("length_s"))
            a["_video"] = _av
        if _rank_by_channel:
            admitted.sort(key=lambda a: ((a["_video"]["score"]["value"] is None),
                                         -(a["_video"]["score"]["value"] or 0.0),
                                         -((a["_video"].get("views_per_day")) or 0.0)))
        print(f"[REFRESH-DISH] VIDEOS: {len(admitted)} passed questions 1 to 3. "
              + ("They are taken in this order, by how each does against its own channel's typical video:"
                 if _rank_by_channel else "They are taken most watched first (ranking by channel is off):"))
        for _i, a in enumerate(admitted, 1):
            _av = a["_video"]; _sv = _av["score"]
            _st = (f"{_sv['value']:.1f} x its channel's typical {_sv['channel_typical']:,.0f} a day"
                   if _sv["value"] is not None else
                   f"a Short ({_sv.get('length_s')}s): no comparable channel figure" if _sv.get("short") else
                   "its channel could not be measured" if not _sv.get("channel_typical") else "no score")
            print(f"      {_i}. {_st}  {_who(a.get('title'), _av.get('channel'), _av.get('views_per_day'), a['url'])}")
    except Exception as _se:
        print(f"[REFRESH-DISH] VIDEOS: the channel scores could not be worked out "
              f"({type(_se).__name__}: {_se}); most watched first, as before.")
    # CAPTIONS REFUSED (2026-11-24: YouTube blocked this machine's caption
    # requests after a day of heavy reading). A video classed `ingredients`
    # HAS a caption track, so if the first one's captions cannot be read the
    # refusal is YouTube's, not the video's. Nothing is retired and nothing is
    # seated in that run: last time's videos stay exactly as they are.
    _first_spoken = next((a for a in admitted
                          if (a.get("_video") or {}).get("class") in ("ingredients", "transcript")), None)
    if _first_spoken is not None:
        try:
            from intake import youtube_source as _pys
            _probe = await asyncio.to_thread(
                _pys.fetch_transcript, _pys.youtube_id(_first_spoken["url"]),
                log=lambda *_a, **_k: None)
        except Exception:
            _probe = None
        if _probe is None:
            out["captions_refused"] = True
            print(f"[REFRESH-DISH] VIDEOS for {canonical_name!r}: STOPPED. YouTube is refusing caption "
                  f"requests right now, so a spoken method cannot be read. {len(admitted)} video(s) passed "
                  f"questions 1 to 3 and were not examined further; the videos kept last time stay.")
            return out
    with _db() as conn:
        retired = dishes_lib.delete_master_rows_for_dish(conn, canonical_name, kind="video")
    if retired:
        print(f"[REFRESH-DISH] VIDEOS: the {retired} video(s) kept last time are removed; this run chooses again.")

    _not_needed = 0
    for _pos, a in enumerate(admitted):
        if out["seated"] >= seats:
            _not_needed = len(admitted) - _pos
            break
        url = a["url"]
        _v = a.get("_video") or {}
        _vclass = _v.get("class")
        trail = [(1, True, _written(_vclass)),
                 (2, True, f"{_views(_v.get('views_per_day'))}; this dish needs {bar:,.0f} a day")]
        _tver = a.get("_title_verdict")
        if _tver == "same":
            trail.append((3, True, ""))
        elif _tver == "unclear":
            trail.append((3, True, "the title does not say either way, so it goes on"))
        elif _tver == "different":
            trail.append((3, False, "the title reads as another dish (the screen is set to report only, "
                                    "so the video goes on)"))
        else:
            trail.append((3, None, "the title screen is off or gave no answer for this one"))
        norm = normalize_url(url) or url
        with _db() as conn:
            held = conn.execute("SELECT data FROM master_recipes WHERE url_normalized = ? "
                                "AND user_id = 0", (norm,)).fetchone()
        if held:
            _pm = (json.loads(held[0]).get("_master") or {})
            _holder = f" under {_pm.get('dish')!r}" if _pm.get("dish") else ""
            _reject(a, trail, 4, f"it is already saved{_holder} and is left as it is", "already in the library",
                    "already in the library"
                    + (f" (held by {_pm.get('dish')!r})" if _pm.get("dish") else "")
                    + ", left as it is")
            continue
        trail.append((4, True, ""))
        try:
            extract_result = await asyncio.to_thread(
                extract_recipe_from_url, url, user_id=0, force_refresh=True)
        except Exception as e:
            _reject(a, trail, 5, f"reading the page failed ({type(e).__name__}"
                    + (f": {str(e)[:160]}" if str(e).strip() else "") + ")", "recipe could not be read",
                    f"extract-miss: {type(e).__name__}: {str(e)[:120]}")
            continue
        recipe_dict = (extract_result or {}).get("recipe") or {}
        if not recipe_dict:
            _reject(a, trail, 5, "nothing usable came back from the page", "recipe could not be read",
                    "extract-miss: empty recipe")
            continue
        ok, reason = _is_cacheable(recipe_dict, min_ings=SAVE_GATE_MIN_INGREDIENTS,
                                   min_steps=SAVE_GATE_MIN_INSTRUCTIONS)
        if not ok:
            _reject(a, trail, 5, f"what was read is too thin to be a recipe ({reason})",
                    "recipe could not be read", f"skip-thin: {reason}")
            continue
        # INGREDIENTS CLASS: the method must have come from the captions beside
        # the written ingredient list (ladder rung 1b). When the captions could
        # not be read the ladder falls through to another rung (a link, a bare
        # transcript) - that is not the recipe this video was admitted for.
        _vcap = ((recipe_dict.get("_source") or {}).get("capture") or {})
        _rung = _vcap.get("rung")
        # SPOKEN METHOD: rung 1b, or a "description" rung reached on a method
        # heading with fewer than two written step lines while captions rode
        # along - there the extractor took the steps from the captions too, and
        # the method check must see it (Dosa 0xyV0q49WrA, 2026-11-27).
        _ws = _vcap.get("written_steps")
        _spoken = (_rung in ("description+transcript", "transcript")
                   or (_rung == "description" and isinstance(_ws, int) and _ws < 2
                       and bool(_vcap.get("transcript_words"))))
        if _vclass == "ingredients" and _rung not in ("description+transcript", "description"):
            _reject(a, trail, 5, "the spoken method could not be read from the captions",
                    "recipe could not be read",
                    f"spoken method not read (the captions gave {_rung or 'nothing'})")
            continue
        if _vclass == "transcript" and _rung != "transcript":
            # A spoken-only video must have been read from its captions; any other
            # rung (a stray link, a comment) is not the recipe it was admitted for.
            _reject(a, trail, 5, "the spoken recipe could not be read from the captions",
                    "recipe could not be read",
                    f"spoken recipe not read (the reader gave {_rung or 'nothing'})")
            continue
        _n_ing = len(recipe_dict.get("recipeIngredient") or [])
        _n_step = len(recipe_dict.get("recipeInstructions") or [])
        trail.append((5, True, f"\"{(recipe_dict.get('name') or '')[:50]}\", {_n_ing} ingredients, {_n_step} steps, "
                               + ("the whole recipe taken from the captions" if _rung == "transcript"
                                  else "method taken from the captions" if _spoken else "method as written")))
        # Right-dish guard, as for a web winner: far from the dish AND never names it.
        _guard_note = ""
        try:
            from input.pipeline import dish_match as _vdm
            from input.pipeline.embeddings import compose_recipe_text as _vtxt, embed_text as _vemb
            _t = _vtxt(recipe_dict)
            _vec = _vemb(_t) if _t.strip() else None
            with _db() as conn:
                _stranger = _vdm.off_dish(conn, _vec, canonical_name, recipe_dict)
        except Exception as _oe:
            _stranger = None
            _guard_note = f"could not be measured ({type(_oe).__name__}), so it stays"
        if _stranger:
            _reject(a, trail, 6, f"the recipe reads as a different dish and never names {canonical_name!r}",
                    "not this dish", str(_stranger))
            continue
        trail.append((6, True, _guard_note))
        # METHOD CHECK (input/pipeline/video_method_check.py): a spoken method
        # was composed by the extractor from the captions. A separate model
        # call reads captions, description and recipe side by side and answers
        # five specific questions, strictly (is it a real recipe lesson at all,
        # then four on the method). A fail takes no seat; so does a check that
        # could not be run - an unchecked spoken method is not seated.
        _mcheck = None
        if not _spoken:
            trail.append((7, None, "the method is written, so there is nothing to check"))
        elif check_mode not in ("drop", "report"):
            trail.append((7, None, "the method check is switched off"))
        else:
            try:
                from intake import youtube_source as _vys
                from input.pipeline import video_method_check as _vmc
                _vid_id = _vys.youtube_id(url)
                _quiet = lambda *_a, **_k: None                      # noqa: E731
                _tr = await asyncio.to_thread(_vys.fetch_transcript, _vid_id, log=_quiet)
                _winfo = await asyncio.to_thread(_vys.fetch_watch, _vid_id, log=_quiet)
                _mcheck = await asyncio.to_thread(
                    _vmc.check, recipe_dict, _tr.text if _tr else "",
                    (_winfo.description if _winfo else "") or "", spoken_only=(_rung == "transcript"))
            except Exception as _ce:
                _mcheck = {"verdict": "error", "checks": {},
                           "reason": f"the method check could not be run ({type(_ce).__name__})"}
            _mreason = str(_mcheck.get("reason") or "").strip()
            if _mcheck.get("verdict") != "pass" and check_mode == "drop":
                _why = ("Video not seated: its method is spoken, and our reading of it did not pass the "
                        f"method check. {_mcheck.get('reason') or ''}".strip())
                out["notes"].append({"url": url, "title": recipe_dict.get("name") or a.get("title") or "",
                                     "reason": _why})
                _reject(a, trail, 7, _mreason or "the check gave no reason", "spoken method failed its check", _why)
                continue
            if _mcheck.get("verdict") != "pass":
                trail.append((7, False, f"{_mreason} (the check is set to report only, so the video goes on)"))
            else:
                trail.append((7, True, _mreason))
        payload = dict(recipe_dict)
        payload["recipe_id"] = extract_result.get("recipe_id") or recipe_dict.get("id")
        payload["user_id"] = 0
        payload["_master"] = {
            "kind": "video", "lane": "video", "dish": canonical_name,
            "refreshed_at": now_iso, "rank": out["seated"] + 1,
            "queries": a.get("_queries") or [],
            "search_line": ((a.get("_lines") or a.get("_queries") or [None])[0]),
            "lines": a.get("_lines") or [],
            "batch_source": "/dishes/refresh",
            # value + inputs + method, absent when the page did not state them
            "video": {k: v for k, v in (a.get("_video") or {}).items() if v not in (None, "")},
            "google_rank": a.get("google_rank"),
        }
        payload["_master"]["video"]["bar"] = dict(out["bar"])
        if _spoken:
            # the method is OUR reading of what was said, not the creator's written text
            payload["_master"]["video"]["method_from"] = "captions"
        if _rung == "transcript":
            # ...and for a spoken-only video, the ingredients are too
            payload["_master"]["video"]["recipe_from"] = "captions"
        if _mcheck:
            # value + method id + the four answers, on the row
            payload["_master"]["video"]["method_check"] = _mcheck
        _inherit_dish_origin(payload)
        payload["_skip_auto_enrich"] = True
        try:
            await asyncio.to_thread(_save_recipe_core, payload)
        except HTTPException as e:
            out["dropped"].append({"url": url, "reason": f"save-fail-{e.status_code}: {e.detail}"})
            _block(a, trail, f"REJECTED: it passed every question but could not be saved ({e.status_code}: {e.detail})")
            continue
        except Exception as e:
            out["dropped"].append({"url": url, "reason": f"save-fail: {type(e).__name__}: {str(e)[:120]}"})
            _block(a, trail, f"REJECTED: it passed every question but could not be saved ({type(e).__name__})")
            continue
        out["seated"] += 1
        out["saved"].append(url)
        _block(a, trail, f"ACCEPTED: kept as video {out['seated']} of {seats}")
    _summary(f" {_not_needed} more passed questions 1 to 3 but were not examined: the {seats} places were "
             f"already filled by {'higher-ranked' if _rank_by_channel else 'more-watched'} videos." if _not_needed else "")
    return out


def _inherit_dish_origin(payload: dict) -> None:
    """A dish-library recipe with no ethnicity / origin region / cuisine of its own takes its
    DISH's (curator 2026-11-28: 96% of library recipes carried neither, while nearly
    every dish does). Only a BLANK field is filled; a value the page or the enrich
    step gave stays. `_master.origin_from_dish` names the fields taken (value +
    where it came from), so the dish's own signals (dish_signals) do not count
    their echo as evidence. Reads the dish `_master` finally names, so a recipe
    whose label stayed with another dish inherits from THAT dish."""
    m = payload.get("_master")
    dish = (m or {}).get("dish")
    if not dish:
        return
    try:
        with _db() as _c:
            row = _c.execute("SELECT ethnicity, origin_region FROM dishes WHERE name = ?",
                             (dish,)).fetchone()
    except Exception as e:
        print(f"[REFRESH-DISH] dish origin not inherited: {type(e).__name__}: {e}")
        return
    if not row:
        return
    from intake.cuisine_canon import canonicalize
    prov = dict(payload.get("provenance") or {})
    # A field the identity card filled (provenance.fromCard) counts as open: the
    # dish outranks the card (curator 2026-11-28: page, then dish, then card).
    _card = set(prov.get("fromCard") or [])
    _eth = canonicalize(row[0] or "")
    _own = str(prov.get("ethnicity") or "").strip()
    if _own and "ethnicity" not in _card and _own.lower() != _eth.lower():
        return      # the PAGE names another cuisine: the dish's region would contradict it
    took = []
    for key, val in (("ethnicity", _eth), ("originRegion", (row[1] or "").strip())):
        _cur = str(prov.get(key) or "").strip()
        if val and (not _cur or key in _card) and _cur != val:
            prov[key] = val
            took.append(key)
    # The card's region must not stand beside an ethnicity the dish just replaced.
    if "ethnicity" in took and "originRegion" in _card and "originRegion" not in took:
        prov["originRegion"] = ""
        _card.discard("originRegion")
    # CUISINE takes the dish's ethnicity under the same rule (a page's value stays).
    _cui = str(payload.get("recipeCuisine") or "").strip()
    if _eth and (not _cui or "recipeCuisine" in _card) and _cui != _eth:
        payload["recipeCuisine"] = _eth
        took.append("recipeCuisine")
    if took:
        _card -= set(took)
        if _card:
            prov["fromCard"] = sorted(_card)
        else:
            prov.pop("fromCard", None)
        payload["provenance"] = prov
        m["origin_from_dish"] = took


async def _handle_dish_refresh_job(job: dict) -> dict:
    """Job handler — registered with the runner under type 'dish_refresh'.
    The runner has already tee'd stdout/stderr to the per-job log file
    and stamped log_filename on the job row by the time we run.
    Returns a result dict that the runner stores in jobs.result.

    Mostly the same logic as the prior /refresh endpoint body — the
    stdout-tee bookkeeping moved to the runner, leaving this focused
    on the actual work."""
    from intake.build_query_batch import build_batch

    params = job.get("params") or {}
    name = params.get("dish_name") or ""
    log_filename = job.get("log_filename")

    # Re-fetch dish at run-time (could have been edited/deleted between
    # enqueue and run).
    with _db() as conn:
        dish = dishes_lib.get_dish(conn, name)
    if dish is None:
        raise RuntimeError(f"Dish {name!r} not found at run time (deleted?)")
    canonical_name = dish["name"]

    # Safety net: clamp to the configured hard caps even if a dish row somehow
    # holds an oversized value (the create/edit form rejects above the cap, but
    # this protects pre-existing rows + any direct DB edit from a runaway
    # SerpAPI request). System → Limits.
    _max_serp, _max_final = dishes_lib.dish_limits()
    top_serp = min(int(dish["top_n_serpapi"]), _max_serp)
    top_final = min(int(dish["top_n_final"]), _max_final)
    if top_serp != dish["top_n_serpapi"] or top_final != dish["top_n_final"]:
        print(f"[REFRESH-DISH] CLAMPED to limits: serpapi {dish['top_n_serpapi']}->{top_serp}, "
              f"final {dish['top_n_final']}->{top_final}")

    # Canonical query ROWS ({q, n, gl, hl}) — each line runs at its own select
    # size and Google locale. None gl/hl = "follow the dish": resolved HERE,
    # at run time, from source_language — so a French dish's default rows
    # query the French Google, and retarget automatically if Sources-in
    # changes. Per-row n gets the same hard-cap clamp as the dish default.
    query_rows = dishes_lib.resolve_query_locales(
        [dict(r) for r in (dish.get("query_rows") or [])],
        dish.get("source_language"))
    for r in query_rows:
        if r.get("n") and r["n"] > _max_serp:
            print(f"[REFRESH-DISH] CLAMPED row n {r['n']}->{_max_serp} for {r['q']!r}")
            r["n"] = _max_serp

    print(f"=== Dish refresh: {canonical_name!r} ===")
    print(f"The plan: keep the best {top_final} web recipes. Its search lines:")
    for r in query_rows:
        # Reserved places printed so the log shows whether a reservation was in
        # force - Pizza Sauce #2411 ran with none and nobody could tell from here.
        _keep_disp = (f"; {r['keep']} place(s) reserved for its pages" if r.get("keep")
                      else "; no places reserved")
        _src_disp = f"  (translated from {r['q_src']!r})" if r.get("q_src") else ""
        print(f"  {r['q']!r}: up to {r['n'] or top_serp} results, searched in country {r['gl']}, "
              f"language {r['hl']}{_keep_disp}{_src_disp}")
    print(f"[REFRESH-DISH] {canonical_name!r} starting")

    # Editor's Choice awards are NOT injected into the candidate pool any more.
    # They were, and that was the bug: a pin went in as an extra candidate, got
    # scored, and surfaced only "if it ranks" — handing a curator's rescue back to
    # the exact gate that had dropped the recipe. Awards are now ingested at pin
    # time as kind='editors_choice' and are exempt from ranking, so a refresh must
    # leave them alone. They already survive the delete below (it is scoped to
    # kind='top') and are already excluded from the OU fit.
    with _db() as conn:
        pinned_urls = dishes_lib.editors_choice_urls(conn, canonical_name)
    if pinned_urls:
        print(f"[REFRESH-DISH] {len(pinned_urls)} Editor's Choice award(s) preserved "
              f"(exempt from ranking)")

    from input.pipeline.jobs import JobCancelled
    job_id = job.get("id")

    # Pages a refresh of a more general dish handed on to this one
    # (input/pipeline/dish_handoff.py): offered once, as ordinary candidates.
    try:
        from input.pipeline import dish_handoff as _dhp
        with _db() as conn:
            _handed = _dhp.pending(conn, canonical_name)
            if _handed:
                print(f"[REFRESH-DISH] {len(_handed)} page(s) handed on to {canonical_name!r} by "
                      f"{', '.join(sorted({h['from_dish'] for h in _handed}))} join the candidates")
    except Exception as _hpe:
        _handed = []
        print(f"[REFRESH-DISH] handed-on pages not read ({type(_hpe).__name__}: {_hpe})")

    def _should_cancel():
        # Cross-process poll: the server sets cancel_requested; this out-of-process
        # job sees it via WAL between candidates (in _is_recipe_filter) and aborts.
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    try:
        batch_result = await asyncio.to_thread(
            build_batch,
            queries=query_rows,
            dish=canonical_name,
            top_n_serpapi=top_serp,
            top_n_final=top_final,
            extra_urls=None,   # see the Editor's Choice note above — awards don't compete
            handed=_handed or None,
            should_cancel=_should_cancel,
        )
        if _handed:   # taken: marked only once the run got past the search
            try:
                with _db() as conn:
                    _dhp.mark_used(conn, canonical_name, [h["url_normalized"] for h in _handed], job_id)
            except Exception as _hme:
                print(f"[REFRESH-DISH] handed-on pages not marked used ({type(_hme).__name__})")
    except JobCancelled:
        # Cooperative cancel — record a clean 'cancelled' run (NOT an error), then
        # re-raise so the runner marks the job cancelled.
        print(f"[REFRESH-DISH] {canonical_name!r} cancelled by user")
        with _db() as conn:
            # preserve_*: the cancel happened before any save/delete, so the
            # prior run's winners, count, fit AND schedule all still stand —
            # only the status + log tell the cancel's story.
            dishes_lib.record_run_result(
                conn, canonical_name, status="cancelled",
                log_filename=log_filename, rejects=[],
                preserve_outcome=True, preserve_schedule=True)
        raise
    except Exception as e:
        print(f"[REFRESH-DISH] build_batch failed: {e}")
        with _db() as conn:
            # Pass rejects=[] (not None) so the per-run wipe still
            # fires — semantically: "this refresh produced zero
            # rejects because it failed before any URL was processed."
            # Otherwise stale rejects from a previous successful run
            # would persist + mislead the form.
            # preserve_outcome: the failure happened before any save/delete, so
            # the prior run's winners/count/fit still stand. Schedule is NOT
            # preserved — an errored run stamps last_refreshed as before.
            dishes_lib.record_run_result(
                conn, canonical_name,
                status=f"error:build_batch:{type(e).__name__}",
                log_filename=log_filename,
                rejects=[], preserve_outcome=True,
            )
        raise  # runner records error status + stores the message

    entries = batch_result["entries"]
    # AUTHORITY ABSENT ≠ AUTHORITY ZERO (curator decision 2026-09-13, Xiamen Chow
    # Mei Fun #2010: a Chinese-only line ended at ZERO because Moz has no PA/DA
    # for Chinese pages and _moz_score drops what it cannot score). Pages Moz
    # cannot score stay OUT of the ranked race — they have no OU to race with —
    # but a search line that RESERVED seats (`keep`) may fill them with its own
    # unscored pages, in Google's own rank order, after its scored ones. They
    # never take an open seat and never enter the top-up. Their _master row
    # carries no pa/da/ou (absent, not 0). Lines without `keep` are unchanged.
    # Lines are identified by text + locale (dishes.line_key), never text alone.
    _line_keep = {dishes_lib.line_key(r): int(r.get("keep") or 0)
                  for r in query_rows if int(r.get("keep") or 0) > 0}
    _absent_pool = [
        e for e in (batch_result.get("dropped_moz") or [])
        if (e.get("_dropped_reason") == "moz-unavailable"
            and any(_line_keep.get(q, 0) > 0
                    for q in (e.get("_lines") or e.get("_queries") or [])))
    ]
    _absent_pool.sort(key=lambda e: (e.get("google_rank") is None, e.get("google_rank") or 0))
    for e in _absent_pool:
        e["_authority_absent"] = True
    if _absent_pool:
        print(f"[REFRESH-DISH] {len(_absent_pool)} page(s) have no authority figures. They can only take "
              f"a place reserved for the search line that found them, in search-result order.")
    print(f"[REFRESH-DISH] STEP 8 - READING AND SAVING. {len(entries)} pages were chosen. Each one's recipe "
          f"is now read from its page and saved; if one fails, the next page in reserve takes its place.")
    # SERP page losses (retries exhausted) = ~10 candidates each, silently
    # shrinking the pool. Alert LOUDLY + email the curator (alerts.py).
    _out_of_credit = False
    try:
        from input.pipeline.serp_search import pop_page_losses
        _losses = pop_page_losses()
        # HTTP 402 = the search account is out of prepaid credit. Unlike a lost
        # page this is not partial and not transient: every later request fails
        # the same way until the account is topped up.
        _out_of_credit = any("HTTP 402" in str(l.get("error") or "") for l in _losses)
        if _losses:
            from input.pipeline.alerts import alert_curator
            alert_curator(
                (f"Search provider OUT OF CREDIT (dish refresh '{canonical_name}')"
                 if _out_of_credit else
                 f"SERP pages lost during '{canonical_name}' dish refresh"),
                f"{len(_losses)} search page(s) exhausted their retries — roughly "
                f"{10*len(_losses)} candidate(s) never reached the run.\n\n" +
                "\n".join(f"- {l['query']!r} page {l['page']}: {l['error']}" for l in _losses) +
                "\n\nThe run continued on the partial pool; re-run the refresh "
                "when the SERP provider recovers for full coverage.")
    except Exception as _e:
        print(f"[REFRESH-DISH] loss-alert failed (non-fatal): {_e}")
    # ZERO CANDIDATES = ABORT, not delete-and-replace-with-nothing. Found
    # 2026-08-26: Scale SERP had an outage (ReadTimeout x3 per page, their own
    # 'unable to fulfil, please retry' error), both queries returned 0 URLs,
    # and the run sailed on to the unconditional delete below — which on an
    # EXISTING dish would have wiped every kind=top winner and reported
    # success. Cheese Sauce survived only by being new. A refresh that found
    # nothing must not destroy what a working refresh found before it.
    # OUT OF CREDIT = ABORT too, even with candidates in hand (2026-11-28: the
    # prepaid search balance ran out mid-batch at 23:56). A run whose credit
    # died part-way holds only the lines searched before it did, and the
    # delete-and-replace below would rebuild the dish from that partial pool.
    if _out_of_credit:
        raise RuntimeError(
            f"dish refresh for {canonical_name!r} stopped: the search provider "
            f"answered HTTP 402, the account is out of prepaid credit. Top up the "
            f"account, then run the refresh again. Prior winners left untouched.")
    if not entries and not _absent_pool:
        raise RuntimeError(
            f"dish refresh for {canonical_name!r} found ZERO candidates. Either "
            f"the search lines do not find this dish (results dropped as "
            f"off-topic, or none passed the recipe gate: see the search "
            f"provider's lines and the DROP lines above; fix the dish's search "
            f"lines) or the search provider failed (timeouts or errors in its "
            f"lines; retry later). Prior winners left untouched.")

    # Persist the (URL, DA, PA) cohort the dish fit saw — used by the
    # chapter-level aggregate fit to grade niche dishes whose own
    # cohort is below the n=25 floor. Done before saves so that even
    # if the save loop crashes mid-way, the chapter rollups still
    # have today's data.
    fit_points = batch_result.get("fit_data_points") or []
    if fit_points:
        try:
            from input.pipeline.chapters import (
                replace_data_points_for_dish, score_data_points_for_dish,
            )
            from input.pipeline.config import POWER_BLEND_WEIGHT
            job_id = job.get("id")
            ou_fit = batch_result.get("ou_fit") or {}
            winner_urls = [e["url"] for e in entries if e.get("url")]
            with _db() as conn:
                n_written = replace_data_points_for_dish(
                    conn, canonical_name, fit_points, model_version=job_id)
                # SQL scorer: fills ou/power/percentiles/rank_score over the
                # full cohort + flags selected winners (model_version=job id).
                n_scored = score_data_points_for_dish(
                    conn, canonical_name, ou_fit, POWER_BLEND_WEIGHT, winner_urls)
            print(f"[REFRESH-DISH] this run's scores are stored for {n_written} pages "
                  f"({n_scored} scored; run {job_id})")
        except Exception as e:
            print(f"[REFRESH-DISH] data-points persist/score failed (non-fatal): {e}")

    # The candidate ledger — every URL this run considered and what it decided,
    # winners and losers alike (docs/ai-editor-mediation.md Phase 0). Written
    # HERE, before the save loop, for the same reason the data points are: a
    # crash mid-save must not cost us the record of what we threw away. Until
    # this existed the drops lived only in the log file — dish_rejects captured
    # 1 of 39 on job 794 and 1 of 61 on job 795.
    try:
        from input.pipeline import candidate_ledger
        ledger_rows = candidate_ledger.build_rows(
            batch_result, collection_type="dish", collection_key=canonical_name,
            job_id=job.get("id"),
            run_started_at=job.get("started_at") or datetime.now(timezone.utc).isoformat(),
        )
        with _db() as conn:
            n_led = candidate_ledger.record_run(conn, ledger_rows)
            summary = candidate_ledger.run_summary(conn, job.get("id"))
        n_med = sum(1 for r in ledger_rows if r["outcome"] == "dropped" and r["overturnable"])
        print(f"[REFRESH-DISH] what was decided for all {n_led} pages is recorded; {n_med} of the removed "
              f"ones could be reconsidered by an editor. Counts by where each page stopped: {summary}")
    except Exception as e:
        print(f"[REFRESH-DISH] candidate ledger failed (non-fatal): {e}")

    # Recompute + persist THIS dish's chapter fit now that its cohort data
    # points are refreshed. Every dish update keeps the chapter formula
    # current, so chapter fits never drift from the dish corpus — there is
    # no corpus-diff to surface in the chapters editor (the fit IS the
    # corpus, re-derived each batch). See memory/project_admin_editor_nav.md.
    dish_chapter = dish.get("chapter") if isinstance(dish, dict) else None
    if dish_chapter and dish_chapter != "Uncertain":
        try:
            from input.pipeline.chapters import compute_and_store_chapter_fit
            with _db() as conn:
                cf = compute_and_store_chapter_fit(conn, dish_chapter)
            print(f"[REFRESH-DISH] the chapter-wide figures for {dish_chapter!r} are updated "
                  f"({cf.get('n')} pages across its dishes; {cf.get('model')}, in use: {cf.get('used')})")
        except Exception as e:
            print(f"[REFRESH-DISH] chapter-fit recompute failed (non-fatal): {e}")

    # (Dish competitiveness vs chapter is a CROSS-dish rollup that drifts when
    # any sibling refreshes — it is NOT computed here. The nightly
    # chapter_rollups job recomputes it for the whole chapter and stores it on
    # dishes.competitiveness_pct; the editorial enrich reads it live by dish.)

    # Delete prior top-kind rows for this dish — editors_choice and
    # legacy survive. Done BEFORE saves so the (url_normalized,
    # user_id=0) unique index can't collide between old + new.
    with _db() as conn:
        deleted = dishes_lib.delete_master_rows_for_dish(conn, canonical_name, kind="top")
    print(f"[REFRESH-DISH] the {deleted} web recipes kept by the last refresh of {canonical_name!r} are "
          f"removed; this run's choices replace them.")

    now_iso = datetime.now(timezone.utc).isoformat()
    saved_count = 0
    # Saved pages whose dish label STAYS with another dish (label_holder below):
    # this run's winners and refreshed, but not filed under this dish. Counted
    # apart so the summary does not claim them (Kebabs 2026-12-17: "15 of 15
    # saved" with 13 under Kebabs; one stayed with Kofta, one with Lamb Kabobs).
    label_elsewhere: list[dict] = []
    filed_here = 0     # saved AND filed under this dish (saved_count minus label_elsewhere)
    # Unified rejects list: every URL that *made it past the batch's
    # front-end pipeline* but then failed extract / save / save-gate.
    # Each entry preserves the original DA/PA/OU/title from the
    # SerpAPI+Moz step so the form can render "would have qualified"
    # against the dish's last_run_bottom_ou. Pre-extract rejects
    # (filter_disallowed, is_recipe, Moz-fail) are intentionally
    # excluded — they have no recipe candidate to recover.
    rejects: list[dict] = []

    def _record_reject(entry: dict, reason: str) -> None:
        exc = entry.get("exceptionalism") or {}
        rejects.append({
            "url": entry.get("url"),
            "reason": reason,
            "title": entry.get("title") or "",
            "da": entry.get("da"),
            "pa": entry.get("pa"),
            "ou": entry.get("ou"),
            "rank": entry.get("rank"),
            # Cohort grade — shows on the dish-form reject row so the
            # user can see "this reject would have graded A-" before
            # deciding whether to harvest it. None for n<25 dishes that
            # didn't get a per-dish fit.
            "exc_score": exc.get("score"),
            "exc_grade": exc.get("grade"),
        })

    # Save until top_n_final winners land, backfilling from the reserve when a
    # winner fails extract/save-gate ("ensure 10 if available"). The loop stops
    # at the target, so reserve URLs are only extracted when a backfill is needed.
    pool = list(entries) + list(batch_result.get("reserve", [])) + list(_absent_pool)
    target = top_final
    saved_urls: list[str] = []
    _seat_taken: dict = {}      # saved url -> the search line whose reserved place it took (log only)
    backfilled = 0
    last_saved_ou: Optional[float] = None
    # PER-LINE SLOT RESERVATION (the language-tax fix, 2026-08-30). A search
    # line with `keep` reserves that many winner seats for ITS candidates,
    # ranked among themselves by the same blend order — measured on Soupe au
    # Pistou: the fr/fr line's marmiton (DA 83) lost every seat to anglophone
    # pages purely on PA (link-graph geography, not merit). Mechanics:
    #   open seats = target − Σ reserved; a candidate seats from its line's
    #   quota first, else an open seat; one with NEITHER is deferred, and a
    #   TOP-UP pass re-offers deferred candidates (blend order, no quotas) if
    #   an exhausted line leaves seats empty. Seats are consumed on SAVE
    #   SUCCESS only, so extract/save failures backfill exactly as before.
    #   No line reserves → everything above is a no-op (open = target).
    _quotas = {dishes_lib.line_key(r): int(r.get("keep") or 0)
               for r in query_rows if int(r.get("keep") or 0) > 0}
    _open = [max(0, target - sum(_quotas.values()))]
    if _quotas:
        print(f"[REFRESH-DISH] places: "
              + ", ".join(f"{k} reserved for search line {q!r}" for q, k in _quotas.items())
              + f"; {_open[0]} open to any page; {target} in all.")

    def _seating(seq):
        """Yield (entry, seat_line) lazily — the seat decision reads the
        CURRENT quota state at yield time, so save failures upstream never
        strand a seat. Deferred candidates re-offered quota-free at the end."""
        deferred = []
        absent_wait = []     # authority-absent, their line's seats all held just now

        def _line_of(e):
            _lines = e.get("_lines") or e.get("_queries") or []
            return next((q for q in _lines if _quotas.get(q, 0) > 0), None)

        def _freed():
            """Candidates passed over while every seat was HELD by an extraction
            in flight, now that one of those failed and gave its seat back, best
            first. Never fires when winners are extracted one at a time: seats
            are then only ever consumed."""
            for w in list(absent_wait):
                _l = _line_of(w)
                if _l is not None:
                    absent_wait.remove(w)
                    yield w, _l
            for d in list(deferred):
                _l = _line_of(d)
                if _l is not None or _open[0] > 0:
                    deferred.remove(d)
                    yield d, _l

        for e in seq:
            if not _quotas:
                yield e, None
                continue
            yield from _freed()
            _line = _line_of(e)
            if e.get("_authority_absent"):
                # No OU → no claim on an open seat and no place in the top-up;
                # its line's reserved seat or nothing.
                if _line is not None:
                    yield e, _line
                else:
                    absent_wait.append(e)
                continue
            if _line is None and _open[0] <= 0:
                deferred.append(e)
                continue
            yield e, _line
        while True:
            yield from _freed()
            for e in list(deferred):          # top-up: quotas done or unfillable
                deferred.remove(e)
                yield e, None
            if not absent_wait:
                return
            # Nothing to offer NOW, but a candidate is waiting on a seat an
            # extraction in flight still holds: ask again once one is given back.
            yield None

    # THE NEXT FEW WINNERS ARE EXTRACTED SIDE BY SIDE AND SAVED IN ORDER
    # (2026-11-27). Extraction is the slow part of this stage - a fetch, a model
    # call and, for a foreign page, a 12-53 s translation - and it ran one page
    # at a time: a Greek dish spent 1-3 minutes on translations alone. Now up to
    # `dish_refresh_extract_workers` extractions are in flight. Everything that
    # decides (the guards, the seat rules, the rank, the save) still runs one
    # candidate at a time, in the seating order.
    #   A candidate HOLDS its seat from the moment its extraction starts, so the
    #   seating rules see the seats already spoken for; a candidate that then
    #   fails gives the seat back, and the seating re-offers it to the best
    #   candidate passed over meanwhile. Never more in flight than seats left,
    #   so nothing is extracted that could not be saved.
    from collections import deque as _deque
    from input.pipeline import system_config as _sc_x
    try:
        _workers = max(1, int(_sc_x.get_setting("dish_refresh_extract_workers", 3) or 1))
    except Exception:
        _workers = 1
    _seats = _seating(pool)
    _ahead = _deque()            # (entry, seat_line, held, extraction) in seating order
    _seats_reserved = dict(_quotas)      # as configured, for the log line
    _seats_filled: dict = {}
    _seats_done = [False]

    def _hold(line):
        if line is not None and _quotas.get(line, 0) > 0:
            _quotas[line] -= 1
            return ("line", line)
        if _quotas and _open[0] > 0:
            _open[0] -= 1
            return ("open", None)
        return None

    def _release(held):
        if held and held[0] == "line":
            _quotas[held[1]] += 1
        elif held:
            _open[0] += 1

    def _extract_ahead():
        while not _seats_done[0] and len(_ahead) < min(_workers, target - saved_count):
            try:
                _next = next(_seats)
            except StopIteration:
                _seats_done[0] = True
                break
            if _next is None:        # see _seating: wait for a seat to come back
                break
            _e, _l = _next
            # Dish refresh always force-refreshes the extract cache (see below).
            _ahead.append((_e, _l, _hold(_l), asyncio.ensure_future(asyncio.to_thread(
                extract_recipe_from_url, _e["url"], user_id=0, force_refresh=True))))

    _extract_ahead()
    while _ahead:
        entry, _seat_line, _seat_hold, _task = _ahead.popleft()
        _won = False
        try:
            if saved_count >= target:
                break
            url = entry["url"]
            try:
                # Dish refresh always force-refreshes the extract cache:
                # the refresh has already paid SerpAPI + Moz quota; re-extracting
                # is the cheap, deterministic step, and cache hits would
                # mask updates to the extraction pipeline (e.g. extraction-
                # stage translation provenance landing 2026-05-29). Cache
                # is still useful for the interactive form / single-URL
                # extracts that aren't part of a batch refresh.
                extract_result = await _task
            except Exception as e:
                print(f"[REFRESH-DISH] NOT SAVED - its recipe could not be read from the page "
                      f"({type(e).__name__}: {e})  {url}")
                _record_reject(entry, f"extract-miss: {type(e).__name__}")
                continue
            recipe_dict = (extract_result or {}).get("recipe") or {}
            if not recipe_dict:
                print(f"[REFRESH-DISH] NOT SAVED - nothing usable was read from the page  {url}")
                _record_reject(entry, "extract-miss: empty recipe")
                continue

            ok, reason = _is_cacheable(
                recipe_dict,
                min_ings=SAVE_GATE_MIN_INGREDIENTS,
                min_steps=SAVE_GATE_MIN_INSTRUCTIONS,
            )
            if not ok:
                print(f"[REFRESH-DISH] NOT SAVED - what was read is too thin to be a recipe ({reason})  {url}")
                _record_reject(entry, f"skip-thin: {reason}")
                continue

            # QUALIFIER GUARD: a run harvesting a family-split dish (Chicken
            # Breast - Boneless) must not stamp a recipe whose OWN words claim the
            # sibling attribute ('split chicken breasts (bone-in, skin on)').
            # Google returns them for the sibling's query; the blind stamp was how
            # 21 contradictions got into the breast/thigh cohorts (2026-08-30).
            # Dropped like any other reject — the slot backfills from the pool.
            try:
                from input.pipeline import dish_match as _dm
                with _db() as _qc:
                    _cat = [r[0] for r in _qc.execute("SELECT name FROM dishes")]
                _sib = _dm.qualifier_contradiction(
                    canonical_name, _dm.evidence_text(recipe_dict), _cat)
            except Exception as _qe:
                _sib = None
                print(f"[REFRESH-DISH] the check for a different version of the dish could not run "
                      f"({type(_qe).__name__}: {_qe}); the page goes on")
            if _sib:
                print(f"[REFRESH-DISH] NOT SAVED - its own words say it is {_sib!r}, a different version "
                      f"of the dish than {canonical_name!r}  {url}")
                _record_reject(entry, f"qualifier-contradiction: recipe text says {_sib}")
                continue

            # RIGHT-DISH GUARD: a stranger Google padded the results with (kimchi in
            # Apple Crumble, 2026-09-18) is far from the dish AND never names it -
            # dish_match.off_dish wants both. Uses the row's stored vector when the
            # page is already in the library, else embeds the same text the save
            # will. Dropped like any other reject; the slot backfills.
            _ovec = None   # never the previous candidate's vector (the hand-on guard reads it)
            try:
                from input.pipeline import dish_match as _dmo
                from input.pipeline.embeddings import (bytes_to_vec as _ob2v,
                                                       compose_recipe_text as _octxt,
                                                       embed_text as _oemb)
                with _db() as _oc:
                    _orow = _oc.execute(
                        "SELECT embedding FROM master_recipes WHERE url_normalized = ? "
                        "AND user_id = 0", (normalize_url(url) or url,)).fetchone()
                    _ovec = _ob2v(_orow[0]) if (_orow and _orow[0]) else None
                    if _ovec is None:
                        _otxt = _octxt(recipe_dict)
                        _ovec = _oemb(_otxt) if _otxt.strip() else None
                    _stranger = _dmo.off_dish(_oc, _ovec, canonical_name, recipe_dict)
            except Exception as _oe:
                _stranger = None
                print(f"[REFRESH-DISH] the right-dish check could not run ({type(_oe).__name__}: {_oe}); "
                      f"the page goes on")
            if _stranger:
                print(f"[REFRESH-DISH] NOT SAVED - the recipe reads as a different dish and never names "
                      f"{canonical_name!r} ({_stranger})  {(recipe_dict.get('name') or '')[:60]!r}  {url}")
                _record_reject(entry, _stranger)
                continue

            # HAND-ON GUARD (input/pipeline/dish_handoff.py): a page that plainly
            # belongs to a MORE SPECIFIC dish in the catalog (roasted cauliflower in a
            # Cauliflower run) is not saved here; it joins that dish's next refresh as
            # a candidate, and the slot backfills from the pool.
            _home = None
            try:
                from input.pipeline import dish_handoff as _dho
                _ho_mode = _dho.mode(DB_PATH)
                if _ho_mode != "off" and _ovec is not None:
                    with _db() as _hoc:
                        _home = _dho.better_home(
                            _hoc, _ovec, canonical_name,
                            likely_dish=((recipe_dict.get("_identity") or {}).get("likelyDish") or ""))
                        if _home and _ho_mode == "drop":
                            _dho.record(_hoc, to_dish=_home["to"], from_dish=canonical_name, url=url,
                                        url_normalized=normalize_url(url) or url,
                                        title=recipe_dict.get("name") or entry.get("title") or "",
                                        verdict=_home)
            except Exception as _hoe:
                _home = None
                print(f"[REFRESH-DISH] the more-specific-dish check could not run "
                      f"({type(_hoe).__name__}: {_hoe}); the page goes on")
            if _home:
                _why = (f"{_home['method']}: {canonical_name}={_home.get('current')} vs "
                        f"{_home['to']}={_home.get('challenger')}")
                if _ho_mode == "drop":
                    print(f"[REFRESH-DISH] NOT SAVED as a winner - handed on to {_home['to']!r}, the more "
                          f"specific dish it belongs to ({_why})  {(recipe_dict.get('name') or '')[:60]!r}  {url}")
                    _record_reject(entry, f"handed-on: belongs to {_home['to']} ({_why})")
                    # OPTION 4 (curator 2026-12-17): keep the paid extraction in the
                    # library as a plain row with NO winner block. The save path
                    # matches it to the child (its own likelyDish names it), so it is
                    # a member of the child at once; the child's next refresh decides
                    # whether it wins. A page already in the library is left alone:
                    # this save carries no _master and must not strip anyone's.
                    try:
                        _ho_norm = normalize_url(url) or url
                        with _db() as _hoc2:
                            _ho_have = _hoc2.execute(
                                "SELECT 1 FROM master_recipes WHERE url_normalized = ? AND user_id = 0",
                                (_ho_norm,)).fetchone()
                        if _ho_have:
                            print(f"[REFRESH-DISH]   already in the library; left as it is  {url}")
                        else:
                            _lib = dict(recipe_dict)
                            _lib.pop("_master", None)
                            _lib["recipe_id"] = extract_result.get("recipe_id") or recipe_dict.get("id")
                            _lib["user_id"] = 0
                            _lib["_skip_auto_enrich"] = True
                            await asyncio.to_thread(_save_recipe_core, _lib)
                            print(f"[REFRESH-DISH]   kept in the library as a member of {_home['to']!r} "
                                  f"(not a winner)  {url}")
                    except Exception as _hle:
                        if type(_hle).__name__ == "JobCancelled":
                            raise
                        print(f"[REFRESH-DISH]   could not keep it in the library "
                              f"({type(_hle).__name__}: {_hle}); it is still queued for {_home['to']!r}")
                    continue
                print(f"[REFRESH-DISH] (report) would hand on to {_home['to']!r} ({_why})  {url}")

            payload = dict(recipe_dict)
            payload["recipe_id"] = extract_result.get("recipe_id") or recipe_dict.get("id")
            payload["user_id"] = 0
            master_block = {
                "kind": "top",
                "dish": canonical_name,
                "refreshed_at": now_iso,
                # Re-sequence 1..N over the ACTUAL saved set (a backfilled reserve
                # takes the next slot rather than showing its raw blend rank).
                "rank": saved_count + 1,
                "queries": entry.get("_queries") or [],
                # WHICH search line captured this recipe: the first line (row order)
                # whose results carried it, text + locale. `lines` = every line that
                # did. `seat_line` = the line whose RESERVED seat it took; absent
                # when it won an open seat on merit.
                "search_line": ((entry.get("_lines") or entry.get("_queries") or [None])[0]),
                "lines": entry.get("_lines") or [],
                "batch_source": "/dishes/refresh",
            }
            if _seat_hold == ("line", _seat_line):
                master_block["seat_line"] = _seat_line
            # Found through a video whose description links to this page (the video
            # lane's link class): keep which video, so the page can show it.
            if entry.get("_via_video"):
                master_block["via_video"] = {k: v for k, v in entry["_via_video"].items()
                                             if v not in (None, "")}
            # Exceptionalism grade was computed in _compute_custom_ou at the
            # batch step. Stamp it onto _master so the row carries its grade
            # forever (the cohort's σ is also persisted on dish.last_ou_fit
            # for future harvest-grading). n<25 dishes don't get a custom
            # fit and therefore no exceptionalism — surfaces as em-dash in
            # display.
            exc = entry.get("exceptionalism")
            if exc:
                master_block["exceptionalism"] = exc
            payload["_master"] = master_block
            _stays_with = None
            # A recipe ANOTHER dish already holds moves here only if this dish is
            # its nearer neighbour (dish_match.label_holder - the suggested-dish
            # judgment). When the other dish keeps it, its _master block is left
            # exactly as it was: the recipe is still THIS run's winner (the
            # selection ledger says so, and the dish results page reads the ledger),
            # its content is still refreshed, only the label does not move.
            try:
                from input.pipeline import dish_match as _dmh
                from input.pipeline.embeddings import bytes_to_vec as _b2v
                _norm = normalize_url(url) or url
                with _db() as _hc:
                    _held = _hc.execute(
                        "SELECT data, embedding FROM master_recipes "
                        "WHERE url_normalized = ? AND user_id = 0", (_norm,)).fetchone()
                    _prior = (json.loads(_held[0]).get("_master") or {}) if _held else {}
                    if (_prior.get("kind") == "top" and _prior.get("dish")
                            and _prior["dish"] != canonical_name):
                        _v = _b2v(_held[1]) if _held[1] else None
                        _who = _dmh.label_holder(
                            _hc, _v, _prior["dish"], canonical_name,
                            likely_dish=((recipe_dict.get("_identity") or {}).get("likelyDish") or ""))
                        if _who["holder"] == _prior["dish"]:
                            payload["_master"] = _prior
                            _stays_with = _prior["dish"]
                            print(f"[REFRESH-DISH] LABEL STAYS with {_prior['dish']!r} "
                                  f"({_who['method']}: {_prior['dish']}={_who['current']} vs "
                                  f"{canonical_name}={_who['challenger']})  {url}")
                        else:
                            print(f"[REFRESH-DISH] LABEL MOVES {_prior['dish']!r} -> "
                                  f"{canonical_name!r} ({_who['method']}: "
                                  f"{_prior['dish']}={_who['current']} vs "
                                  f"{canonical_name}={_who['challenger']})  {url}")
            except Exception as _he:
                print(f"[REFRESH-DISH] label-holder check skipped: {type(_he).__name__}: {_he}")
            # Stamp the DISH-COHORT scoring (in-cohort percentiles + field context +
            # competitiveness) onto _scoring. This is the LIVE refresh path — it does
            # NOT use pre_scored_from_entry, so the cohort signals must be merged here,
            # on top of the URL-static Moz _scoring set during extract. Feeds the
            # editorial authority commentary (relative/qualitative only).
            _cs = payload.get("_scoring") or {}
            if entry.get("power") is not None:
                _cs["power"] = float(entry["power"])
            if entry.get("ou_pct") is not None:
                _cs["ouPercentile"] = round(float(entry["ou_pct"]) * 100, 1)
            if entry.get("power_pct") is not None:
                _cs["powerPercentile"] = round(float(entry["power_pct"]) * 100, 1)
            _f = entry.get("_field") or {}
            if _f.get("avg_power") is not None:
                _cs["fieldAvgPower"] = float(_f["avg_power"])
                _cs["fieldMaxPower"] = float(_f.get("max_power", _f["avg_power"]))
                _cs["fieldMinPower"] = float(_f.get("min_power", _f["avg_power"]))
                _cs["fieldN"] = int(_f.get("n", 0))
            if _f.get("site_restriction"):
                _cs["fieldScope"] = ", ".join(_f["site_restriction"])
            payload["_scoring"] = _cs
            # A dish refresh never enriches at save time: the three enrich blocks
            # (~$0.05 + ~10s per row) are a separate, batch-shaped step. The
            # per-dish opt-in that used to sit here was removed 2026-10-16 (3 of
            # 461 dishes had it on; everyone enriched later by hand).
            _inherit_dish_origin(payload)
            payload["_skip_auto_enrich"] = True
            try:
                await asyncio.to_thread(_save_recipe_core, payload)
                saved_count += 1
                saved_urls.append(url)
                if _stays_with:
                    label_elsewhere.append({"url": url, "dish": _stays_with})
                else:
                    filed_here += 1
                # The seat held when this extraction started is now consumed; a
                # failure anywhere above gave it back (the `finally` below).
                _won = True
                if _seat_hold == ("line", _seat_line):
                    # Counted from what is SAVED: `_quotas` also drops for a seat
                    # merely held by an extraction in flight, so "N left" read
                    # off it said 0 three saves running (Kolokithopita).
                    _seats_filled[_seat_line] = _seats_filled.get(_seat_line, 0) + 1
                    _seat_taken[url] = _seat_line
                    print(f"[REFRESH-DISH] SAVED {saved_count} of {target}: "
                          f"{(recipe_dict.get('name') or '')[:60]!r}  {url}  - in a place reserved for search "
                          f"line {_seat_line!r} ({_seats_filled[_seat_line]} of {_seats_reserved[_seat_line]} filled)"
                          f"{'; no authority figures, taken in search-result order' if entry.get('_authority_absent') else ''}")
                else:
                    print(f"[REFRESH-DISH] SAVED {saved_count} of {target}: "
                          f"{(recipe_dict.get('name') or '')[:60]!r}  {url}"
                          + (f"  - stays filed under {_stays_with!r}" if _stays_with else ""))
                if isinstance(entry.get("ou"), (int, float)):
                    last_saved_ou = float(entry["ou"])   # lowest saved = the real cut bar
                if (entry.get("rank") or 0) > target:
                    backfilled += 1
            except HTTPException as e:
                print(f"[REFRESH-DISH] NOT SAVED - saving failed ({e.status_code} {e.detail})  {url}")
                _record_reject(entry, f"save-fail-{e.status_code}: {e.detail}")
            except Exception as e:
                print(f"[REFRESH-DISH] NOT SAVED - saving failed ({type(e).__name__}: {e})  {url}")
                _record_reject(entry, f"save-fail: {type(e).__name__}")

        finally:
            if not _won:
                _release(_seat_hold)
            _extract_ahead()

    # The web part ends with every page's verdict (log only, never fatal).
    try:
        _print_page_report(canonical_name, batch_result, _absent_pool, saved_urls, rejects,
                           _seat_taken, target)
    except Exception as _pre:
        print(f"[REFRESH-DISH] the page-by-page report could not be written (non-fatal): "
              f"{type(_pre).__name__}: {_pre}")

    # VIDEO LANE: its own seats, after the web winners, never competing with them.
    try:
        video_summary = await _seat_video_lane(
            canonical_name, batch_result.get("video_lane") or {}, now_iso)
    except Exception as _vle:
        if type(_vle).__name__ == "JobCancelled":
            raise
        print(f"[REFRESH-DISH] video lane failed (non-fatal): {type(_vle).__name__}: {_vle}")
        video_summary = {"error": f"{type(_vle).__name__}: {_vle}"}
    # The video lane's notes (not considered / not seated) go on the dish's
    # reject list beside the web rejects. No authority numbers: a video has none.
    for _vn in (video_summary.get("notes") or []):
        rejects.append({"url": _vn.get("url"), "reason": _vn.get("reason"), "title": _vn.get("title") or "",
                        "da": None, "pa": None, "ou": None, "rank": None,
                        "exc_score": None, "exc_grade": None})

    # Phase A: record authority-scored FETCH-FAILS (likely anti-bot) as rejects
    # so the dish UI flags which would have qualified (ou vs bottom_ou) for a
    # Playwright/bookmarklet recovery. They carry Moz DA/PA + a fit-derived OU
    # but no recipe candidate (we couldn't crawl the page).
    # Phase B rescues are NOT rejects: they were unblocker-fetched into the
    # batch and (usually) saved — recording them here made the run report a
    # page it had just saved at rank 2 as 'fetch-failed' (moules, 2026-08-25).
    for c in batch_result.get("fetch_fail_candidates", []):
        if c.get("rescued"):
            continue
        # Say what the fetch SAW. A page that is simply gone (404/410) is not an
        # anti-bot wall and no browser will recover it (jamieoliver.com, job 3326).
        _why = str(c.get("why") or "")
        _gone = bool(re.search(r"\b(404|410)\b|\bgone\b|not found", _why, re.I))
        rejects.append({
            "url": c.get("url"),
            "reason": (f"fetch-failed (the page is gone: {_why})" if _gone else
                       "fetch-failed (likely anti-bot — recover via Playwright/bookmarklet)"
                       + (f": {_why}" if _why else "")),
            "title": "",
            "da": c.get("da"), "pa": c.get("pa"), "ou": c.get("ou"),
            "rank": None, "exc_score": None, "exc_grade": None,
        })
    _ffc = batch_result.get("fetch_fail_candidates", [])
    _n_ff_qual = sum(1 for c in _ffc if c.get("would_qualify") and not c.get("rescued"))
    _n_rescued = sum(1 for c in _ffc if c.get("rescued"))
    if _ffc:
        print(f"[REFRESH-DISH] {len(_ffc) - _n_rescued} fetch-fail(s) recorded as rejects; "
              f"{_n_ff_qual} would have qualified; {_n_rescued} rescued by Phase B")

    # Re-flag the ACTUAL saved winners in the cohort data points — backfill may
    # have swapped a failed winner for a reserve, so the pre-save flagging
    # (intended top-N) can be stale. Cheap DB pass, no extracts.
    if saved_urls:
        try:
            from input.pipeline.chapters import score_data_points_for_dish
            from input.pipeline.config import POWER_BLEND_WEIGHT
            # Pass the save-loop rejects so cohort_status can explain WHY a
            # high-authority also-ran isn't a winner (too thin / extract-fail / …).
            reject_map = {r["url"]: r.get("reason", "rejected")
                          for r in rejects if r.get("url")}
            with _db() as conn:
                score_data_points_for_dish(conn, canonical_name,
                                           batch_result.get("ou_fit") or {},
                                           POWER_BLEND_WEIGHT, saved_urls,
                                           reject_reasons=reject_map)
        except Exception as e:
            print(f"[REFRESH-DISH] winner re-flag failed (non-fatal): {e}")

    # Clean, readable end-of-run summary (separate from the per-recipe noise):
    # how many landed, how many were backfilled, and why any were dropped.
    # Web pages only: the video notes joined `rejects` above and are summed up under VIDEOS.
    _save_drops = [r for r in rejects
                   if not str(r.get("reason", "")).startswith(("fetch-failed", "Video"))]
    from collections import Counter
    _by_reason = Counter(_page_reason_words(r.get("reason"))[1].split(" (")[0] for r in _save_drops)
    _drop_summary = "; ".join(f"{v} - {k}" for k, v in _by_reason.items()) or "none"
    print(f"[REFRESH-DISH] RESULT for {canonical_name!r}: {saved_count} of {target} web recipes saved"
          + (f" ({backfilled} of them taken from the reserve)" if backfilled else "")
          + (f"; {filed_here} filed under {canonical_name!r}, "
             f"{len(label_elsewhere)} stay filed under the dish that already held them ("
             + ", ".join(f"{k} {v}" for k, v in Counter(x['dish'] for x in label_elsewhere).items())
             + ")" if label_elsewhere else "")
          + f". Chosen or considered but not saved: {_drop_summary}. (The dish page lists them under Rejects.)")

    # Bar-to-beat for "would have qualified": the OU of the LOWEST WINNER WE
    # ACTUALLY SAVED (with backfill, that may be a promoted reserve, not the
    # original #N). Falls back to the original cut if nothing saved.
    bottom_ou: Optional[float] = last_saved_ou
    if bottom_ou is None and entries:
        last = entries[-1]
        if isinstance(last.get("ou"), (int, float)):
            bottom_ou = float(last["ou"])

    dish_status = "success" if saved_count > 0 else "error:no_saves"
    with _db() as conn:
        dishes_lib.record_run_result(
            conn, canonical_name, status=dish_status, count=filed_here,
            log_filename=log_filename,
            ou_fit=batch_result.get("ou_fit"),
            rejects=rejects,
            bottom_ou=bottom_ou,
        )

    # The run replaced this dish's master set — re-derive its stored card
    # thumbnail (dishes.preview_image) from the new winners. Never fatal.
    try:
        with _db() as conn:
            dishes_lib.refresh_preview_images(conn, only_dish=canonical_name)
    except Exception as e:  # noqa: BLE001
        print(f"[REFRESH-DISH] preview_image refresh failed (non-fatal): {e}")

    # The cohort was just rebuilt: does the dish's DESCRIPTION still fit the
    # recipes it holds? A material disagreement is filed as a suggestion for the
    # curator (dish page); nothing is overwritten. One model call. Never fatal.
    if saved_count > 0:
        try:
            from input.pipeline import dish_describe
            with _db() as conn:
                dish_describe.check_after_refresh(conn, canonical_name)
        except Exception as e:  # noqa: BLE001
            print(f"[REFRESH-DISH] description check failed (non-fatal): {type(e).__name__}: {e}")

    # The cohort was just rebuilt: fill the dish's BLANK editorial fields
    # (story / ethnicity / region / cook's notes) from it — one grounded Sonnet
    # call, ~2c; curator-written fields are never touched. Never fatal.
    if saved_count > 0:
        try:
            from input.pipeline import dish_story
            with _db() as conn:
                dish_story.fill(conn, canonical_name)
        except Exception as e:  # noqa: BLE001
            print(f"[REFRESH-DISH] dish story fill failed (non-fatal): {type(e).__name__}: {e}")

    print(f"[REFRESH-DISH] {canonical_name!r} done: "
          f"saved={saved_count} filed_here={filed_here} rejects={len(rejects)} "
          f"bottom_ou={bottom_ou}")

    return {
        "dish": canonical_name,
        "deleted_prior_rows": deleted,
        "saved_count": saved_count,
        "filed_here_count": filed_here,
        "label_elsewhere": label_elsewhere,
        "rejects": rejects,
        "bottom_ou": bottom_ou,
        "ou_fit": batch_result.get("ou_fit"),
        "front_end_counts": batch_result["counts"],
        "elapsed_s": batch_result["elapsed_s"],
        "video_lane": video_summary,
    }


# Register the handler so the runner knows about it. Done at module
# import time — the runner loop reads JOB_HANDLERS each tick.
jobs_lib.register_handler("dish_refresh", _handle_dish_refresh_job)


async def _handle_chapter_rollups_job(job: dict) -> dict:
    """Nightly CROSS-dish rollup: recompute every dish's in-chapter
    competitiveness percentile and store it on dishes.competitiveness_pct.
    Off the hot refresh path (it drifts whenever any sibling refreshes), so it
    runs on a schedule instead. See dishes_lib.recompute_competitiveness."""
    def _run():
        with _db() as conn:
            return dishes_lib.recompute_competitiveness(conn)
    summary = await asyncio.to_thread(_run)
    print(f"[ROLLUPS] chapter competitiveness: {summary}")
    return summary


jobs_lib.register_handler("chapter_rollups", _handle_chapter_rollups_job)


async def _handle_dish_rematch_job(job: dict) -> dict:
    """Nightly: re-score every master row that carries no curated `_master.dish`
    against the CURRENT dish catalog.

    This is NOT how new recipes get a dish — they are matched at save. It is for
    the other direction: the catalog moves (~45-60 new dishes a month, plus
    description/query edits that move a dish's own vector), and a row otherwise
    keeps the best match from a catalog that no longer exists. Creating
    "Pumpkin Pie" does not move the pumpkin pies out of Cream Pie; only a
    re-score does.

    Cheap by construction: every row already has its embedding stored and the
    dish index is local, so this is a KNN query per row (~14s for 3,200) with no
    embedding call and nothing billable. It writes ONLY the rows whose verdict
    changed, so a quiet night costs reads and no writes.
    """
    def _run():
        from input.pipeline import dish_match
        out = {}
        # Both tables: personal collections resolve a dish through the same
        # ladder (docs/dish-product-matching.md) — the sweep heals them
        # against catalog moves the same way it heals master.
        with _db() as conn:
            for table in ("master_recipes", "recipes"):
                out[table] = dish_match.rematch_unclaimed(
                    conn, db_path=DB_PATH, table=table)
        return out
    summaries = await asyncio.to_thread(_run)
    all_flags = []
    for table, summary in summaries.items():
        moves = summary.pop("moves", [])
        all_flags += summary.pop("flags", [])
        summary["flagged"] = sum(1 for f in all_flags if f["table"] == table)
        print(f"[REMATCH] {table}: {summary}")
        # Each changed row logs BOTH matched-dish fields with their prior
        # values, but only the fields that actually moved — a verdict flip,
        # a nearest-candidate flip, or both; neither means only the distance
        # shifted (still a verdict change worth the write).
        for rid, old, new_dish, old_near, new_near in moves[:50]:
            bits = []
            if old != new_dish:
                bits.append(f"match {old!r} -> {new_dish!r}")
            if old_near != new_near:
                bits.append(f"nearest {old_near!r} -> {new_near!r}")
            print(f"[REMATCH]   {table} {rid}: {' · '.join(bits) or 'distance moved'}")
        if len(moves) > 50:
            print(f"[REMATCH]   ... {len(moves) - 50} more")
    # Questionable moves (and held cross-chapter ones) reach staff as ONE
    # email: four log lines were the only witness to Sauce Jean Vignard
    # (2026-10-23). alert_curator banners the log too and never raises.
    if all_flags:
        from input.pipeline import alerts, dish_match as _dm
        for f in all_flags:                   # the full list; the email may be counts only
            print(f"[REMATCH] flag {f['table']} {f['id']} {f['recipe']!r}: {f['rung']} "
                  f"{f['from']!r} -> {f['to']!r} | {'; '.join(f['reasons'])}")
        _subj, _body = _dm.flag_digest(all_flags)
        # Email from the nightly run and the on-demand dish check only. A run
        # started by a dish create carries notify=False (see create_dish_endpoint).
        if (job.get("params") or {}).get("notify", True) in (False, 0, "false", "False"):
            print(f"[REMATCH] {len(all_flags)} flagged move(s) listed above; no email "
                  f"(this run followed a dish create - the nightly run reports them)")
        else:
            try:
                _html = _dm.flag_digest_html(all_flags)
            except Exception as e:  # noqa: BLE001 - the text notice still goes
                print(f"[REMATCH] html notice failed, sending text only: {type(e).__name__}: {e}")
                _html = None
            alerts.alert_curator(_subj, _body, html=_html)
    # Rows moved between dishes — the stored card thumbnails may point at
    # recipes that left. Full sweep (~300ms nightly), prints what changed.
    try:
        with _db() as conn:
            n_prev = dishes_lib.refresh_preview_images(conn)
        if n_prev:
            print(f"[REMATCH] preview_image sweep: {n_prev} dish(es) updated")
    except Exception as e:  # noqa: BLE001
        print(f"[REMATCH] preview_image sweep failed (non-fatal): {e}")
    # A dish that gained its FIRST rows here (a hole-born dish's cohort arrives
    # by rematch, never by refresh) has no story yet; rows that moved may have
    # emptied nothing but can have filled a blank dish. Fill whatever has a
    # cohort and a blank field — dishes with nothing blank cost one row read.
    try:
        from input.pipeline import dish_story
        def _fill():
            with _db() as conn:
                return dish_story.fill_where_blank(conn)
        _st = await asyncio.to_thread(_fill)
        if _st["filled"] or _st["failed"]:
            print(f"[REMATCH] dish story fill: filled {list(_st['filled'])}"
                  + (f"; failed {_st['failed']}" if _st["failed"] else ""))
        summaries["dish_story"] = {k: len(v) for k, v in _st.items()}
    except Exception as e:  # noqa: BLE001
        print(f"[REMATCH] dish story fill failed (non-fatal): {e}")
    summaries["flagged_moves"] = len(all_flags)
    summaries["held_moves"] = sum(1 for f in all_flags if f["reasons"][0].startswith("held"))
    # ON-DEMAND DISH CHECK (POST /dishes/run-check): the holes report follows the
    # rematch in the same job, so it reads the catalogue as the rematch left it.
    if (job.get("params") or {}).get("gap_report"):
        print("\n[DISH-CHECK] rematch done - now the holes report")
        summaries["gap_report"] = await _handle_dish_gap_report_job(
            {"id": job.get("id"), "params": {"adhoc": True}})
    return summaries


jobs_lib.register_handler("dish_rematch", _handle_dish_rematch_job)


async def _handle_dish_signals_job(job: dict) -> dict:
    """Stamp dishes.cohort_signals for one dish (params.dish_name) or, with
    no dish given, every dish that has at least one cohort row. The evidence
    layer of the dish->product pipeline (docs/dish-product-matching.md):
    term df + lift vs corpus + example lines, no LLM, nothing billable.
    ~One corpus scan per dish; the sweep mode is minutes, not hours."""
    from input.pipeline import dish_signals
    params = job.get("params") or {}
    dish = (params.get("dish_name") or "").strip()

    def _run():
        out = {}
        with _db() as conn:
            names = ([dish] if dish else
                     [r[0] for r in conn.execute(
                         "SELECT DISTINCT dish_effective FROM master_recipes "
                         "WHERE dish_effective IS NOT NULL "
                         "INTERSECT SELECT name FROM dishes")])
            for n, name in enumerate(names, 1):
                # BEFORE -> AFTER, like the rematch log (curator request
                # 2026-08-29): read the prior stamp first, then say what
                # actually moved — cohort size and the top-5 ingredient
                # terms — or say "unchanged" quietly. A re-run that shifts
                # a dish's identity terms is a real event (its class
                # proposals will change); a quiet re-stamp is not.
                _prev_row = conn.execute(
                    "SELECT cohort_signals FROM dishes WHERE name = ?",
                    (name,)).fetchone()
                prev = {}
                try:
                    prev = json.loads(_prev_row[0]) if _prev_row and _prev_row[0] else {}
                except Exception:
                    pass
                sig = dish_signals.stamp_signals(conn, name)
                old_top = [r["term"] for r in (prev.get("ingredients") or [])[:5]]
                new_top = [r["term"] for r in (sig.get("ingredients") or [])[:5]]
                oc, nc = prev.get("cohort_n"), sig.get("cohort_n")
                if not prev:
                    print(f"[SIGNALS] {n}/{len(names)} {name}: FIRST STAMP — "
                          f"cohort={nc} top={new_top}")
                elif oc != nc or old_top != new_top:
                    bits = []
                    if oc != nc:
                        bits.append(f"cohort {oc} -> {nc}")
                    if old_top != new_top:
                        bits.append(f"top {old_top} -> {new_top}")
                    print(f"[SIGNALS] {n}/{len(names)} {name}: {'; '.join(bits)}")
                else:
                    print(f"[SIGNALS] {n}/{len(names)} {name}: unchanged (cohort={nc})")
                out[name] = {"cohort_n": nc,
                             "ingredients": len(sig.get("ingredients") or []),
                             "equipment": len(sig.get("equipment") or [])}
        return out
    summary = await asyncio.to_thread(_run)
    return {"stamped": len(summary), "dishes": summary if len(summary) <= 20 else
            {"(first 20)": dict(list(summary.items())[:20])}}


jobs_lib.register_handler("dish_signals", _handle_dish_signals_job)


async def _handle_dish_story_fill_job(job: dict) -> dict:
    """Fill blank dish editorial (story / ethnicity / region / cook's notes) for
    one dish (params.dish_name) or, with no dish given, every dish that has a
    cohort. params.force=true also redoes 'enrich'-written fields; a curator's
    are never replaced. One grounded Sonnet call per dish that has something
    blank (~2c); dishes with nothing blank cost nothing.
    See input/pipeline/dish_story.py."""
    from input.pipeline import dish_story
    params = job.get("params") or {}
    dish = (params.get("dish_name") or "").strip()
    force = str(params.get("force") or "").lower() in ("1", "true", "yes")

    def _run():
        out = {"filled": 0, "nothing_blank": 0, "no_cohort": 0, "failed": 0, "dishes": {}}
        with _db() as conn:
            names = ([dish] if dish else
                     [r[0] for r in conn.execute(
                         "SELECT DISTINCT dish_effective FROM master_recipes "
                         "WHERE dish_effective IS NOT NULL "
                         "INTERSECT SELECT name FROM dishes ORDER BY 1")])
            for n, name in enumerate(names, 1):
                try:
                    r = dish_story.fill(conn, name, force=force,
                                        log=lambda m, _n=n, _t=len(names): print(f"{_n}/{_t} {m}"))
                except Exception as e:  # noqa: BLE001
                    print(f"[DISH-STORY] {n}/{len(names)} {name}: FAILED {type(e).__name__}: {e}")
                    out["failed"] += 1
                    continue
                if r["filled"]:
                    out["filled"] += 1
                    out["dishes"][name] = r["filled"]
                elif r["skipped"] == "nothing blank":
                    out["nothing_blank"] += 1
                else:
                    out["no_cohort"] += 1
        return out
    summary = await asyncio.to_thread(_run)
    if len(summary["dishes"]) > 40:
        summary["dishes"] = {"(first 40)": dict(list(summary["dishes"].items())[:40])}
    return summary


jobs_lib.register_handler("dish_story_fill", _handle_dish_story_fill_job)


async def _handle_dish_gap_report_job(job: dict) -> dict:
    """Weakest-link report (input/pipeline/dish_gaps.py): the top-N master
    rows with the feeblest dish connection, and — the actionable half —
    likelyDish clusters with no catalog dish behind them: the holes to fill.
    Read-only, nothing billable. Params: limit (100), min_group (3),
    max_dist (defaults to the match confidence bar)."""
    from input.pipeline import dish_gaps, dish_match
    p = job.get("params") or {}
    limit = int(p.get("limit") or 100)
    min_group = int(p.get("min_group") or 3)
    max_dist = float(p.get("max_dist") or dish_match.max_distance(DB_PATH))

    def _run():
        with _db() as conn:
            # The window: since the last report that ran to success (params.since
            # overrides), else the last 24 h - so nothing matched between two
            # reports is missed and nothing is reported twice.
            since = (p.get("since") or "").strip()
            if not since:
                row = conn.execute(
                    "SELECT MAX(COALESCE(finished_at, started_at, created_at)) FROM jobs "
                    "WHERE type = 'dish_gap_report' AND status = 'success' AND id <> ?",
                    (job.get("id"),)).fetchone()
                since = (row[0] if row and row[0] else
                         (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat())
            return dish_gaps.build_report(conn, limit=limit, min_group=min_group,
                                          max_dist=max_dist, since=since)
    rep = await asyncio.to_thread(_run)
    dish_gaps.print_report(rep)
    # The notice (curator 2026-11-19): recipes matched in the window that no dish
    # came close enough to, and the dishes they say they are that the catalog
    # lacks. One email, only when the window has such rows; the banner lands in
    # the log either way through alert_curator.
    # An on-demand check (adhoc) always reports: the curator asked for it, and the
    # standing holes are worth the mail even when nothing new fell short.
    if rep.get("new_weak") or p.get("adhoc"):
        from input.pipeline import alerts
        _subj, _body = dish_gaps.digest(rep)
        try:
            _html = dish_gaps.digest_html(rep)
        except Exception as e:  # noqa: BLE001 - the text notice still goes
            print(f"[GAPS] html notice failed, sending text only: {type(e).__name__}: {e}")
            _html = None
        alerts.alert_curator(_subj, _body, html=_html)
    return {"weak_total": rep["weak_total"], "holes": len(rep["holes"]),
            "unmatched": rep["unmatched"], "since": rep.get("since"),
            "new_weak": len(rep.get("new_weak") or []),
            "suggested": [h["likely_dish"] for h in rep["holes"] if h.get("new_count")][:25],
            "top_holes": [{k: h[k] for k in ("likely_dish", "count", "avg_distance")}
                          for h in rep["holes"][:15]]}


jobs_lib.register_handler("dish_gap_report", _handle_dish_gap_report_job)


async def _handle_dish_class_propose_job(job: dict) -> dict:
    """Step 3 of docs/dish-product-matching.md: turn one dish's stamped
    cohort_signals into labeled, registry-snapped, evidence-cited PROPOSED
    junction rows (dish_product_classes). One Sonnet call per dish; nothing
    proposed ever renders — approval is the curator's."""
    from intake.products import dish_class_proposals as dcp
    params = job.get("params") or {}
    dish = (params.get("dish_name") or "").strip()

    prefix = (params.get("prefix") or "").strip()

    def _run():
        out = {"proposed": 0, "new_classes": 0, "failed": 0, "dishes": 0}
        with _db() as conn:
            names = ([dish] if dish else
                     [r[0] for r in conn.execute(db_lib.sql(
                         "SELECT name FROM dishes WHERE cohort_signals IS NOT NULL "
                         "AND name LIKE ? ORDER BY name",
                         # name is NOCASE (nondeterministic): ILIKE is refused on it
                         "SELECT name FROM dishes WHERE cohort_signals IS NOT NULL "
                         'AND name COLLATE "C" ILIKE %s ORDER BY name'), (prefix + "%",))])
            for n, name in enumerate(names, 1):
                try:
                    s = dcp.propose_for_dish(conn, name)
                    out["dishes"] += 1
                    out["proposed"] += s["proposed"]
                    out["new_classes"] += s["new_classes"]
                    tops = [p["class"] for p in s["proposals"] if p.get("tier") == 1][:3]
                    print(f"[PROPOSE] {n}/{len(names)} {name}: {s['proposed']} proposals "
                          f"({s['new_classes']} new classes) T1={tops}")
                except Exception as e:
                    out["failed"] += 1
                    print(f"[PROPOSE] {n}/{len(names)} {name} FAILED: {type(e).__name__}: {e}")
        return out
    summary = await asyncio.to_thread(_run)
    print(f"[PROPOSE] {summary}")
    return summary


jobs_lib.register_handler("dish_class_propose", _handle_dish_class_propose_job)


# ---- Product-class REGISTRY editor (forms/classes.html) --------------------
# The registry (product_classes) is the join hub of the whole commerce chain
# — signals→class→collection→products all meet on the NAME string — and until
# now it was SQL-only. These endpoints give it the ACDV treatment. Rename is
# the load-bearing one: it re-keys every referencing table in one
# transaction, and renaming ONTO an existing name is the merge the
# provisional-class cleanup needs.

def _class_usage(conn, name: str) -> dict:
    """Everything that references a class name — the refcounts every
    destructive action must show first."""
    conn.row_factory = sqlite3.Row    # callers vary; dict(r) needs Row here
    dishes = [dict(r) for r in conn.execute(
        "SELECT dish_name, status, tier FROM dish_product_classes "
        "WHERE class_name = ? ORDER BY status, dish_name", (name,))]
    products = [dict(r) for r in conn.execute(
        "SELECT product_id, name FROM products WHERE product_class = ? ORDER BY name",
        (name,))]
    collections = [r[0] for r in conn.execute(
        "SELECT name FROM curated_collections WHERE product_class = ?", (name,))]
    return {"dishes": dishes, "products": products, "collections": collections,
            "approved_dishes": sum(1 for d in dishes if d["status"] == "approved")}


@app.get("/product-classes")
def product_classes_list_endpoint(request: Request):
    _require_perm(request, "edit_master")
    from intake.products import class_registry as _cr
    with _db() as conn:
        _cr.ensure_registry(conn)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT name, family, category, created_at, updated_at, "
            "embedding IS NOT NULL AS embedded FROM product_classes ORDER BY name")]
        dj = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT class_name, COUNT(*), SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) "
            "FROM dish_product_classes GROUP BY class_name")}
        pc = dict(conn.execute(
            "SELECT product_class, COUNT(*) FROM products "
            "WHERE COALESCE(product_class,'') != '' GROUP BY product_class"))
        cc = dict(conn.execute(
            "SELECT product_class, COUNT(*) FROM curated_collections "
            "WHERE COALESCE(product_class,'') != '' GROUP BY product_class"))
        for r in rows:
            d = dj.get(r["name"], (0, 0))
            r["dish_count"], r["approved_count"] = d[0], int(d[1] or 0)
            r["product_count"] = pc.get(r["name"], 0)
            r["collection_count"] = cc.get(r["name"], 0)
    return {"classes": rows}


@app.post("/product-classes")
def product_class_create_endpoint(request: Request, payload: dict = Body(...)):
    """Staff-supplied class (memory/feedback: categories are curator inputs,
    not model output). Embedded immediately so snap() and the proposer can
    reuse it on the very next run."""
    _require_perm(request, "edit_master")
    from intake.products.dish_class_proposals import FAMILIES
    name = (payload.get("name") or "").strip()
    fam = (payload.get("family") or "equipment").strip().lower()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if fam not in FAMILIES:
        raise HTTPException(status_code=400,
                            detail=f"family must be one of {', '.join(FAMILIES)}")
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        if conn.execute("SELECT 1 FROM product_classes WHERE name = ?",
                        (name,)).fetchone():
            raise HTTPException(status_code=409, detail=f"Class {name!r} already exists")
        conn.execute(
            "INSERT INTO product_classes(name, category, criteria, buying_guide, data, "
            "family, created_at, updated_at) VALUES(?,?,'[]','','{}',?,?,?)",
            (name, (payload.get("category") or "").strip(), fam, now, now))
        conn.commit()
    try:
        from intake.products import class_registry
        with _db() as conn:
            class_registry.ensure_embeddings(conn)
    except Exception as e:
        print(f"[CLASSES] embed after create skipped: {e}")
    return product_class_detail_endpoint(request, name)


@app.get("/product-classes/{name}")
def product_class_detail_endpoint(request: Request, name: str):
    _require_perm(request, "edit_master")
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT name, family, category, criteria, buying_guide, signals, "
            "created_at, updated_at, embedding IS NOT NULL AS embedded "
            "FROM product_classes WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Class not found")
        out = dict(row)
        try:
            out["signals"] = json.loads(out.get("signals") or "[]")
        except Exception:
            out["signals"] = []
        out["usage"] = _class_usage(conn, name)
    return out


@app.patch("/product-classes/{name}")
def product_class_patch_endpoint(request: Request, name: str, payload: dict = Body(...)):
    _require_perm(request, "edit_master")
    from intake.products.dish_class_proposals import FAMILIES
    sets, params = [], []
    if "family" in payload:
        fam = (payload["family"] or "").strip().lower()
        if fam not in FAMILIES:
            raise HTTPException(status_code=400,
                                detail=f"family must be one of {', '.join(FAMILIES)}")
        sets.append("family = ?"); params.append(fam)
    if "category" in payload:
        sets.append("category = ?"); params.append((payload["category"] or "").strip())
    if "signals" in payload:
        raw = payload["signals"]
        if raw is None:
            items = []
        elif isinstance(raw, str):
            items = [p.strip() for chunk in raw.splitlines() for p in chunk.split(",")]
        elif isinstance(raw, list):
            items = [str(p).strip() for p in raw]
        else:
            raise HTTPException(status_code=400,
                                detail="signals must be a list, a string, or null")
        seen, cleaned = set(), []
        for s in items:
            if s and s.lower() not in seen:
                seen.add(s.lower()); cleaned.append(s)
        sets.append("signals = ?")
        params.append(json.dumps(cleaned, ensure_ascii=False) if cleaned else None)
    if not sets:
        raise HTTPException(status_code=400, detail="Nothing to update")
    sets.append("updated_at = ?"); params.append(datetime.now(timezone.utc).isoformat())
    with _db() as conn:
        cur = conn.execute(
            f"UPDATE product_classes SET {', '.join(sets)} WHERE name = ?",
            params + [name])
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Class not found")
        conn.commit()
    return product_class_detail_endpoint(request, name)


@app.post("/product-classes/{name}/rename")
def product_class_rename_endpoint(request: Request, name: str, payload: dict = Body(...)):
    """Rename — or, when the target already exists, MERGE onto it. One
    transaction re-keys every referencing table; junction duplicates keep the
    more-decided row (approved > rejected > proposed)."""
    _require_perm(request, "edit_master")
    to = (payload.get("to") or "").strip()
    if not to:
        raise HTTPException(status_code=400, detail="'to' is required")
    if to == name:
        raise HTTPException(status_code=400, detail="Same name")
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        src = conn.execute("SELECT * FROM product_classes WHERE name = ?",
                           (name,)).fetchone()
        if src is None:
            raise HTTPException(status_code=404, detail="Class not found")
        merging = conn.execute("SELECT 1 FROM product_classes WHERE name = ?",
                               (to,)).fetchone() is not None
        if not merging:
            conn.execute(
                "INSERT INTO product_classes(name, category, criteria, buying_guide, "
                "data, family, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (to, src["category"], src["criteria"], src["buying_guide"],
                 src["data"], src["family"], src["created_at"], now))
        # Junction: move rows; on a (dish, target) collision keep the more-
        # decided side — an approval must never be silently downgraded.
        _rank = "CASE status WHEN 'approved' THEN 2 WHEN 'rejected' THEN 1 ELSE 0 END"
        moved = dropped = 0
        for r in conn.execute(
                "SELECT dish_name, status FROM dish_product_classes WHERE class_name = ?",
                (name,)).fetchall():
            tgt = conn.execute(
                "SELECT status FROM dish_product_classes WHERE dish_name = ? AND class_name = ?",
                (r["dish_name"], to)).fetchone()
            if tgt is None:
                conn.execute(
                    "UPDATE dish_product_classes SET class_name = ? "
                    "WHERE dish_name = ? AND class_name = ?",
                    (to, r["dish_name"], name))
                moved += 1
            else:
                keep_src = conn.execute(
                    f"SELECT ({_rank}) > (SELECT {_rank} FROM dish_product_classes "
                    f"WHERE dish_name = ? AND class_name = ?) "
                    f"FROM dish_product_classes WHERE dish_name = ? AND class_name = ?",
                    (r["dish_name"], to, r["dish_name"], name)).fetchone()[0]
                if keep_src:
                    conn.execute(
                        "DELETE FROM dish_product_classes WHERE dish_name = ? AND class_name = ?",
                        (r["dish_name"], to))
                    conn.execute(
                        "UPDATE dish_product_classes SET class_name = ? "
                        "WHERE dish_name = ? AND class_name = ?",
                        (to, r["dish_name"], name))
                    moved += 1
                else:
                    conn.execute(
                        "DELETE FROM dish_product_classes WHERE dish_name = ? AND class_name = ?",
                        (r["dish_name"], name))
                    dropped += 1
        n_prod = conn.execute(
            "UPDATE products SET product_class = ? WHERE product_class = ?",
            (to, name)).rowcount
        n_coll = conn.execute(
            "UPDATE curated_collections SET product_class = ? WHERE product_class = ?",
            (to, name)).rowcount
        conn.execute("DELETE FROM product_classes WHERE name = ?", (name,))
        conn.commit()
    # Fresh embedding for a brand-new name (merge target already has one).
    try:
        from intake.products import class_registry
        with _db() as conn:
            class_registry.ensure_embeddings(conn)
    except Exception as e:
        print(f"[CLASSES] re-embed after rename skipped: {e}")
    return {"renamed": name, "to": to, "merged": merging,
            "junction_moved": moved, "junction_kept_target": dropped,
            "products": n_prod, "collections": n_coll}


@app.delete("/product-classes/{name}")
def product_class_delete_endpoint(request: Request, name: str):
    """Delete a class nothing depends on. Products, collections, or APPROVED
    junction rows block it (merge instead); its proposed/rejected junction
    rows are cleaned up with it."""
    _require_perm(request, "edit_master")
    with _db() as conn:
        if conn.execute("SELECT 1 FROM product_classes WHERE name = ?",
                        (name,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Class not found")
        usage = _class_usage(conn, name)
        blockers = []
        if usage["products"]:
            blockers.append(f"{len(usage['products'])} product(s)")
        if usage["collections"]:
            blockers.append(f"collection(s): {', '.join(usage['collections'])}")
        if usage["approved_dishes"]:
            blockers.append(f"{usage['approved_dishes']} approved dish junction(s)")
        if blockers:
            raise HTTPException(
                status_code=409,
                detail="In use — " + "; ".join(blockers) + ". Merge it onto "
                       "another class instead of deleting.")
        n_j = conn.execute("DELETE FROM dish_product_classes WHERE class_name = ?",
                           (name,)).rowcount
        conn.execute("DELETE FROM product_classes WHERE name = ?", (name,))
        conn.commit()
    return {"deleted": name, "junction_rows_removed": n_j}


async def _handle_page_cache_purge_job(job: dict) -> dict:
    """Nightly: delete cached raw pages past their retention and reclaim the disk.

    The cache's TTL was read-only — `get()` refuses a page older than
    `page_cache_ttl_days` (5) and nothing ever deleted one — so the file grew by
    ~100KB per candidate fetched, with no ceiling. Found 2026-08-22 at 1.28 GB
    across 12,253 pages, 65% of which had never been served once.

    Retention is `page_cache_retain_days` (30), six times the serving TTL, so
    nothing that could still be served is touched. VACUUM only fires above 20%
    free pages, because it rewrites the whole file and briefly needs double the
    disk — not a nightly cost for a few hundred rows.
    """
    def _run():
        from input.pipeline import page_cache
        return page_cache.purge()
    summary = await asyncio.to_thread(_run)
    mb = (summary.get("bytes_before", 0) - summary.get("bytes_after", 0)) / 1e6
    print(f"[PAGE-CACHE] purge: deleted {summary.get('deleted', 0)} rows, "
          f"free {summary.get('free_pct')}%, vacuumed={summary.get('vacuumed')}, "
          f"reclaimed {mb:.0f} MB")
    return summary


jobs_lib.register_handler("page_cache_purge", _handle_page_cache_purge_job)


async def _handle_pg_statement_snapshot_job(job: dict) -> dict:
    """Daily: copy pg_stat_statements' counters for the app's statements into
    pg_statement_snapshots, so the native-SQL review has history that survives
    a Postgres restart (input/pipeline/pg_statements.py,
    docs/postgres-optimization-log.md)."""
    def _run():
        from input.pipeline import pg_statements
        with _db() as conn:
            return pg_statements.snapshot(conn)
    summary = await asyncio.to_thread(_run)
    print(f"[PG-STATEMENTS] snapshot: {summary}")
    return summary


jobs_lib.register_handler("pg_statement_snapshot", _handle_pg_statement_snapshot_job)


async def _handle_ai_mediation_job(job: dict) -> dict:
    """SHADOW review of one run by the AI editor (docs/ai-editor-mediation.md).

    Params: {job_id} — the run to review — or {dish}/{collection_key} to review that
    collection's LATEST ledgered run. Records verdicts and changes nothing; the
    handler refuses `apply` rather than accepting it and quietly ignoring it.
    """
    p = job.get("params") or {}
    if isinstance(p, str):
        p = json.loads(p or "{}")
    if p.get("apply"):
        raise ValueError("apply is Phase 2 — shadow mediation records verdicts only")
    target = int(p.get("job_id") or 0)
    ctype = p.get("collection_type") or "dish"
    ckey = (p.get("collection_key") or p.get("dish") or "").strip()

    def _run():
        from input.pipeline import ai_editor
        with _db() as conn:
            jid = target
            if not jid:
                if not ckey:
                    raise ValueError("job_id or collection_key/dish is required")
                row = conn.execute(
                    "SELECT job_id FROM run_candidates WHERE collection_type = ? "
                    "AND collection_key = ? ORDER BY run_started_at DESC, id DESC "
                    "LIMIT 1", (ctype, ckey)).fetchone()
                if not row:
                    raise ValueError(
                        f"no candidate ledger for {ctype} {ckey!r} — the ledger is "
                        f"written by a run, so run one first")
                jid = row[0]
            return ai_editor.mediate_run(conn, jid, apply=False)

    res = await asyncio.to_thread(_run)
    print(f"[AI-EDITOR] shadow review: {res}")
    return res


jobs_lib.register_handler("ai_mediation", _handle_ai_mediation_job)


async def _handle_screenshot_refresh_job(job: dict) -> dict:
    """Keep source-page screenshots current. Captures what is MISSING and
    re-shoots what has gone STALE, in one pass.

    Four reasons a row is picked up, all read from data we already keep:

      no-shot     `_source.pageScreenshot` empty — never captured.
      no-blob     the recipe points at a /screenshot/<id> whose media.db row is
                  gone (media.db is git-ignored and regenerable, so this is the
                  expected state after a restore).
      changed     `source_changed_at` is newer than the blob — the publisher
                  edited the page since we shot it, so the image is a picture of
                  something that no longer exists.
      aged        the blob is older than `max_age_days` (default 365; 0 = off).
                  Sites redesign; a two-year-old shot misrepresents them.

    Re-shooting is cheap and idempotent: `screenshot_id_for(url_normalized)` is
    deterministic, so a recapture OVERWRITES one media.db row and the recipe's
    `/screenshot/<id>` URL is unchanged — the recipe row is only rewritten when
    it had no screenshot before.

    params: {mode: "all"|"missing"|"stale", limit: int, max_age_days: int,
             tables: ["master_recipes","recipes"],
             host: "williams-sonoma.com"   (optional: only that publisher's rows),
             shot_from / shot_to: ISO times (optional): ALSO re-shoot shots
               taken in that window - for a capture bug with a known start and
               end (2026-12-18: the ad-slot rule deleted Dotdash articles from
               12-02 until its fix). Pair with max_age_days=0 to redo only those.}
    Wall time is Playwright-bound, ~4s/row, so `limit` is the real control —
    a nightly schedule with limit ~200 keeps the corpus fresh without ever
    running long.
    """
    p = job.get("params") or {}
    mode = (p.get("mode") or "all").strip()
    limit = int(p.get("limit") or 0)
    max_age_days = int(p.get("max_age_days", 365))
    tables = p.get("tables") or ["master_recipes", "recipes"]
    # An AIMED backfill. Without it a "missing" run walks the library in table
    # order and spends its whole limit before reaching the publisher it was run
    # for: #2251 (2026-09-24) used 89 captures on a Greek site and the Washington
    # Post and never touched one Williams Sonoma row.
    host = str(p.get("host") or "").strip().lower().removeprefix("www.")
    shot_from = str(p.get("shot_from") or "").strip()
    shot_to = str(p.get("shot_to") or "").strip()

    def _run():
        from input.pipeline.screenshot_pipeline import screenshot_id_for
        from datetime import timedelta
        counts = {"scanned": 0, "no-shot": 0, "no-blob": 0, "changed": 0,
                  "aged": 0, "window": 0, "captured": 0, "failed": 0, "skipped": 0,
                  # Always present, so a run that latched nothing still says 0
                  # rather than omitting the key and reading as "not implemented".
                  "latched": 0}
        media = db_connect(MEDIA_DB_PATH, timeout=30)
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=max_age_days) if max_age_days > 0 else None
        queued = 0   # rows sent to capture, across tables (`limit` counts these)
        with _db() as conn:
            for table in tables:
                # The scan reads only `_source` (all it needs to decide); the full
                # document is loaded for the few rows actually recaptured
                # (docs/postgres-optimization-log.md F2).
                _scan = db_lib.sql(
                    f"SELECT id, json_extract(data, '$._source'), url_normalized, "
                    f"source_changed_at FROM {table}",
                    f"SELECT id, data->'_source', url_normalized, source_changed_at FROM {table}")
                if host:
                    rows = conn.execute(
                        db_lib.sql(
                            _scan + " WHERE url_normalized LIKE ? OR url_normalized LIKE ?",
                            _scan + " WHERE url_normalized LIKE %s OR url_normalized LIKE %s"),
                        (f"https://{host}/%", f"https://%.{host}/%")).fetchall()
                else:
                    rows = conn.execute(_scan).fetchall()
                todo: list = []   # (rid, url, key) to shoot, in scan order
                for rid, src_json, url_norm, changed_at in rows:
                    if limit and queued + len(todo) >= limit:
                        break
                    # Cancel is honoured between captures. It was never checked
                    # here at all: the curator's cancel of #2250 (2026-09-24) set
                    # the flag and the job ran on regardless.
                    if jobs_lib.is_cancel_requested(conn, job["id"]):
                        counts["cancelled"] = True
                        print("[SCREENSHOT-REFRESH] cancel requested — stopping "
                              f"after {counts['captured']} capture(s)")
                        return counts
                    counts["scanned"] += 1
                    try:
                        src = (json.loads(src_json) if isinstance(src_json, str)
                               else src_json) or {}
                    except Exception:
                        continue
                    if not isinstance(src, dict):
                        src = {}
                    url = (src.get("originalUrl") or "").strip()
                    if not url or not url.startswith(("http://", "https://")):
                        counts["skipped"] += 1
                        continue
                    if _SELF_PERMALINK_RE.search(url):
                        counts["skipped"] += 1
                        continue
                    key = (url_norm or url).strip()
                    had_shot = bool((src.get("pageScreenshot") or "").strip())

                    # Resolve the blob by the id the RECIPE POINTS AT first, and
                    # only then by the id we would compute today. Measured
                    # 2026-08-06: 31 rows carry a working screenshot stored
                    # under a different id than screenshot_id_for(url_normalized)
                    # now yields (the key used at capture time differed). Trusting
                    # only the computed id calls those "missing" and re-shoots a
                    # perfectly good page, orphaning the original blob.
                    blob_at = None
                    stored_id = ((src.get("pageScreenshot") or "")
                                 .strip().rsplit("/", 1)[-1])
                    for sid in (stored_id, screenshot_id_for(key)):
                        if not sid:
                            continue
                        row = media.execute(
                            "SELECT created_at FROM page_screenshots WHERE screenshot_id = ?",
                            (sid,)).fetchone()
                        if row:
                            blob_at = row[0]
                            break

                    reason = None
                    if not had_shot:
                        reason = "no-shot"
                    elif blob_at is None:
                        reason = "no-blob"
                    elif changed_at and blob_at and str(changed_at) > str(blob_at):
                        reason = "changed"
                    elif cutoff and blob_at and str(blob_at) < cutoff.isoformat():
                        reason = "aged"
                    elif (shot_from or shot_to) and blob_at \
                            and (not shot_from or str(blob_at) >= shot_from) \
                            and (not shot_to or str(blob_at) < shot_to):
                        reason = "window"
                    if reason is None:
                        continue
                    if mode == "missing" and reason not in ("no-shot", "no-blob"):
                        continue
                    if mode == "stale" and reason in ("no-shot",):
                        continue
                    # Skip a row that has already failed repeatedly, until its
                    # retry window opens. Counted separately so "we are not trying"
                    # never looks like "we tried and it worked".
                    _fails = int((src.get("screenshotFailures") or 0))
                    if _fails >= SCREENSHOT_FAIL_LATCH:
                        _last = str(src.get("screenshotLastFailedAt") or "")
                        _retry_at = (datetime.now(timezone.utc)
                                     - timedelta(days=SCREENSHOT_RETRY_DAYS)).isoformat()
                        if _last and _last > _retry_at:
                            counts["latched"] = counts.get("latched", 0) + 1
                            continue
                    counts[reason] += 1
                    todo.append((rid, url, key))

                # CAPTURE IN ONE BATCH (2026-12-18): one browser, several pages
                # at a time (screenshot_parallel), results handled as each page
                # finishes. Was one Python + one Chromium per row, ~16 s each.
                if not todo:
                    continue
                queued += len(todo)
                from input.pipeline.screenshot_pipeline import capture_and_store_many
                _set_source = db_lib.sql(
                    f"UPDATE {table} SET data = json_set(data, '$._source', json(?)) WHERE id = ?",
                    f"UPDATE {table} SET data = jsonb_set(data, '{{_source}}', %s::jsonb) "
                    f"WHERE id = %s")
                shots = capture_and_store_many([(u, k) for _, u, k in todo], MEDIA_DB_PATH)
                try:
                    for n, shot_url in shots:
                        rid, url, key = todo[n]
                        # Cancel is honoured between pages; closing the batch
                        # kills its browser.
                        if jobs_lib.is_cancel_requested(conn, job["id"]):
                            counts["cancelled"] = True
                            print("[SCREENSHOT-REFRESH] cancel requested — stopping "
                                  f"after {counts['captured']} capture(s)")
                            return counts
                        # Only `_source`, read fresh: the capture and the latch
                        # write nothing else (docs/postgres-optimization-log.md F6).
                        _full = conn.execute(db_lib.sql(
                            f"SELECT json_extract(data, '$._source') FROM {table} WHERE id = ?",
                            f"SELECT data->'_source' FROM {table} WHERE id = %s"),
                            (rid,)).fetchone()
                        try:
                            _s = (json.loads(_full[0]) if isinstance(_full[0], str)
                                  else _full[0]) if _full else None
                        except Exception:
                            _s = None
                        if not isinstance(_s, dict):
                            counts["skipped"] += 1
                            continue
                        _src = _s
                        if not shot_url:
                            # Judged by what the capture REPORTS: the blob key is
                            # derived from the url, so a failed recapture of a row
                            # that had a shot still shows the old URL (2026-11-30:
                            # 100 failed recaptures reported as "captured 100").
                            counts["failed"] += 1
                            # LATCH IT, with an expiry: the same 45 rows failed six
                            # nights running (2026-08-14) and would eat half of every
                            # nightly budget; SCREENSHOT_RETRY_DAYS later the row is
                            # eligible again, so a site that starts working is
                            # picked up without anyone clearing a flag.
                            _src["screenshotFailures"] = int(_src.get("screenshotFailures") or 0) + 1
                            _src["screenshotLastFailedAt"] = datetime.now(timezone.utc).isoformat()
                            conn.execute(_set_source, (json.dumps(_src), rid))
                            conn.commit()
                            continue
                        counts["captured"] += 1
                        print(f"[SCREENSHOT] stored blob: {shot_url}")
                        # Recovered: clear the latch so the counter cannot creep up
                        # over years of unrelated misses and retire a working page.
                        changed = _src.get("pageScreenshot") != shot_url
                        _src["pageScreenshot"] = shot_url
                        if _src.pop("screenshotFailures", None) is not None:
                            _src.pop("screenshotLastFailedAt", None)
                            changed = True
                        if changed:
                            conn.execute(_set_source, (json.dumps(_src), rid))
                            conn.commit()
                finally:
                    shots.close()
        media.close()
        return counts

    summary = await asyncio.to_thread(_run)
    print(f"[SCREENSHOT-REFRESH] {summary}")
    return summary


jobs_lib.register_handler("screenshot_refresh", _handle_screenshot_refresh_job)


async def _handle_semrush_ranks_refresh_job(job: dict) -> dict:
    """Re-import the newest SEMrush Rank export (input/ ∪ ~/Downloads) and re-stamp
    every domain's semrush_rank from it. The export is MANUAL (no SEMrush API at
    our tier — see docs/semrush-harvest-scheduling.md), so this re-imports whatever
    fresh file the admin dropped; it never downloads. Idempotent (import is delete-
    and-replace per region). Schedulable weekly/monthly — not time-critical.
    Optional params: region (override the filename-detected region)."""
    params = job.get("params") or {}
    region = params.get("region")

    def _run():
        from input.pipeline import semrush_ranks, domains_lib
        path = semrush_ranks.find_newest_ranks_file()
        if not path:
            return {"imported": False, "reason": "no SEMrush ranks file in input/ or ~/Downloads"}
        with _db() as conn:
            imp = semrush_ranks.import_ranks_file(conn, path, region=region)
            ref = domains_lib.refresh_all_semrush_ranks(conn, region=imp["region"])
        return {"imported": True, **imp, **ref}

    summary = await asyncio.to_thread(_run)
    print(f"[SEMRUSH-RANKS] {summary}")
    return summary


jobs_lib.register_handler("semrush_ranks_refresh", _handle_semrush_ranks_refresh_job)


async def _handle_realrank_research_job(job: dict) -> dict:
    """RealRank: research ONE product across the named expert reviews + owner ratings and
    write the attributed brief (docs/RealRank/realrank_research.py).

    Long and costly — 8 SERP calls + 8 unblocker fetches + one research call with web search
    — which is why it belongs here rather than in a request: the run is tracked, tailable via
    the per-job log, and cooperatively cancellable between sources.

    Params: product (required) — the product NAME, the identity, not a search string
    (§3.1, same rule as --dish). Optional out_stem to override the output path. Optional
    owner_sources — a JSON list of ADDITIONAL retailer histograms to pool with Amazon's,
    [{"source":"bestbuy","histogram":[5,4,3,2,1 counts],"total":n}] — how a retailer we
    can't fetch (Best Buy blocks our unblocker) gets its ratings into the score.
    """
    params = job.get("params") or {}
    product = (params.get("product") or "").strip()
    if not product:
        raise ValueError("realrank_research requires params.product")
    extra = params.get("owner_sources") or None
    if isinstance(extra, str):          # --param arrives as a string from the CLI
        extra = json.loads(extra)
    job_id = job["id"]
    print(f"[REALRANK] {product}")

    def _should_cancel():
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    product_id = (params.get("product_id") or "").strip()

    def _run():
        sys.path.insert(0, str(Path(__file__).resolve().parent / "docs" / "RealRank"))
        import realrank_research as rr
        rec = rr.research_product(product, out_stem=params.get("out_stem") or None,
                                  should_cancel=_should_cancel,
                                  extra_owner_sources=extra,
                                  brand=params.get("brand", ""),
                                  asin=params.get("asin", ""))
        summary = rr.job_summary(rec)
        # Attach to the catalog row when the run was launched FROM a product. Storing the
        # analysis is the point — the files are a by-product. Failure here must not lose
        # the run: the record is already on disk, so we report and carry on.
        if product_id:
            try:
                from intake.products import catalog_store
                realrank, realstory = rr.to_product_blocks(rec, job_id=job_id)
                with _db() as conn:
                    saved = catalog_store.set_realrank(conn, product_id, realrank)
                    if saved:
                        saved = catalog_store.set_realstory(conn, product_id, realstory)
                summary["attached_to"] = product_id if saved else None
                if not saved:
                    print(f"[REALRANK] product {product_id} not found — analysis kept on disk only")
            except Exception as e:
                summary["attach_error"] = str(e)
                print(f"[REALRANK] attach to {product_id} failed: {e}")
        return summary

    try:
        summary = await asyncio.to_thread(_run)
    except KeyboardInterrupt as e:      # raised by research_product's cancel checkpoint
        raise jobs_lib.JobCancelled(str(e)) from e
    print(f"[REALRANK] {summary}")
    return summary


jobs_lib.register_handler("realrank_research", _handle_realrank_research_job)


# How deep the widget-measurement pass reaches into the Wilson-ordered cohort
# (curator calibration, 2026-09-05). Shortlist (keep_top_n) stays separate.
MEASURE_TOP_N = 30


def _collection_refresh_sync(name: str, job_id: int, _should_cancel) -> dict:
    """The collection_refresh job's body as a plain function — search the pool's
    lines, replace candidates, off-class screen, widget histograms → RealRank,
    shortlist. Shared by the job handler and the curated run's INLINE pool step
    (2026-09-14) so there is ONE way a pool gets refreshed."""
    from intake.products import collections_store as cst, amazon_rainforest as ep, amazon_widget as aw
    sys.path.insert(0, str(Path(__file__).resolve().parent / "docs" / "RealRank"))
    from realrank_index import realrank_index, polarization
    with _db() as conn:
        coll = cst.get_collection(conn, name)
    if not coll:
        raise ValueError(f"collection {name!r} not found")

    # SEARCH LINES (2026-09-09, the dish model): each row is its own
    # Amazon search at its own page count; results union and dedupe by
    # ASIN, each candidate remembering which lines surfaced it (the seat
    # reservation reads that). One quoted phrase runs thin and Amazon pads
    # the page — "alpine cookbooks" came back with ten Filipino cookbooks.
    rows = cst.rows_of(coll)
    if not rows:
        raise ValueError(f"collection {name!r} has no search line")
    by_asin: dict = {}
    credits = {}
    for qi, row in enumerate(rows, 1):
        url = cst.row_search_url(row["q"])
        pages = int(row.get("n") or coll.get("pages") or 1)
        print(f"[COLLECTION] [LINE {qi}/{len(rows)}] {row['q']!r} pages={pages} -> {url}")
        res = ep.search_url(url, pages=pages)
        for w in (res.get("warnings") or []):
            print(f"[COLLECTION] warning: {w}")
        if not res.get("ok"):
            raise ValueError(f"search failed for line {row['q']!r}: {res.get('error')}")
        credits = res.get("credits") or credits
        added = merged = 0
        for it in res["items"]:
            asin = (it.get("asin") or "").strip().upper()
            if not asin:
                continue
            prior = by_asin.get(asin)
            if prior is None:
                it["_queries"] = [row["q"]]
                by_asin[asin] = it
                added += 1
            else:
                prior.setdefault("_queries", []).append(row["q"])
                p_new, p_old = it.get("position"), prior.get("position")
                if p_new is not None and (p_old is None or p_new < p_old):
                    prior["position"] = p_new
                if len(it.get("title") or "") > len(prior.get("title") or ""):
                    prior["title"] = it["title"]
                merged += 1
        print(f"[COLLECTION]     -> {added} new, {merged} merged with prior lines")
    items = list(by_asin.values())
    print(f"[COLLECTION] {len(items)} unique ASINs across {len(rows)} line(s)")
    res = {"credits": credits}
    with _db() as conn:
        cst.replace_candidates(conn, name, items)
    # OFF-CLASS SCREEN before anything is measured or ranked (2026-09-09,
    # Alpine Cookbooks: Amazon padded the quoted search with Filipino
    # cookbooks that out-RealRanked the real ones). One haiku call; the
    # excluded rows are skipped by the measure below and by the book run.
    try:
        _scr = _screen_offclass_sync(name)
        if _scr.get("excluded"):
            print(f"[COLLECTION] off-class screen excluded {len(_scr['excluded'])}: "
                  + ", ".join(f"{o['asin']} ({o['reason']})" for o in _scr["excluded"][:8]))
    except Exception as e:
        print(f"[COLLECTION] off-class screen skipped: {type(e).__name__}: {e}")
    with _db() as conn:
        cohort = cst.list_candidates(conn, name)
    # Measure the Wilson top-30 — wide enough that RealRank rescoring can't
    # promote anything from below it into a top-10 pool, narrow enough to
    # go easy on the undocumented widget endpoint. The shortlist flag stays
    # top-keep_top_n by Wilson.
    screen = [c for c in cohort if c.get("wilson_score") and not c.get("excluded")
              ][:MEASURE_TOP_N]
    # Shortlist with RESERVED SEATS per search line (a floor, not a cap —
    # the dish refresh's seating, so a thinly-rated line still seats its
    # own best candidates against a well-rated neighbour class).
    _target = int(coll.get("keep_top_n") or 10)
    shortlist = cst.pool_shortlist(screen, rows, _target)
    _res = {r["q"]: r["keep"] for r in rows if r.get("keep")}
    if _res:
        print("[COLLECTION] reserved seats: "
              + ", ".join(f"{q!r}={k}" for q, k in _res.items())
              + f" | open={max(0, _target - sum(_res.values()))} of {_target}")
    print(f"[COLLECTION] {len(items)} candidates kept "
          f"(credits {res.get('credits')}) — measuring Wilson top {len(screen)}, "
          f"shortlisting top {len(shortlist)}")
    screened, failed = 0, 0
    for c in screen:
        if _should_cancel():
            raise KeyboardInterrupt("cancelled during screening")
        # Pacing: 0.4s back-to-back drew a widget throttle (25 straight
        # failures, measured 2026-09-05) — batch job, a second is free.
        time.sleep(1.0)
        h = aw.rating_histogram(c["asin"])
        if not h.get("ok") or not h.get("histogram"):
            failed += 1
            print(f"[COLLECTION]   {c['asin']} histogram unavailable: {h.get('error')}")
            continue
        score = round(realrank_index(h["histogram"], h["ratings_total"]), 1)
        pol = (polarization(h["histogram"]) or {}).get("label") or ""
        with _db() as conn:
            cst.set_screen_result(conn, name, c["asin"], histogram=h["histogram"],
                                  realrank_score=score, polarization=pol,
                                  selected=c["asin"] in shortlist)
        screened += 1
        print(f"[COLLECTION]   {c['asin']} wilson {c['wilson_score']} -> real {score}"
              f"{' (' + pol + ')' if pol else ''}"
              + ("" if c["asin"] in shortlist else "  (measured, not shortlisted)"))
    # Every histogram failing is systemic (throttled/endpoint moved), not a bad candidate.
    if screen and failed == len(screen):
        raise ValueError(f"all {failed} histogram fetches failed — widget may be blocked "
                         f"or its endpoint moved; not publishing an unscored shortlist")
    with _db() as conn:
        conn.execute("UPDATE product_collections SET last_job_id = ? WHERE name = ?",
                     (job_id, name))
        conn.commit()
    return {"collection": name, "candidates": len(items), "screened": screened,
            "histogram_failures": failed, "credits": res.get("credits")}


async def _handle_collection_refresh_job(job: dict) -> dict:
    """Run a product collection: the saved Amazon search URL -> the cohort -> a screened
    shortlist (intake/products/collections_store).

    Stage 1 — EasyParser SEARCH on the URL (1 credit per page). Every ASIN returned is KEPT,
    each with a Wilson screen computed from its average and count. Stage 2 — the Wilson
    top-30 get a real star histogram from the free Amazon widget and a RealRank score
    (curator, 2026-09-05: batch system, free widget — but "ordered first by wilson with a
    limit of top 30 you wouldn't miss any that mattered": Wilson is a conservative lower
    bound, so nothing below its top-30 can rescore into a top-10 pool; measuring past 30
    is pure endpoint traffic). `keep_top_n` still sizes the SHORTLIST (`selected=1`, who
    reaches the bake-off); measurement covers three times that.

    Params: collection (required, the name — identity, never the URL off argv).
    """
    # 2026-09-04: Amazon search back on Traject Data's Rainforest (EasyParser retired
    # — account unmanageable). amazon_rainforest.search_url keeps the same contract.
    from intake.products import collections_store as cst, amazon_rainforest as ep, amazon_widget as aw
    params = job.get("params") or {}
    name = (params.get("collection") or "").strip()
    if not name:
        raise ValueError("collection_refresh requires params.collection")
    job_id = job["id"]

    def _should_cancel():
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    def _run():
        return _collection_refresh_sync(name, job_id, _should_cancel)

    try:
        summary = await asyncio.to_thread(_run)
    except KeyboardInterrupt as e:
        raise jobs_lib.JobCancelled(str(e)) from e
    print(f"[COLLECTION] {summary}")
    return summary


jobs_lib.register_handler("collection_refresh", _handle_collection_refresh_job)


# ---------------------------------------------------------------------------
#  Acquisition ledger + technique registry (docs/acquisition-ledger.md, phase 2)
# ---------------------------------------------------------------------------
async def _handle_acquisition_report_job(job: dict) -> dict:
    """`python -m jobs run acquisition_report [--days N] [--domain host]`:
    per technique and per domain, attempts / ok / usable / saved / cost /
    cost-per-usable / latency over the window. The BEFORE measurement the
    ladder carve is judged against; phase 4 derives the policy from it."""
    from input.pipeline import acquisition as acq
    params = job.get("params") or {}
    days = int(params.get("days") or 90)
    domain = (params.get("domain") or params.get("host") or "").strip() or None
    with _db() as conn:
        rep = acq.report(conn, days=days, domain=domain)
    acq.print_report(rep)
    return {"days": days, "domain": domain,
            "techniques": [{k: d[k] for k in ("technique", "n", "ok_rate", "usable_rate", "saved_n",
                                              "cost", "cost_per_usable", "ms")} for d in rep["by_technique"]],
            "domains": len({d["domain"] for d in rep["by_domain"]})}


jobs_lib.register_handler("acquisition_report", _handle_acquisition_report_job)


@app.get("/acquisition/techniques")
def acquisition_techniques_endpoint():
    """The registry: one row per technique, text seeded from
    docs/acquisition-techniques.md (an admin edit in place wins over a reseed)."""
    from input.pipeline import acquisition as acq
    with _db() as conn:
        return acq.list_techniques(conn)


@app.put("/acquisition/techniques/{key}")
async def acquisition_technique_update_endpoint(key: str, request: Request):
    from input.pipeline import acquisition as acq
    body = await request.json()
    with _db() as conn:
        ok = acq.update_technique(conn, key, body if isinstance(body, dict) else {})
        if not ok:
            raise HTTPException(status_code=404, detail="Technique not found or nothing to change.")
        return next(t for t in acq.list_techniques(conn) if t["key"] == key)


@app.get("/acquisition/report")
def acquisition_report_endpoint(days: int = 90, domain: str = ""):
    """Ledger stats for the System → Acquisition page and the domain form's
    Acquisition panel (`domain=` narrows to one publisher)."""
    from input.pipeline import acquisition as acq
    with _db() as conn:
        return acq.report(conn, days=max(1, min(int(days), 365)), domain=domain or None)


@app.get("/acquisition/attempts")
def acquisition_attempts_endpoint(domain: str = "", limit: int = 50):
    """Recent attempt rows for one publisher — what the domain form lists."""
    from input.pipeline import acquisition as acq
    with _db() as conn:
        acq.ensure_tables(conn)
        cur = conn.execute(
            "SELECT ts, job_id, run_kind, url_normalized, technique, rung, ok, reason, detail, "
            "status_code, bytes, ms, cost_units, gate, gate_score, usable, saved FROM acquisition_attempts "
            "WHERE domain = ? ORDER BY id DESC LIMIT ?", (acq._host(domain), max(1, min(int(limit), 500))))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


async def _handle_curated_collection_run_job(job: dict) -> dict:
    """The review-sourced selection run: a product CLASS -> the expert reviews -> ranked,
    evidenced picks -> catalog product records.

    The sibling of `collection_refresh`. That one starts from a saved Amazon search URL and
    screens the cohort on owner ratings; this one starts from a class name and the reviews the
    named authorities published, then verifies those picks against our own data. Both end in
    products, which is the point of having two — expert consensus and owner arithmetic
    disagree usefully and neither is folded into the other.

    Long and costly — ~8 SERP + ~8 unblocker fetches + one research call, minutes — so it
    belongs here: tracked, tailable, cancellable between stages.

    Params: collection (required, the NAME — identity, never the class string off argv;
    §3.1, the --dish rule). Optional refresh to re-fetch the cached source documents.
    """
    from intake.products import curated_collections as ccs
    from intake.products.curate import pipeline, to_products
    params = job.get("params") or {}
    name = (params.get("collection") or "").strip()
    if not name:
        raise ValueError("curated_collection_run requires params.collection")
    job_id = job["id"]

    def _should_cancel():
        try:
            with db_connect(DB_PATH, timeout=5) as conn:
                return jobs_lib.is_cancel_requested(conn, job_id)
        except Exception:
            return False

    def _run():
        with _db() as conn:
            coll = ccs.get_collection(conn, name)
        if not coll:
            raise ValueError(f"curated collection {name!r} not found")
        pclass = coll["product_class"]
        cats = coll.get("categories") or []
        mode = (coll.get("source_mode") or "authorities").strip() or "authorities"
        print(f"[CURATE] {name} -> {pclass}"
              + (f" (amazon_pool ← {coll.get('pool_collection')})"
                 if mode == "amazon_pool" else ""))

        # AMAZON OWNER REVIEWS as a standard source (curator, 2026-09-14) — the pool
        # runs INSIDE this job rather than as a separate process: link (or create) the
        # class's search pool, refresh it when stale, then supply its listings as one
        # "Amazon (owner reviews)" document. The pool/curated split is flagged for a
        # rethink; this is the bridge.
        amazon_owners = bool(coll.get("amazon_owners")) and mode == "authorities"
        pool = (coll.get("pool_collection") or "").strip()
        if amazon_owners:
            from intake.products import collections_store as cst
            from input.pipeline import system_config as _cfg
            ttl_days = int(_cfg.get_setting("amazon_pool_ttl_days", 7))
            with _db() as conn:
                if not pool:
                    pool = name
                    if not cst.get_collection(conn, pool):
                        cst.create_collection(conn, {
                            "name": pool,
                            "query_rows": [{"q": pclass, "n": None, "keep": None}],
                            "notes": f"auto-created by curated run {name!r} — Amazon owner "
                                     f"reviews, inline pool"})
                        print(f"[CURATE] Amazon owner reviews: created pool {pool!r} "
                              f"with search line {pclass!r}")
                    ccs.update_collection(conn, name, {"pool_collection": pool})
                prow = cst.get_collection(conn, pool)
            age_days = None
            if prow and prow.get("last_run_at"):
                try:
                    age_days = (datetime.now(timezone.utc)
                                - datetime.fromisoformat(prow["last_run_at"])).days
                except Exception:
                    age_days = None
            if params.get("refresh") or age_days is None or age_days >= ttl_days:
                print(f"[CURATE] Amazon owner reviews: refreshing pool {pool!r} inline "
                      f"({'never run' if age_days is None else f'{age_days} day(s) old'})")
                _collection_refresh_sync(pool, job_id, _should_cancel)
            else:
                print(f"[CURATE] Amazon owner reviews: pool {pool!r} is {age_days} day(s) old "
                      f"— reused (TTL {ttl_days}; pass refresh to redo)")

        out = pipeline.run(pclass, cats, refresh=bool(params.get("refresh")),
                           reuse_raw=str(params.get("reuse_raw") or "").lower() in ("1", "true", "yes"),
                           amazon_owners=amazon_owners, amazon_pool=pool,
                           use_network=bool(coll.get("use_network", 1)),
                           terms=coll.get("search_terms") or [],
                           editors_choice=coll.get("editors_choice") or "",
                           class_criteria=coll.get("class_criteria") or "",
                           source_mode=mode,
                           pool_collection=coll.get("pool_collection") or "",
                           should_cancel=_should_cancel)
        record, report, brief_text = out["record"], out["report"], out["brief_text"]

        picks = pipeline.picks_from(record)
        with _db() as conn:
            ccs.replace_picks(conn, name, picks)
            ccs.set_run_result(conn, name, record=record, report=report,
                               brief_text=brief_text, job_id=job_id, pick_count=len(picks))
            stored = [p for p in ccs.list_picks(conn, name) if not p.get("excluded")]

        if _should_cancel():
            raise KeyboardInterrupt("cancelled before materializing products")

        # The deliverable. Failure here must not lose the run — the brief and its picks are
        # already stored, so we report and carry on rather than raising over the top of them.
        print(f"[CURATE] materializing {len(stored)} placements into product records…")
        try:
            with _db() as conn:
                def _link(slot, pid, action):
                    ccs.set_pick_product(conn, name, slot, pid, action)
                summary = to_products.materialize(
                    conn, collection=name, product_class=pclass, picks=stored,
                    job_id=job_id, on_result=_link)
        except Exception as e:
            print(f"[CURATE] materialization failed: {e}")
            summary = {"materialize_error": str(e)}

        # Report what each number IS. The first cut labelled the verified-pick count
        # "sources", which read as "3 of 8 publishers answered" when it meant "3 picks had
        # their listing confirmed" — the summary is what a curator sees without opening a log.
        # SOURCE ACCOUNTING in the log, not just byte counts: what each authority's page
        # actually contained (per the model's reading of it) and whether it was usable.
        # This is how "why does Serious Eats get cited every time" is answered from the
        # log — the others often answered with an off-topic page or not at all.
        srep = (out.get("sources") or {}).get("report") or []
        if srep:
            print("[CURATE] source accounting:")
            for r in srep:
                if r.get("error"):
                    print(f"[CURATE]   {r['source']:<24} FAILED — {r['error']}")
                else:
                    used = ("used" if r.get("used_in_ranking") else "not used") \
                        if "used_in_ranking" in r else "?"
                    covers = r.get("page_covers") or r.get("page_title") or ""
                    print(f"[CURATE]   {r['source']:<24} {r.get('relevance') or '?':<13} "
                          f"{used:<9} | {covers}")
        summary.update({"collection": name, "product_class": pclass,
                        "categories": cats, "picks": len(picks),
                        "source_report": srep,
                        "sources_retrieved": len((out.get("sources") or {}).get("retrieved") or []),
                        "sources_missing": (out.get("sources") or {}).get("missing") or [],
                        "identity_verified": len(report.get("verified") or []),
                        "identity_rejected": len(report.get("rejected") or []),
                        "asins_recovered": len(report.get("filled") or []),
                        "owner_scored": len(report.get("scored") or []),
                        "brief_chars": len(brief_text)})
        return summary

    try:
        summary = await asyncio.to_thread(_run)
    except KeyboardInterrupt as e:
        raise jobs_lib.JobCancelled(str(e)) from e
    except Exception as e:
        # A failed run leaves a record on the collection, not just a job row: the editor is
        # where the curator looks, and "nothing happened" is the worst thing it can say.
        try:
            with _db() as conn:
                from intake.products import curated_collections as _ccs
                _ccs.set_run_error(conn, name, str(e), job_id)
        except Exception:
            pass
        raise
    print(f"[CURATE] {summary}")
    return summary


jobs_lib.register_handler("curated_collection_run", _handle_curated_collection_run_job)


async def _handle_review_ingest_job(job: dict) -> dict:
    """Ingest one captured review page (bookmarklet or paste) into the review store.

    This used to run inline in POST /extract-review, which made it the ONE ingestion path
    with no job behind it: ~30s of LLM time with no tracked record, nothing to find in the
    job list afterwards, and no retry. Four silent truncation failures on 2026-07-27 were
    only recoverable from the raw stdout log. Now it's a job like everything else.

    Params: markdown (required), url, captured_at.
    """
    from intake.products import review_sources
    params = job.get("params") or {}
    md = params.get("markdown") or ""
    url = (params.get("url") or "").strip()
    if not md.strip():
        raise ValueError("review_ingest requires params.markdown")
    print(f"[REVIEW-INGEST] {url or '(no url)'} — {len(md)} chars")

    def _run():
        with _db() as conn:
            return review_sources.ingest_review(
                conn, md, url=url, captured_at=params.get("captured_at") or "")

    review = await asyncio.to_thread(_run)
    summary = {"review_id": review.get("review_id"), "reviewer": review.get("reviewer", ""),
               "title": review.get("title", ""), "url": url,
               "product_count": len(review.get("products") or [])}
    print(f"[REVIEW-INGEST] {summary}")
    return summary


jobs_lib.register_handler("review_ingest", _handle_review_ingest_job)


async def _handle_review_ingest_url_job(job: dict) -> dict:
    """Fetch ONE review URL through the unblocker and ingest it — the finder's
    'Fetch selected' as a REAL job (2026-09-04: the multi-select used to run
    each fetch inside the HTTP request, invisible to the jobs list and blocking
    a server worker for tens of unblocker-seconds per URL)."""
    params = job.get("params") or {}
    url = (params.get("url") or "").strip()
    if not url:
        raise ValueError("review_ingest_url requires params.url")

    def _run():
        from intake.products import review_finder
        with _db() as conn:
            return review_finder.ingest_url(conn, url)
    return await asyncio.to_thread(_run)


jobs_lib.register_handler("review_ingest_url", _handle_review_ingest_url_job)


async def _handle_domain_scoring_job(job: dict) -> dict:
    """System-wide domain scoring: refit ONE global PA~DA quadratic over the whole
    corpus (every dish cohort point + every publisher member), then rescore every
    publisher member's rank_score against it (paywall-remapped PA → OU/power blend,
    percentiled system-wide). Replaces raw-PA ranking with a cross-publisher-
    comparable authority score. Schedulable (the corpus drifts slowly — weekly).
    See input/pipeline/domain_scoring.py + docs/domain-scoring.md."""
    def _run():
        from input.pipeline import domain_scoring
        from input.pipeline.config import POWER_BLEND_WEIGHT
        with _db() as conn:
            return domain_scoring.recompute_and_rescore(conn, weight=POWER_BLEND_WEIGHT)

    summary = await asyncio.to_thread(_run)
    fit = summary.get("fit") or {}
    print(f"[DOMAIN-SCORING] fit used={fit.get('used')} n={fit.get('n')} "
          f"coeffs={fit.get('coefficients')} paywall_cal={fit.get('n_paywall_calibrated')} "
          f"| rescored {summary.get('members_rescored')} members "
          f"across {summary.get('collections')} collections")
    return summary


jobs_lib.register_handler("domain_scoring", _handle_domain_scoring_job)


async def _handle_paid_pa_calibration_job(job: dict) -> dict:
    """Recompute the per-publisher paywall PA-remap calibration.

    WHY THIS IS A JOB. Gated publishers' recipe PAGES are link-starved (paywall →
    few backlinks → low Moz PA) while their DOMAIN authority stays high, so OU
    reads them as under-performing and the selector drops them. The fix is a
    per-publisher shift-and-scale of PA onto its free-equivalent, calibrated from
    the publisher's own PA distribution against matched-DA free publishers. That
    calibration is a SNAPSHOT of two moving distributions: PA drifts as links
    accrue, and the free baseline moves as the corpus grows. Left alone it goes
    stale silently — as it did between 2026-06-23 and 2026-08-09, when all four
    stored calibrations were seven weeks old and nobody noticed, because a stale
    remap fails quietly by mis-ranking rather than by erroring.

    WHAT IT DOES, per domain flagged `paywall=1` in the domains master:
      1. resolve that publisher's recipe-page PA samples — ingested corpus rows
         first, then already-harvested collection_members (both free)
      2. compute its PA mean + spread (mu_paid, sigma_paid)
      3. find the matched-DA FREE reference (free publishers within +/-8 DA) for
         mu_free, sigma_free — paywall-flagged hosts are excluded from that
         baseline so a gated publisher never calibrates against itself
      4. floor sigma_paid at 0.5 x sigma_free, capping the slope at 2.0
      5. require n >= 15 samples, else refuse and report why
      6. persist mu/sigma/n + the free reference onto the domains row
    Scoring then applies `adjusted_PA = max(pa, mu_free + (pa - mu_paid) *
    (sigma_free/sigma_paid))` — one-directional, so a publisher already above the
    free line (NYT) is untouched.

    SPEND. `harvest_missing` (default FALSE) controls the live SERP+Moz fallback
    for publishers with too few local samples. It is off deliberately: this runs
    unattended, and a scheduled job must never surprise-spend. Turn it on per-run
    from the params if a newly-flagged publisher has no corpus footprint yet.

    The result carries a per-domain `results` list including the REASON a
    publisher was skipped (too_few_samples / no_data / no_free_reference), so the
    Job Monitor shows why coverage failed to grow rather than just a count.
    See memory/project_paid_pa_calibration.

    REWIRED 2026-08-12 to pa_gap_v1 (input/pipeline/paywall_calibration.py). The
    docstring above describes the SUPERSEDED shift-and-scale method, which this
    job used to run monthly; leaving it wired would have resurrected the old
    pa_cal_* remap on the next scheduled tick and re-introduced the impossible
    scores it produced. The current method instead measures the PA gap against
    free peers at matched DA and converts it to a DA haircut, gated on effect
    size and peer-window stability, then re-stamps every affected recipe row so
    the stored adjustment tracks the new calibration.

    No SERP/Moz spend at all — the corpus is the sample — so `harvest_missing`
    no longer applies and is ignored.
    """
    p = job.get("params") or {}
    dry_run = bool(p.get("dry_run"))

    def _run():
        from input.pipeline import paywall_calibration
        with _db() as conn:
            return paywall_calibration.calibrate(conn, persist=not dry_run)

    summary = await asyncio.to_thread(_run)
    skipped = [f"{r.get('domain')}({r.get('status')})"
               for r in summary.get("results", [])
               if r.get("status") != "adjusted"]
    print(f"[PAYWALL-CAL] method={summary.get('method')} "
          f"flagged={summary.get('flagged')} adjusted={summary.get('adjusted')} "
          f"corpus={summary.get('corpus_rows')} free={summary.get('free_rows')} "
          f"restamped={summary.get('restamped')}{'  DRY RUN' if dry_run else ''}")
    if skipped:
        print(f"[PAYWALL-CAL] not adjusted: {', '.join(skipped)}")
    return summary


jobs_lib.register_handler("paywall_calibration", _handle_paid_pa_calibration_job)
# The pre-2026-08-12 job type, kept registered so historical `jobs` rows and any
# job queued under the old name still resolve to a handler. The name said "PA"
# but the job now discounts DA — renaming without this alias would turn a
# re-run of an old row into an unhandled-type failure.
jobs_lib.register_handler("paid_pa_calibration", _handle_paid_pa_calibration_job)


def _size_face(size):
    """Coerce a size value to a plain display string. `_cook` equipment sizes are
    measurement DICTS ({imperial, metric, convertible}); the top-level `equipment.size`
    (Tool.size: Optional[str]) MUST be a string, else a raw dict leaks into the recipe
    and serializes as "{'imperial': …}". Prefer the imperial face (source of truth)."""
    if isinstance(size, dict):
        return (str(size.get("imperial") or size.get("metric") or "")).strip() or None
    if isinstance(size, str):
        return size.strip() or None
    return None


def _recipe_equipment_from_cook(cook_equipment) -> list:
    """Mirror the cook-rework's inferred tools (`_cook.equipment`: id/name/size) into
    the recipe's top-level schema `equipment` (HowToTool). Makes the tools REAL recipe
    data — the recipe editor shows them AND the product-commerce match keys off them
    (equipment -> product_class; `size` is the class grain, e.g. "Saucepans (2 qt)").
    Carries `size` (coerced to the imperial-face STRING) when present. Deduped by name."""
    # Guard against a stringified list (would char-explode into single-letter
    # HowToTools, deduped — see enrich.equipment.derive_equipment for the same fix).
    if isinstance(cook_equipment, str):
        try:
            cook_equipment = json.loads(cook_equipment)
        except Exception:
            cook_equipment = []
    if not isinstance(cook_equipment, list):
        cook_equipment = []
    out, seen = [], set()
    for e in cook_equipment:
        name = ((e.get("name") if isinstance(e, dict) else getattr(e, "name", None)) or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        item = {"@type": "HowToTool", "name": name}
        size = _size_face(e.get("size") if isinstance(e, dict) else getattr(e, "size", None))
        if size:
            item["size"] = size
        out.append(item)
    return out


def _ensure_equipment(recipe: dict, *, path_used: str = "") -> None:
    """Guarantee a top-level `equipment` list on an extracted recipe, in place. The
    JSON-LD fast lane (`jsonld_to_recipe`) emits NO equipment (JSON-LD rarely lists
    tools), and the enrich() `do_equipment` fallback is skipped on the legacy extract
    path (_USE_ENRICHMENT_API off), so a fast-lane recipe would reach the form with no
    equipment (the shrimp-creole bug). Derive it here when empty. Markdown-LLM extracts
    already carry it (their prompt derives it) -> no-op. Best-effort; never raises."""
    if not recipe or (recipe.get("equipment") or []):
        return
    try:
        from enrich.equipment import derive_equipment
        eq = derive_equipment(recipe)
        if eq:
            recipe["equipment"] = eq
            print(f"[EXTRACT] equipment derived ({len(eq)} tools)"
                  + (f" [{path_used} had none]" if path_used else ""))
    except Exception as e:
        print(f"[EXTRACT] equipment derive failed: {type(e).__name__}: {e}")


def _finalize_extract_recipe(recipe, *, url_norm=None, usage_log=None,
                             progress_token: str = "") -> None:
    """The per-recipe enrichment triplet every extract endpoint runs AFTER the extract
    cache write: cookbook chapter + Moz PA/DA/OU scoring + dish identity card. Converges
    the identical block that was copy-pasted across extract-from-{image,pdf,markdown}
    (each step idempotent / best-effort). Equipment is deliberately NOT here — it runs
    BEFORE the cache write (see _ensure_equipment) so a fast-lane recipe's derived tools
    are cached; chapter/moz/identity intentionally re-stamp per serve as before.

    PARALLEL since 2026-09-03 (the bookmarklet-wait session): the three attaches are
    independent (two small LLM calls + one Moz HTTP call) and ran back to back —
    ~7s serial, ~5s of it identity. Each runs under contextvars.copy_context() so
    the llm gateway's buffered-journal contextvars survive the thread hop; the
    per-attach usage_log appends are GIL-atomic list.append calls."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    import extract_progress as _ep
    _ep.update(progress_token, "finalizing", 0.82)
    jobs = [
        (lambda: _attach_chapter(recipe, usage_log=usage_log)),
        (lambda: _attach_moz_scoring(recipe, url_norm)),
        (lambda: _attach_identity_card(recipe, usage_log=usage_log)),
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(contextvars.copy_context().run, fn) for fn in jobs]
        for f in futs:
            try:
                f.result()
            except Exception as e:  # each step was already best-effort when serial
                print(f"[FINALIZE] attach step failed (non-fatal): {e}")
    _ep.update(progress_token, "finalizing", 0.97)


# A BCC self-permalink — our own page, nothing to screenshot.
_SELF_PERMALINK_RE = re.compile(
    r"/r/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _stored_screenshot_url(url_norm: str) -> Optional[str]:
    """`/screenshot/<id>` if a blob for this URL is ALREADY in media.db, else None.

    The id is a deterministic hash of url_normalized, so existence is a cheap
    lookup with no capture. Three callers need exactly this question: the capture
    helper (so a URL we already shot is never re-shot), the /screenshot-status
    poll the form uses while a deferred capture runs, and the save backstop.
    """
    if not url_norm:
        return None
    try:
        from input.pipeline.screenshot_pipeline import screenshot_id_for, read_screenshot_blob
        sid = screenshot_id_for(url_norm)
        if read_screenshot_blob(MEDIA_DB_PATH, sid):
            return f"/screenshot/{sid}"
    except Exception:
        pass
    return None


def _attach_page_screenshot(recipe, url: str, url_norm: str, timings=None,
                            *, force: bool = False, defer: bool = False) -> bool | None:
    """Capture the source page and stamp `_source.pageScreenshot`.

    Returns True when THIS call stored a fresh capture, False when it tried and
    got none, None when it did not try (skipped, already held, or deferred).
    The refresh job needs that: the blob key is derived from url_normalized, so
    a recapture leaves `pageScreenshot` the same string whether it worked or not.

    Stored as a compact JPEG BLOB in media.db keyed by url_normalized; the
    recipe carries only the short `/screenshot/<id>` URL the blob endpoint
    serves. Durable — image_store's generated/ is git-ignored + ephemeral.

    SHARED (2026-08-06) between the URL path and the markdown/bookmarklet path.
    It had lived inline in extract_recipe_from_url only, so the bookmarklet —
    which stages HTML client-side and lands on /extract-from-markdown — never
    attempted a capture at all. That is why personal saves sat at 172/412 while
    master ran 3927/4356, with NO "capture failed" lines anywhere: nothing was
    failing, nothing was being tried. Call this BEFORE the extract-cache write
    on every path, so the screenshot travels with the cached row.

    Idempotent and best-effort: a row that already has one is left alone (guards
    a cache hit from re-capturing), and any failure is swallowed — a missing
    screenshot must never cost the caller their extraction.
    """
    if not url or not url_norm:
        return
    if not url.startswith(("http://", "https://")):
        return
    if _SELF_PERMALINK_RE.search(url):
        return
    # `force` is the RECAPTURE path (the screenshot_refresh job): the blob key
    # is deterministic from url_normalized, so a re-shoot overwrites the same
    # media.db row and the recipe's /screenshot/<id> URL never changes.
    if not force and (recipe.get("_source") or {}).get("pageScreenshot"):
        return
    # Already shot this URL? Stamp it for free. Without this, a deferred capture
    # would be re-run on every later extract of the same page (a cache hit no
    # longer carries pageScreenshot into the cached row), paying 25s of Chromium
    # to produce a blob we are already holding.
    if not force:
        existing = _stored_screenshot_url(url_norm)
        if existing:
            src = recipe.get("_source") or {}
            src["pageScreenshot"] = existing
            recipe["_source"] = src
            if timings is not None:
                timings["screenshot_ms"] = 0
            return
    if defer:
        # DEFERRED: hand the capture to a background thread and return now.
        #
        # Measured 2026-08-11 on the live log: the capture is 60-75% of an
        # interactive extract — 22s of 27s, worst case 31s of 43s — while a
        # cache-warm extract is 6s. A user watching a spinner for 40 seconds
        # reloads, which is exactly what happened on an allrecipes egg foo
        # young: the server finished at 08:22:49 and the browser had already
        # gone, so the work was done and thrown away, and the retry looked
        # instant because the blob was by then stored.
        #
        # Nothing is stamped on the recipe here. The id is derivable from
        # url_normalized, so we COULD stamp the /screenshot/<id> URL up front —
        # but 45 of 45 captures failed in one recent refresh job, and stamping a
        # URL for a blob that may never exist asserts something false
        # ([[absent-is-not-zero]]). The client polls /screenshot-status instead,
        # and _backfill_screenshot_on_save is the backstop for whoever does not.
        def _bg():
            try:
                # Re-check on the way in. The bookmarklet uploads its own
                # browser-rendered capture (/stage-image) at roughly the same
                # moment this starts, and that one is strictly better — it is the
                # page as the USER saw it, signed in, with no paywall over it.
                # Without this the anonymous capture finishes 5-31s later and
                # overwrites it, which is precisely the ATK complaint.
                if _stored_screenshot_url(url_norm):
                    print(f"[SCREENSHOT] deferred capture skipped for {url_norm} — "
                          f"a browser-rendered capture arrived first")
                    return
                from input.pipeline.screenshot_pipeline import capture_and_store_blob
                shot = capture_and_store_blob(url, url_norm, MEDIA_DB_PATH)
                print(f"[SCREENSHOT] deferred capture {'stored ' + shot if shot else 'FAILED'} "
                      f"for {url_norm}")
            except Exception as e:
                print(f"[SCREENSHOT] deferred capture failed for {url_norm}: {e}")
        threading.Thread(target=_bg, name=f"shot:{url_norm[:40]}", daemon=True).start()
        if timings is not None:
            timings["screenshot_ms"] = 0     # honestly zero: we did not wait
        return
    try:
        from input.pipeline.screenshot_pipeline import capture_and_store_blob
        t_shot = time.perf_counter()
        shot_url = capture_and_store_blob(url, url_norm, MEDIA_DB_PATH)
        if timings is not None:
            timings["screenshot_ms"] = int((time.perf_counter() - t_shot) * 1000)
        if shot_url:
            src = recipe.get("_source") or {}
            src["pageScreenshot"] = shot_url
            recipe["_source"] = src
            print(f"[SCREENSHOT] stored blob: {shot_url}")
            return True
        print(f"[SCREENSHOT] no capture for {url_norm}")
        return False
    except Exception as e:
        print(f"[SCREENSHOT] capture failed (continuing): {e}")
        return False


def _stamp_translation_provenance(recipe, meta) -> None:
    """Stamp `_source` translation provenance (originalLanguage/translated/translatedAt/
    originalTitle) from a translation meta dict. Was duplicated in the bookmarklet and
    URL extract paths. `_SOURCE_STATIC_SUBKEYS` whitelists these for cache/claim survival."""
    if not recipe or not meta:
        return
    src = recipe.get("_source") or {}
    src["originalLanguage"] = meta.get("originalLanguage", "")
    src["translated"] = True
    src["translatedAt"] = meta.get("translatedAt", "")
    if meta.get("originalTitle"):
        src["originalTitle"] = meta["originalTitle"]
    recipe["_source"] = src


def _extract_response(recipe, *, new_recipe_id, timings, prompts, usage_log,
                      t_start, user_id, ok_msg="Extraction successful") -> dict:
    """The shared extract-endpoint response envelope: journal token usage, stamp source
    drift, record true wall-clock total, and return the `{success, recipe_id, recipe,
    _timings, _prompt, _usage}` dict. `recipe['id']` is stamped by the caller (its position
    differs per endpoint). Converges the identical return tails of extract-from-{image,pdf,
    markdown}. `ok_msg` sets the [OK] log line."""
    _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
    _maybe_stamp_source_drift(timings, user_id=user_id)
    timings["total_ms"] = int((time.perf_counter() - t_start) * 1000)
    print(f"[OK] {ok_msg}")
    return {
        "success": True,
        "recipe_id": new_recipe_id,
        "recipe": recipe,
        "_timings": timings,
        "_prompt": prompts,
        "_usage": usage_log,
    }


async def _handle_cook_rework_job(job: dict) -> dict:
    """Cook-rework: turn a captured recipe into a validated `_cook` block
    (cook_rework.rework_recipe) and persist it ONLY when the §5 gauntlet passes.
    SHARED engine — works on a master row (user_id=0) or a personal row. Logs
    each pass + the gate result via print() (captured to the job log)."""
    params = job.get("params") or {}
    recipe_id = params.get("recipe_id")
    user_id = int(params.get("user_id", 0) or 0)
    if not recipe_id:
        raise ValueError("cook_rework requires params.recipe_id")
    table = _recipes_table_for(user_id)

    def _load():
        with _db() as conn:
            row = conn.execute(
                f"SELECT data FROM {table} WHERE recipe_id = ? AND user_id = ?",
                (recipe_id, user_id)).fetchone()
        return json.loads(row[0]) if row else None

    recipe = await asyncio.to_thread(_load)
    if recipe is None:
        raise ValueError(f"recipe {recipe_id} not found in {table} (user_id={user_id})")
    print(f"[COOK-REWORK] {recipe.get('name')!r} (user_id={user_id}, table={table})")

    from cook_rework import rework_recipe, REWORK_PROMPT_VERSION
    import llm
    # Stamp every LLM call inside the rework (opus emit + repair + sonnet augment) with
    # this recipe/user so their token usage lands in bcc_token_journal. asyncio.to_thread
    # propagates the contextvar to the worker; the buffer flushes on `with` exit.
    with llm.context(recipe_id=recipe_id, user_id=user_id):
        cook, report = await asyncio.to_thread(rework_recipe, recipe, print)

    if not report.passed:
        print(f"[COOK-REWORK] gauntlet FAILED ({len(report.failures)}) — NOT persisting. "
              f"First failures: {report.failures[:5]}")
        return {"persisted": False, "passed": False, "failures": report.failures}

    cook.rework_prompt_version = REWORK_PROMPT_VERSION
    cook.reworked_at = datetime.now(timezone.utc).isoformat()

    def _save():
        with _db() as conn:
            cur = json.loads(conn.execute(
                f"SELECT data FROM {table} WHERE recipe_id = ? AND user_id = ?",
                (recipe_id, user_id)).fetchone()[0])
            ck_dump = cook.model_dump()
            cur["_cook"] = ck_dump
            # Mirror the inferred tools into the recipe's REAL top-level `equipment`
            # (HowToTool + size) so the editor shows them and product-commerce can key
            # off equipment -> product_class. The rework is the authoritative derivation,
            # so a re-rework re-syncs it.
            cur["equipment"] = _recipe_equipment_from_cook(ck_dump.get("equipment"))
            conn.execute(
                f"UPDATE {table} SET data = ?, updated_at = ? WHERE recipe_id = ? AND user_id = ?",
                (json.dumps(cur, ensure_ascii=False), cook.reworked_at, recipe_id, user_id))
            # Keep it by address too, so a refresh that re-creates this row gets it
            # back instead of paying for the rework again (cook_store.py). Stamped
            # with the text the rework READ (`recipe`), not the row as it is now.
            if user_id == 0:
                _url = conn.execute(f"SELECT url_normalized FROM {table} WHERE recipe_id = ? AND user_id = ?",
                                    (recipe_id, user_id)).fetchone()
                import cook_store
                cook_store.remember(conn, (_url[0] if _url else "") or "", ck_dump, recipe)
            conn.commit()

    await asyncio.to_thread(_save)
    print(f"[COOK-REWORK] persisted _cook — {len(cook.steps)} steps, "
          f"{len(cook.bundles)} bundles, {len(cook.reserved)} put-asides; gauntlet PASSED")
    return {"persisted": True, "passed": True, "steps": len(cook.steps),
            "bundles": len(cook.bundles)}


jobs_lib.register_handler("cook_rework", _handle_cook_rework_job)


@app.post("/recipes/{recipe_id}/cook-rework")
def cook_rework_endpoint(recipe_id: str, request: Request, user_id: int = PLACEHOLDER_USER_ID):
    """Kick off a cook-rework, OUT-OF-PROCESS. It's a 30s-2min multi-pass frontier
    job that must survive a server restart (the dal-makhani scar), dodge tunnel
    request timeouts, stream a live log, and batch — exactly the dish_refresh
    class of work, so it reuses that enqueue + Popen-spawn + SSE-stream infra.
    SHARED: master rows (user_id=0) need edit_master; a personal row is the user's
    own. Returns the spawned job + its stream url."""
    if user_id == 0:
        _require_perm(request, "edit_master")
    table = _recipes_table_for(user_id)
    with _db() as conn:
        row = conn.execute(db_lib.sql(
            f"SELECT json_extract(data, '$.name') FROM {table} "
            f"WHERE recipe_id = ? AND user_id = ?",
            f"SELECT data #>> '{{name}}' FROM {table} "
            f"WHERE recipe_id = %s AND user_id = %s"), (recipe_id, user_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Recipe not found")
        # log_label puts the recipe NAME in the log filename (entity_ref is the
        # opaque UUID, needed for locking) — see jobs._build_log_filename.
        job_id = jobs_lib.enqueue_job(
            conn, type="cook_rework",
            params={"recipe_id": recipe_id, "user_id": user_id,
                    "log_label": (row[0] or recipe_id)},
            entity_ref=f"cook:{recipe_id}")
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"; env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags(),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to spawn runner: {e}") from e
    return {"recipe_id": recipe_id, "job_id": job_id, "spawned": True,
            "stream_url": f"/jobs/{job_id}/stream"}


@app.post("/recipes/{recipe_id}/notes-ask")
def notes_ask_endpoint(recipe_id: str, request: Request, payload: dict = Body(...)):
    """Chef's-Notes chat: a grounded, recipe-context Q&A whose answer the user keeps
    as a Chef's Notes block. Reuses cook_ask's grounding (this recipe + our KB +
    general cooking knowledge, brand-safe, cooking-only), but journals under
    operation='notes_chat' so this feature's spend is legible per-feature AND
    per-user in bcc_token_journal. Personal, on-device content (the split's local
    'possess & use' side) — never flows to the corpus. Degrades to a friendly 503."""
    _require_signed_in(request)   # a paid model call; no check before 2026-12-19
    question = (payload.get("question") or "").strip()
    try:
        user_id = int(payload.get("user_id", PLACEHOLDER_USER_ID))
    except (TypeError, ValueError):
        user_id = PLACEHOLDER_USER_ID
    if not question:
        raise HTTPException(status_code=400, detail="question is required.")

    # Grounding source, in priority order:
    #   1. the SAVED row (richest — carries `_cook`, KB links, etc.)
    #   2. the form's CURRENT recipe context sent in the payload (`recipe`) — lets
    #      the user ask BEFORE the recipe is ever saved (un-gates the ✨ Ask button;
    #      cook_ask.build_context falls back to name/ingredients/instructions/notes).
    # So a brand-new, never-saved recipe still gets a grounded answer instead of a
    # silent 404. See project_notes_chat.
    recipe = None
    if recipe_id and recipe_id != "_new":
        table = _recipes_table_for(user_id)
        with _db() as conn:
            row = conn.execute(
                f"SELECT data FROM {table} WHERE recipe_id = ?", (recipe_id,)
            ).fetchone()
        if row:
            recipe = json.loads(row[0])
    if recipe is None:
        form_recipe = payload.get("recipe")
        if isinstance(form_recipe, dict) and (
            form_recipe.get("recipeIngredient") or form_recipe.get("recipeInstructions")
            or form_recipe.get("name")
        ):
            recipe = form_recipe
    if recipe is None:
        raise HTTPException(
            status_code=400,
            detail="Add a name, ingredients, or steps first so Chef has something to answer about.",
        )

    # Chef's memory — only for a SAVED recipe (a never-saved "_new" has no stable
    # key to remember under; its history starts once the recipe is saved).
    import cook_chat
    has_ledger_key = bool(recipe_id) and recipe_id != "_new"
    history = None
    if has_ledger_key:
        with _db() as conn:
            history = cook_chat.recent_history(conn, recipe_id=recipe_id, user_id=user_id)

    import llm  # gateway: attribute this Q&A to the recipe/user, label it notes_chat
    llm.enter(recipe_id=(recipe_id or "_new"), user_id=user_id)
    try:
        from cook_ask import ask as chef_ask
        answer = chef_ask(recipe, question, operation="notes_chat", history=history)
    except Exception as e:
        print(f"[ERROR] /recipes/{recipe_id}/notes-ask: {e}")
        raise HTTPException(status_code=503, detail="Chef is unavailable right now — try again in a moment.") from e
    finally:
        llm.flush()   # write the buffered notes_chat usage to the journal
    if has_ledger_key and answer:
        try:
            with _db() as conn:
                cook_chat.record_exchange(conn, recipe_id=recipe_id, user_id=user_id,
                                          surface="notes", question=question, answer=answer)
                conn.commit()
        except Exception as e:  # noqa: BLE001 — the answer still goes out
            print(f"[WARN] cook_chat record failed for {recipe_id}: {e}")
    return {"answer": answer}


# NOTE: the manual POST /recipes/{id}/derive-equipment endpoint was removed —
# equipment is now derived automatically at extract time (enrich/api.py folds it into
# the markdown-LLM prompt and fast-lane fallback). The shared derivation lives on in
# enrich/equipment.py::derive_equipment (used by the extract path + the batch backfill).


@app.get("/recipes/{recipe_id}/equipment-products")
def equipment_products_endpoint(recipe_id: str, user_id: int = PLACEHOLDER_USER_ID):
    """Map each of the recipe's `equipment` items to one of OUR product classes (the
    `product_classes` registry, family 'equipment') — the commerce bridge from a recipe's
    tools to purchasable products. Curator 2026-11-19: the form's "Shop the tools" shows
    our taxonomy, not the Williams-Sonoma paths (those stay behind /ws-categories for the
    taxonomy tester; how classes cascade to collections is a later step). Per-item: the
    class picked by the LLM (cached per term), its family, and the catalog products in
    that class. See intake/products/equipment_match + docs/equipment-product-linking.md."""
    table = _recipes_table_for(user_id)
    with _db() as conn:
        row = conn.execute(
            f"SELECT data FROM {table} WHERE recipe_id = ? AND user_id = ?",
            (recipe_id, user_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Recipe not found.")
        recipe = json.loads(row[0])
        try:
            from intake.products.equipment_match import match_recipe_equipment_classes
            from intake.products.category_link import products_for_class
            matches = match_recipe_equipment_classes(recipe, conn)
            # Attach catalog products per matched class (equipment → class → products).
            for m in matches:
                if m.get("matched") and m.get("class_name"):
                    m["catalog_products"] = products_for_class(conn, m["class_name"], limit=6)
        except Exception as e:
            print(f"[ERROR] /recipes/{recipe_id}/equipment-products: {e}")
            raise HTTPException(status_code=503, detail="Equipment matching is unavailable right now.") from e
    return {"recipe_id": recipe_id, "count": len(matches), "equipment_matches": matches}


@app.get("/ws-categories")
def list_ws_categories_endpoint():
    """The Williams-Sonoma product taxonomy (ws_categories) for the admin viewer — WS's own
    headline/subcategory hierarchy + description + sample products. Omits the embedding BLOB;
    reports has_embedding + a product count. Built by scripts/build_ws_taxonomy.py."""
    with _db() as conn:
        try:
            rows = conn.execute(
                "SELECT id, headline, section, subcategory, leaf, ws_path, url, description, "
                "products_sample, source, (embedding IS NOT NULL) FROM ws_categories "
                "ORDER BY headline, section, subcategory, leaf"
            ).fetchall()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"ws_categories unavailable: {e}") from e
    out = []
    for rid, hl, sec, sub, leaf, path, url, desc, samp, source, has in rows:
        prods = [p for p in (samp or "").split("; ") if p.strip()]
        out.append({"id": rid, "headline": hl, "section": sec, "subcategory": sub, "leaf": leaf,
                    "ws_path": path, "url": url, "description": desc, "products": prods,
                    "product_count": len(prods), "has_embedding": bool(has),
                    "source": source or "ws", "curator_added": (source == "curator")})
    return out


@app.get("/ws-categories/match")
def match_ws_categories_endpoint(q: str, k: int = 5):
    """Test the equipment→category matcher: the LLM classification of `q` into the taxonomy
    (the real answer, cached in tool_term_map) PLUS the embedding candidate shortlist for
    context. Powers the taxonomy viewer's 'Test a term' box."""
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="q is required.")
    with _db() as conn:
        try:
            from intake.products.equipment_match import match_equipment_name
            res = match_equipment_name(q, conn, k=max(1, min(int(k), 10)))
        except Exception as e:
            print(f"[ERROR] /ws-categories/match: {e}")
            raise HTTPException(status_code=503, detail="Matching is unavailable right now.") from e
    return {"query": q, **res}


def _ws_path(headline, section, subcategory, leaf) -> str:
    """Full display path from the 4 levels present (blank levels skipped)."""
    return " > ".join(p for p in (headline, section, subcategory, leaf) if (p or "").strip())


def _ws_embed_blob(path: str, description: str, products: str) -> bytes:
    """Embed a WS category the SAME way scripts/build_ws_taxonomy.py does — full path +
    description + sample products — so a curator LEAF matches on equal footing with the
    scraped rows."""
    from input.pipeline.embeddings import embed_text, vec_to_bytes
    text = f"{path}."
    if description:
        text += f" {description}"
    if products:
        text += f" Sample products: {products}"
    return vec_to_bytes(embed_text(text))


def _ws_category_row(rid, headline, section, subcategory, leaf, path, url, description,
                     products, source) -> dict:
    prods = [p for p in (products or "").split("; ") if p.strip()]
    return {"id": rid, "headline": headline, "section": section, "subcategory": subcategory,
            "leaf": leaf, "ws_path": path, "url": url, "description": description,
            "products": prods, "product_count": len(prods), "has_embedding": True,
            "source": source, "curator_added": (source == "curator")}


def _invalidate_tool_term_cache(conn) -> None:
    """Clear the LLM term→category cache after a taxonomy change so added/edited/deleted
    categories (and curator leaves) are reconsidered on the next match. Best-effort."""
    try:
        from intake.products.equipment_match import clear_term_cache
        n = clear_term_cache(conn)
        if n:
            print(f"[WS-TAXONOMY] cleared {n} cached term classifications (taxonomy changed)")
    except Exception as e:
        print(f"[WS-TAXONOMY] term-cache clear skipped: {e}")


@app.post("/ws-categories")
def create_ws_category_endpoint(payload: dict = Body(...)):
    """Curator adds a node to the WS taxonomy inline (from the taxonomy viewer) when the
    matcher misses — typically a LEAF (L4) under an existing subcategory (compost bags, glass
    food-storage containers), but any of headline/section/subcategory/leaf may be supplied.
    Persists WITH its embedding so the very next match can hit it. url is NULL (WS has no page
    for it); source='curator'. No restart needed — the matcher reloads the table each call."""
    headline = (payload.get("headline") or "").strip()
    section = (payload.get("section") or "").strip()
    subcategory = (payload.get("subcategory") or "").strip()
    leaf = (payload.get("leaf") or "").strip()
    description = (payload.get("description") or "").strip()
    products = (payload.get("products_sample") or "").strip()
    if not headline or not (section or subcategory or leaf):
        raise HTTPException(status_code=400,
                            detail="headline plus at least one of section/subcategory/leaf are required.")
    path = _ws_path(headline, section, subcategory, leaf)
    try:
        emb = _ws_embed_blob(path, description, products)
    except Exception as e:
        print(f"[ERROR] create ws-category embed: {e}")
        raise HTTPException(status_code=503, detail="Embedding is unavailable right now.") from e
    with _db() as conn:
        cur = conn.execute(db_lib.sql(
            "INSERT INTO ws_categories (headline, section, subcategory, leaf, ws_path, url, "
            "description, products_sample, embedding, source, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?, 'curator', strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
            "INSERT INTO ws_categories (headline, section, subcategory, leaf, ws_path, url, "
            "description, products_sample, embedding, source, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::vector, 'curator', "
            "        to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')) "
            "RETURNING id"),
            (headline, section or None, subcategory or None, leaf or None, path, None,
             description or None, products or None, emb))
        rid = cur.fetchone()[0] if db_lib.is_pg() else cur.lastrowid
        conn.commit()
        _invalidate_tool_term_cache(conn)   # new category -> reconsider classifications
    print(f"[WS-TAXONOMY] curator added '{path}' (embedded)")
    return _ws_category_row(rid, headline, section or None, subcategory or None, leaf or None,
                            path, None, description, products, "curator")


@app.put("/ws-categories/{cat_id}")
def update_ws_category_endpoint(cat_id: int, payload: dict = Body(...)):
    """Edit a node (leaf/description/products) and RE-EMBED so a refinement immediately
    changes what it matches. Used to sharpen a near-miss (e.g. add a leaf/description so
    'glass storage containers' lands right)."""
    with _db() as conn:
        row = conn.execute(
            "SELECT headline, section, subcategory, leaf, url, description, products_sample, source "
            "FROM ws_categories WHERE id = ?", (cat_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Category not found.")
        cur_hl, cur_sec, cur_sub, cur_leaf, url, cur_desc, cur_prod, source = row
        def _pick(key, cur):
            v = payload.get(key)
            return (v if v is not None else (cur or "")).strip()
        headline = _pick("headline", cur_hl) or cur_hl
        section = _pick("section", cur_sec)
        subcategory = _pick("subcategory", cur_sub)
        leaf = _pick("leaf", cur_leaf)
        description = _pick("description", cur_desc)
        products = _pick("products_sample", cur_prod)
        path = _ws_path(headline, section, subcategory, leaf)
        try:
            emb = _ws_embed_blob(path, description, products)
        except Exception as e:
            print(f"[ERROR] update ws-category embed: {e}")
            raise HTTPException(status_code=503, detail="Embedding is unavailable right now.") from e
        conn.execute(
            "UPDATE ws_categories SET headline=?, section=?, subcategory=?, leaf=?, ws_path=?, "
            "description=?, products_sample=?, embedding=? WHERE id=?",
            (headline, section or None, subcategory or None, leaf or None, path,
             description or None, products or None, emb, cat_id))
        conn.commit()
        _invalidate_tool_term_cache(conn)   # edited category -> reconsider classifications
    print(f"[WS-TAXONOMY] curator edited #{cat_id} -> '{path}' (re-embedded)")
    return _ws_category_row(cat_id, headline, section or None, subcategory or None,
                            leaf or None, path, url, description, products, source or "ws")


@app.delete("/ws-categories/{cat_id}")
def delete_ws_category_endpoint(cat_id: int):
    """Remove a taxonomy node. Curator leaves are gone for good; a WS-scraped row will
    reappear on the next scrape (the scrape only clears source='ws'). Returns the deleted
    row's path for the UI toast."""
    with _db() as conn:
        row = conn.execute("SELECT ws_path, source FROM ws_categories WHERE id = ?",
                           (cat_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Category not found.")
        conn.execute("DELETE FROM ws_categories WHERE id = ?", (cat_id,))
        conn.commit()
        _invalidate_tool_term_cache(conn)   # removed category -> reconsider classifications
    print(f"[WS-TAXONOMY] deleted #{cat_id} '{row[0]}' (source={row[1]})")
    return {"deleted": cat_id, "ws_path": row[0], "source": row[1] or "ws"}


@app.post("/product-classes/relink")
def relink_product_classes_endpoint():
    """Auto-map every catalog product_class → its nearest ws_category by embedding (the
    commerce join's last hop). Preserves curator (manual) mappings. See
    intake/products/category_link + docs/equipment-product-linking.md."""
    with _db() as conn:
        try:
            from intake.products.category_link import relink_product_classes
            res = relink_product_classes(conn)
        except Exception as e:
            print(f"[ERROR] /product-classes/relink: {e}")
            raise HTTPException(status_code=503, detail=f"Relink failed: {e}") from e
    return res


@app.get("/ws-categories/{cat_id}/products")
def ws_category_products_endpoint(cat_id: int, limit: int = 12):
    """Catalog products linked to a WS category (via product_class → ws_category map),
    best first. Powers the recipe's 'Shop the tools' + the taxonomy viewer."""
    with _db() as conn:
        try:
            from intake.products.category_link import products_for_ws_category
            prods = products_for_ws_category(conn, cat_id, limit=max(1, min(int(limit), 50)))
        except Exception as e:
            print(f"[ERROR] /ws-categories/{cat_id}/products: {e}")
            raise HTTPException(status_code=503, detail="Product lookup unavailable.") from e
    return {"ws_category_id": cat_id, "count": len(prods), "products": prods}


def _inject_dish_competitiveness(recipe: dict) -> None:
    """Stamp the dish's LIVE (nightly-rolled-up) in-chapter competitiveness onto
    _scoring transiently, just before enrich, so the editorial commentary
    reflects the CURRENT chapter standing rather than a frozen snapshot.
    Best-effort — a miss just means the commentary skips that angle."""
    try:
        dish = ((recipe.get("_master") or {}).get("dish") or "").strip()
        if not dish:
            return
        with _db() as conn:
            row = conn.execute(
                "SELECT competitiveness_pct FROM dishes WHERE name = ?", (dish,)
            ).fetchone()
        if row and row[0] is not None:
            recipe.setdefault("_scoring", {})["dishCompetitivenessPct"] = float(row[0])
    except Exception as e:
        print(f"[ENRICH] competitiveness lookup failed (non-fatal): {e}")


@app.post("/dishes/{name}/refresh")
async def refresh_dish_endpoint(name: str, request: Request):
    _require_perm(request, "refresh_dishes")
    """Enqueue a dish_refresh job. Returns 202 with the job_id immediately
    — no long-held HTTP, no Cloudflare 100s timeout. The browser then
    opens an SSE stream at GET /jobs/<id>/stream to watch progress, or
    polls GET /jobs/<id>.

    Refuses if a job for this dish is already queued or running (409,
    with the existing job_id in the response so the UI can attach to
    that stream instead)."""
    with _db() as conn:
        dish = dishes_lib.get_dish(conn, name)
    if dish is None:
        raise HTTPException(status_code=404, detail="Dish not found")
    if not dish["queries"]:
        raise HTTPException(status_code=400,
                            detail=f"Dish {name!r} has no queries")

    entity_ref = f"dish:{dish['name']}"
    with _db() as conn:
        existing = jobs_lib.find_in_flight_for_entity(conn, entity_ref)
        if existing:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "already in flight",
                    "job_id": existing["id"],
                    "status": existing["status"],
                    "log_filename": existing.get("log_filename"),
                },
            )
        job_id = jobs_lib.enqueue_job(
            conn,
            type="dish_refresh",
            params={"dish_name": dish["name"]},
            entity_ref=entity_ref,
        )

    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": "queued",
            "entity_ref": entity_ref,
            "stream_url": f"/jobs/{job_id}/stream",
            "status_url": f"/jobs/{job_id}",
        },
    )


# =========================================================================
# Jobs endpoints (generic — usable by any future job type + the future
# /forms/jobs.html admin page)
# =========================================================================

@app.get("/jobs")
def list_jobs_endpoint(type: Optional[str] = None,
                       entity_ref: Optional[str] = None,
                       status: Optional[str] = None,
                       limit: int = 100):
    """List jobs, optionally filtered. Newest first."""
    with _db() as conn:
        return jobs_lib.list_jobs(
            conn, type=type, entity_ref=entity_ref,
            status=status, limit=limit,
        )


@app.get("/jobs/{job_id}/fetch-summary")
def job_fetch_summary_endpoint(job_id: int):
    """How one job got its pages (acquisition ledger, by job): attempts and
    pages got per route, paid units, time spent waiting on rate limits, and
    the hosts it could not reach at all — each flagged when it is on the
    disallowed list or marked paid-first. Read by the dish form's Run panel."""
    from input.pipeline import acquisition as acq, domains_lib
    with _db() as conn:
        out = acq.run_summary(conn, job_id)
    blocked = domains_lib.get_blocked_root_domains()
    for h in out["unreachable"]:
        h["disallowed"] = h["host"] in blocked
        h["paid_first"] = domains_lib.fetch_policy(h["host"]).paid_first
    return out


@app.get("/jobs/{job_id}")
def get_job_endpoint(job_id: int):
    """Single-job status. Polled by UIs that don't use the SSE stream."""
    with _db() as conn:
        job = jobs_lib.get_job(conn, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/jobs/{job_id}/spawn")
def spawn_job_endpoint(job_id: int, request: Request):
    """Run an already-enqueued job OUT-OF-PROCESS: Popen `python -m jobs exec
    --job-id N` and return immediately. The child owns its own stdout (the
    per-job log file) and never touches uvicorn's event loop, so the UI stays
    responsive and a server restart can't kill the job (recipes.db is WAL, so
    the child + server write concurrently). The browser tails the same log via
    GET /jobs/{id}/stream — the SSE reads the DB + the log file, which is fully
    cross-process. This is the phase-4 UI path (docs/jobs-as-executables.md)."""
    _require_perm(request, "refresh_dishes")
    with _db() as conn:
        job = jobs_lib.get_job(conn, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] not in ("queued", "running"):
        raise HTTPException(status_code=409,
                            detail=f"Job #{job_id} is {job['status']}, not runnable")
    # A 'running' job is spawnable ONLY if its executor died (crash recovery).
    # Spawning one with a live owner was the Guacamole double-run: two refreshes
    # interleaving delete-and-replace on the same dish. The atomic claim in
    # mark_running is the real guarantee; this 409 is the honest UI answer.
    if job["status"] == "running" and jobs_lib.pid_alive(job.get("pid")):
        raise HTTPException(status_code=409,
                            detail=f"Job #{job_id} is already running "
                                   f"(pid {job.get('pid')}) — watch its stream instead")
    _spawn_job_runner(job_id)
    return {"job_id": job_id, "spawned": True, "stream_url": f"/jobs/{job_id}/stream"}


def _spawn_job_runner(job_id: int) -> None:
    """Popen `python -m jobs exec --job-id N`, detached. Shared by /jobs/{id}/spawn and by
    the endpoints that enqueue-and-launch in one call (e.g. /products/{id}/realrank), so
    there is ONE way a job reaches a runner process."""
    import subprocess
    proj = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-m", "jobs", "exec", "--job-id", str(job_id)],
            cwd=proj, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_detached_flags(),  # no console window (Windows)
        )
        print(f"[JOBSPAWN] out-of-process: python -m jobs exec --job-id {job_id}")
    except Exception as e:
        print(f"[JOBSPAWN] failed to spawn runner for #{job_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to spawn runner: {e}") from e


def _queue_dish_story_fill(dish_name: str, *, why: str) -> Optional[int]:
    """Queue ONE dish's editorial fill (dish_story_fill job, params.dish_name)
    when the dish has a blank field the model may write — nothing when it has
    none, nothing when a fill for it is already queued or running. Called off
    the request path by the save core when a recipe joins a cohort. Returns the
    job id or None. Never raises."""
    try:
        from input.pipeline import dish_story
        with _db() as conn:
            blanks = dish_story.blank_fields(conn, dish_name)
            if not blanks:
                return None
            ref = f"dish-story:{dish_name}"
            existing = jobs_lib.find_in_flight_for_entity(conn, ref)
            if existing:
                print(f"[DISH-STORY] {dish_name!r}: fill job #{existing['id']} already "
                      f"{existing['status']} — not queued twice")
                return None
            job_id = jobs_lib.enqueue_job(conn, type="dish_story_fill",
                                          params={"dish_name": dish_name}, entity_ref=ref)
        _spawn_job_runner(job_id)
        print(f"[DISH-STORY] {dish_name!r}: fill job #{job_id} queued ({why}; blank: "
              f"{', '.join(blanks)})")
        return job_id
    except Exception as e:  # noqa: BLE001
        print(f"[DISH-STORY] {dish_name!r}: fill not queued ({type(e).__name__}: {e})")
        return None


@app.get("/jobs/{job_id}/stream")
async def job_stream_endpoint(job_id: int):
    """Server-Sent Events stream for a job. Emits:
      - event: status   → status changes (queued → running → success/error)
      - event: log      → new log lines appended to the job's log file
      - event: heartbeat → every ~25s so Cloudflare's idle-close timer
                           never fires (free plan ≈ 100s)
      - event: done     → final event when the job hits a terminal status;
                          the stream closes immediately after.

    Browser opens with `new EventSource('/jobs/<id>/stream')` and adds
    listeners for the four event types. The dishes form's Run button
    uses this for the live log tail."""
    async def event_gen():
        last_log_size = 0
        last_status = None
        last_heartbeat = time.time()
        consecutive_missing = 0
        while True:
            try:
                with _db() as conn:
                    job = jobs_lib.get_job(conn, job_id)
            except Exception as e:
                yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"
                return

            if not job:
                # Tolerate a few misses immediately post-enqueue (DB
                # commit race). Give up after a handful of polls.
                consecutive_missing += 1
                if consecutive_missing > 5:
                    yield f"event: error\ndata: {json.dumps({'error': 'job not found'})}\n\n"
                    return
                await asyncio.sleep(0.5)
                continue
            consecutive_missing = 0

            # Status change
            if job["status"] != last_status:
                yield (
                    f"event: status\n"
                    f"data: {json.dumps({'status': job['status'], 'started_at': job['started_at'], 'finished_at': job['finished_at'], 'log_filename': job['log_filename'], 'result': job['result'], 'error_detail': job['error_detail']})}\n\n"
                )
                last_status = job["status"]

            # New log content (only if log_filename has been stamped)
            if job.get("log_filename"):
                log_path = LOGS_DIR / job["log_filename"]
                if log_path.exists():
                    size = log_path.stat().st_size
                    if size > last_log_size:
                        try:
                            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                                f.seek(last_log_size)
                                new_text = f.read()
                            last_log_size = size
                            # Send line by line so the client can append cleanly.
                            for line in new_text.splitlines():
                                if not line:
                                    continue
                                yield f"event: log\ndata: {json.dumps({'line': line})}\n\n"
                        except Exception as e:
                            print(f"[SSE] log read failed: {e}")

            # Terminal status → emit `done` and close stream
            if job["status"] in ("success", "error", "cancelled"):
                yield f"event: done\ndata: {json.dumps({'status': job['status'], 'result': job['result'], 'error_detail': job['error_detail']})}\n\n"
                return

            # Heartbeat to keep the connection alive past Cloudflare's
            # idle-close (~100s on free plan).
            now = time.time()
            if now - last_heartbeat > 25:
                yield f"event: heartbeat\ndata: {json.dumps({'t': now})}\n\n"
                last_heartbeat = now

            await asyncio.sleep(1.0)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # tells any nginx/proxy not to buffer
            "Connection": "keep-alive",
        },
    )


# =========================================================================
# On-demand queue drain
# =========================================================================
#
# The background *poll* runner below is disabled on purpose (its 2s
# sqlite poll stalled the event loop — see start_job_runner + memory
# project_job_runner_disabled). The consequence: an enqueued job (a dish
# refresh from the dishes form, etc.) sits in status='queued' forever
# because nothing dispatches it. This endpoint is the event-driven
# alternative — it runs ONLY when a human clicks "Run queued jobs" in
# the nav menu, so it never sits polling. It drains serially because the
# per-job stdout tee in jobs_lib is process-global; one job at a time,
# exactly as runner_loop would have.

_drain_task: Optional["asyncio.Task"] = None


async def _drain_queued_jobs(job_ids: list) -> None:
    """Run the given jobs serially via the same `_run_one_job` path the
    (disabled) runner uses. Re-fetches each job fresh and skips any that
    are no longer queued (cancelled, or a racing drain already took it)."""
    global _drain_task
    try:
        for jid in job_ids:
            with _db() as conn:
                job = jobs_lib.get_job(conn, jid)
            if job is None or job["status"] != "queued":
                continue
            await jobs_lib._run_one_job(job, DB_PATH, LOGS_DIR)
    finally:
        _drain_task = None


@app.post("/jobs/run-queued")
async def run_queued_jobs_endpoint(request: Request):
    """Drain the queued-jobs backlog on demand. Kicks off a single
    background task that runs every currently-queued job serially and
    returns immediately (202) with the ordered id list so the browser
    can watch each one's /jobs/<id>/stream. Returns 200 with count=0 when
    the queue is empty, or 409 if a drain is already in flight."""
    _require_perm(request, "refresh_dishes")
    global _drain_task
    if _drain_task is not None and not _drain_task.done():
        with _db() as conn:
            running = jobs_lib.list_jobs(conn, status="running", limit=10)
        return JSONResponse(
            status_code=409,
            content={"error": "drain already running",
                     "running": [j["id"] for j in running]},
        )
    with _db() as conn:
        queued = jobs_lib.list_jobs(conn, status="queued", limit=100)
    queued.sort(key=lambda j: j["created_at"])  # oldest first
    job_ids = [j["id"] for j in queued]
    if not job_ids:
        return JSONResponse(
            status_code=200,
            content={"count": 0, "job_ids": [], "message": "No queued jobs"},
        )
    _drain_task = asyncio.create_task(_drain_queued_jobs(job_ids))
    return JSONResponse(
        status_code=202,
        content={"count": len(job_ids), "job_ids": job_ids},
    )


# =========================================================================
# Job runner — background asyncio task
# =========================================================================

@app.on_event("startup")
async def start_job_runner():
    """Spawn the jobs runner as a background asyncio task. Runs for the
    life of the uvicorn worker, polling the jobs table every ~2s for
    the next ready job and dispatching to the registered handler.

    DISABLED during development: the 2s poll did a blocking sqlite3.connect
    on the asyncio event loop every tick, stalling all request handling.
    No background timer for now — invoke jobs manually when needed. To
    re-enable, uncomment the create_task below (and consider moving the
    DB calls off the loop via asyncio.to_thread first)."""
    # asyncio.create_task(
    #     jobs_lib.runner_loop(DB_PATH, LOGS_DIR, poll_interval=2.0)
    # )
    # print("[STARTUP] job runner spawned")
    print("[STARTUP] job runner DISABLED (no background poll; invoke jobs manually)")


# Slim projection for the list/sidebar. The sidebar (recipe_form_styled.html
# loadRecipes/renderRecipes) only renders these fields — keep ONLY them so the
# list payload drops the heavy body (ingredients/instructions/_cook/_measurements/
# nutrition/_identity/embedding-adjacent prose…). Nested shape preserved so the
# sidebar's r.data.* pickers work unchanged. If the sidebar ever renders a new
# field, ADD it here (else the card silently loses it) — see the getter list in
# recipe_form_styled.html renderRecipes().
#
# SIZE, and why this keeps needing attention: the original audit (2026-06-15)
# measured 702 master rows at ~13MB full / ~700KB slim. The corpus is now 5,435
# rows and the same projection weighed 6.89MB — the projection did not regress,
# the corpus grew 7.7x underneath it. Anything kept here is multiplied by the
# whole table, so "harmless little field" is not a category that exists.
#
# What is deliberately NOT here (measured 2026-08-20, master, 5,435 rows):
#   classification.story  0.37MB  } read only by renderRecipes' isEnriched(),
#   editorial.opinion     0.22MB  } which was defined and never called. Dead.
#   image (when a preview 1.64MB   getImage() prefers _source.previewImage and
#     image exists)               falls back to image[]; 5,295 of 5,435 rows
#                                 carried both, so the fallback was dead weight
#                                 on 97% of rows. Still emitted for the 140
#                                 pre-coopt rows that have no previewImage.
#   exceptionalism.basis' 0.45MB  renderExcBadge (library-shell.js) builds its
#     match_* / sigma_observed    tooltip from grade/score and basis.{model, n,
#                                 sigma_effective} ONLY. The match provenance is
#                                 still in the full record the card fetches on
#                                 click; it was never on screen from the list.
# Those are per-field sizes and do not sum exactly to the total, which also
# loses the JSON key overhead of the containers they emptied. End to end, over
# all 5,435 master rows and with byte-for-byte parity checked on every field
# the cards read: 6.89MB -> 4.40MB raw, 1.18MB -> 0.66MB gzipped.
_EXC_BASIS_KEYS = ("model", "n", "sigma_effective")


def _slim_exceptionalism(exc):
    """Grade + score + the three basis fields the badge tooltip prints."""
    if not isinstance(exc, dict):
        return exc
    out = {"score": exc.get("score"), "grade": exc.get("grade")}
    basis = exc.get("basis")
    if isinstance(basis, dict):
        out["basis"] = {k: basis[k] for k in _EXC_BASIS_KEYS if k in basis}
    return out


def _dish_top_fields(d: dict) -> dict:
    """The fields a dish page's top-recipes row takes from the recipe document. Runs
    on `data` or on Postgres' `card` (pgmigrate bcc_card keeps these paths)."""
    source = d.get("_source") or {}
    master = d.get("_master") or {}
    exc = master.get("exceptionalism") or {}
    scoring = d.get("_scoring") or {}
    return {
        "name": d.get("name") or "(no title)",
        "source_url": source.get("originalUrl") or "",
        "site_name": friendly_site_name(source.get("siteName"), source.get("originalUrl")),
        "queries": master.get("queries") or [],
        "search_line": master.get("search_line"),
        "seat_line": master.get("seat_line"),
        "grade": exc.get("grade"),
        "exc_score": exc.get("score"),
        "exc_basis": exc.get("basis") or {},
        "pa": scoring.get("pageAuthority"),
        "da": scoring.get("domainAuthority"),
        "ou": scoring.get("ouScore"),
        # Cooped og:image thumbnail (preferred) - falls back to the hotlinked
        # schema.org image[0] when the row pre-dates the coopt pipeline.
        "preview_image": source.get("previewImage") or "",
        "fallback_image": (d.get("image") or [None])[0] if isinstance(d.get("image"), list) else None,
    }


def _dish_award_fields(d: dict) -> dict:
    """The fields an editor's-choice row takes from the recipe document (data or card)."""
    src = d.get("_source") or {}
    sc = d.get("_scoring") or {}
    m = d.get("_master") or {}
    return {
        "name": d.get("name") or "(no title)",
        "source_url": src.get("originalUrl") or "",
        "site_name": friendly_site_name(src.get("siteName"), src.get("originalUrl")),
        "note": m.get("note"),
        "awarded_at": m.get("awarded_at"),
        "pa": sc.get("pageAuthority"),
        "da": sc.get("domainAuthority"),
        "ou": sc.get("ouScore"),
        "preview_image": src.get("previewImage") or "",
    }


def _recipe_list_data(d: dict) -> dict:
    out: dict = {"name": d.get("name")}
    cls = d.get("classification") or {}
    if cls:
        out["classification"] = {"chapter": cls.get("chapter")}
    sc = d.get("_scoring") or {}
    if sc:
        out["_scoring"] = {k: sc.get(k) for k in
                           ("ouScore", "pageAuthority", "domainAuthority", "rootDomain")}
    src = d.get("_source") or {}
    if src:
        out["_source"] = {k: src.get(k) for k in ("originalUrl", "previewImage", "siteName")}
    b = d.get("_batch") or {}
    if b:
        out["_batch"] = {"rank": b.get("rank"), "name": b.get("name")}
    m = d.get("_master")
    if isinstance(m, dict):
        out["_master"] = {"exceptionalism": _slim_exceptionalism(m.get("exceptionalism"))}
    if d.get("_grade") is not None:
        out["_grade"] = _slim_exceptionalism(d.get("_grade"))
    # Only the image the card will actually use. previewImage is the cooped
    # local copy and getImage() prefers it; shipping the original image[] too
    # just to have it lose a comparison is the single fattest thing this
    # projection used to do.
    if not (src.get("previewImage") or "").strip() and d.get("image") is not None:
        out["image"] = d.get("image")
    pv = d.get("provenance") or {}
    if pv.get("author"):
        out["provenance"] = {"author": pv.get("author")}
    return out


# ORDER BY for every entry in the sidebar's SORT_ORDERS table
# (recipe_form_styled.html). The two must stay in step: a key the client offers
# and the server does not know falls back to updated_desc, which would silently
# ignore the user's choice, so ADD BOTH SIDES when adding a sort.
#
# Null handling is not incidental — it is the contract the client comparator
# already established and this has to reproduce:
#   numbers  missing sorts LAST in BOTH directions, because null means "not
#            measured" and must never outrank a real value ([[absent is not
#            zero]]). SQLite puts NULLs first in ASC and last in DESC, so ASC
#            needs an explicit NULLS LAST and DESC gets one anyway for clarity.
#   text     the client mapped '' to U+FFFF so blanks sort last; the CASE does
#            the same for NULL and ''.
#   power    DERIVED as DA+PA, never read from the stored `_scoring.power`
#            (which is 0 on ~51% of master rows). The generated column is
#            already DA+PA, and SQLite's NULL arithmetic makes it NULL unless
#            BOTH operands exist — exactly the client's "one measured signal is
#            UNMEASURED, not half-powerful".
# Read the FACET COLUMNS, not json_extract. They already carry the
# TRIM/NULLIF normalisation, so "absent" and "blank" are the same NULL here and
# a plain NULLS LAST reproduces the client's '' -> U+FFFF blank-sinking without
# a CASE. `rank` has no column: it lives on 25 rows of 5,435, so it is not worth
# one until something other than this sort reads it.
_NAME_SQL = "bcc_sortkey(recipe_name)"
_CHAPTER_SQL = "bcc_sortkey(chapter)"


# EVERY sort ends in a total order. Measured over the 5,435 master rows, the
# share of rows sitting in a tie group is: page_authority 99.9%, power 99.9%,
# recipe_score 99.9%, batch rank 99.8%, chapter 100%, ou_score 92.9%, name 15.8%
# — and created_at 0%. Ties are the normal case here, not the edge, because PA
# saturates (0e2be0a measured the same thing from the other end).
#
# Without a total order the list is genuinely non-deterministic: SQLite's sorter
# is not stable, so two identical requests can return tied rows in different
# order, and any LIMIT/OFFSET paging on top of that can show a row twice or skip
# it entirely. The browser was no better — its stable sort merely FROZE whatever
# arbitrary order the fetch arrived in, which looked deterministic and wasn't.
#
# The tail follows the ruling already made in 0e2be0a for authority ranking:
# traffic DESC where we have it, insertion order otherwise. `id` last makes the
# order total, since it is unique and never null.
_TOTAL = "id ASC"
_AUTHORITY_TAIL = f"traffic DESC NULLS LAST, {_TOTAL}"

# THE DISH SCORE (curator 2026-12-04: "use the 'score' we're using in dishes for
# the time being"): rank_score from the dish's last scored run, the OU/power
# percentile blend 0-100 WITHIN that dish's cohort, keyed (dish, url). A master
# row reads its own dish's point; a personal row borrows the master row at the
# same URL. NULL = never scored (absent, not 0): it sorts last.
_DISH_SCORE_SQL = {
    "master_recipes": ("(SELECT dp.rank_score FROM dish_run_data_points dp "
                       "WHERE dp.dish_name = master_recipes.dish_key "
                       "AND dp.url = master_recipes.url_normalized)"),
    "recipes": ("(SELECT dp.rank_score FROM master_recipes mm JOIN dish_run_data_points dp "
                "ON dp.dish_name = mm.dish_key AND dp.url = mm.url_normalized "
                "WHERE mm.url_normalized = recipes.url_normalized LIMIT 1)"),
}


def _order_sql(order_by: str, table: str) -> str:
    """Fill a SORT_SQL clause's {SCORE} and {T} for `table` (one of two literals)."""
    return order_by.replace("{SCORE}", _DISH_SCORE_SQL[table]).replace("{T}", table)


SORT_SQL = {
    # Only meaningful alongside q= — with no text match temp.q_match does not
    # exist, so _recipes_search_impl falls back to the default rather than
    # letting a relevance sort reference a table that was never built.
    "relevance":    f"(SELECT rel FROM temp.q_match WHERE id = {{T}}.id) DESC, "
                    f"updated_at DESC, {_TOTAL}",
    "updated_desc": f"updated_at DESC, {_TOTAL}",
    "created_desc": f"created_at DESC, {_TOTAL}",
    "name_asc":     f"{_NAME_SQL} ASC NULLS LAST, {_TOTAL}",
    "score_desc":   f"{{SCORE}} DESC NULLS LAST, ou_score DESC NULLS LAST, {_AUTHORITY_TAIL}",
    "ou_desc":      f"ou_score DESC NULLS LAST, {_AUTHORITY_TAIL}",
    "pa_desc":      f"page_authority DESC NULLS LAST, {_AUTHORITY_TAIL}",
    "power_desc":   f"power DESC NULLS LAST, page_authority DESC NULLS LAST, {_AUTHORITY_TAIL}",
    "chapter_asc":  f"{_CHAPTER_SQL} ASC NULLS LAST, {_NAME_SQL} ASC NULLS LAST, {_TOTAL}",
    "quality":      f"ou_score DESC NULLS LAST, recipe_score DESC NULLS LAST, "
                    f"updated_at DESC, {_AUTHORITY_TAIL}",
    # "batch_rank" REMOVED 2026-09-19 (curator): it ordered by $._batch.rank, a field
    # of the pre-dish-refresh import pipeline that 21 of 10,940 master rows carry,
    # none written since 2026-05-28 - so it listed those 21 and then everything else
    # by name. Its successor, _master.rank, is a recipe's place WITHIN one dish and
    # is not a global order. A stale client asking for it falls back to the default.
    # THE HOTLIST (curator, 2026-08-24): publisher flagships — the pages that
    # ARE a site, ordered by their share of the publisher's tracked traffic.
    # The leading CASE sinks micro-site artifacts (a 2-visit page can be 100%
    # of a tiny domain) below anything with real volume; NULL pct (SERP-sourced
    # rows have no traffic data) sinks last.
    # The qualifying WHERE (traffic >= 1000, pct measured) is added in
    # _recipes_search_impl when this sort is chosen — hotlist SELECTS, so the
    # order itself is simple.
    "hotlist":      f"traffic_pct DESC, traffic DESC, {_TOTAL}",
}
DEFAULT_SORT = "updated_desc"

# Match tiers of a text search (see _materialise_text_match). Lower = closer to
# what was typed; with a query present every sort orders by tier first.
MATCH_TIER_DISH, MATCH_TIER_ABOUT, MATCH_TIER_CONTAINS = 0, 1, 2
MATCH_TIER_LABEL = {MATCH_TIER_DISH: "dish", MATCH_TIER_ABOUT: "title",
                    MATCH_TIER_CONTAINS: "ingredients"}


# List recipes for the given owner. user_id=0 returns the master collection
# (master_recipes table); any other value returns that owner's personal
# recipes. `summary=1` returns the slim list projection (the sidebar uses it —
# big payload win); `limit`/`offset` paginate (0 = all, the default). Default
# (no params) preserves the prior full-data behavior for any other consumer.
# ---------------------------------------------------------------------------
# Faceted search
# ---------------------------------------------------------------------------
# The filterable facets. Each maps a query parameter to the indexed generated
# column that answers it — never a json_extract, which is the whole point of
# those columns (SELECT DISTINCT cuisine: 471ms through JSON, 0.4ms through the
# indexed column). Adding a facet is one entry here: the WHERE, the dropdown,
# and the cascade all read this table, so they cannot drift apart.
FACET_COLUMNS = {
    "cuisine": "cuisine",
    "ethnicity": "ethnicity",
    "chapter": "chapter",
    # web | video | social (SOURCE_CLASS_SQL) - the lane tab in the recipe list.
    "source": "source_class",
}


def _search_where(user_id: int, filters: dict, q: str, *, skip: str = ""):
    """Build the WHERE for a search, optionally omitting ONE facet.

    `skip` is what makes the dropdowns cascade without dead-ending. A facet's
    own list is counted with every OTHER filter applied but not its own: pick
    Greek and the chapter list narrows to the 25 chapters that actually have
    Greek recipes, while the cuisine list still shows every cuisine, so you can
    switch away from Greek instead of having to clear it first. Counting a facet
    against its own filter would collapse it to the single value you chose.
    """
    clauses = ["user_id = ?"]
    params: list = [user_id]
    for key, col in FACET_COLUMNS.items():
        if key == skip:
            continue
        val = (filters.get(key) or "").strip()
        if val:
            clauses.append(f"{col} = ?")
            params.append(val)
    # Domain is a filter but NOT a facet column: it matches the url_normalized
    # prefix (full-host grain, same as the domains master). normalize_url strips
    # www. but keeps the original scheme, so both schemes are covered — two
    # sargable prefix LIKEs, no leading wildcard. The picker is fed from
    # GET /domains (friendly names), not from cascaded facet counts.
    if skip != "domain":
        host = (filters.get("domain") or "").strip().lower()
        host = host.removeprefix("https://").removeprefix("http://")
        host = host.removeprefix("www.").strip("/ ")
        if host:
            # Exact host AND its subdomains: giallozafferano.it must find
            # recipes living on ricette.giallozafferano.it (curator 2026-08-26 —
            # the picker showed the domain but selecting it returned nothing,
            # and the zero count hid it from the suggest list entirely).
            clauses.append(
                "(url_normalized LIKE 'http://' || ? || '/%' "
                "OR url_normalized LIKE 'https://' || ? || '/%' "
                "OR url_normalized LIKE 'http://%.' || ? || '/%' "
                "OR url_normalized LIKE 'https://%.' || ? || '/%')")
            params.extend([host, host, host, host])
    if q:
        # The text match is NOT inlined here — it is pre-resolved into a temp
        # table by _materialise_text_match and joined in, because this predicate
        # is the expensive one and every caller would otherwise re-run it. See
        # that function for the numbers.
        clauses.append("id IN (SELECT id FROM temp.q_match)")
    return " AND ".join(clauses), params


def _fts_query(raw: str) -> str:
    """Turn what a person typed into an FTS5 MATCH expression.

    RAW INPUT CAN NEVER REACH MATCH. FTS5 has its own grammar, so an unbalanced
    quote or a bare `-` is a syntax error, which would surface as a 500 on a
    search box — the one place users type whatever they like. Everything is
    quoted as a literal token and the operators are ones this function emits.

    Supported, in the shape people already expect from a search box:
        two words        -> both must appear (AND, not the OR FTS5 defaults to)
        "exact phrase"   -> kept together
        -word            -> excluded
        word OR word     -> either (and, or, not work in either case)
        author:kenji     -> the word must be in THAT field (FTS_FIELD_ALIASES:
        site:nytimes        name/title, dish, ingredient(s), cuisine,
                            author/chef/by, domain/site/publisher/host);
                            `site:"serious eats"` aims a phrase

    Bare-words-mean-AND is the important one. FTS5's implicit operator is OR, so
    passing "shrimp corn chowder" through untouched returns everything matching
    ANY of the three — thousands of rows, ranked plausibly enough that it looks
    like it worked.

    Two operators in a row collapse to the LAST one ("chicken AND NOT lemon" ->
    chicken NOT lemon): FTS5's NOT is binary, so the pair is a syntax error, and
    before 2026-10-17 it reached MATCH and the search box showed "Failed to
    load recipes".
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    tokens: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch.isspace():
            i += 1
            continue
        neg = False
        if ch == "-" and i + 1 < n and not raw[i + 1].isspace():
            neg, i = True, i + 1
            ch = raw[i]
        # A field prefix, read before the body so its colon survives the
        # scrub: `author:kenji`, `site:"serious eats"`. An unknown prefix
        # ("re:" in a title) is left in the body and scrubbed to a space.
        col = ""
        j = i
        while j < n and (raw[j].isalpha()):
            j += 1
        if (j + 1 < n and raw[j] == ":" and not raw[j + 1].isspace()
                and raw[i:j].lower() in FTS_FIELD_ALIASES):
            col = FTS_FIELD_ALIASES[raw[i:j].lower()]
            i = j + 1
            ch = raw[i]
        # "author: kenji" (a space after the colon) aims nothing: both words
        # stay plain, the colon is scrubbed with the other punctuation.
        if ch == '"':                      # quoted phrase, to the next quote or end
            j = raw.find('"', i + 1)
            body = raw[i + 1:] if j == -1 else raw[i + 1:j]
            i = n if j == -1 else j + 1
        else:
            j = i
            while j < n and not raw[j].isspace():
                j += 1
            body = raw[i:j]
            i = j
        # Keep only what FTS5 tokenizes anyway; this is what makes a stray
        # apostrophe or bracket harmless rather than fatal.
        body = "".join(c if (c.isalnum() or c.isspace()) else " " for c in body).strip()
        if not body:
            continue
        if body.upper() in ("AND", "OR", "NOT") and not neg and not col:
            tokens.append(body.upper())
            continue
        term = '"' + body + '"'
        if col:
            term = f"{col} : {term}"
        tokens.append(("NOT " if neg else "") + term)
    # Join with AND, but never around an operator — either one the user supplied
    # or the NOT this function generates for a -exclusion. FTS5's NOT is BINARY
    # ("a NOT b" = a and not b), so "AND NOT" is a syntax error rather than the
    # emphasis it looks like; two operators in a row keep the last.
    out: list[str] = []
    for t in tokens:
        starts_op = t.startswith("NOT ")
        is_op = t in ("AND", "OR", "NOT")
        if is_op and out and out[-1] in ("AND", "OR", "NOT"):
            out[-1] = t
            continue
        if starts_op and out and out[-1] in ("AND", "OR", "NOT"):
            out.pop()
        if (out and not starts_op and not is_op
                and out[-1] not in ("AND", "OR", "NOT")):
            out.append("AND")
        out.append(t)
    while out and out[-1] in ("AND", "OR", "NOT"):
        out.pop()
    # A leading NOT has no left operand and is a syntax error. "-lemon chicken"
    # means chicken without lemon, so the exclusions typed first are moved
    # behind everything else, which is parenthesised so an OR in it stays
    # whole: "(chicken OR turkey) NOT lemon". A query that is NOTHING but
    # exclusions ("-clam") has nothing to subtract from — FTS5 cannot express
    # "everything except clam" — and is treated as unusable rather than
    # guessed at.
    lead: list[str] = []
    while out and out[0].startswith("NOT "):
        lead.append(out.pop(0))
    while out and out[0] in ("AND", "OR", "NOT"):
        out.pop(0)
    if not out:
        return ""
    if lead:
        return "(" + " ".join(out) + ") " + " ".join(lead)
    return " ".join(out)


def _search_named_dish(conn, q: str):
    """The catalog dish the query names, if any: display name or alias, folded
    like the matcher's name-exact override with connector words (and/with/&)
    neutralized on BOTH sides. Exact folded equality only (Boston Cream Pie is
    not Cream Pie). None when the query names no dish."""
    from input.pipeline import dish_match

    def _conn_norm(s: str) -> str:
        s = f" {dish_match._fold_name(s)} "
        for w in (" and ", " with ", " & ", " w ", " n "):
            s = s.replace(w, " ")
        return " ".join(s.split())

    want = _conn_norm(q)
    if not want:
        return None
    idx: dict = {}
    for k, v in dish_match.name_index(conn).items():
        idx.setdefault(_conn_norm(k), v)
    return idx.get(want)


# FTS5 column -> the tsvector weight it carries in Postgres (bcc_recipe_fts:
# name and dish A, author and site B, ingredients C, cuisine D). Postgres has
# four weights for six columns, so a field search pairs up: `name:` also finds
# the dish, `author:` also finds the site. The ABOUT tier (FTS_ABOUT_COLUMNS) is
# exactly A and B.
FTS_PG_WEIGHT = {"name": "A", "dish": "A", "author": "B", "domain": "B",
                 "ingredients": "C", "cuisine": "D"}
# ts_rank's weights, in its order {D, C, B, A}: the bm25 column weights
# (name 10, dish 8, author 6, domain 4, ingredients 2, cuisine 1) scaled to 1.
FTS_PG_RANK_WEIGHTS = "{0.1, 0.2, 0.6, 1.0}"
_FTS5_TOKEN = re.compile(r'\(|\)|\bAND\b|\bOR\b|\bNOT\b|(\w+) : "([^"]*)"|"([^"]*)"')


def _fts5_to_tsquery(expr: str, about: bool = False) -> str:
    """The FTS5 expression _fts_query builds, as to_tsquery('bcc', ...) text.
    _fts_query has already reduced every term to letters, digits and spaces,
    so each word can be quoted as a lexeme with nothing to escape. Operator for
    operator: AND -> &, OR -> |, binary NOT -> & !, a quoted phrase -> <->,
    a field -> its weight. FTS5's precedence (NOT, AND, OR) is tsquery's, so the
    tree is the same. `about` restricts every term to the A/B weights: the
    tier-1 test (_materialise_text_match's second MATCH)."""
    out: list[str] = []
    for m in _FTS5_TOKEN.finditer(expr or ""):
        tok = m.group(0)
        if tok in ("(", ")"):
            out.append(tok)
        elif tok == "AND":
            out.append("&")
        elif tok == "OR":
            out.append("|")
        elif tok == "NOT":
            out.append("& !")
        else:
            col, body = (m.group(1), m.group(2)) if m.group(1) else ("", m.group(3))
            w = FTS_PG_WEIGHT.get(col, "")
            never = False
            if about:
                # A field outside the about columns cannot be "about": FTS5's
                # nested column filter is empty there, so the term never matches.
                never = bool(w) and w not in "AB"
                w = w or "AB"
            words = body.split()
            if not words:
                continue
            lex = [f"'{x}'" + (f":{w}" if w else "") for x in words]
            term = lex[0] if len(lex) == 1 else "(" + " <-> ".join(lex) + ")"
            out.append(f"({term} & !{term})" if never else term)
    return " ".join(out)


def _pg_text_match_cte(conn, user_id: int, q: str) -> tuple[str, list]:
    """Postgres: the text match as a CTE named q_match (id, rel, tier), the same
    rows and columns _materialise_text_match puts in temp.q_match. A CTE rather
    than a temp table: a pooled connection (and PgBouncer later) gives no
    guarantee the next statement lands on the session that made the table, and
    temp tables per search churn the catalog under load. Each statement that
    reads q_match carries this CTE; the GIN index on fts makes that cheap.
    rel is ts_rank (higher = better); identity dish members that the text did
    not hit rank just above the best text hit, as before."""
    table = _recipes_table_for(user_id)
    expr = _fts_query(q)
    if not expr:
        return ("q_match(id, rel, tier) AS (SELECT NULL::bigint, NULL::float8, NULL::int WHERE false)", [])
    try:
        dish = _search_named_dish(conn, q)
    except Exception as e:
        print(f"[SEARCH] dish-aware layer skipped: {e}")
        dish = None
    member = "(t.dish_effective = ? AND t.dish_effective_source IN ('assigned','matched'))"
    cte = (
        f"q_hits AS ("
        f" SELECT t.id, (t.fts @@ qq.x) AS hit, (t.fts @@ qa.x) AS about,"
        f"        ts_rank('{FTS_PG_RANK_WEIGHTS}', t.fts, qq.x) AS r, {member} AS is_dish"
        f"   FROM {table} t, to_tsquery('bcc', ?) qq(x), to_tsquery('bcc', ?) qa(x)"
        f"  WHERE t.fts @@ qq.x OR {member}), "
        f"q_match AS ("
        f" SELECT id,"
        f"        CASE WHEN hit THEN r"
        f"             ELSE COALESCE(MAX(r) FILTER (WHERE hit) OVER (), 0) + 1 END AS rel,"
        f"        CASE WHEN is_dish THEN {MATCH_TIER_DISH}"
        f"             WHEN about THEN {MATCH_TIER_ABOUT}"
        f"             ELSE {MATCH_TIER_CONTAINS} END AS tier"
        f"   FROM q_hits)")
    # Placeholders in text order: is_dish (select list), the two queries, the WHERE arm.
    return cte, [dish, _fts5_to_tsquery(expr), _fts5_to_tsquery(expr, about=True), dish]


def _materialise_text_match(conn, user_id: int, q: str) -> None:
    """Resolve the free-text match ONCE into temp.q_match, via FTS5.

    A search issues five queries — the match count, the page, and one count per
    facet — so the text predicate is resolved once and joined rather than
    re-evaluated by each. That mattered enormously when this was a LIKE driven
    by a Python callback (~43,000 callbacks, 964ms); it still matters, and the
    temp table also carries FTS5's bm25 rank so relevance ordering is available
    without running the match again.

    Rank is stored NEGATED. bm25() returns a more-negative number for a better
    match, which sorts correctly ascending but reads backwards everywhere else;
    flipping it here means `ORDER BY rel DESC` means what it says at every
    call site.

    Temp tables are per-connection and _db() hands out a fresh connection per
    request, so this cannot leak between callers.

    SQLite only: on Postgres the match is the q_match CTE (_pg_text_match_cte).
    """
    if db_lib.is_pg():
        return
    expr = _fts_query(q)
    table = _recipes_table_for(user_id)
    conn.execute("DROP TABLE IF EXISTS temp.q_match")
    if not expr:
        # The query was all punctuation. An empty FTS5 expression is a syntax
        # error, and matching everything would silently ignore what was typed,
        # so match nothing and let the caller report no results.
        conn.execute("CREATE TEMP TABLE q_match (id INTEGER PRIMARY KEY, rel REAL, tier INTEGER)")
        return
    fts = f"{table}_fts"
    # WEIGHTED bm25 (2026-09-05, the black-beans-rice search): unweighted, a
    # name hit counted the same as an ingredient-scatter hit, and bm25's
    # short-doc bias floated cocktails over the actual dish. Columns are
    # FTS_COLUMNS (name, dish, ingredients, cuisine, author, domain): a match
    # in the NAME or canonical dish is the recipe being ABOUT the query;
    # ingredients merely contain it; author and domain (2026-10-17) say whose
    # it is, weighted between the two.
    #
    # THE MATCH TIER (2026-10-17, curator: "best match works great, switch the
    # sort to the blend and it lists a whole bunch of irrelevant dishes").
    # The weights only ORDER the set; the set itself holds every row whose
    # ingredient list happens to contain the words. "lemon chicken" matched
    # 410 master rows of which 37 are about lemon chicken - the other 373
    # (Shawarma, Butter Chicken, braised short ribs) list lemon and chicken.
    # Best match buried them; any other sort let them lead. So each match
    # carries which column it was found in, and every sort orders by that
    # tier FIRST while a query is present (_recipes_search_impl):
    #   0  identity dish member (the dish-aware layer below)
    #   1  the query is in the name, the canonical dish, the author or the
    #      publisher (FTS_ABOUT_COLUMNS) - the recipe is ABOUT it, or is
    #      whose it is
    #   2  found only in the ingredients or the cuisine - it CONTAINS it
    # Tier 2 stays in the set (the ingredients index exists so "shrimp" can
    # reach a dish whose title never says so) but never outranks tier 1.
    conn.execute(
        f"CREATE TEMP TABLE q_match AS "
        f"SELECT rowid AS id, -bm25({fts}, 10.0, 8.0, 2.0, 1.0, 6.0, 4.0) AS rel, "
        f"{MATCH_TIER_CONTAINS} AS tier "
        f"FROM {fts} WHERE {fts} MATCH ?",
        [expr],
    )
    conn.execute(
        f"UPDATE temp.q_match SET tier = {MATCH_TIER_ABOUT} WHERE id IN "
        f"(SELECT rowid FROM {fts} WHERE {fts} MATCH ?)",
        ["{" + " ".join(FTS_ABOUT_COLUMNS) + "} : (" + expr + ")"],
    )
    # The sort and the page both look rows up by id; CREATE TABLE AS gives no key.
    conn.execute("CREATE INDEX temp.q_match_id ON q_match(id)")
    # DISH-AWARE layer (2026-09-01 — the beef-WITH-broccoli 15-vs-2): FTS ANDs
    # every typed word, so one connector ('with' where titles say 'and') hides
    # an entire dish. If the query names a catalog dish, display name or alias
    # — folded exactly like the matcher's name-exact override, with connector
    # words (and/with/&) neutralized on BOTH sides — then every row RESOLVING
    # to that dish (dish_effective: covers publisher-harvested rows too) joins
    # the match, ranked above the text hits. Exact folded equality only; the
    # token-subset trap stays rejected (Boston Cream Pie ≠ Cream Pie).
    try:
        dish = _search_named_dish(conn, q)
        if dish:
            top = conn.execute(
                "SELECT COALESCE(MAX(rel), 0) FROM temp.q_match").fetchone()[0]
            # IDENTITY ONLY — never the 'nearest' rung (2026-09-05, the
            # black-beans-rice search: Mojito led the results because its
            # REJECTED match's nearest candidate was this dish, and
            # dish_effective serves that rung for gear inheritance). A
            # search for a dish means recipes that ARE the dish:
            # assigned or confidently matched, nothing looser.
            conn.execute(
                f"INSERT INTO temp.q_match(id, rel, tier) "
                f"SELECT id, ?, {MATCH_TIER_DISH} FROM {table} WHERE dish_effective = ? "
                f"AND dish_effective_source IN ('assigned','matched') "
                f"AND id NOT IN (SELECT id FROM temp.q_match)",
                (float(top or 0) + 1.0, dish))
            # A text hit that is ALSO a member of the named dish is the dish.
            conn.execute(
                f"UPDATE temp.q_match SET tier = {MATCH_TIER_DISH} WHERE id IN "
                f"(SELECT id FROM {table} WHERE dish_effective = ? "
                f"AND dish_effective_source IN ('assigned','matched'))",
                (dish,))
    except Exception as e:
        print(f"[SEARCH] dish-aware layer skipped: {e}")


def _recipes_search_impl(*, user_id: int, q: str, cuisine: str, ethnicity: str,
                         chapter: str, domain: str = "", source: str = "", sort: str,
                         limit: int, offset: int, facets: int) -> dict:
    """One page of matching rows plus every dropdown's options, in one request.

    Returns an ENVELOPE, unlike GET /recipes which returns a bare array. The
    counts are the reason: a list UI has to say "129 of 5,435" and populate its
    filters, and issuing four more requests to learn that would undo the saving.
    GET /recipes keeps its array shape for the full-record consumers.
    """
    table = _recipes_table_for(user_id)
    filters = {"cuisine": cuisine, "ethnicity": ethnicity, "chapter": chapter,
               "domain": domain,
               # An unknown class is ignored, not an empty list: a stale client
               # must not make the recipes look gone.
               "source": source if source in SOURCE_CLASSES else ""}
    q = (q or "").strip()

    order_by = SORT_SQL.get(sort) or SORT_SQL[DEFAULT_SORT]
    if sort == "relevance" and not q:
        order_by = SORT_SQL[DEFAULT_SORT]
    # BEST MATCH ALWAYS, then the chosen order within it (curator, 2026-10-17):
    # with a query present the match tier leads EVERY sort, so the blend ranks
    # the lemon-chicken recipes among themselves and the 373 rows that merely
    # list lemon and chicken follow, in the same order, below them. Without
    # the tier the OU sort put Shawarma and Butter Chicken first. See
    # _materialise_text_match for the tiers.
    if q:
        order_by = f"(SELECT tier FROM temp.q_match WHERE id = {{T}}.id) ASC, {order_by}"
    # Relevance and the tier read temp.q_match, which is named per request;
    # bind the table.
    order_by = _order_sql(order_by, table)
    score_col = _DISH_SCORE_SQL[table]
    # THE HOTLIST IS A SELECTION, not just an ordering — and it is ONE page
    # per publisher (curator, 2026-08-24, second correction: 1,683 qualifying
    # rows "sorted by pct" read as noise — the hotlist means THE hot page of
    # each site). The window picks each domain's top share among rows with
    # real volume (>=1000/mo) and a measured share; ~95 rows, one flagship
    # per measured publisher. Applied to matched-count, rows AND facet counts
    # so "N of total" and the dropdowns all describe the same set. user_id is
    # a framework-validated int, safe to inline.
    # RESOLVED ONCE per request into temp.hot_ids (2026-09-19), like the text
    # match: the selection used to be inlined into all SIX queries a search
    # issues, so its cost was paid six times (6 x 341 ms = 2.1 s for 7 rows).
    # The WHERE below restates idx_<table>_hotlist's partial predicate verbatim
    # - that is what lets the planner use the index.
    extra_where = ""
    hot_select = ""
    if sort == "hotlist":
        hot_select = (
            f"SELECT id FROM ("
            f"SELECT id, ROW_NUMBER() OVER (PARTITION BY source_host "
            f"ORDER BY traffic_pct DESC, traffic DESC) rn "
            f"FROM {table} WHERE user_id = {int(user_id)} "
            f"AND traffic >= 1000 AND traffic_pct IS NOT NULL) WHERE rn = 1")
        extra_where = " AND id IN (SELECT id FROM temp.hot_ids)"
    limit = max(1, min(int(limit or 200), 1000))
    offset = max(0, int(offset or 0))

    pg = db_lib.is_pg()
    try:
        with _db() as conn:
            # Postgres: no temp tables (see _pg_text_match_cte). Every statement
            # below goes through _w, which, on Postgres, drops the temp. prefix and
            # puts in front the CTEs the statement actually reads.
            ctes: dict = {}
            if q:
                if pg:
                    ctes["q_match"] = _pg_text_match_cte(conn, user_id, q)
                else:
                    _materialise_text_match(conn, user_id, q)
            if hot_select:
                if pg:
                    ctes["hot_ids"] = (f"hot_ids AS ({hot_select})", [])
                else:
                    conn.execute("DROP TABLE IF EXISTS temp.hot_ids")
                    conn.execute(f"CREATE TEMP TABLE hot_ids AS {hot_select}")

            def _w(sql: str, params: list) -> tuple[str, list]:
                if not pg:
                    return sql, params
                sql = sql.replace("temp.q_match", "q_match").replace("temp.hot_ids", "hot_ids")
                use = [k for k in ctes if k in sql]
                if not use:
                    return sql, params
                head = ", ".join(ctes[k][0] for k in use)
                pre = [x for k in use for x in ctes[k][1]]
                return f"WITH {head} {sql}", [*pre, *params]

            where, params = _search_where(user_id, filters, q)
            where += extra_where
            matched = conn.execute(*_w(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", params)
            ).fetchone()[0]
            total = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", [user_id]
            ).fetchone()[0]

            # `relevance` rides along when a query is present (2026-09-05
            # curator ask): the weighted-bm25 rank (higher = better), or the
            # flat above-text boost for identity dish members — so a caller
            # can SEE why a row placed where it did. NULL when no query.
            rel_col = (f", (SELECT rel FROM temp.q_match WHERE id = {table}.id), "
                       f"(SELECT tier FROM temp.q_match WHERE id = {table}.id)"
                       if q else ", NULL, NULL")
            # TWO STEPS, so the optimizer can choose well ON ITS OWN (2026-09-19).
            # Selecting `data` means no index can ever cover the page query, so
            # the planner picks among the owner-led indexes blind to the one cost
            # that matters here: a virtual column read from a ~16 KB JSON. After
            # an ANALYZE it moved the name sort onto an index without recipe_name
            # and the sort went 44 ms -> 395 ms (every row's JSON parsed to sort
            # 11k names). The inner query asks only for ids, so an index that
            # carries the sort key COVERS it and wins on the planner's own
            # costing; the outer query then opens `data` for one page of rows.
            # No INDEXED BY: a hint would break under filters and on rename.
            # Postgres reads `card` (pgmigrate bcc_card): the document cut to what
            # _recipe_list_data reads, same shape, ~0.9 KB instead of ~15 KB.
            _list_doc = "card" if pg else "data"
            if pg and q:
                # Postgres: join the match ONCE. The per-row lookups above read a
                # CTE Postgres materializes (it is referenced more than once) and
                # has no index on, so each was a scan per row: quadratic, 980 ms
                # for "chicken -lemon" (2,716 hits). qm_* names keep `id` in
                # {where} pointing at the recipe row.
                qm_order = re.sub(r"\(SELECT (rel|tier) FROM temp\.q_match WHERE id = \w+\.id\)",
                                  r"qm.qm_\1", order_by)
                page_sql = (
                    f"SELECT {table}.id, recipe_id, user_id, {_list_doc}, source_changed_at, "
                    f"created_at, updated_at, qm.qm_rel, qm.qm_tier, source_class, {score_col} FROM {table} "
                    f"JOIN (SELECT id AS qm_id, rel AS qm_rel, tier AS qm_tier FROM q_match) qm "
                    f"  ON qm.qm_id = {table}.id "
                    f"WHERE {where} ORDER BY {qm_order} LIMIT ? OFFSET ?")
            else:
                page_sql = (
                    f"SELECT id, recipe_id, user_id, {_list_doc}, source_changed_at, "
                    f"created_at, updated_at{rel_col}, source_class, {score_col} FROM {table} WHERE id IN ("
                    f"SELECT id FROM {table} WHERE {where} "
                    f"ORDER BY {order_by} LIMIT ? OFFSET ?) "
                    f"ORDER BY {order_by}")
            rows = conn.execute(*_w(page_sql, [*params, limit, offset])).fetchall()

            out = []
            for row in rows:
                try:
                    data = json.loads(row[3])
                except json.JSONDecodeError as e:
                    print(f"[SEARCH] skipping unparseable recipe {row[1]}: {e}")
                    continue
                out.append({
                    "id": row[0], "recipe_id": row[1], "user_id": row[2],
                    "data": _recipe_list_data(data),
                    "source_changed_at": row[4], "created_at": row[5],
                    "updated_at": row[6], "bccUrl": _bcc_permalink(row[1]),
                    "relevance": round(row[7], 3) if row[7] is not None else None,
                    # Where the query was found - why the row placed where it did.
                    "match": MATCH_TIER_LABEL.get(row[8]),
                    # web | video | social - the lane (SOURCE_CLASS_SQL).
                    "source_class": row[9],
                    # The dish score (rank_score, 0-100 within the recipe's dish);
                    # None = never scored.
                    "score": round(row[10], 1) if row[10] is not None else None,
                })

            facet_counts: dict = {}
            if facets:
                for key, col in FACET_COLUMNS.items():
                    fw, fp = _search_where(user_id, filters, q, skip=key)
                    fw += extra_where
                    facet_counts[key] = [
                        {"value": v, "count": n}
                        for v, n in conn.execute(*_w(
                            f"SELECT {col}, COUNT(*) FROM {table} WHERE {fw} "
                            f"AND {col} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 ASC",
                            fp),
                        ).fetchall()
                    ]
                # Site counts, LIVE from the same predicate the filter runs
                # (host = url_normalized between :// and the next /), cascaded
                # like every other facet (skip='domain'). The picker used to
                # label options with domains.master_recipe_count — a stored
                # counter that neither cascades nor matches the prefix filter,
                # which read as "numbers that don't correlate" (curator,
                # 2026-08-24). ~7k plain-column rows; milliseconds.
                fw, fp = _search_where(user_id, filters, q, skip="domain")
                fw += extra_where
                host_expr = ("substr(substr(url_normalized, instr(url_normalized,'://')+3), 1, "
                             "instr(substr(url_normalized, instr(url_normalized,'://')+3) || '/', '/') - 1)")
                facet_counts["domain"] = [
                    {"value": v, "count": n}
                    for v, n in conn.execute(*_w(
                        f"SELECT {host_expr} AS h, COUNT(*) FROM {table} WHERE {fw} "
                        f"AND url_normalized != '' GROUP BY h ORDER BY 2 DESC, 1 ASC",
                        fp),
                    ).fetchall() if v
                ]
    except Exception as e:
        print(f"[ERROR] recipe search failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e

    # ---- SEMANTIC NEAR-MISSES ------------------------------------------
    # Lexical search is exact: when the words are not there it returns nothing,
    # which is correct and unhelpful. The identity vectors answer the other
    # question — "what dish is this?" — so a query with no literal match can
    # still be answered with what the user probably meant. Measured: "shrimp and
    # corn chowder" has no lexical match anywhere in the corpus, and the vectors
    # return lobster-and-corn chowder, chicken corn chowder, creamy corn chowder.
    #
    # ONLY ON A MISS, deliberately. Embedding the query is a network round trip
    # (~200-900ms) against a search path that is otherwise ~1ms, and the facet
    # dialog re-queries on every dropdown change. Spending that on a search that
    # already succeeded would make the common case pay for the rare one.
    #
    # Returned SEPARATELY from rows, never merged into them: these did not match
    # what was asked for, and presenting them as though they did is how a search
    # box starts lying. The caller labels them.
    # Two gates, both learned from watching it misbehave.
    #
    # A query that produced no usable FTS expression ("((((") has no searchable
    # content, so there is nothing to be near. Embedding it spent 700ms — the
    # slowest path in the endpoint — to return "test" and Tonkotsu Ramen.
    #
    # And a floor, because a nearest neighbour always exists: cosine is a
    # ranking, not a verdict. Real hits sit far above it ("shrimp and corn
    # chowder" -> lobster-and-corn chowder at 0.69, "something brothy and
    # warming" -> hot pot broth at 0.49); the junk run topped out at 0.46 with
    # numbers trailing to 0.23. 0.45 separates those two populations on the
    # evidence available, and is a threshold to revisit with more, not a
    # constant anyone derived.
    SUGGESTION_FLOOR = 0.45
    suggestions: list = []
    if q and matched == 0 and offset == 0 and _fts_query(q):
        try:
            from input.pipeline.embeddings import embed_text
            from input.pipeline import vector_store
            with _db() as vconn:
                vector_store.enable_vec(vconn)
                qvec = embed_text(q)
                near = vector_store.find_similar_master_recipes(vconn, qvec, k=6)
                if near:
                    ids = [n["id"] for n in near]
                    marks = ",".join("?" * len(ids))
                    by_id = {
                        r[0]: r for r in vconn.execute(
                            f"SELECT id, recipe_id, recipe_name FROM master_recipes "
                            f"WHERE id IN ({marks})", ids)
                    }
                    for n in near:
                        row = by_id.get(n["id"])
                        if not row:
                            continue
                        sim = 1 - (n["distance"] ** 2) / 2   # cosine on unit vectors
                        if sim < SUGGESTION_FLOOR:
                            continue
                        suggestions.append({
                            "recipe_id": row[1],
                            "name": row[2],
                            "dish": n.get("dish"),
                            "similarity": round(sim, 3),
                            # WHICH COLLECTION THIS LIVES IN. Suggestions come
                            # from master_recipes ALWAYS — the vector index is
                            # the master one — regardless of the user_id being
                            # browsed. The client opens a row by
                            # /recipes/{id}?user_id=…, and sending the browsed
                            # user_id looked the master id up in the personal
                            # table: 404, and a click that did nothing. Rows
                            # carry their own user_id for exactly this reason;
                            # suggestions now do too.
                            "user_id": 0,
                        })
        except Exception as e:
            # A search that found nothing must not become a search that errored.
            print(f"[SEARCH] semantic suggestions unavailable: {type(e).__name__}: {e}")

    print(f"[SEARCH] user={user_id} q={q!r} {filters} sort={sort or DEFAULT_SORT} "
          f"-> {matched}/{total}, returning {len(out)} from offset {offset}"
          + (f", {len(suggestions)} suggestion(s)" if suggestions else ""))
    return {
        "suggestions": suggestions,
        "rows": out,
        "total": total,
        "matched": matched,
        "limit": limit,
        "offset": offset,
        "hasMore": offset + len(out) < matched,
        "sort": sort or DEFAULT_SORT,
        "filters": {k: v for k, v in filters.items() if v},
        "q": q,
        "facets": facet_counts,
    }


# --- Curated data: page cap + daily budget for non-staff (pentest 2026-12-19) ---
# One member account could pull all 22,785 curated recipes in a single request
# (GET /recipes?user_id=0, 318 MB). The recipes are the company's asset, so a
# non-staff caller gets at most `member_page_cap` rows a request (the app's own
# list asks for 100) and `member_daily_curated_rows` rows a day. Staff are
# unlimited. The day's tally is the usage_daily table (one row per person per
# day, 2026-12-19), so a restart no longer resets it and the history stays.
_USAGE_DAILY_READY = False


def _usage_daily_add(uid: int, day: str, rows: int) -> int:
    """Add `rows` to (uid, day); -> the total BEFORE adding."""
    global _USAGE_DAILY_READY
    with _db() as conn:
        if not _USAGE_DAILY_READY:
            conn.execute("""CREATE TABLE IF NOT EXISTS usage_daily (
                                user_id      INTEGER NOT NULL,
                                day          TEXT NOT NULL,
                                curated_rows INTEGER NOT NULL DEFAULT 0,
                                PRIMARY KEY (user_id, day))""")
            conn.commit()
            _USAGE_DAILY_READY = True
        row = conn.execute("SELECT curated_rows FROM usage_daily WHERE user_id = ? AND day = ?",
                           (uid, day)).fetchone()
        used = int(row[0]) if row else 0
        if rows:
            conn.execute("INSERT INTO usage_daily (user_id, day, curated_rows) VALUES (?, ?, ?) "
                         "ON CONFLICT (user_id, day) DO UPDATE SET "
                         "curated_rows = usage_daily.curated_rows + excluded.curated_rows",
                         (uid, day, rows))
            conn.commit()
    return used


def _curated_allowance(request: Request, limit: int) -> int:
    """-> the limit to use for a curated (user_id=0) read; 429 when the day's
    budget is spent. Staff get their limit unchanged."""
    caller = _caller_or_cookie(request) or {}
    if auth_lib.is_staff(caller):
        return limit
    from input.pipeline.system_config import get_setting
    try:
        cap = max(1, int(get_setting("member_page_cap", 100)))
        budget = max(0, int(get_setting("member_daily_curated_rows", 3000)))
    except Exception:
        cap, budget = 100, 3000
    lim = cap if (not limit or limit <= 0 or limit > cap) else int(limit)
    try:
        uid = int(caller.get("user_id"))
    except (TypeError, ValueError):
        uid = -1                          # no identifiable caller: one shared bucket
    day = time.strftime("%Y-%m-%d")
    used = _usage_daily_add(uid, day, 0)
    if used >= budget:
        print(f"[QUOTA] user {uid} refused: {used} curated rows today (budget {budget})")
        raise HTTPException(status_code=429, detail="You've reached today's browsing limit. Please come back tomorrow.")
    _usage_daily_add(uid, day, lim)
    if used < budget * 0.8 <= used + lim:
        print(f"[QUOTA] user {uid} passed 80% of today's curated budget ({used + lim}/{budget})")
    return lim


@app.get("/recipes")
def list_recipes(request: Request, user_id: int = PLACEHOLDER_USER_ID, summary: int = 0,
                 limit: int = 0, offset: int = 0, sort: str = DEFAULT_SORT):
    if user_id != 0:
        _require_owner(request, user_id)
    else:                                 # curated: capped for non-staff
        limit = _curated_allowance(request, limit)
    table = _recipes_table_for(user_id)
    # An unknown key means the client offers a sort this server has never heard
    # of — almost always a deploy skew. Fall back to the default rather than
    # 400, but SAY SO: silently ignoring the user's chosen order is the failure
    # mode where the list looks fine and is simply wrong.
    order_by = SORT_SQL.get(sort)
    if order_by is None:
        if sort != DEFAULT_SORT:
            print(f"[LIST] unknown sort {sort!r} — falling back to {DEFAULT_SORT}")
        order_by = SORT_SQL[DEFAULT_SORT]
    order_by = _order_sql(order_by, table)
    print(f"[LIST] List recipes user_id={user_id} table={table} summary={summary} "
          f"limit={limit} sort={sort}")
    try:
        with _db() as conn:
            # summary on Postgres: `card` (bcc_card), the document cut to what
            # _recipe_list_data reads - ~0.9 KB a row instead of ~15 KB.
            doc = "card" if (summary and db_lib.is_pg()) else "data"
            sql = (f"SELECT id, recipe_id, user_id, {doc}, source_changed_at, created_at, updated_at "
                   f"FROM {table} WHERE user_id = ? ORDER BY {order_by}")
            params: list = [user_id]
            if limit and limit > 0:
                sql += " LIMIT ? OFFSET ?"
                params += [int(limit), max(0, int(offset))]
            rows = conn.execute(sql, params).fetchall()
            result = []
            for row in rows:
                try:
                    data = json.loads(row[3])
                except json.JSONDecodeError as e:
                    print(f"[WARN] Failed to parse recipe {row[1]}: {e}")
                    continue
                result.append({
                    "id": row[0],
                    "recipe_id": row[1],
                    "user_id": row[2],
                    "data": _recipe_list_data(data) if summary else data,
                    "source_changed_at": row[4],
                    "created_at": row[5],
                    "updated_at": row[6],
                    "bccUrl": _bcc_permalink(row[1]),
                })
            print(f"[OK] Returning {len(result)} recipes")
            return result
    except Exception as e:
        print(f"[ERROR] Error in list_recipes: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


def _grade_recipe_on_save(recipe_dict: dict, *, user_id: int) -> None:
    """Stamp Exceptionalism grade on the recipe dict in place.

    Master rows: result lands at `_master.exceptionalism` (existing
    shape — batch path already populates it this way; we fill in for
    rows that came through other paths).
    Personal rows: result lands at top-level `_grade` so the form's
    badge component reads one location regardless of table.

    Cohort selection:
      - Master rows with `_master.dish`: grade against that dish's
        stored last_ou_fit (cohort known).
      - Master rows without `_master.dish` OR personal rows: embedding-
        match to a dish; below threshold → no grade.

    DA/PA come from `_scoring.{pageAuthority, domainAuthority}` which
    the extract step already populated via Moz. No Moz call here —
    we trust the freshness of what just landed (TTL refresh handled
    elsewhere by url_scoring's get_or_create_url_metadata).

    Best-effort: any failure leaves the recipe ungraded (em-dash in
    UI) rather than blocking the save.
    """
    scoring = recipe_dict.get("_scoring") or {}
    da = scoring.get("domainAuthority")
    pa = scoring.get("pageAuthority")
    if da is None or pa is None:
        return  # no Moz scores → can't grade

    is_master = (user_id == 0)
    master_block = recipe_dict.get("_master") or {}

    # Path 1 — already stamped (batch path). Don't overwrite.
    if is_master and master_block.get("exceptionalism"):
        return

    # Path 2 — explicit cohort via _master.dish
    explicit_dish = (master_block.get("dish") or "").strip() if is_master else ""
    grade: Optional[dict] = None
    if explicit_dish:
        try:
            with _db() as conn:
                dish_row = dishes_lib.get_dish(conn, explicit_dish)
            if dish_row and dish_row.get("last_ou_fit"):
                grade = compute_exceptionalism(
                    da, pa, dish_row["last_ou_fit"],
                    matched_dish=explicit_dish,
                    match_method="explicit",
                )
        except Exception as e:
            print(f"[GRADE] explicit-cohort lookup failed for {explicit_dish!r}: {e}")

    # Path 3 — embedding match (any row without an explicit dish, or
    # explicit-path failed)
    if grade is None:
        try:
            with _db() as conn:
                match = find_best_dish_match(conn, recipe_dict)
            if match and match.get("ou_fit"):
                grade = compute_exceptionalism(
                    da, pa, match["ou_fit"],
                    matched_dish=match["dish_name"],
                    match_confidence=match["confidence"],
                    match_method=("embedding-match-narrow"
                                  if match.get("chapter_filtered")
                                  else "embedding-match-wide"),
                )
        except Exception as e:
            print(f"[GRADE] embedding match failed: {e}")

    # Path 4 — chapter-level fallback. Triggered when neither the
    # explicit dish fit nor the embedding-matched dish fit produced
    # a usable grade (typical cause: dish cohort below_min_n=25).
    # The chapter cohort is broader and noisier but covers the niche-
    # dish gap so recipes still show grades rather than em-dashes.
    if grade is None:
        chapter = ((recipe_dict.get("classification") or {}).get("chapter") or "").strip()
        if chapter:
            try:
                from input.pipeline.chapters import get_chapter_fit
                with _db() as conn:
                    ch_fit = get_chapter_fit(conn, chapter)
                if ch_fit and ch_fit.get("used"):
                    grade = compute_exceptionalism(
                        da, pa, ch_fit,
                        matched_dish=chapter,
                        match_method="chapter-fallback",
                    )
            except Exception as e:
                print(f"[GRADE] chapter-fallback failed for {chapter!r}: {e}")

    if grade is None:
        print(f"[GRADE] no cohort match → ungraded")
        return

    if is_master:
        master_block["exceptionalism"] = grade
        recipe_dict["_master"] = master_block
    else:
        recipe_dict["_grade"] = grade

    basis = grade.get("basis") or {}
    print(f"[GRADE] {grade.get('grade')} (score={grade.get('score')}) "
          f"via {basis.get('match_method') or 'explicit'} "
          f"dish={basis.get('matched_dish') or explicit_dish!r}")


# Save (insert or update) a recipe
# Moz-derived `_scoring` keys. Every one is a MEASUREMENT: absent means we could
# not measure it, and 0 is not a legal measured value for any of them — Moz PA/DA
# are >= 1 for any page it has crawled, and a cohort percentile of exactly 0.0
# alongside fieldN 0 means there was no cohort, not that the recipe came last.
# The authority half comes from MOZ_SCORING_FIELDS — the same tuple
# apply_moz_scores writes and clear_moz_scores removes — minus mozHttpCode
# (see below). The cohort half is batch-derived and belongs to this module.
# One list of "what the Moz writer touches", so a field added there cannot be
# forgotten by the sanitizer that has to recognise its unmeasured zero.
_MOZ_SCORING_KEYS = tuple(
    k for k in MOZ_SCORING_FIELDS if k != "mozHttpCode"
) + ("ouPercentile", "powerPercentile", "fieldAvgPower",
     "fieldMaxPower", "fieldMinPower", "fieldN",
     "dishCompetitivenessPct")
# Of those, the COHORT-derived ones — computed only when a batch ranked this row
# against its peers. For these, 0.0 is a LEGAL measurement: PERCENT_RANK gives
# exactly 0.0 to the bottom-ranked member of every cohort, and fieldMinPower is
# the cohort's floor. `fieldN` is NOT here — fieldN 0 really does mean no cohort.
_COHORT_SCORING_KEYS = ("ouPercentile", "powerPercentile", "fieldMinPower")
# DELIBERATELY NOT IN THAT LIST: `mozHttpCode`. It is the one _scoring field
# where 0 is a REAL measurement — "Moz answered and has no data for this URL",
# i.e. any PA on the row is a placeholder. Stripping it would delete exactly the
# finding it exists to record. See input/pipeline/url_scoring.moz_http_status.


def _render_retry_would_help(url: str) -> tuple[bool, str]:
    """Is a forced-render retry of `url` capable of returning anything new?

    The retry exists for a JS publisher whose recipe card loads late: the first
    STATIC fetch gets a shell, a rendered fetch gets the card. That is a real
    case and it stays.

    It is useless when the domain is already `render_required`: the first fetch
    ALREADY rendered, so `fetch_render=True` re-issues a byte-identical request.
    That is the condition checked here, and it is knowable from one DB read
    before paying anything.

    Measured on job 822 (177milkstreet.com, render_required): five winners each
    paid TWO full unblocker fetches and TWO LLM extracts to reach the same
    "fewer than 2 ingredients (0)" verdict. The second of each pair could not
    have gone differently.

    A second condition is real but NOT implemented here: a page declaring
    itself paywalled (`isAccessibleForFree: false`) cannot be rendered into
    content the server never sent. Wiring it needs the fetched HTML, which this
    function does not have — and for the case that prompted R6 it is redundant,
    since that publisher is render_required anyway.

    Returns (worth_trying, why_not).
    """
    try:
        from urllib.parse import urlparse as _urlparse
        from input.pipeline import domains_lib
        from input.pipeline.url_utils import root_domain as _rootd
        host = (_urlparse(url).hostname or "").lower()
        with _db() as conn:
            row = domains_lib.get_domain(conn, host) or domains_lib.get_domain(conn, _rootd(url) or "")
        if row and row.get("render_required"):
            return False, ("domain is render_required, so the first fetch already "
                           "rendered — the retry is the same request")
    except Exception as e:
        # Unknown policy: keep the retry. Never let a lookup failure remove a
        # recovery path — the whole point of the retry is the uncertain case.
        print(f"[WARN] render-retry policy lookup failed (retrying anyway): {e}")
    return True, ""


def _sanitize_scoring(recipe: dict, url_normalized: str = "") -> None:
    """Strip UNMEASURED zeros out of `_scoring`, and say why they are missing.

    The recipe form serialises its whole scoring section on every save, so an
    input it never received a value for is submitted as 0.0. Saved verbatim, a
    DA-88 publisher is recorded as domainAuthority 0 — indistinguishable from a
    real measurement, and it sits at the floor of every ranking dimension.

    Observed 2026-08-03 on a sun-sentinel.com bookmarklet grab: the article was
    three days old, Moz had not crawled it yet (all four URL variants http_code
    0), score_url_via_moz correctly returned None — and the save wrote a complete
    block of zeros anyway. Same failure as the _scoring.power bug fixed on
    2026-07-30 across 1,881 rows, arriving by a different route: there the writer
    invented the zero, here the form did and the writer accepted it.

    The rule, third time of asking: a value we could not compute must be ABSENT.
    Absent is honest, re-scoreable, and reads correctly everywhere — the metabase
    cache already stores NULL for exactly this state.

    `scoringNote` records WHY, because "no score" with no explanation is the thing
    that sends someone digging through logs. A page Moz has not crawled YET (fresh
    article on a known publisher) is a different situation from one it will never
    crawl, and the note distinguishes them.
    """
    scoring = recipe.get("_scoring")
    if not isinstance(scoring, dict):
        return
    # A cohort was computed iff fieldN says so. When it was, the cohort-derived
    # zeros are REAL (the bottom row of any ranking is the 0th percentile) and
    # must survive — same exemption logic as mozHttpCode above, established by
    # measurement: 26 master rows had already lost a true percentile this way,
    # each of them the lowest-power row of its own dish batch, and each stamped
    # with a scoringNote blaming "saved outside a dish batch" while sitting IN one.
    try:
        _field_n = float(scoring.get("fieldN") or 0)
    except (TypeError, ValueError):
        _field_n = 0.0
    _strip_keys = (_MOZ_SCORING_KEYS if _field_n <= 0 else
                   tuple(k for k in _MOZ_SCORING_KEYS if k not in _COHORT_SCORING_KEYS))
    dropped = [k for k in _strip_keys
               if k in scoring and isinstance(scoring[k], (int, float))
               and not isinstance(scoring[k], bool) and float(scoring[k]) == 0.0]
    # An UNSCORED row needs the explanation just as much as a zero-stripped one —
    # arguably more, since there is nothing on screen to interpret. Observed
    # 2026-08-13 on the sun-sentinel swordfish bookmarklet grab: the form now
    # submits nulls rather than 0.0 (the absent-not-zero fix working as intended),
    # so `dropped` was empty, this function returned here, and the note that
    # exists precisely to stop someone digging through logs was never written.
    # The trigger is the STATE (no page authority), not the repair.
    _unscored = scoring.get("pageAuthority") is None
    if not dropped and not _unscored:
        return
    for k in dropped:
        scoring.pop(k, None)
    if not (scoring.get("fieldScope") or "").strip():
        scoring.pop("fieldScope", None)

    # Why — and be accurate about WHICH thing was missing. If pageAuthority
    # survived, Moz answered fine and only the dish-cohort signals were absent
    # (a recipe saved outside a batch has no cohort to be a percentile of). Saying
    # "no Moz data" there would send the reader to the wrong place.
    if _field_n > 0 and dropped:
        # It WAS in a batch — fieldN proves it. Do not repeat the no-cohort story.
        reason = (f"ranked in a cohort of {int(_field_n)}; the dropped field(s) "
                  f"{dropped} arrived as an unmeasured 0 from the caller")
    elif scoring.get("pageAuthority") is not None:
        reason = ("saved outside a dish batch, so there was no cohort to rank "
                  "against — Moz page/domain authority above is measured")
    else:
        reason = "no Moz data at save time"
        try:
            with _db() as conn:
                ensure_metabase_url_table(conn)
                row = get_metabase_url(conn, url_normalized) if url_normalized else None
            if not row:
                reason = "URL was never submitted to Moz"
            else:
                # Read the PROVENANCE, not the timestamp. moz_http_code 0 is Moz
                # saying "I answered, I have nothing" — a measured fact, now
                # persisted. The old test here was `not moz_last_scored`, which
                # meant the same thing only for as long as the uncrawled case
                # left that column NULL; it no longer does, precisely so the
                # 4-row probe stops repeating. See _record_moz_uncrawled.
                code = row.get("moz_http_code")
                if code is not None and int(code) == 0:
                    reason = ("Moz has not crawled this URL yet — common for a recently "
                              "published article; re-score later rather than treating it "
                              f"as zero (retried every {MOZ_UNCRAWLED_RETRY_DAYS} days)")
                elif not row.get("moz_last_scored"):
                    reason = ("URL is in the Moz queue but has no answer yet — no score "
                              "was recorded, and none was invented")
        except Exception:
            pass
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    scoring["scoringNote"] = f"{reason} (checked {stamp})"
    recipe["_scoring"] = scoring
    if dropped:
        print(f"[SCORING] dropped {len(dropped)} unmeasured zero(s) "
              f"{dropped} for {url_normalized or '(no url)'} — {reason}")
    else:
        print(f"[SCORING] unscored: {url_normalized or '(no url)'} — {reason}")


def _stamp_dish_match(conn, recipe_dict: dict, rec_vec, *, label: str) -> bool:
    """Infer which canonical dish a recipe is and persist it on `_match`.

    Gated on NOT ALREADY KNOWING THE DISH — not on which table the row is in.
    A master row from a dish refresh carries `_master.dish` as ground truth; an
    interactive capture carries nothing, and used to keep nothing.

    The matching itself lives in input.pipeline.dish_match, shared with the
    backfill script and the nightly dish_rematch job. It was duplicated across
    those three and they had already drifted on whether to stamp the vec index.
    Reuses the vector the caller computed — no second embed, no API call.
    """
    from input.pipeline import dish_match as _dm
    m = _dm.build_match(
        conn, rec_vec, max_dist=_dm.max_distance(),
        likely_dish=((recipe_dict.get("_identity") or {}).get("likelyDish") or ""),
        text=_dm.evidence_text(recipe_dict), chapter=_dm.recipe_chapter(recipe_dict))
    if not m:
        return False
    recipe_dict["_match"] = m
    print(f"[MATCH] {label} -> {m['candidates'][0]['dish']!r} "
          f"d={m['distance']:.3f} confident={m['confident']}  candidates="
          + ", ".join(f"{x['dish']}({x['distance']:.2f})" for x in m["candidates"]))
    return True


def _save_recipe_core(payload: dict) -> dict:
    """Synchronous core of POST /recipes. Same behavior as the endpoint —
    same return shape, same HTTPException raises — but callable
    in-process from other endpoints (e.g. /dishes/<name>/refresh)
    without going through self-HTTP. Sanitize + validate + save-gate +
    dedup + auto-enrich + insert/update + journal.

    All async behavior (request.json(), to_thread wrapping) lives in the
    thin endpoint wrapper below; this function is pure synchronous Python.
    """
    # Manual-from-reject rescue: the bookmarklet harvested #_bcc_dish/
    # #_bcc_run from the dish-form reject link, threaded them through
    # staging, and the form replayed them in this payload. user_id was
    # already forced to 0 at the auth gate; here we stamp the _master
    # block so the row attributes back to its originating batch.
    # kind="harvest" — distinct from "top" (algorithmic batch winners)
    # and "editors_choice" (curator's deliberate elevation).
    hints = payload.pop("bcc_hints", None)
    if isinstance(hints, dict) and (hints.get("dish") or "").strip():
        existing_master = payload.get("_master") or {}
        payload["_master"] = {
            **existing_master,
            "kind": "harvest",
            "dish": hints["dish"].strip(),
            "refreshed_at": (hints.get("run") or "").strip() or datetime.now(timezone.utc).isoformat(),
            "batch_source": "manual-from-reject",
        }
        print(f"[HARVEST] manual-from-reject save: dish={hints['dish']!r} "
              f"run={hints.get('run')!r}")
    print("[SAVE] Save recipe endpoint called")
    try:
        # One-line summary instead of dumping the whole recipe JSON — the full
        # payload flooded the run log and buried the save-loop drop reasons.
        print(f"[DATA] payload: {(payload.get('name') or '?')!r} "
              f"({len(payload.get('recipeIngredient') or [])} ings, "
              f"{len(payload.get('recipeInstructions') or [])} steps) "
              f"user={payload.get('user_id')}")
        cleaned = sanitize_recipe_data(payload)
        recipe = RecipeModel(**cleaned)
        print("[OK] Recipe model validation passed")
    except ValidationError as e:
        print(f"[ERROR] Validation error: {e}")
        raise HTTPException(status_code=422, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error processing request: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=400, detail=f"Bad input: {e}") from e

    # Save-quality gate. Refuse rows below the minimum-ingredients /
    # minimum-instructions floor so the recipes/master_recipes tables
    # stay statistically clean. The form catches the structured 422 and
    # offers a "Save anyway" dialog that retries with force_save=true.
    # The curator claim path bypasses this naturally because it re-saves
    # data that already passed the gate originally.
    force_save = bool(payload.get("force_save"))
    if not force_save:
        cleaned_for_check = recipe.model_dump(by_alias=True)
        save_worthy, reason = _is_cacheable(
            cleaned_for_check,
            min_ings=SAVE_GATE_MIN_INGREDIENTS,
            min_steps=SAVE_GATE_MIN_INSTRUCTIONS,
        )
        if not save_worthy:
            print(f"[SAVE-GATE] Refused: {reason}")
            raise HTTPException(
                status_code=422,
                detail={
                    "thin_recipe": True,
                    "reason": reason,
                    "min_ingredients": SAVE_GATE_MIN_INGREDIENTS,
                    "min_instructions": SAVE_GATE_MIN_INSTRUCTIONS,
                    "message": (
                        f"This recipe looks too thin to save ({reason}). "
                        f"Add more ingredients/steps, or confirm to save anyway."
                    ),
                },
            )

    # VIDEO CAUTION (curator, 2026-11-24). The dish library is strict about
    # video; a person saving for themselves is not held to that - they may want
    # a spoken recipe precisely to fill in the blanks in the editor. So a hand
    # save of a questionable video recipe is never refused: it gets ONE polite,
    # specific warning with the choice to save or cancel (same structured-422
    # envelope as the thin gate; the form retries with video_ack=true). The
    # acknowledgement is kept on the capture block so later saves do not ask
    # again. The dish lane's own saves (_master.lane == "video") were judged
    # already and never see this.
    _vsrc = recipe.source
    _vcap = _vsrc.capture if (_vsrc is not None and isinstance(_vsrc.capture, dict)) else None
    _lane_save = ((payload.get("_master") or {}).get("lane") == "video")
    if _vcap and _vcap.get("kind") == "youtube" and not _lane_save:
        _caution = _vcap.get("caution") if isinstance(_vcap.get("caution"), dict) else None
        if payload.get("video_ack") and _caution:
            _caution["acknowledged"] = True
        elif not (_caution and _caution.get("acknowledged")):
            _vmsg = _video_caution_message(_vcap, recipe.model_dump(by_alias=True))
            if _vmsg:
                _vcap["caution"] = {"message": _vmsg, "acknowledged": bool(payload.get("video_ack"))}
                if not payload.get("video_ack"):
                    print(f"[SAVE-GATE] video caution: {_vmsg}")
                    raise HTTPException(status_code=422, detail={
                        "video_caution": True, "message": _vmsg,
                        # the verdict rides back so the retry does not run the check again
                        "method_check": _vcap.get("method_check")})

    # recipe_id is now app-minted at extract time and must be present on save.
    # Fallback to a fresh UUID kept only for callers that still POST without
    # one (no UI path produces such a request post-extract changes).
    recipe_id = (payload.get("recipe_id") or "").strip()
    if not recipe_id:
        recipe_id = str(uuid.uuid4())
        print(f"[SAVE] WARNING: payload missing recipe_id; minted {recipe_id}")
    now = datetime.now(timezone.utc).isoformat()

    # Normalize the source URL one more time at save (defensive — covers
    # recipes that were created before normalize_url existed in the extract
    # path, or hand-edited URLs).
    recipe_dict = recipe.model_dump(by_alias=True)
    # user_id is a row-column discriminator (0 = master_recipes, else =
    # recipes); pop it from the JSON blob so we don't double-store. Default
    # to PLACEHOLDER_USER_ID (1) when the caller didn't supply one — keeps
    # existing form payloads working unchanged.
    user_id = recipe_dict.pop("user_id", None)
    if user_id is None:
        user_id = PLACEHOLDER_USER_ID
    table = _recipes_table_for(user_id)
    source = recipe_dict.get("_source") or {}
    raw_source_url = source.get("originalUrl") or ""
    # A Wayback URL reaching this point is the TRANSPORT that fetched the page,
    # never the page's identity. Stored as-is it makes archive.org the recipe's
    # publisher: the row scores archive.org's authority, the mandatory
    # attribution link points at the archive instead of the author, and the same
    # recipe fetched directly later does not dedupe against it. 16 rows had to be
    # repaired on 2026-08-13 (scripts/unwrap_wayback_urls.py) — repairing them
    # without fixing this line just schedules the next repair.
    # The exact snapshot is preserved on `_source.archiveUrl`, so HOW we got the
    # page is not lost; `_source.origin` already records "archive.org".
    if is_wayback(raw_source_url):
        source.setdefault("archiveUrl", raw_source_url)
        raw_source_url = unwrap_wayback(raw_source_url)
        source["originalUrl"] = raw_source_url
        recipe_dict["_source"] = source
        print(f"[SOURCE] Wayback transport unwrapped to publisher identity: {raw_source_url}")
    normalized_source_url = normalize_url(raw_source_url) if raw_source_url else ""
    if normalized_source_url and normalized_source_url != raw_source_url:
        source["originalUrl"] = normalized_source_url
        recipe_dict["_source"] = source

    # Publisher auto-attribution (parity with
    # /process-selected): when a MASTER save's URL is already a publisher
    # cohort member, stamp the publisher block so a manual-queue / bookmarklet
    # capture reaches the corpus WITH publisher provenance — no per-capture
    # hint, no bookmarklet change. Only FILLS an absent publisher (never
    # clobbers a dish/kind from the reject-rescue path; the typed-membership
    # model allows both a dish AND a publisher block on one row). The matching
    # ledger row is re-flagged selected=1 AFTER the insert succeeds (below).
    _pub_attr_host = None
    if user_id == 0 and normalized_source_url:
        try:
            with _db() as _pconn:
                _prow = _pconn.execute(
                    "SELECT collection_key FROM collection_members "
                    "WHERE collection_type='publisher' AND url_normalized = ? LIMIT 1",
                    (normalized_source_url,),
                ).fetchone()
            if _prow:
                _pub_attr_host = _prow[0]
                _m = dict(recipe_dict.get("_master") or {})
                if not (_m.get("publisher") or "").strip():
                    _m["publisher"] = _pub_attr_host
                    _m.setdefault("kind", "top")
                    _m.setdefault("refreshed_at", datetime.now(timezone.utc).isoformat())
                    _m.setdefault("batch_source", "manual-capture")
                    recipe_dict["_master"] = _m
                    print(f"[ATTRIBUTE] master save attributed to publisher "
                          f"{_pub_attr_host!r} (URL is a cohort member)")
        except Exception as e:
            print(f"[ATTRIBUTE] publisher auto-attribution skipped: {e}")

    # Friendly publisher name -> _source.siteName, STORED on the model so
    # every list (recipe sidebar, master winners, chapter top-10) reads one
    # field. Prefer the page's captured og:site_name; fall back to the
    # curated domain map for known publishers. Runs on every save path
    # (paste, bookmarklet, markdown, batch) — this is the single chokepoint
    # all writes funnel through, including the job-runner's master writes.
    try:
        resolved_site = friendly_site_name(source.get("siteName"), raw_source_url)
        if resolved_site and resolved_site != (source.get("siteName") or ""):
            source["siteName"] = resolved_site
            recipe_dict["_source"] = source
    except Exception as e:
        print(f"[SITENAME] resolve failed (continuing): {e}")

    # Ingredient-aware measurements (_measurements) — RECOMPUTED from the
    # current ingredient list on every save so the metric/imperial toggle data
    # always matches what's actually stored (adds/edits/reorders stay in sync).
    # Deterministic-only here: free + instant, no LLM on the save path. Any
    # exotic ingredient an EXTRACT-time LLM pass already resolved is carried
    # forward by string (prior=incoming _measurements), so a plain save never
    # downgrades or re-pays for it. Covers ALL save paths (paste, bookmarklet,
    # image, pdf, manual), not just the URL extract.
    try:
        from enrich.measurement import convert_recipe_measurements
        convert_recipe_measurements(
            recipe_dict,
            use_llm_fallback=False,
            prior=recipe_dict.get("_measurements"),
        )
    except Exception as e:
        print(f"[MEASURE] recompute on save failed (continuing): {e}")

    # "Copy not subscription": claimed rows are detached from the source
    # URL. The `_source.claimedFrom` stamp (set by /recipes/<id>/claim)
    # marks the row as a clone. For claimed rows:
    #   - url_normalized is forced to "" so the dedup query below won't
    #     adopt this row when the user later re-extracts the same URL.
    #     Their fresh extract becomes a new row; their claimed-and-
    #     possibly-edited row stays untouched.
    #   - The daily cache-refresh's drift stamp also scopes by
    #     url_normalized, so it won't touch claimed rows either.
    # `_source.originalUrl` is preserved inside the data blob for
    # display ("claimed from allrecipes.com/..."); it's just not the
    # row's identity hook anymore.
    is_claimed_row = bool(source.get("claimedFrom"))
    if is_claimed_row:
        normalized_source_url = ""

    # Self-URL minting: when no external source URL exists (handwritten,
    # photo, typed recipe), generate one pointing back at this DB record:
    # https://bestcooksclub.com/r/<recipe_id>. The BCC domain is the
    # canonical public URL regardless of which host the server was
    # reached on (tunnel host, localhost, future cnames). Done BEFORE
    # the adopt-existing check below so a re-save of a once-saved local
    # recipe still works (the second save sees the same minted URL and
    # adopts the existing row). Skip for claimed rows — they
    # intentionally have no url_normalized.
    if not raw_source_url and not is_claimed_row:
        synthetic_url = _bcc_permalink(recipe_id)
        normalized_source_url = normalize_url(synthetic_url)
        source["originalUrl"] = synthetic_url
        # Stamp type so the form / future logic can tell apart minted-self
        # URLs from real external sources without parsing the URL.
        if not source.get("type") or source.get("type") in ("cookbook", ""):
            source["type"] = "local"
        recipe_dict["_source"] = source
        print(f"[SAVE] Minted self-URL: {synthetic_url}")

    # Drop unmeasured zeros out of _scoring before anything persists them. Placed
    # here because the URL is final by this point (including a minted self-URL),
    # and because EVERY save reaches it — the form, the bookmarklet, the batch and
    # the in-process callers — rather than fixing the one caller that happened to
    # send zeros. See _sanitize_scoring for why 0 is never a legal measurement.
    _sanitize_scoring(recipe_dict, normalized_source_url)

    # Deferred-screenshot backstop. The interactive extract no longer waits for
    # the capture, so a recipe can reach save with pageScreenshot unset while the
    # blob has since landed. Stamp it here rather than relying on the form having
    # polled — every save passes through this function, and a screenshot that
    # exists but is not referenced is a silent loss of something already paid for.
    try:
        _src = recipe_dict.get("_source") or {}
        if not (_src.get("pageScreenshot") or "").strip():
            _shot = _stored_screenshot_url(normalized_source_url)
            if _shot:
                _src["pageScreenshot"] = _shot
                recipe_dict["_source"] = _src
                print(f"[SCREENSHOT] backfilled at save: {_shot}")
    except Exception as e:
        print(f"[SCREENSHOT] save backstop skipped: {e}")

    # Dedup: if a row already exists for (url_normalized, user_id) in the
    # OWNER'S table, adopt ITS recipe_id instead of the form-sent UUID so
    # the existing record gets updated rather than creating a parallel
    # duplicate. The (url_normalized, user_id) unique index in each table
    # enforces this server-side too.
    # ONE PAGE CAN HOLD SEVERAL RECIPES. Found 2026-08-28: four dressings
    # entered from one loirekitchen technique page silently collapsed into a
    # single row — each save adopted the URL's existing row and overwrote it;
    # three recipes were lost. `_url_conflict` says what to do when this
    # save's URL is already owned by a DIFFERENT record:
    #   "adopt" (default) — update the existing row. Right for batch/harvest:
    #           a re-fetch of an unchanged URL must update, not duplicate.
    #   "ask"   — 422 with the existing row's name; the interactive form
    #           sends this and re-sends the curator's choice.
    #   "new"   — keep both: this row keeps its own recipe_id and stores
    #           url_normalized='' (the unique index is partial on != '', the
    #           repo's established "row deliberately owns no URL" sentinel —
    #           claimed rows already use it); the page link survives on
    #           _source.originalUrl. URL-keyed dedup stays with the row that
    #           owns the column.
    # A row that ALREADY gave up URL ownership (its stored url_normalized is
    # '') re-saves through the "new" path automatically — otherwise the upsert
    # would rewrite the column and hit the unique index.
    # AGGREGATOR door (curated `domains.aggregator`, 2026-09-10): a page on an
    # aggregator never holds the recipe — refuse the save outright rather than
    # file a teaser under the real publisher's slot.
    if normalized_source_url:
        try:
            from urllib.parse import urlparse as _urlparse
            from input.pipeline import domains_lib as _dl
            _page_host = (_urlparse(normalized_source_url).netloc or "").lower()
            with _db() as _c:
                _is_agg = _dl.is_aggregator(_c, _page_host)
        except Exception:
            _is_agg = False
        if _is_agg:
            raise HTTPException(status_code=409, detail=(
                f"{_page_host} is marked AGGREGATOR: its pages point at the real publisher and "
                f"never carry the directions. Save from the original publisher's page instead."))
    adopted = False
    conflict = None
    _creating_row = False
    url_conflict_mode = str(payload.get("_url_conflict") or "adopt").strip().lower()
    try:
        with _db() as conn:
            if normalized_source_url:
                # One round trip answers both questions: who owns this URL,
                # and does this recipe_id already have a row (and with what
                # stored URL). UNION ALL keeps both arms index-driven. The
                # redundant-looking url_normalized != '' is what lets SQLite
                # use the PARTIAL unique index (its WHERE must be implied by
                # the query) — without it this lookup is a full table scan,
                # which is what every save had been paying (found 2026-08-28
                # via EXPLAIN while merging the two probes).
                rows = conn.execute(
                    f"SELECT 'url' AS why, recipe_id, url_normalized FROM {table} "
                    f"  WHERE url_normalized = ? AND url_normalized != '' AND user_id = ? "
                    f"UNION ALL "
                    f"SELECT 'own' AS why, recipe_id, url_normalized FROM {table} "
                    f"  WHERE recipe_id = ? AND user_id = ?",
                    (normalized_source_url, user_id, recipe_id, user_id),
                ).fetchall()
                url_owner = next((r[1] for r in rows if r[0] == 'url'), None)
                own_stored_url = next((r[2] for r in rows if r[0] == 'own'), None)
                # Neither this URL nor this recipe_id has a row: the save CREATES
                # one, which is when content parked at a refresh's delete returns.
                _creating_row = (url_owner is None and own_stored_url is None)
                if url_owner and url_owner != recipe_id:
                    if (own_stored_url == "") or url_conflict_mode == "new":
                        print(f"[SAVE] URL owned by {url_owner}; keeping {recipe_id} as its own row "
                              f"(url column blanked; page link stays in _source)")
                        normalized_source_url = ""
                    elif url_conflict_mode == "ask":
                        _erow = conn.execute(db_lib.sql(
                            f"SELECT json_extract(data,'$.name') FROM {table} WHERE recipe_id = ? LIMIT 1",
                            f"SELECT data #>> '{{name}}' FROM {table} WHERE recipe_id = %s LIMIT 1"),
                            (url_owner,),
                        ).fetchone()
                        _ename = (_erow[0] if _erow else "") or ""
                        conflict = {
                            "adopt_conflict": True,
                            "existing_recipe_id": url_owner,
                            "existing_name": _ename,
                            "message": ("A different saved recipe already exists for this URL"
                                        + (f": “{_ename}”" if _ename else "") + "."),
                        }
                    else:
                        # DEGRADE GUARD (punchfork, job 1911, 2026-09-10): an
                        # aggregator's teaser resolved its source URL to the
                        # real publisher's page, adopted THAT row by URL and
                        # overwrote a full Allrecipes recipe with seven
                        # ingredients and "See full directions at…". An adopt
                        # must never replace a record with a thinner one: fewer
                        # real steps than the row already holds, and fewer
                        # than three, is refused — the caller records a reject.
                        _erow = conn.execute(db_lib.sql(
                            f"SELECT json_array_length(json_extract(data,'$.recipeInstructions')) "
                            f"FROM {table} WHERE recipe_id = ? LIMIT 1",
                            # json_array_length is 0 for a non-array (jsonb_array_length
                            # raises); missing is NULL there, 0 here: both read as 0 below
                            f"SELECT CASE jsonb_typeof(data -> 'recipeInstructions') "
                            f"       WHEN 'array' THEN jsonb_array_length(data -> 'recipeInstructions') "
                            f"       ELSE 0 END "
                            f"FROM {table} WHERE recipe_id = %s LIMIT 1"), (url_owner,)).fetchone()
                        _existing_steps = int((_erow[0] if _erow and _erow[0] is not None else 0))
                        _incoming_steps = _real_instruction_count(recipe_dict)
                        if _incoming_steps < _existing_steps and _incoming_steps < 3:
                            raise HTTPException(status_code=409, detail=(
                                f"Refusing to overwrite the saved recipe for {normalized_source_url} "
                                f"({_existing_steps} steps) with a thinner one ({_incoming_steps} real "
                                f"step(s)) — a teaser or an aggregator page. Nothing was changed."))
                        print(f"[SAVE] Adopting existing recipe_id {url_owner} for {normalized_source_url!r} "
                              f"(was {recipe_id}) in {table}")
                        recipe_id = url_owner
                        adopted = True
    except HTTPException:
        raise                                   # the degrade guard's refusal is the answer
    except Exception as e:
        print(f"[WARN] dup lookup failed (continuing as insert): {e}")
    if conflict:
        raise HTTPException(status_code=422, detail=conflict)

    print(f"[SAVE] Saving recipe with ID: {recipe_id} (adopted={adopted}) user_id={user_id} table={table}")

    # REFRESH CARRY (curator option B, 2026-12-03). A refresh deletes its web
    # recipes and re-saves the winners from the extract cache; what only the old
    # row held (story, editorial, edited wording) was parked by address at the
    # delete (input/pipeline/recipe_carry.py). Lay it back on before enrich, so
    # auto-enrich sees the story and does not pay for a new one. The parked entry
    # is removed with the INSERT below, in the same transaction.
    # A BATCH save (the four refresh/harvest writers all send _skip_auto_enrich)
    # that lands on an EXISTING row overwrites it in place - a row kept because
    # another owner still holds it (1,893 rows had both a dish and a publisher
    # block on 2026-12-03). Park that row first, then merge the same way. An
    # editor save is never touched: its payload IS the curator's current row.
    _carry_url = ""
    _batch_save = bool(payload.get("_skip_auto_enrich"))
    if user_id == 0 and normalized_source_url and (_creating_row or _batch_save):
        try:
            from input.pipeline import recipe_carry
            with _db() as conn:
                if not _creating_row:
                    _old = conn.execute(
                        f"SELECT data, updated_at FROM {table} WHERE url_normalized = ? AND user_id = 0",
                        (normalized_source_url,)).fetchone()
                    if _old:
                        recipe_carry.park(conn, normalized_source_url, json.loads(_old[0]), _old[1] or "")
                _carry_notes = recipe_carry.merge(conn, normalized_source_url, recipe_dict)
            if _carry_notes:
                _carry_url = normalized_source_url
                print(f"[CARRY] {recipe_dict.get('name')!r}: " + "; ".join(_carry_notes))
        except Exception as e:
            print(f"[CARRY] could not merge parked content (continuing save): {e}")

    # Auto-enrich hook for master writes — keeps the "pay-once
    # enrichment" property: any recipe that enters master_recipes
    # carries provenance + classification + editorial, so every future
    # claimer inherits the rich data via static_subset. Idempotent:
    # skips rows where the LLM's biggest unique output
    # (classification.story) is already populated.
    # ~Few seconds per row (claude-haiku-4-5). Batch flows take the
    # latency hit one row at a time; interactive curator saves only pay
    # it if the row arrives un-enriched.
    # Best-effort: enrich failures log and continue — the save still
    # proceeds with whatever data we have. Token usage is appended to
    # save_usage_log so it can be journaled after the INSERT below.
    save_usage_log: list = []
    # _skip_auto_enrich is set true by the batch writers (dish refresh,
    # publisher harvest): batch saves never pay the ~$0.05 + ~10s enrich
    # cost per row; enrichment runs later as its own step. Live form saves
    # (no _skip flag set) keep the auto-enrich behavior for master writes.
    # `_skip_auto_enrich` is the LEGACY boolean the batch jobs still send; `_enrich`
    # is the per-save control ("auto" | "always" | "never"). Both are honoured, and
    # an explicit `_enrich` wins, so nothing that sends the old flag changes.
    _mode = str(payload.get("_enrich") or "").strip().lower()
    if _mode not in ("auto", "always", "never"):
        _mode = "never" if payload.get("_skip_auto_enrich") else "auto"
    if _auto_enrich_applies(user_id) and _mode != "never":
        cls = recipe_dict.get("classification") or {}
        story = (cls.get("story") or "").strip()
        name = (recipe_dict.get("name") or "").strip()
        ingredients = recipe_dict.get("recipeIngredient") or []
        # AUTO enriches only a row that has no story yet — the "pay once" property.
        # ALWAYS re-runs even when a story exists, which is the only way to refresh
        # a stale one at save time (the form's Enrich button is the other route).
        _wanted = (_mode == "always") or not story
        if _wanted and name and ingredients:
            try:
                print(f"[SAVE-ENRICH] enrich_recipe (mode={_mode}, "
                      f"{'no story yet' if not story else 'refreshing existing story'})")
                t_enrich = time.perf_counter()
                _inject_dish_competitiveness(recipe_dict)
                enrich_recipe(recipe_dict, usage_log=save_usage_log)
                dt = int((time.perf_counter() - t_enrich) * 1000)
                new_story = ((recipe_dict.get("classification") or {})
                             .get("story") or "").strip()
                if new_story:
                    print(f"[SAVE-ENRICH] OK story={len(new_story)} chars ({dt}ms)")
                else:
                    print(f"[SAVE-ENRICH] WARN: no story produced after {dt}ms")
            except Exception as e:
                print(f"[SAVE-ENRICH] FAILED (continuing save): {e}")
    elif user_id == 0 and _mode == "never":
        # Was `skip_auto_enrich` — a name that stopped existing when the flag became
        # the three-way `_enrich` mode, and nothing caught it because this branch is
        # only reached when a caller explicitly opts OUT. Publisher-refresh does
        # exactly that, so every harvest save raised NameError AFTER paying for the
        # extract, the identity card and the screenshot. Read the resolved mode.
        print("[SAVE-ENRICH] skipped (caller opted out)")

    # === Identity card generation ==========================================
    # Every recipe (master or personal) gets a structured dish identity
    # card stamped on top-level `_identity`. The card encodes
    # ingredientRoles (per-ingredient role tags), cuisine, ethnicity,
    # technique, servingForm, and the LLM's canonical-dish conclusion
    # in `likelyDish` — derived from the facts the LLM just committed
    # to via the ordered tool_use schema.
    #
    # This replaces the older classification.dishSignal field. The
    # card is the structured truth; dishSignal becomes a derived
    # display string (filled in below from card.likelyDish) for
    # backward-compat with UI that still reads dishSignal.
    #
    # Cost: ~$0.0001/call via Haiku with ordered tool_use, ~2-3s.
    # Skipped when the card already exists (idempotent) and when the
    # recipe has no name. Failures swallowed — embedding composer
    # falls back to dishSignal then to raw ingredients.
    existing_card = recipe_dict.get("_identity")
    if (recipe_dict.get("name") or "").strip() and not (
        isinstance(existing_card, dict)
        and (existing_card.get("likelyDish") or "").strip()
    ):
        try:
            card = generate_identity_card_for_recipe(recipe_dict, usage_log=save_usage_log)
            if card:
                recipe_dict["_identity"] = card
                _fill_origin_from_card(recipe_dict)
                # Keep classification.dishSignal in sync as a derived
                # display string. UI surfaces that still read it
                # continue to work; new code reads _identity.
                cls_for_signal = recipe_dict.get("classification") or {}
                cls_for_signal["dishSignal"] = (card.get("likelyDish") or "").strip()
                recipe_dict["classification"] = cls_for_signal
                print(f"[IDENTITY] stamped: likelyDish={card.get('likelyDish')!r} "
                      f"primary={card.get('primaryIngredients')}")
        except Exception as e:
            print(f"[IDENTITY] FAILED (continuing save): {e}")

    # === Exceptionalism grade ==============================================
    # Three paths to a grade, picked in order:
    #   1. Already stamped (batch path stamps _master.exceptionalism per
    #      entry in the batch step) — keep as-is.
    #   2. Master row with explicit _master.dish (harvest / editors_choice /
    #      manually-tagged) — grade against THAT dish's stored last_ou_fit.
    #   3. Master row OR personal row without an explicit dish — embedding-
    #      match the recipe to a dish, grade against the matched dish's
    #      last_ou_fit. Below the confidence threshold, no grade
    #      (em-dash in UI).
    # Master rows stamp the result on `_master.exceptionalism` (existing
    # shape). Personal rows stamp on `_grade` (new top-level field) so
    # the UI can render the same badge for both.
    try:
        _grade_recipe_on_save(recipe_dict, user_id=user_id)
    except Exception as e:
        print(f"[GRADE] FAILED (continuing save): {e}")

    # COOK REWORK CARRY (2026-12-03). A refresh re-creates its web recipes from
    # the extract cache, which never holds `_cook`; the rework is kept by address
    # in recipe_cooks (cook_store.py) and put back here when the recipe's text is
    # the text it was built from. Same equipment mirror as the rework job.
    if user_id == 0 and normalized_source_url and not (recipe_dict.get("_cook") or {}).get("steps"):
        try:
            import cook_store
            with _db() as conn:
                _kept = cook_store.recall(conn, normalized_source_url, recipe_dict)
            if _kept:
                recipe_dict["_cook"] = _kept
                _mirrored = _recipe_equipment_from_cook(_kept.get("equipment"))
                if _mirrored:
                    recipe_dict["equipment"] = _mirrored
                print(f"[COOK] the kept cook rework is back on this recipe "
                      f"({len(_kept.get('steps') or [])} steps; text unchanged)")
        except Exception as e:
            print(f"[COOK] kept rework lookup failed (continuing save): {e}")

    # The dish whose cohort THIS save joined (a master row that had to be
    # matched), read after the write so the editorial fill can be queued
    # outside the transaction and off the request path.
    _story_dish = None
    try:
        with _db() as conn:
            # Save clears source_changed_at: the user reviewing and saving is
            # the acknowledgement of any prior drift signal.
            conn.execute(f"""
                INSERT INTO {table} (recipe_id, user_id, data, url_normalized, source_changed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(recipe_id) DO UPDATE SET
                    data = excluded.data,
                    url_normalized = excluded.url_normalized,
                    source_changed_at = NULL,
                    updated_at = excluded.updated_at;
            """, (
                recipe_id,
                user_id,
                json.dumps(recipe_dict, indent=2),
                normalized_source_url,
                now,
                now
            ))
            if _carry_url:
                from input.pipeline import recipe_carry
                recipe_carry.forget(conn, _carry_url)
            # Moz scoring happens at EXTRACT time now (see _attach_moz_scoring
            # in each /extract-from-* endpoint). The recipe arriving at save
            # already carries PA/DA/OU/rootDomain in its _scoring block; we
            # just persist it as-is. Bump last_accessed on the metabase_url
            # row though, so refresh_url_metadata.py's --refresh-stale logic
            # knows the URL is still in active use.
            if normalized_source_url:
                # Acquisition ledger: a save is the strict success — flip it on
                # the attempt that obtained this page (phase 2, write-only).
                # ON THIS CONNECTION: a second connection here waited out the
                # 30 s busy timeout against our own uncommitted write, on every
                # save (2026-09-10, job 1928 — 33 s per recipe).
                try:
                    from input.pipeline import acquisition as _acq
                    _acq.mark_saved(normalized_source_url, conn=conn)
                except Exception:
                    pass
                try:
                    conn.execute(
                        "UPDATE metabase_url SET last_accessed = ? WHERE url = ?",
                        (now, normalized_source_url),
                    )
                except Exception as e:
                    print(f"[WARN] metabase_url last_accessed bump failed: {e}")
            print("[OK] Recipe saved to database")
            # Video lane: a recipe read off a YouTube video names its channel in
            # `_source.capture` (the ladder's stamp). The channel master row
            # appears on the first SAVE from a channel and is refreshed on every
            # later one — same connection, for the reason mark_saved gives.
            _cap = (recipe_dict.get("_source") or {}).get("capture") or {}
            if _cap.get("kind") == "youtube" and _cap.get("channel_id"):
                try:
                    from input.pipeline import channels_lib as _channels_lib
                    _ch = _channels_lib.touch_channel(
                        conn, channel_id=_cap["channel_id"], name=_cap.get("channel") or "",
                        handle=_cap.get("handle") or "")
                    if _ch:
                        print(f"[CHANNEL] {_ch['channel_id']} @{_ch.get('handle') or '?'} "
                              f"{_ch.get('display_name')!r} touched")
                except Exception as e:
                    print(f"[CHANNEL] touch skipped: {e}")
            # Re-flag the publisher ledger so selected=1 matches this actually-
            # saved master row (parity with /process-selected
            # — a manual-queue capture now flips the cohort row to a winner and
            # the harvest worklist / leaderboard reflect it). Idempotent.
            if _pub_attr_host:
                try:
                    conn.execute(
                        "UPDATE collection_members SET selected = 1 WHERE "
                        "collection_type='publisher' AND collection_key = ? "
                        "AND url_normalized = ?",
                        (_pub_attr_host, normalized_source_url),
                    )
                    print(f"[ATTRIBUTE] ledger selected=1 for {_pub_attr_host} :: {normalized_source_url}")
                except Exception as e:
                    print(f"[ATTRIBUTE] ledger selected re-flag skipped: {e}")
            # Journal token usage from the save-time auto-enrich hook
            # (master rows only). Tagged with the row's recipe_id +
            # user_id so cost shows up in bcc_token_journal next to
            # extract-time usage.
            if save_usage_log:
                write_usage_entries(
                    conn,
                    user_id=user_id,
                    recipe_id=recipe_id,
                    entries=save_usage_log,
                )
            # Fetch the DB-assigned integer PK so the form can display it.
            row = conn.execute(f"SELECT id FROM {table} WHERE recipe_id = ?", (recipe_id,)).fetchone()
            seq_id = row[0] if row else None

            # For master rows, embed the recipe and upsert into
            # recipes_master_vec so the "We Think You'd Like"
            # recommender has fresh KNN data. classification.dishSignal
            # is already stamped above — compose_recipe_text uses it as
            # the dominant signal, so the embedding captures dish
            # identity cleanly. Best-effort: failure doesn't break the
            # save (sqlite-vec may be absent, the embedder may fail,
            # etc. — the row still lands).
            # Embed EVERY saved recipe (master AND user) and persist the vector
            # on its row's `embedding` BLOB — the source of truth for
            # dish-matching, "find similar", dedup, and recommendations.
            # compose_recipe_text leans on the identity card / dishSignal so the
            # vector captures dish identity cleanly. Master rows additionally
            # upsert the recipes_master_vec KNN index (the live recommender);
            # user rows just store the BLOB (a recipes_vec index can derive from
            # it later). Best-effort: a failure here never breaks the save.
            if seq_id is not None:
                try:
                    from input.pipeline.embeddings import (
                        EMBED_MODEL, compose_recipe_text, embed_text, text_hash,
                        vec_to_bytes,
                    )
                    from input.pipeline import vector_store
                    txt = compose_recipe_text(recipe_dict)
                    if txt.strip():
                        rec_vec = embed_text(txt)
                        # PROVENANCE, stamped with the vector rather than after
                        # it. Saving has always written the embedding and never
                        # said what text produced it, so every newly saved row
                        # arrived with a NULL embedding_text_hash — and a NULL
                        # hash can never match, which means check_embeddings
                        # cannot tell "current" from "stale" and reembed_identity
                        # redoes the row on every pass. That is how the
                        # 2026-08-06 composer-order bug went unnoticed across
                        # 41% of the corpus. `dishes` stamped these three from
                        # the start; the recipe tables never did.
                        # embeddings.text_hash is THE definition — a local
                        # sha256 here stored 64 chars while both readers
                        # computed 16, so every saved row read as stale.
                        _emb_hash = text_hash(txt)
                        _emb_now = datetime.now(timezone.utc).isoformat()
                        if user_id == 0:
                            # Master: store the source-of-truth vector + the
                            # derived KNN index the recommender reads.
                            vector_store.enable_vec(conn)
                            ch = ((recipe_dict.get("classification") or {}).get("chapter") or None)
                            dish_for_vec = (recipe_dict.get("_master") or {}).get("dish") or None
                            # A master row that does NOT already know its dish
                            # gets one inferred, exactly like a user row. Dish
                            # refreshes curate FOR a dish and carry _master.dish
                            # as ground truth; an interactive capture carries
                            # nothing, and used to keep nothing — embedded, but
                            # with the "Matched dish" chip empty, which reads as
                            # "it never got embedded".
                            _stamped = False
                            if not dish_for_vec:
                                _stamped = _stamp_dish_match(
                                    conn, recipe_dict, rec_vec,
                                    label=f"master recipe {seq_id}")
                                dish_for_vec = (recipe_dict.get("_match") or {}).get("dish") or None
                            if _stamped:
                                _story_dish = dish_for_vec
                                # _match changed the row, so `data` goes back too.
                                # compose_recipe_text never reads _match, so the
                                # hash stamped above is still the right one.
                                conn.execute(
                                    "UPDATE master_recipes SET embedding = ?, data = ?, "
                                    "embedding_model = ?, embedding_text_hash = ?, "
                                    "embedding_updated_at = ? WHERE id = ?",
                                    (vec_to_bytes(rec_vec), json.dumps(recipe_dict),
                                     EMBED_MODEL, _emb_hash, _emb_now, seq_id),
                                )
                            else:
                                conn.execute(
                                    "UPDATE master_recipes SET embedding = ?, "
                                    "embedding_model = ?, embedding_text_hash = ?, "
                                    "embedding_updated_at = ? WHERE id = ?",
                                    (vec_to_bytes(rec_vec), EMBED_MODEL, _emb_hash,
                                     _emb_now, seq_id),
                                )
                            vector_store.upsert_recipe_vector(
                                conn, seq_id, rec_vec, chapter=ch, dish=dish_for_vec,
                            )
                            print(f"[VEC] upserted master recipe {seq_id} (dish={dish_for_vec!r}, chapter={ch!r})")
                        else:
                            # User recipe: store the vector AND match it to a dish.
                            # Same helper the master branch uses — the rule is
                            # "infer a dish when the row doesn't know one", and a
                            # user row never knows one.
                            vector_store.enable_vec(conn)
                            _stamp_dish_match(conn, recipe_dict, rec_vec,
                                              label=f"user recipe {seq_id}")
                            conn.execute(
                                "UPDATE recipes SET embedding = ?, data = ?, "
                                "embedding_model = ?, embedding_text_hash = ?, "
                                "embedding_updated_at = ? WHERE id = ?",
                                (vec_to_bytes(rec_vec), json.dumps(recipe_dict),
                                 EMBED_MODEL, _emb_hash, _emb_now, seq_id),
                            )
                except Exception as e:
                    print(f"[VEC] recipe embed/match failed: {e}")
    except Exception as e:
        print(f"[ERROR] Database error: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e

    # A recipe just joined a dish's cohort. If that dish still has blank
    # editorial (story / ethnicity / region / cook's notes), fill it — as a
    # job, so a bookmarklet save never waits ~12 s on a Sonnet call. Dish
    # refreshes carry _master.dish and never reach this; their fill is inline.
    if _story_dish:
        _queue_dish_story_fill(_story_dish, why=f"master recipe {seq_id} joined the cohort")

    # WHY THERE IS NO SCORE. Scoring happens HERE, at save — but the form
    # clears itself on a successful save (the 2026-05-29 "each save is a
    # discrete transaction" UX), so the scoring strip the user is looking at was
    # populated at EXTRACT time, before any scoring existed. The reason was
    # written to `_scoring.scoringNote` and displayed to nobody. Return it so
    # the save confirmation can say it out loud.
    _unscored_note = ""
    try:
        _sc = (recipe_dict.get("_scoring") or {})
        if _sc.get("pageAuthority") is None:
            _unscored_note = (_sc.get("scoringNote") or "").strip()
    except Exception:
        _unscored_note = ""

    return {
        "recipe_id": recipe_id,
        "id": seq_id,
        "adopted": adopted,
        "bccUrl": _bcc_permalink(recipe_id),
        # '' when the row scored normally — the caller shows this only when set.
        "unscoredNote": _unscored_note,
    }


@app.post("/recipes")
async def save_recipe(request: Request):
    """Thin async wrapper around _save_recipe_core. Pulls payload from the
    request body and offloads the synchronous DB work to a worker thread
    so the event loop stays free to service other requests (notably the
    self-call pattern when /dishes/<name>/refresh saves many rows).

    Master writes (payload.user_id == 0) require the `edit_master`
    permission. Personal saves are open to anyone (own_recipes is
    granted to all roles including 'member')."""
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    # Manual-from-reject rescues: when the bookmarklet harvested a dish
    # hint from #_bcc_dish=… the staged data carries bcc_hints. The form
    # threads them into the save payload. The hint determines the TARGET
    # (force user_id=0 → master), the role check still gates the ACTOR.
    # This means a non-staff member who somehow crafts a bcc_hints
    # payload still gets 403'd at the master gate below — no privilege
    # escalation.
    # `master` joins `dish` as a target hint. A PUBLISHER capture from the domains
    # cohort queue has no dish to name, which is why that flow previously had to
    # nudge the form through localStorage['sidebar:user_id'] — a global that a bare
    # bookmarklet press never set (a Milk Street grab landed in user 5's library)
    # and that, once set, persisted to mis-target the next personal grab. Same
    # channel, same actor gate below: the hint says WHERE, the permission says WHO.
    hints = payload.get("bcc_hints")
    if isinstance(hints, dict) and ((hints.get("dish") or "").strip() or hints.get("master")):
        payload["user_id"] = 0

    # Gate master writes here, before threading off the DB work. The
    # job-runner path (dish refresh) calls _save_recipe_core directly,
    # NOT this endpoint, so it bypasses this gate by design — it's a
    # trusted in-process caller, not user input.
    #
    # Careful: payload.get("user_id", 1) or 1 would mis-fire on 0
    # because Python treats 0 as falsy. Explicit None-check instead.
    uid_raw = payload.get("user_id")
    if uid_raw is not None and int(uid_raw) == 0:
        # Master write. Gate the actor + preserve the explicit 0
        # (don't overwrite with the caller's personal id below).
        _require_perm(request, "edit_master")
    else:
        # Personal save. Honor the X-Self-User-Id header (set by
        # library-shell.js patchFetch from localStorage's
        # app:self_user_id) over whatever the form's hidden user_id
        # field defaulted to. The hidden field in
        # recipe_form_styled.html defaults to "1" on fresh extracts,
        # which silently routes every paste-extract save to user 1
        # regardless of who's signed in — the bug user reported
        # 2026-05-29 (John Landry/Official = user 5, paste-extracted
        # recipes landing on user 1). The header is authoritative for
        # which user owns the write; the hidden form field stays as a
        # last-resort fallback when no header is set.
        #
        # 2026-12-19: no caller is now a 401. Before, an anonymous request kept
        # whatever user_id its body named, so anyone could write into any
        # member's recipes.
        caller = _require_signed_in(request)
        payload["user_id"] = int(caller["user_id"])
    result = await asyncio.to_thread(_save_recipe_core, payload)

    # REDACT OPERATIONAL DETAIL FOR NON-STAFF. A member who bookmarklets a
    # recipe is an END USER of a product, not an operator of our pipeline: the
    # names of the data vendors we buy from, and instructions like "set MOZ
    # creds and run refresh", are ours and mean nothing to them. Done HERE, at
    # the response boundary, rather than in the form — client-side redaction
    # only hides the string, it still ships it.
    try:
        if isinstance(result, dict) and (result.get("unscoredNote") or "").strip():
            if not auth_lib.is_staff(_resolve_caller(request) or {}):
                result["unscoredNote"] = GENERIC_UNSCORED_NOTE
    except Exception:
        # Never fail a save over message cosmetics — but fail CLOSED, to the
        # generic text, so an error here cannot leak the detailed one.
        if isinstance(result, dict) and result.get("unscoredNote"):
            result["unscoredNote"] = GENERIC_UNSCORED_NOTE
    return result


# Read-only metadata lookup for the form's collapsible metadata section.
# URL is passed as a query param to avoid edge cases with slashes in path
# params, and is re-normalized server-side regardless of what the client sent.
@app.get("/video-lookup")
def video_lookup_endpoint(url: str):
    """Recipe form: the curator typed/pasted a video link → the VideoObject to
    store (title, thumbnail, embed URL for YouTube/Vimeo; a bare contentUrl for
    anything else). One module, video_lookup.resolve_video, is the chokepoint."""
    from video_lookup import resolve_video
    try:
        return resolve_video(url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[ERROR] video-lookup failed for {url!r}: {e}")
        raise HTTPException(status_code=502, detail="video lookup failed") from e


@app.get("/url-metadata")
def get_url_metadata(url: str, request: Request = None):
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    try:
        with _db() as conn:
            ensure_metabase_url_table(conn)
            row = get_metabase_url(conn, url)
            # Self-heal: if a row exists but Moz scoring never landed (null
            # moz_last_scored — e.g. transient Moz outage at the save that
            # created the row), try once now so the viewer sees real scores
            # instead of "scoring not yet run." Failed scoring leaves the
            # null state intact; never zeroes existing values.
            if row and not row.get("moz_last_scored"):
                from input.pipeline.url_scoring import score_url_via_moz, _apply_moz_scores
                from datetime import datetime, timezone
                scores = score_url_via_moz(row["url"])
                if scores:
                    _apply_moz_scores(conn, row["url"], scores,
                                      datetime.now(timezone.utc).isoformat())
                    row = get_metabase_url(conn, url)
    except Exception as e:
        print(f"[ERROR] url-metadata lookup failed: {e}")
        raise HTTPException(status_code=500, detail=f"Lookup error: {e}") from e
    if not row:
        # Empty shape so the form can render placeholder fields without
        # branching on null vs missing.
        return _redact_metadata_keys({
            "url": normalize_url(url),
            "root_domain": "",
            "raw_title": "",
            "page_authority": None,
            "domain_authority": None,
            "ou_score": None,
            "moz_last_scored": None,
            "first_seen": None,
            "last_accessed": None,
            "exists": False,
        }, request)
    row["exists"] = True
    return _redact_metadata_keys(row, request)


# The vendor's name is not only in our PROSE — it is in our FIELD NAMES, and a
# key is as readable as a sentence to anyone with devtools open. The 2026-08-14
# sweep caught the messages and missed these, because structured data does not
# look like a message. /url-metadata is on the public-host allowlist
# (host_gate.py) and the recipe form calls it, so a member receives this body.
#
# Renamed rather than dropped: the form legitimately shows "Score updated <date>",
# so the VALUE is the customer's business and only the vendor-named KEY is ours.
# moz_http_code is dropped outright — it is a diagnostic with no user meaning.
_METADATA_STAFF_ONLY_KEYS = ("moz_http_code",)
_METADATA_KEY_RENAMES = {"moz_last_scored": "score_updated_at"}


def _redact_metadata_keys(row: dict, request) -> dict:
    """Strip vendor-named keys from a /url-metadata body for non-staff callers.

    Fails CLOSED: any error resolving the caller redacts. Staff get the row
    unchanged AND the renamed alias, so one client shape works for both.
    """
    if not isinstance(row, dict):
        return row
    try:
        staff = bool(auth_lib.is_staff(_resolve_caller(request) or {})) if request else False
    except Exception:
        staff = False
    out = dict(row)
    for src, dst in _METADATA_KEY_RENAMES.items():
        if src in out:
            out[dst] = out[src]          # alias for every caller...
            if not staff:
                out.pop(src, None)       # ...but only staff keep the original key
    if not staff:
        for k in _METADATA_STAFF_ONLY_KEYS:
            out.pop(k, None)
    return out


@app.get("/public-score")
def get_public_score(ou: float = None, da: float = None, pa: float = None):
    """The PUBLIC face of a recipe's score — stars and, sometimes, a badge.

    The quantising lives on the server on purpose (see
    input/pipeline/public_scoring): a page that receives the raw numbers and
    works out stars in JavaScript has published the ranking method to anyone
    who opens devtools. The admin recipe form already holds the raw scores, so
    this endpoint is not hiding anything FROM it — it exists so there is ONE
    implementation of the mapping, and so the curator sees exactly what a user
    would see rather than a second copy of the arithmetic that can drift.

    Percentiles are computed against master_recipes — the curated index IS the
    cohort a public star is relative to. Two counting scans over ~4.5k rows;
    ou_score is indexed, power is not, which is fine at this size.

    Takes the raw scores as query params rather than a recipe id so it also
    answers for a recipe that has been extracted but not yet saved.
    """
    if ou is None or da is None or pa is None:
        return {}
    try:
        from input.pipeline.public_scoring import public_score
        power = float(da) + float(pa)
        with _db() as conn:
            r = conn.execute(
                """
                SELECT (SELECT COUNT(*) FROM master_recipes
                          WHERE ou_score IS NOT NULL AND ou_score < ?)  AS ou_below,
                       (SELECT COUNT(*) FROM master_recipes
                          WHERE ou_score IS NOT NULL AND power IS NOT NULL) AS n_ou,
                       (SELECT COUNT(*) FROM master_recipes
                          WHERE power IS NOT NULL AND power < ?)        AS pw_below
                """,
                (float(ou), power),
            ).fetchone()
        n = (r["n_ou"] if isinstance(r, sqlite3.Row) else r[1]) or 0
        if n <= 1:
            return {}
        ou_below = r["ou_below"] if isinstance(r, sqlite3.Row) else r[0]
        pw_below = r["pw_below"] if isinstance(r, sqlite3.Row) else r[2]
        out = public_score(ou_below / n, pw_below / n)
        # The inputs are NOT echoed back. This endpoint's whole job is to be
        # the boundary; a convenience echo here is how the boundary leaks.
        return out
    except Exception as e:
        print(f"[ERROR] public-score failed: {e}")
        return {}


# Delete a recipe. user_id dispatches to the right table (0 = master,
# else = personal). Cross-table delete is a 404 — admins must be explicit
# about which collection they're removing from.
@app.delete("/recipes/{recipe_id}")
def delete_recipe(recipe_id: str, request: Request, user_id: int = PLACEHOLDER_USER_ID):
    # Master-row deletes require the `delete_master` permission.
    # Personal deletes are open (the user is deleting their own row).
    # In neither case do we verify the caller IS the owner of the
    # target personal row — that gate belongs to a later visibility/
    # auth pass; today the trust model is "client sent the right uid".
    if user_id == 0:
        _require_perm(request, "delete_master")
    else:
        _require_owner(request, user_id)
    table = _recipes_table_for(user_id)
    print(f"[DELETE] Delete recipe endpoint called for: {recipe_id} user_id={user_id} table={table}")
    try:
        with _db() as conn:
            _enable_vec_for_delete(conn)  # trg_master_vec_cleanup needs the module
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM {table} WHERE recipe_id = ? AND user_id = ?",
                           (recipe_id, user_id))
            if cursor.rowcount == 0:
                print(f"[ERROR] Recipe {recipe_id} not found in {table} for user_id={user_id}")
                raise HTTPException(status_code=404, detail="Recipe not found")
            conn.commit()
            print(f"[OK] Recipe {recipe_id} deleted successfully from {table}")
        return {"message": "Recipe deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error deleting recipe: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Database error: {e}") from e


# Extract recipe from image (no save). Image is OCR'd to markdown via the
# vision model, then routed through the same /extract-from-markdown pipeline
# so source_url/title plumbing and validation are handled in one place.
@app.post("/extract-from-image")
async def extract_from_image_endpoint(
    request: Request,
    image: UploadFile = File(...),
    source_url: str = Form(""),
    title: str = Form(""),
    user_id: int = Form(PLACEHOLDER_USER_ID),
    # The multi-page photo tray (2026-11-27): pages 2..n of the SAME recipe, in
    # reading order after `image`. All pages are read in one vision call.
    more_images: Optional[list[UploadFile]] = File(None),
):
    # PAID WORK — an authenticated caller only. These endpoints each spend
    # real LLM money, and until 2026-07-30 every one of them was reachable
    # anonymously AND allowlisted on the public host, so a stranger could
    # burn our model spend by POSTing in a loop. The recipe form's
    # client-side sign-in prompt never protected this: a client check
    # cannot gate a paid endpoint, it only decides what our own UI does.
    # `own_recipes` is held by every role including member, so this costs
    # no real user anything; anonymous gets a 401 it can act on.
    _require_perm(request, "own_recipes")
    print("[EXTRACT] Extract from image endpoint called")
    try:
        if not image.content_type or not image.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail="File must be an image")

        temp_dir = Path("input")
        temp_dir.mkdir(exist_ok=True)

        file_ext = Path(image.filename).suffix.lower() if image.filename else ".jpg"
        temp_filename = f"extract_{uuid.uuid4()}{file_ext}"
        temp_path = temp_dir / temp_filename

        print(f"[EXTRACT] Saving uploaded image to {temp_path}")
        content = await image.read()
        with open(temp_path, "wb") as f:
            f.write(content)

        # pages = every photo of this recipe, in order: [(bytes, temp path, ext)]
        pages = [(content, temp_path, file_ext)]
        for extra in (more_images or []):
            if not extra.content_type or not extra.content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Every page must be an image")
            _ext = Path(extra.filename).suffix.lower() if extra.filename else ".jpg"
            _p = temp_dir / f"extract_{uuid.uuid4()}{_ext}"
            _b = await extra.read()
            with open(_p, "wb") as f:
                f.write(_b)
            pages.append((_b, _p, _ext))
        if len(pages) > _PHOTO_MAX_PAGES:
            raise HTTPException(status_code=400,
                                detail=f"Too many pages ({len(pages)}). The limit is {_PHOTO_MAX_PAGES} photos for one recipe.")
        if len(pages) > 1:
            print(f"[EXTRACT] {len(pages)} pages of one recipe")

        print(f"[EXTRACT] Running canonical image -> markdown -> recipe chain (source_url={source_url!r})")
        # Mint the recipe UUID now so token-journal entries (and any future
        # ledger writes) can reference the eventual recipe before save.
        new_recipe_id = str(uuid.uuid4())
        # Canonical chain: vision OCR -> markdown -> single LLM extract that
        # also fills provenance + classification. Per-stage timings reported.
        timings: dict = {}
        prompts: dict = {}
        usage_log: list = []
        import llm  # gateway: attribute migrated-module usage to this recipe/user (flushed by _journal_usage)
        llm.enter(recipe_id=new_recipe_id, user_id=user_id)
        t_start = time.perf_counter()

        # Endpoint-level cache: when the bookmarklet supplies a source_url,
        # a previously-extracted recipe for that URL skips both the vision
        # OCR call AND the markdown-extract LLM call.
        url_norm = normalize_url(source_url) if source_url else ""
        recipe, prior_fp, _src_fp, cache_status = _extract_cache_lookup(url_norm, usage_log=usage_log)
        drift = False
        path_used = "cache-hit" if recipe is not None else "image-llm"

        if recipe is None:
            try:
                md = await asyncio.to_thread(images_to_markdown, [str(p[1]) for p in pages],
                                             timings=timings, usage_log=usage_log)
            except Exception as e:
                print(f"[ERROR] image_to_markdown failed: {e}")
                print(f"[ERROR] Traceback: {traceback.format_exc()}")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail=f"Vision extraction error: {e}") from e

            if not md or not md.strip():
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail="Vision step returned empty markdown")

            # Stash the vision-stage prompt so the UI can surface it. Use a
            # sub-key to avoid colliding with markdown_to_recipe's prompts.
            prompts["vision"] = {
                "model": "claude-sonnet-4-6",
                "system_prompt": PAGES_TO_MARKDOWN_PROMPT if len(pages) > 1 else IMAGE_TO_MARKDOWN_PROMPT,
            }

            try:
                recipe = await asyncio.to_thread(
                    markdown_to_recipe,
                    md,
                    source_name=image.filename or "",
                    source_url=source_url,
                    title=title,
                    timings=timings,
                    prompts=prompts,
                    usage_log=usage_log,
                )
            except Exception as e:
                print(f"[ERROR] markdown_to_recipe failed: {e}")
                print(f"[ERROR] Traceback: {traceback.format_exc()}")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e

            if recipe is None:
                print("[ERROR] Extraction failed - no result")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail="Failed to extract recipe from image")

            cache_status, drift = _extract_cache_write(url_norm, recipe, prior_fingerprint=prior_fp)

        timings["path"] = path_used
        _stamp_cache_timings(timings, status=cache_status, url_normalized=url_norm, drift=drift)

        # Moz scoring at extract time so the form can show PA/DA/OU/root
        # before the user decides whether to save. Cheap, URL-keyed, no
        # dependency on the recipe being persisted.
        _finalize_extract_recipe(recipe, url_norm=url_norm, usage_log=usage_log)
        # Stamp the minted UUID onto the recipe so the form picks it up.
        recipe["id"] = new_recipe_id
        # Retain the ORIGINAL captured image as the recipe's sourceImage
        # (provenance + a reference to validate our extraction against — e.g.
        # handwritten margin notes). Stored via the no-crop hero path so the
        # whole page stays legible. Best-effort — a failure here must never
        # fail the extraction.
        try:
            from input.pipeline.image_pipeline import standardize_and_meta
            from input.pipeline.image_store import get_image_store as _store
            _stored = []   # [(url, bytes to look at)] one per page, in order
            for _pbytes, _ppath, _pext in pages:
                _proc, _smeta = standardize_and_meta(_pbytes, source_url=None, localized=True)
                if _proc:
                    src_name = f"upload_{uuid.uuid4()}.{_smeta.get('format') or 'webp'}"
                    _u = _store().put(f"heroes/{src_name}", _proc,
                                      content_type=f"image/{_smeta.get('format') or 'webp'}")
                else:
                    src_name = f"upload_{uuid.uuid4()}{_pext}"
                    _u = _store().put(f"heroes/{src_name}", _pbytes)
                _stored.append((_u, _proc or _pbytes))
            src_url = _stored[0][0]
            recipe["sourceImage"] = [u for u, _ in _stored]
            # The capture is a picture of the PAGE, not of the dish, so it goes
            # in the Screenshot box and the hero is left empty for a real dish
            # image (curator, 2026-11-25; until then the hero defaulted to it).
            # With a source_url the image is the bookmarklet's fallback capture
            # and the real page screenshot is taken separately, so leave that
            # slot alone.
            if not source_url:
                _isrc = recipe.get("_source")
                if not isinstance(_isrc, dict):
                    _isrc = {}
                    recipe["_source"] = _isrc
                if not (_isrc.get("pageScreenshot") or "").strip():
                    _isrc["pageScreenshot"] = src_url
                # Hero: the printed dish photograph, cut out of the page photo,
                # when one is there and whole. Otherwise the hero stays empty.
                from input.pipeline.system_config import get_setting as _gs
                if not recipe.get("image") and _gs("photo_dish_crop", True):
                    from input.pipeline.dish_photo_crop import crop_and_store
                    # Page by page, stopping at the first whole dish photograph.
                    _hero_url, _crop_info = None, {}
                    for _n, (_u, _look) in enumerate(_stored, 1):
                        _hero_url, _crop_info = await asyncio.to_thread(crop_and_store, _look)
                        _crop_info["page"] = _n
                        if _hero_url:
                            break
                    _isrc["dishCrop"] = {k: _crop_info.get(k) for k in
                                         ("method", "model", "found", "complete", "what", "box", "reason", "page")}
                    if _hero_url:
                        recipe["image"] = [_hero_url]
                        if _crop_info.get("meta"):
                            recipe["_imageMeta"] = _crop_info["meta"]
        except Exception as e:
            print(f"[EXTRACT] sourceImage persist skipped: {e}")
        return _extract_response(
            recipe, new_recipe_id=new_recipe_id, timings=timings,
            prompts=prompts, usage_log=usage_log, t_start=t_start, user_id=user_id)

    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error extracting from image: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e


# Extract recipe from a PDF upload (no save). Mirrors /extract-from-image
# but uses pdf_bytes_to_markdown (multi-page vision OCR) instead of
# image_to_markdown. URL-based PDFs go through /extract-from-url, which
# detects Content-Type: application/pdf and dispatches to pdf_url_to_markdown
# itself — same canonical markdown -> recipe chain at the end.
@app.post("/extract-from-pdf")
async def extract_from_pdf_endpoint(
    request: Request,
    file: UploadFile = File(...),
    source_url: str = Form(""),
    title: str = Form(""),
    user_id: int = Form(PLACEHOLDER_USER_ID),
):
    # PAID WORK — an authenticated caller only. These endpoints each spend
    # real LLM money, and until 2026-07-30 every one of them was reachable
    # anonymously AND allowlisted on the public host, so a stranger could
    # burn our model spend by POSTing in a loop. The recipe form's
    # client-side sign-in prompt never protected this: a client check
    # cannot gate a paid endpoint, it only decides what our own UI does.
    # `own_recipes` is held by every role including member, so this costs
    # no real user anything; anonymous gets a 401 it can act on.
    _require_perm(request, "own_recipes")
    from to_markdown.pdf_to_markdown import pdf_bytes_to_markdown
    print("[EXTRACT] Extract from PDF endpoint called")
    try:
        ctype = (file.content_type or "").lower()
        if "pdf" not in ctype and not (file.filename or "").lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="File must be a PDF")

        pdf_bytes = await file.read()
        if not pdf_bytes:
            raise HTTPException(status_code=400, detail="PDF upload was empty")

        new_recipe_id = str(uuid.uuid4())
        timings: dict = {}
        prompts: dict = {}
        usage_log: list = []
        import llm  # gateway: attribute migrated-module usage to this recipe/user
        llm.enter(recipe_id=new_recipe_id, user_id=user_id)
        t_start = time.perf_counter()

        # Endpoint-level cache: a previously-extracted recipe for this URL
        # skips both the PDF render+vision step AND the markdown-extract LLM
        # call. Empty source_url means cache is skipped (e.g. raw upload
        # with no URL context).
        url_norm = normalize_url(source_url) if source_url else ""
        recipe, prior_fp, _src_fp, cache_status = _extract_cache_lookup(url_norm, usage_log=usage_log)
        drift = False
        path_used = "cache-hit" if recipe is not None else "pdf-llm"

        if recipe is None:
            try:
                md = await asyncio.to_thread(
                    pdf_bytes_to_markdown, pdf_bytes,
                    timings=timings, usage_log=usage_log,
                )
            except Exception as e:
                print(f"[ERROR] pdf_bytes_to_markdown failed: {e}")
                print(f"[ERROR] Traceback: {traceback.format_exc()}")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail=f"PDF extraction error: {e}") from e

            if not md or not md.strip():
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail="PDF vision step returned empty markdown")

            prompts["vision"] = {
                "model": "claude-sonnet-4-6",
                "system_prompt": PDF_TO_MARKDOWN_PROMPT,
            }

            try:
                recipe = await asyncio.to_thread(
                    markdown_to_recipe,
                    md,
                    source_name=file.filename or "",
                    source_url=source_url,
                    title=title,
                    timings=timings,
                    prompts=prompts,
                    usage_log=usage_log,
                )
            except Exception as e:
                print(f"[ERROR] markdown_to_recipe failed: {e}")
                print(f"[ERROR] Traceback: {traceback.format_exc()}")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e

            if recipe is None:
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise HTTPException(status_code=500, detail="Failed to extract recipe from PDF")

            cache_status, drift = _extract_cache_write(url_norm, recipe, prior_fingerprint=prior_fp)

        timings["path"] = path_used
        _stamp_cache_timings(timings, status=cache_status, url_normalized=url_norm, drift=drift)

        _finalize_extract_recipe(recipe, url_norm=url_norm, usage_log=usage_log)
        recipe["id"] = new_recipe_id
        return _extract_response(
            recipe, new_recipe_id=new_recipe_id, timings=timings, prompts=prompts,
            usage_log=usage_log, t_start=t_start, user_id=user_id,
            ok_msg="PDF extraction successful")

    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error extracting from PDF: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e


# Extract recipe from markdown text (no save). Canonical path: markdown ->
# RecipeModel via the single JSON-LD-aware LLM call. Provenance and
# classification are filled in the same call.
@app.post("/extract-from-markdown")
async def extract_from_markdown_endpoint(
    request: Request,
    file: UploadFile = File(...),
    source_url: str = Form(""),
    title: str = Form(""),
    user_id: int = Form(PLACEHOLDER_USER_ID),
    progress_token: str = Form(""),
    capture: str = Form(""),
):
    # PAID WORK — an authenticated caller only. These endpoints each spend
    # real LLM money, and until 2026-07-30 every one of them was reachable
    # anonymously AND allowlisted on the public host, so a stranger could
    # burn our model spend by POSTing in a loop. The recipe form's
    # client-side sign-in prompt never protected this: a client check
    # cannot gate a paid endpoint, it only decides what our own UI does.
    # `own_recipes` is held by every role including member, so this costs
    # no real user anything; anonymous gets a 401 it can act on.
    _require_perm(request, "own_recipes")
    print("[EXTRACT] Extract from markdown endpoint called")
    # Typed capture provenance (intake/capture_sources.py): the staged grab's
    # `capture` block, passed through by the importer/form as JSON. Stamped on
    # `_source.capture` below so a Facebook-reel recipe says so forever — the
    # attribution fix (page as author, not facebook.com) and any "how do social
    # captures fare" question both need rows that are findable.
    capture_meta: Optional[dict] = None
    if capture.strip():
        try:
            _c = json.loads(capture)
            if isinstance(_c, dict) and (_c.get("kind") or _c.get("via")):
                capture_meta = {k: _c[k] for k in ("kind", "label", "structure", "via",
                                                   "selected", "chars", "comments", "links",
                                                   "verified", "rung", "channel", "channel_id", "handle",
                                                   "length_s", "transcript_words", "caption_language",
                                                   "fallback_rung") if k in _c}
        except Exception as e:
            print(f"[CAPTURE] ignoring malformed capture field: {e}")
    try:
        raw = await file.read()
        try:
            markdown_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            markdown_text = raw.decode("latin-1")

        if not markdown_text.strip():
            raise HTTPException(status_code=400, detail="Markdown file is empty")

        source_name = file.filename or ""

        # Pre-pass: normalize the markdown and sniff for an embedded source
        # URL / title that the saver may have stamped on top of the body
        # (e.g. "*Source: <url>*" line from a bookmarklet/converter). Lets
        # plain .md drops still benefit from Moz scoring at save time.
        envelope = markdown_passthrough(
            markdown_text,
            source_url=source_url,
            title=title,
        )
        effective_md = envelope["markdown"]
        effective_url = envelope["source_url"]
        effective_title = envelope["title"]
        # Mint the recipe UUID now so the token-journal row references it.
        new_recipe_id = str(uuid.uuid4())
        print(f"[EXTRACT] Running canonical markdown extraction on {source_name} "
              f"({len(effective_md)} chars) source_url={effective_url!r} title={effective_title!r}")

        timings: dict = {}
        prompts: dict = {}
        usage_log: list = []
        import llm  # gateway: attribute migrated-module usage to this recipe/user
        import extract_progress
        _prog = progress_token.strip()[:64]
        extract_progress.update(_prog, "reading", 0.02)
        llm.enter(recipe_id=new_recipe_id, user_id=user_id)
        t_start = time.perf_counter()

        # Cache lookup FIRST — before the expensive translation. A non-English
        # bookmarklet recipe that is already cached (stored as translated
        # English) must return instantly, NOT pay the ~30s translation before
        # the lookup even runs. This mirrors the URL path's speculative
        # fast-path: never do expensive work for a result we already have.
        url_norm = normalize_url(effective_url) if effective_url else ""
        extract_progress.update(_prog, "cache-check", 0.04)
        recipe, prior_fp, _src_fp, cache_status = _extract_cache_lookup(url_norm, usage_log=usage_log)
        drift = False
        path_used = "cache-hit" if recipe is not None else ""
        translation_meta_bm: dict | None = None
        if recipe is not None:
            extract_progress.update(_prog, "cache-hit", 0.85)

        # Cache HIT that carries no equipment — a row cached from the JSON-LD fast lane
        # (or before equipment was derived at extract time). Derive it now and HEAL the
        # cache, else every re-extract of this URL keeps returning tools-less (the
        # shrimp-creole bug: a cache hit skipped the miss-block _ensure_equipment below).
        if recipe is not None and not (recipe.get("equipment") or []):
            _ensure_equipment(recipe, path_used="cache-hit")
            if recipe.get("equipment"):
                try:
                    _extract_cache_write(url_norm, recipe, prior_fingerprint=prior_fp)
                    print("[EXTRACT] healed cached recipe with derived equipment")
                except Exception as e:
                    print(f"[EXTRACT] equipment cache-heal skipped: {e}")

        if recipe is None:
            # === Extraction-stage translation (bookmarklet path), MISS only ===
            # Markdown comes from the bookmarklet/browser, so there are no HTTP
            # headers or <html lang>. Detect language from the markdown body via
            # fasttext (tier 3 of detect_language). If non-English, translate
            # before extraction. JSON-LD blob from the envelope is dropped on
            # translation since its content would still be source-language.
            try:
                from intake.translate import (
                    is_non_english, detect_language, translate_for_extraction, TranslationFailed,
                )
                page_lang_bm = detect_language("", headers=None, visible_text=effective_md)
                if is_non_english(page_lang_bm):
                    t_xlate0 = time.perf_counter()
                    extract_progress.update(_prog, "translating", 0.06)
                    _blk = None
                    if envelope.get("jsonld"):
                        from extract.jsonld_to_recipe import best_recipe_jsonld
                        _blk = best_recipe_jsonld(envelope["jsonld"]) or envelope["jsonld"][0]
                    try:
                        _xl = await asyncio.to_thread(
                            translate_for_extraction, effective_md, _blk, page_lang_bm,
                            fallback_title=effective_title or "",
                            build_recipe=lambda j: jsonld_to_recipe(
                                j, source_url=effective_url,
                                title=str(j.get("name") or effective_title or ""), timings=timings))
                    except TranslationFailed as e:
                        # Never extracted in its source language: fail, retryably.
                        print(f"[XLATE] (bookmarklet) FAILED: {e}")
                        _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                        extract_progress.finish(_prog, ok=False)
                        raise HTTPException(status_code=502, detail=(
                            f"This page is not in English and the translation did not "
                            f"complete. Please try the extract again. ({e})")) from e
                    translation_meta_bm = _xl.meta
                    # The captured structured data is in the source language and
                    # must not reach the fast lane below.
                    envelope["jsonld"] = []
                    if _xl.lane == "structured":
                        recipe, path_used = _xl.recipe, "jsonld-direct"
                    else:
                        effective_md = _xl.markdown
                    timings["translate_ms"] = int((time.perf_counter() - t_xlate0) * 1000)
                    print(f"[XLATE] (bookmarklet) translated via the {_xl.lane} lane "
                          f"({timings['translate_ms']}ms)")
            except ImportError:
                pass

            # JSON-LD fast lane — the bookmarklet harvests JSON-LD in the
            # browser and embeds it in the markdown body under a fenced
            # ```json``` block. When that block exists and parses to a
            # Recipe-typed object with the required fields, build the
            # recipe directly from it and skip the Claude call entirely.
            # Mirrors the `/extract-from-url` fast lane in
            # extract_recipe_from_url().
            if envelope.get("jsonld"):
                print(f"[EXTRACT] has_jsonld=True -> trying jsonld-direct fast lane")
                extract_progress.update(_prog, "structured-data", 0.30)
                try:
                    from extract.jsonld_to_recipe import best_recipe_jsonld
                    block = best_recipe_jsonld(envelope["jsonld"])
                    recipe = jsonld_to_recipe(
                        block if block is not None else envelope["jsonld"][0],
                        source_url=effective_url,
                        title=effective_title,
                        timings=timings,
                    )
                    # Thin markup now returns None from jsonld_to_recipe itself
                    # (>=2 ingredients / >=2 steps), so this lane falls through to
                    # the LLM without needing its own copy of the rule.
                    if recipe is not None:
                        path_used = "jsonld-direct"
                except Exception as e:
                    print(f"[WARN] jsonld_to_recipe raised, will fall back to LLM: {e}")
                    recipe = None

            if recipe is None:
                path_used = "markdown-llm"
                extract_progress.update(_prog, "ai-extract", 0.08)
                # The streamed LLM call reports real within-call progress:
                # its output-char fraction maps onto the 0.08→0.75 slice of
                # the overall bar (it IS ~70% of the wall time on this path).
                _llm_progress = (lambda frac: extract_progress.update(
                    _prog, "ai-extract", 0.08 + 0.67 * frac)) if _prog else None
                try:
                    recipe = await asyncio.to_thread(
                        markdown_to_recipe,
                        effective_md,
                        source_name=source_name,
                        source_url=effective_url,
                        title=effective_title,
                        timings=timings,
                        prompts=prompts,
                        usage_log=usage_log,
                        on_progress=_llm_progress,
                    )
                except Exception as e:
                    print(f"[ERROR] Extraction failed: {e}")
                    print(f"[ERROR] Traceback: {traceback.format_exc()}")
                    _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                    extract_progress.finish(_prog, ok=False)
                    raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e

                if recipe is None:
                    print("[ERROR] Extraction failed - no result")
                    _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                    extract_progress.finish(_prog, ok=False)
                    raise HTTPException(status_code=500, detail="Failed to extract recipe from markdown")

            # Stamp translation provenance on cache row (so refetch sees it).
            if recipe is not None and translation_meta_bm:
                _stamp_translation_provenance(recipe, translation_meta_bm)

            # Every extract carries equipment (fast lane emits none). See _ensure_equipment.
            extract_progress.update(_prog, "equipment", 0.77)
            _ensure_equipment(recipe, path_used=path_used)

            # Page screenshot — DEFERRED on this path, because this is the one a
            # human sits and waits on (bookmarklet -> form). Capture was 60-75% of
            # the wait and cost an allrecipes extract its whole response. The
            # batch/URL path keeps the synchronous capture so cached rows still
            # carry a screenshot; here the form polls /screenshot-status and the
            # save backstop catches anyone who does not.
            _attach_page_screenshot(recipe, effective_url, url_norm, timings, defer=True)

            cache_status, drift = _extract_cache_write(url_norm, recipe, prior_fingerprint=prior_fp)

        timings["path"] = path_used
        _stamp_cache_timings(timings, status=cache_status, url_normalized=url_norm, drift=drift)

        if capture_meta:
            _src = recipe.get("_source") or {}
            _src["capture"] = capture_meta
            recipe["_source"] = _src
            if capture_meta.get("kind") == "youtube":
                _attach_youtube_video(recipe, effective_url, title=effective_title or "",
                                      channel=capture_meta.get("channel") or "")
            else:
                _attach_social_video(recipe, effective_url, capture_meta,
                                     title=effective_title or "")
            _n_ing = len(recipe.get("recipeIngredient") or [])
            _n_step = len(recipe.get("recipeInstructions") or [])
            # The runtime record of how typed captures fare — one line per
            # extraction, greppable: `[CAPTURE] result kind=facebook …`.
            print(f"[CAPTURE] result kind={capture_meta.get('kind')} "
                  f"structure={capture_meta.get('structure')} via={capture_meta.get('via')} "
                  f"path={path_used} ingredients={_n_ing} steps={_n_step} "
                  f"name={'yes' if (recipe.get('name') or '').strip() else 'no'}")

        _finalize_extract_recipe(recipe, url_norm=url_norm, usage_log=usage_log,
                                 progress_token=_prog)
        recipe["id"] = new_recipe_id
        extract_progress.finish(_prog)
        # Journal LLM token usage before returning.
        return _extract_response(
            recipe, new_recipe_id=new_recipe_id, timings=timings, prompts=prompts,
            usage_log=usage_log, t_start=t_start, user_id=user_id)

    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] Error extracting from markdown: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        try:
            import extract_progress as _ep
            _ep.finish(progress_token.strip()[:64], ok=False)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail=f"Extraction error: {e}") from e


def _extract_via_enrichment_api(md_result, page_lang, timings, prompts,
                                usage_log, new_recipe_id, user_id):
    """Strangler reroute (DL-4/DL-6): run the EXTRACT step through the Recipe
    Enrichment API instead of the inline jsonld/markdown calls. Same selection
    (JSON-LD fast lane -> markdown LLM). Returns (recipe, path_used).

    Identity/translate/enrich-blocks/embed stay in the caller's tail for now
    (carved in later, one at a time). Merges the API's trace back into the
    caller's timings/prompts/usage_log so journaling + the trace panel are
    unchanged. Raises RuntimeError on failure to match the inline error contract.
    """
    from enrich import enrich, EnrichmentRequest
    req = EnrichmentRequest(
        markdown=md_result["markdown"],
        # Richest Recipe block, not the first — a page that publishes a component
        # sub-recipe ahead of the main one would otherwise enrich the wrong dish.
        jsonld=(best_recipe_jsonld(md_result["jsonld"]) or md_result["jsonld"][0]
                if md_result.get("jsonld") else None),
        source_url=md_result["source_url"],
        title=md_result["title"],
        page_language=page_lang,
        target_language=INSTANCE_TARGET_LANGUAGE,  # per-user override TODO
        do_identity=False,        # identity stays in the tail (DL-4)
        do_measurements=True,     # ingredient-aware metric/imperial conversion
                                  # -> recipe['_measurements'], powers the editor toggle
        enrich=frozenset(),
        profile="full",
    )
    try:
        result = enrich(req)
    except Exception as e:
        print(f"[ERROR] Enrichment-API extract failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
        raise RuntimeError(f"Extraction error: {e}") from e
    if timings is not None:
        timings.update(result.meta.get("timings") or {})
    if prompts is not None and result.meta.get("prompts"):
        prompts.update(result.meta["prompts"])
    if usage_log is not None:
        usage_log.extend(result.meta.get("usage") or [])
    return result.recipe, (result.meta.get("extract_path") or "markdown-llm")


# Extract recipe from a web page URL (no save). Fetches the page, pulls any
# schema.org Recipe JSON-LD via to_markdown/html_to_markdown, then runs the
# single canonical markdown -> RecipeModel call. Mirrors the JSON shape of
# /extract-from-image and /extract-from-markdown.
def extract_recipe_from_url(
    url: str,
    *,
    pre_scored: dict | None = None,
    batch_overrides: dict | None = None,
    user_id: int = PLACEHOLDER_USER_ID,
    force_refresh: bool = False,
    revalidate: bool = False,
    fetch_render: bool | None = None,
) -> dict:
    """Sync orchestrator: fetch URL → markdown → JSON-LD-or-LLM → enrich
    hooks → attached scoring. Same pipeline as the /extract-from-url
    endpoint, factored out so batch jobs (`intake/process_batch.py`) and
    other in-process callers can run it without HTTP round-trips.

    Returns the same dict shape the endpoint returns (success, recipe_id,
    recipe, source, _timings, _prompt, _usage). Raises plain RuntimeError
    on hard failures — the HTTP wrapper converts to HTTPException.

    Arguments:
        url: target URL to extract.
        pre_scored: when provided, skips the live Moz API call and uses
            these values verbatim. Shape: {"pageAuthority": float,
            "domainAuthority": float, "ouScore": float, "rootDomain": str,
            "rawTitle": str}. Any missing keys fall through to the live
            scoring path. Batch flows pass this in so we don't burn Moz
            quota re-scoring URLs the upstream pipeline already scored.
        batch_overrides: dict applied AFTER all extraction/enrich, taking
            precedence over inferred values. Used by batch ingestion to
            stamp authoritative dish-level fields (name, chapter,
            provenance.ethnicity, etc.). Top-level keys overwrite top-
            level recipe keys; nested dict keys merge into the existing
            nested dict (so {"classification": {"chapter": "Breads"}}
            sets only that one chapter, leaving the rest of
            classification intact).
    """
    print(f"[EXTRACT] extract_recipe_from_url: {url!r}")
    if not url or not url.strip():
        raise RuntimeError("url is required")
    url = url.strip()

    new_recipe_id = str(uuid.uuid4())
    timings: dict = {}
    prompts: dict = {}
    usage_log: list = []
    import llm  # gateway: attribute migrated-module usage to this recipe/user
    llm.enter(recipe_id=new_recipe_id, user_id=user_id)
    t_start = time.perf_counter()

    # === Speculative cache fast-path ===========================
    # Probe the cache on the normalized INPUT url BEFORE paying for
    # HEAD + fetch + parse. For a plainly-pasted url this equals the
    # post-redirect url we'd key on below, so a COMPLETE fresh hit
    # (has screenshot + identity card) lets us skip the network
    # round-trip, HTML parse, screenshot (~3-5s) and identity (~2s)
    # calls entirely — a genuinely sub-second cache hit. A miss or an
    # incomplete/pre-caching row falls through to the full path, which
    # keys on the resolved url and re-caches to self-heal. Batch
    # (pre_scored/batch_overrides) and force_refresh always take the
    # full path so their authoritative fields / fresh extracts apply.
    if not force_refresh and not revalidate and not pre_scored and not batch_overrides:
        spec_norm = normalize_url(url)
        spec_log: list = []
        spec_recipe, _spec_fp, _spec_src, spec_status = _extract_cache_lookup(
            spec_norm, usage_log=spec_log)
        if spec_recipe is not None and _cache_row_complete(spec_recipe):
            usage_log.extend(spec_log)   # journal the hit only if we serve it
            spec_recipe["id"] = new_recipe_id
            _attach_chapter(spec_recipe, usage_log=usage_log)   # no-op if cached
            t_moz = time.perf_counter()
            _attach_moz_scoring(spec_recipe, spec_norm)         # metabase cache read
            timings["moz_ms"] = int((time.perf_counter() - t_moz) * 1000)
            _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
            timings["path"] = "cache-hit"
            timings["fast_path"] = True
            _stamp_cache_timings(timings, status=spec_status, url_normalized=spec_norm)
            timings["total_ms"] = int((time.perf_counter() - t_start) * 1000)
            return {
                "success": True,
                "recipe_id": new_recipe_id,
                "recipe": spec_recipe,
                "source": {
                    "url": (spec_recipe.get("_source") or {}).get("originalUrl") or url,
                    "title": spec_recipe.get("name") or "",
                    "has_jsonld": False,
                },
                "_timings": timings,
                "_prompt": prompts,
                "_usage": usage_log,
            }

    # Probe Content-Type so we can route PDFs through pdf_to_markdown
    # instead of html_to_markdown. (Same routing logic as the endpoint.)
    is_pdf = False
    try:
        head = _probe_url_head(url)
        ctype = (head or "").lower()
        is_pdf = "application/pdf" in ctype
        print(f"[EXTRACT] HEAD Content-Type: {ctype!r} -> {'PDF' if is_pdf else 'HTML'} path")
    except Exception as e:
        print(f"[WARN] Content-Type probe failed (assuming HTML): {e}")

    # THIS domain's fetch policy, so the extract uses the same unblocker/render
    # tiers as the harvest filter — otherwise a JS-rendered / anti-bot publisher
    # (Boston Globe) extracts only the static nav shell. The paid tier is ON by
    # default as a fallback (extract_unblocker_fallback, curator 2026-08-26: 38
    # of 40 giallozafferano.com winners fell to Wayback while the filter phase
    # fetched the SAME pages live); the ladder fetches direct first, so that
    # costs nothing on healthy domains.
    from input.pipeline import domains_lib
    _policy = domains_lib.fetch_policy(url, run="extract")
    _fetch_unblocker, _fetch_render = _policy.unblocker, _policy.render
    # Caller override (render-retry-on-thin): force a full-browser render — and the
    # unblocker it rides on — regardless of the domain's stored policy.
    if fetch_render is not None:
        _fetch_render = bool(fetch_render)
        if _fetch_render:
            _fetch_unblocker = True
    if _fetch_unblocker or _fetch_render:
        print(f"[EXTRACT] domain fetch policy: unblocker={_fetch_unblocker} render={_fetch_render}")

    _yt_capture: Optional[dict] = None
    try:
        from intake import youtube_source
        if youtube_source.is_youtube_url(url):
            # YouTube: the LADDER (intake/youtube_source.py) reads the watch
            # page and the transcript and stages the part that holds the
            # recipe; a link-out or an empty video raises with the sentence the
            # form should show. Same markdown shape as html_to_markdown.
            _t = time.perf_counter()
            md_result = youtube_source.markdown_result(url)
            timings["fetch_ms"] = int((time.perf_counter() - _t) * 1000)
            _yt_capture = {"kind": "youtube", "label": "YouTube", "structure": "video",
                           "via": "url", "verified": True, **md_result.get("youtube", {})}
        elif is_pdf:
            md_result = pdf_url_to_markdown(url, timings, usage_log)
        else:
            md_result = html_to_markdown(url, timings, unblocker=_fetch_unblocker, render=_fetch_render)
    except Exception as e:
        print(f"[ERROR] Fetch/convert failed for {url!r}: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise RuntimeError(f"Failed to fetch/convert URL: {e}") from e

    # Source fingerprint for revalidating reuse: the RAW page recipe-signal from the
    # page's JSON-LD, BEFORE any translation/cleaning — same date-stable basis as
    # compute_recipe_fingerprint (name+ingredients+steps; dates/ratings excluded), so
    # it compares source-to-source and never churns on a date bump. '' when the page
    # has no Recipe JSON-LD (then revalidate can't run cheaply → fall back to the TTL).
    # Parse the page's Recipe JSON-LD ONCE here, reused for BOTH (a) the raw-source
    # fingerprint (revalidating reuse) and (b) the jsonld-direct extraction below — no
    # second parse. None when the page has no usable Recipe JSON-LD (then revalidate
    # falls back to the TTL and extraction falls back to the markdown LLM).
    _src_rec = None
    current_source_fp = ""
    try:
        _jl = (md_result or {}).get("jsonld") or []
        if _jl:
            _src_rec = jsonld_to_recipe(_jl[0], source_url=md_result.get("source_url", ""),
                                        title=md_result.get("title", ""), timings=timings)
            if _src_rec:
                current_source_fp = compute_recipe_fingerprint(_src_rec)
    except Exception as e:
        print(f"[EXTRACT] JSON-LD parse failed (continuing → markdown LLM): {e}")
        _src_rec = None

    print(f"[EXTRACT] has_jsonld={md_result['has_jsonld']} "
          f"markdown_len={len(md_result['markdown'])} "
          f"source_url={md_result['source_url']!r} "
          f"language={md_result.get('language', 'en')!r}")

    # === Extraction-stage translation ===========================
    # Non-English pages get translated to English BEFORE the LLM
    # extract step, so the persisted recipe is canonical English.
    # The JSON-LD section is stripped during translation so the
    # extraction LLM falls back to deriving fields from the (now
    # English) prose rather than trusting original-language JSON-LD.
    # Provenance fields below carry the original-language signal so
    # the UI can render a "Translated from X" pill + view-original link.
    translation_meta: dict | None = None
    _needs_xlate = False
    page_lang = md_result.get("language") or "en"
    try:
        from intake.translate import (
            is_non_english, language_name, detect_language,
        )
        # `md_result['language']` is detected on the narrowed main-content node
        # and trusts <html lang> outright, so a thin sample or a bilingual
        # template (English <html lang>, foreign content) can mislabel a
        # foreign page 'en'. That silently skips translation -> the recipe is
        # left in the source language AND is_recipe scores untranslated text
        # (the jsonld-direct fast lane has no translation of its own, so a miss
        # here is exactly how a Greek recipe + recipeScore=0 lands). When the
        # cheap signal says English, re-detect on the FULL assembled markdown
        # (JSON-LD + body) the way the staged/bookmarklet path already does; a
        # non-English result wins, because a miss biases to the unsafe
        # "no translation" direction.
        if not is_non_english(page_lang):
            page_lang = detect_language(
                "", headers=None, visible_text=md_result.get("markdown", "")
            ) or page_lang
        # When routing through the enrichment API, DON'T translate here — pass
        # the raw markdown + JSON-LD + page_language to enrich(), which now
        # translates the JSON-LD (structured) and runs the fast lane instead of
        # discarding it. Language detection above still runs so page_lang is
        # accurate for enrich(). (Flag OFF: legacy translate-then-drop-jsonld.)
        # The translation itself runs LATER, in the cache-miss branch below
        # (2026-11-27). It used to run here, before the cache lookup, so a
        # cache hit on a foreign page still paid a ~70s whole-page translation
        # whose result was then discarded.
        _needs_xlate = bool(is_non_english(page_lang) and not _USE_ENRICHMENT_API)
    except ImportError:
        pass

    url_norm = normalize_url(md_result["source_url"]) if md_result["source_url"] else ""
    recipe, prior_fp, cached_source_fp, cache_status = _extract_cache_lookup(url_norm, usage_log=usage_log)
    drift = False
    path_used = ""
    if force_refresh and recipe is not None:
        # Caller (the proactive daily-refresh job) wants a fresh extract
        # even though the cache row hasn't expired yet. Keep prior_fp so
        # the write step below can still detect drift; just drop the
        # cached recipe so the LLM branch runs.
        print(f"[CACHE] force_refresh: discarding fresh cache hit, "
              f"prior_fp={prior_fp[:12]!r}")
        recipe = None
        cache_status = "stale"
    elif revalidate and recipe is not None:
        # Reuse the cached FINISHED recipe ONLY if the source is unchanged. Compare
        # this fetch's raw-source fingerprint to the one stored at cache time. A
        # mismatch = the recipe changed at the source → drop the hit so the LLM
        # re-extracts. A match (or no fingerprint on either side — e.g. no JSON-LD)
        # → keep the within-TTL hit and skip the LLM. (The harvest passes this; it
        # already fetched the page for the filter, so the compare is ~free.)
        if current_source_fp and cached_source_fp and current_source_fp != cached_source_fp:
            print(f"[REVALIDATE] source CHANGED {url_norm} — re-extracting "
                  f"(cached={cached_source_fp[:8]} != current={current_source_fp[:8]})")
            recipe = None
            cache_status = "stale"
            # The lookup logged a cache-hit; it's not one (we're re-extracting) — drop it.
            if usage_log and usage_log[-1].get("operation") == "cache_hit_markdown_to_recipe":
                usage_log.pop()
        else:
            print(f"[REVALIDATE] source unchanged {url_norm} — reuse cached recipe (no LLM)")
            # Activate change-detection for rows cached before source_fp existed: stamp it
            # now (no TTL reset, no recipe rewrite) so the NEXT harvest can detect a change.
            if current_source_fp and not cached_source_fp:
                backfill_source_fingerprint(DB_PATH, url_norm, current_source_fp)

    if recipe is not None:
        path_used = "cache-hit"
        # A row written before screenshot/identity were cached reads as
        # incomplete — fall through the enrichment below and RE-WRITE it
        # so it self-heals (future hits then take the fast path up top).
        was_incomplete = not _cache_row_complete(recipe)
    else:
        was_incomplete = False
        if _needs_xlate:
            # === Extraction-stage translation (cache MISS only) ===============
            # intake.translate.translate_for_extraction: the page's own Recipe data
            # first (seconds), the whole page only when there is none, and a
            # failure FAILS this URL. Job 3347 (2026-11-27) saved 'Ratatouille,
            # recette traditionnelle' in French into the master corpus because a
            # cut-off translation fell back to 'using original markdown'.
            from intake.translate import translate_for_extraction, TranslationFailed
            t_xlate0 = time.perf_counter()
            # Offer the structured data only when the ORIGINAL built a recipe:
            # if it could not, its translation will not either.
            _jl0 = ((md_result or {}).get("jsonld") or [None])[0] if _src_rec is not None else None
            try:
                _xl = translate_for_extraction(
                    md_result["markdown"], _jl0, page_lang,
                    fallback_title=md_result.get("title") or "",
                    build_recipe=lambda j: jsonld_to_recipe(
                        j, source_url=md_result.get("source_url", ""),
                        title=str(j.get("name") or md_result.get("title", "")), timings=timings))
            except TranslationFailed as e:
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                print(f"[XLATE] FAILED - not saving in {language_name(page_lang)}: {e}")
                raise
            translation_meta = _xl.meta
            # None on the page lane: the original-language fast-lane recipe is
            # never used. current_source_fp is deliberately NOT cleared - it is
            # the RAW source fingerprint for cache revalidation.
            _src_rec = _xl.recipe
            if _xl.lane == "page":
                md_result["markdown"] = _xl.markdown
                md_result["has_jsonld"] = False
                md_result["jsonld"] = []
            timings["translate_ms"] = int((time.perf_counter() - t_xlate0) * 1000)
            print(f"[XLATE] translated from {language_name(page_lang)} via the {_xl.lane} lane "
                  f"({timings['translate_ms']}ms)")
        if _USE_ENRICHMENT_API:
            # Strangler reroute: the extract step goes through the Enrichment
            # API. enrich() raises on no-recipe, so `recipe` is non-None here and
            # the markdown fallback below is skipped.
            recipe, path_used = _extract_via_enrichment_api(
                md_result, page_lang, timings, prompts, usage_log,
                new_recipe_id, user_id,
            )
        elif _src_rec is not None:
            # Reuse the single JSON-LD parse from above (no second parse). A parse
            # failure left _src_rec None → falls through to the markdown LLM below.
            recipe = _src_rec
            path_used = "jsonld-direct"

        if recipe is None:
            try:
                recipe = markdown_to_recipe(
                    md_result["markdown"],
                    source_name="",
                    source_url=md_result["source_url"],
                    title=md_result["title"],
                    timings=timings,
                    prompts=prompts,
                    usage_log=usage_log,
                )
                path_used = "markdown-llm"
            except Exception as e:
                print(f"[ERROR] Extraction failed: {e}")
                print(f"[ERROR] Traceback: {traceback.format_exc()}")
                _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
                raise RuntimeError(f"Extraction error: {e}") from e

        # Stamp translation provenance BEFORE cache write so the cached
        # recipe carries the same provenance fields a fresh extract
        # would. _SOURCE_STATIC_SUBKEYS in recipe_model.py whitelists
        # these four keys for claim/cache survival.
        if recipe is not None and translation_meta:
            _stamp_translation_provenance(recipe, translation_meta)

    if recipe is None:
        _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
        raise RuntimeError("Failed to extract recipe from URL")

    # Every extract carries equipment — the JSON-LD fast lane emits none and the
    # enrich() do_equipment step is off on the legacy path. Runs in the enrichment
    # tail (before cache write) so a derived list is cached + self-heals old rows.
    # `_eq_healed` = a cache hit that was equipment-less and just gained tools; it
    # forces a cache re-write below (a legacy row is "complete" on screenshot+identity
    # so `was_incomplete` alone wouldn't heal it — the equipment-in-cache miss).
    _eq_missing_before = not (recipe.get("equipment") or [])
    _ensure_equipment(recipe, path_used=path_used)
    _eq_healed = _eq_missing_before and bool(recipe.get("equipment"))

    # === Enrichment tail — runs BEFORE the cache write so its expensive,
    # URL-static outputs (chapter, cooped preview image, identity card,
    # page screenshot) land in the cached recipe_json and are served free
    # on every future hit. Each step is idempotent / guarded so a complete
    # cache hit re-stamps nothing. (Previously this ran AFTER the write,
    # so a cache hit re-paid the ~2s identity + ~3-5s screenshot calls.) ===
    _attach_chapter(recipe, usage_log=usage_log)

    # og: meta block — preview image/description/site name from the page's
    # <meta> tags. The text fields are free to re-stamp; cooping the image
    # refetches + Pillow-processes, so skip it when previewImage is already
    # set (a cache hit carries it).
    og_meta = md_result.get("og_meta") or {}
    if og_meta:
        src = recipe.get("_source") or {}
        for src_key, meta_key in (
            ("previewDescription", "description"),
            ("previewImageAlt",    "imageAlt"),
            ("siteName",           "siteName"),
            ("author",             "author"),
            ("publishedTime",      "publishedTime"),
            ("modifiedTime",       "modifiedTime"),
        ):
            val = (og_meta.get(meta_key) or "").strip()
            if val:
                src[src_key] = val
        og_image_url = (og_meta.get("image") or "").strip()
        # COOPT ANY REMOTE HERO, not just a missing one. The old gate ("previewImage
        # is empty") treated "already set" as "already ours" — but several paths
        # populate previewImage with the publisher's REMOTE url, and those rows then
        # skipped the coopt and hotlinked forever. That is fine until the CDN refuses
        # to be hotlinked: chuimg (xiachufang) serves the image to us server-side but
        # returns 403 to a browser sending OUR referer, so the recipe form showed no
        # hero at all while a server-side fetch of the same url said 200.
        #
        # Non-English rows hit this every time — they always take the markdown-LLM
        # path (the JSON-LD fast lane is skipped for translation), which is one of
        # the paths that pre-fills previewImage.
        _prev = (src.get("previewImage") or "").strip()
        # "Ours" is whatever the store serves - /generated/ in the local days,
        # the bucket now. Checking for "/generated/" alone made every S3-hosted
        # hero look foreign on re-extract and coopted it again under a new hash.
        from input.pipeline.image_store import is_ours as _store_is_ours
        _ours = _store_is_ours(_prev)
        _coopt_target = _prev if (_prev and not _ours) else og_image_url
        if _coopt_target and not _ours:
            try:
                from input.pipeline.image_pipeline import coopt_image
                t_coopt = time.perf_counter()
                cooped = coopt_image(_coopt_target)
                timings["image_coopt_ms"] = int((time.perf_counter() - t_coopt) * 1000)
                if cooped:
                    src["previewImage"] = cooped
                    print(f"[OG-IMAGE] cooped {_coopt_target[:80]!r} -> {cooped}")
            except Exception as e:
                print(f"[OG-IMAGE] coopt failed (continuing): {e}")
        recipe["_source"] = src

    # Friendly publisher name on the EXTRACT response so the recipe form's
    # "Site name" field is populated before the user saves. Prefer the page's
    # captured og:site_name (stamped just above); fall back to the domain
    # master for known publishers. Runs regardless of og-meta presence so a
    # cache-served or markdown path still fills the field. Save re-resolves
    # at the chokepoint, so this is just for in-form display.
    try:
        _src = recipe.get("_source") or {}
        _resolved = friendly_site_name(_src.get("siteName"), _src.get("originalUrl") or url_norm)
        if _resolved and _resolved != (_src.get("siteName") or ""):
            _src["siteName"] = _resolved
            recipe["_source"] = _src
    except Exception as e:
        print(f"[SITENAME] extract resolve failed (continuing): {e}")

    if _yt_capture:
        # A pasted watch URL is a typed capture like a bookmarklet grab of the
        # same video: which rung held the recipe, the channel, the transcript
        # size — findable later, same block the other doors stamp.
        _src = recipe.get("_source") or {}
        _src["capture"] = {k: v for k, v in _yt_capture.items() if v is not None and k != "reject"}
        recipe["_source"] = _src
        _attach_youtube_video(recipe, url, title=md_result.get("title") or "",
                              channel=_yt_capture.get("channel") or "")
        print(f"[CAPTURE] result kind=youtube structure=video via=url rung={_yt_capture.get('rung')} "
              f"transcript_words={_yt_capture.get('transcript_words')}")

    # Moz scoring. Batch (pre_scored) trusts upstream numbers and skips the
    # Moz call to save quota; its authoritative override is applied AFTER
    # the cache write (below) so batch scores never pollute the shared row.
    # The interactive path's scores ARE cached (cheap metabase read).
    if not pre_scored:
        t_moz = time.perf_counter()
        _attach_moz_scoring(recipe, url_norm)
        timings["moz_ms"] = int((time.perf_counter() - t_moz) * 1000)

    # Identity card (~2s Haiku) — idempotent: no-op if _identity present.
    t_idy = time.perf_counter()
    _attach_identity_card(recipe, usage_log=usage_log)
    timings["identity_ms"] = int((time.perf_counter() - t_idy) * 1000)

    # Page screenshot — shared with the markdown/bookmarklet path.
    _attach_page_screenshot(recipe, url, url_norm, timings)

    # Cache write AFTER enrichment so screenshot/identity/preview travel with
    # the row. Write on a fresh extract, to self-heal a hit row that predated
    # screenshot/identity caching (was_incomplete), OR a hit that just gained
    # equipment (_eq_healed — equipment isn't in _cache_row_complete). Stamp the
    # raw-source fingerprint so a future revalidating harvest can detect a source
    # change without an LLM call.
    if path_used != "cache-hit" or was_incomplete or _eq_healed:
        cache_status, drift = _extract_cache_write(
            url_norm, recipe, prior_fingerprint=prior_fp, source_fingerprint=current_source_fp)

    timings["path"] = path_used
    _stamp_cache_timings(timings, status=cache_status, url_normalized=url_norm, drift=drift)

    # Batch pre_scored override — authoritative upstream numbers win, applied
    # AFTER the cache write so they don't pollute the shared cache row.
    if pre_scored:
        scoring = recipe.get("_scoring") or {}
        # mozHttpCode travels with the pageAuthority it describes — an upstream
        # PA arriving without its provenance would read as verified-measured.
        # 0 is a legal value here and passes the guard below (0 != "").
        for k in ("pageAuthority", "domainAuthority", "ouScore", "rootDomain",
                  "rawTitle", "mozHttpCode"):
            v = pre_scored.get(k)
            if v is not None and v != "":
                scoring[k] = v
        recipe["_scoring"] = scoring

    recipe["id"] = new_recipe_id
    _journal_usage(usage_log, recipe_id=new_recipe_id, user_id=user_id)
    _maybe_stamp_source_drift(timings, user_id=user_id)

    # Batch overrides: authoritative fields the upstream batch declared.
    # Apply LAST so they win over anything extract/enrich derived. Shallow-
    # merge nested dicts (don't replace classification wholesale — overlay
    # only the keys the batch supplied). Applied after the cache write so
    # batch-specific fields stay out of the shared cache row.
    if batch_overrides:
        for k, v in batch_overrides.items():
            if isinstance(v, dict) and isinstance(recipe.get(k), dict):
                recipe[k].update(v)
            else:
                recipe[k] = v

    timings["total_ms"] = int((time.perf_counter() - t_start) * 1000)
    return {
        "success": True,
        "recipe_id": new_recipe_id,
        "recipe": recipe,
        "source": {
            "url": md_result["source_url"],
            "title": md_result["title"],
            "has_jsonld": md_result["has_jsonld"],
        },
        "_timings": timings,
        "_prompt": prompts,
        "_usage": usage_log,
    }


@app.post("/extract-from-url")
async def extract_from_url_endpoint(
    request: Request,
    url: str = Form(...),
    user_id: int = Form(PLACEHOLDER_USER_ID),
):
    # PAID WORK — an authenticated caller only. These endpoints each spend
    # real LLM money, and until 2026-07-30 every one of them was reachable
    # anonymously AND allowlisted on the public host, so a stranger could
    # burn our model spend by POSTing in a loop. The recipe form's
    # client-side sign-in prompt never protected this: a client check
    # cannot gate a paid endpoint, it only decides what our own UI does.
    # `own_recipes` is held by every role including member, so this costs
    # no real user anything; anonymous gets a 401 it can act on.
    _require_perm(request, "own_recipes")
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="url is required")
    url = url.strip()
    if _is_bcc_self_url(url):
        # Extracting one of our own permalinks would fetch our /r/<id>
        # redirect, follow to form HTML, and produce a garbage extraction.
        # Point the caller at the right route instead — GET /recipes/<id>
        # already loads the saved recipe directly.
        raise HTTPException(
            status_code=400,
            detail=(
                "This URL is a BCC permalink, not an external recipe page. "
                "Open it via /r/<recipe_id> (which lands on the form) "
                "or fetch /recipes/<recipe_id> for the JSON shape."
            ),
        )
    try:
        return await asyncio.to_thread(
            extract_recipe_from_url, url, user_id=user_id,
        )
    except RuntimeError as e:
        # Differentiate fetch/convert failures (network) from extract failures
        # (LLM/parse) so the form can show the right error type. Fetch/convert
        # errors are prefixed in the message; everything else is a 500.
        msg = str(e)
        if msg.startswith("Failed to fetch/convert URL"):
            # 424, NOT 502 (2026-11-28). Through the tunnel Cloudflare REPLACES the
            # body of an origin 502 with its own "Bad gateway" page, so the form got
            # HTML, could not read `detail`, and blamed a bot challenge when the
            # source site had simply answered 404 for a mistyped address. A 4xx
            # body passes through untouched. And say what the source said, plainly.
            _code = getattr(getattr(e.__cause__, "response", None), "status_code", None)
            if not _code:   # the fetch layer may have re-raised with only the text
                _m = re.search(r"\b([45]\d\d) (?:Client|Server) Error\b", msg)
                _code = int(_m.group(1)) if _m else None
            if _code in (404, 410):
                msg = (f"That page does not exist on the source site (it answered {_code}). "
                       "Check the address.")
            elif _code in (401, 403, 429):
                msg = (f"The source site refused the request (it answered {_code}). "
                       "The page may need a sign-in or may block automated readers.")
            elif _code:
                msg = f"The source site answered with an error ({_code}) and no recipe page."
            raise HTTPException(status_code=424, detail=msg) from e
        raise HTTPException(status_code=500, detail=msg) from e


@app.get("/extract-progress/{token}")
def extract_progress_endpoint(token: str):
    """Live phase/percent for an in-flight extract (extract_progress.py). The
    form mints a token, passes it as `progress_token` on the extract POST, and
    polls here ~1/s to drive the real status line + progress bar. Unknown token
    → not started yet (the POST may not have reached the phase stamps): the
    client keeps its indeterminate state. Cheap dict read, no auth needed —
    a token is an unguessable client-minted UUID and the payload is a phase
    name and a float."""
    import extract_progress
    state = extract_progress.get(token.strip()[:64])
    return state or {"phase": None, "pct": 0.0, "done": False}


@app.get("/screenshot-status")
def screenshot_status_endpoint(url: str = ""):
    """Has the deferred capture for this source URL landed yet?

    {"ready": bool, "url": "/screenshot/<id>"|None}. The form polls this after an
    extract instead of holding the request open for up to 25 seconds of headless
    Chromium. Cheap: a deterministic id plus one media.db lookup, no capture is
    ever triggered from here — a poll that could start work would let a reload
    loop spawn browsers.
    """
    try:
        norm = normalize_url((url or "").strip()) or ""
        if not norm:
            return {"ready": False, "url": None}
        shot = _stored_screenshot_url(norm)
        return {"ready": bool(shot), "url": shot}
    except Exception as e:
        print(f"[ERROR] screenshot_status failed: {e}")
        return {"ready": False, "url": None}


@app.get("/screenshot/{screenshot_id}")
async def screenshot_blob_endpoint(screenshot_id: str, request: Request):
    """Serve a page screenshot stored as a JPEG BLOB in media.db. The
    recipe's _source.pageScreenshot holds /screenshot/<id>; this reads the
    BLOB and returns it as image/jpeg. 404 when the id isn't present (e.g.
    media.db wiped — a re-extract regenerates it).

    REVALIDATED, not cached for a day (2026-12-18). A re-shoot overwrites the
    blob under the SAME id, so max-age=86400 kept showing the old picture (the
    grey Dotdash grid) for a day after it was fixed. The browser keeps the image
    but asks first; an unchanged one costs a 304 with no body."""
    from input.pipeline.screenshot_pipeline import read_screenshot_blob
    data = read_screenshot_blob(MEDIA_DB_PATH, screenshot_id)
    if not data:
        raise HTTPException(status_code=404, detail="screenshot not found")
    etag = '"' + hashlib.md5(bytes(data)).hexdigest() + '"'
    headers = {"Cache-Control": "public, no-cache", "ETag": etag}
    if etag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type="image/jpeg", headers=headers)


# Stage markdown from a bookmarklet so the form can pick it up on load.
# Enrich a recipe with provenance + classification (cultural/historical
# context, confidence, hierarchy path, story). Split out of the main
# extract LLM call so it's opt-in — the user clicks Enrich when they've
# decided the recipe is worth keeping. Returns the same recipe shape
# with provenance and classification fields populated.
@app.post("/enrich-recipe")
async def enrich_recipe_endpoint(request: Request):
    # PAID WORK — an authenticated caller only. These endpoints each spend
    # real LLM money, and until 2026-07-30 every one of them was reachable
    # anonymously AND allowlisted on the public host, so a stranger could
    # burn our model spend by POSTing in a loop. The recipe form's
    # client-side sign-in prompt never protected this: a client check
    # cannot gate a paid endpoint, it only decides what our own UI does.
    # `own_recipes` is held by every role including member, so this costs
    # no real user anything; anonymous gets a 401 it can act on.
    _require_perm(request, "own_recipes")
    print("[ENRICH] Enrich-recipe endpoint called")
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    recipe = payload.get("recipe")
    if not isinstance(recipe, dict) or not recipe:
        raise HTTPException(status_code=400, detail="recipe object required in body")

    timings: dict = {}
    prompts: dict = {}
    usage_log: list = []
    t_start = time.perf_counter()
    recipe_id = recipe.get("id") or recipe.get("recipe_id") or payload.get("recipe_id")
    # user_id can come from either the wrapping payload or the embedded recipe
    # (the form sends it as a sibling to `recipe` today). Default to placeholder.
    user_id = payload.get("user_id")
    if user_id is None:
        user_id = recipe.get("user_id")
    if user_id is None:
        user_id = PLACEHOLDER_USER_ID
    # No llm.enter() here: the enrichment blocks run in worker threads, which do not
    # carry the gateway's context, so each block's usage comes back on a list that is
    # journalled below with this request's attribution. See docs/llm-gateway.md.

    # `blocks`: optional list of enrichment block names to run individually
    # (e.g. ["provenance"], ["editorial","classification"]). Omitted/None -> all
    # blocks (legacy behavior). Only honored on the API path.
    blocks = payload.get("blocks")
    try:
        if _USE_ENRICHMENT_API:
            # Strangler reroute (DL-11): run the SELECTED enrichment blocks via
            # the Recipe Enrichment API instead of the all-or-nothing legacy call.
            from enrich import run_enrichment_blocks
            e_meta = await asyncio.to_thread(
                run_enrichment_blocks, recipe, blocks,
            )
            timings.update(e_meta.get("timings") or {})
            usage_log.extend(e_meta.get("usage") or [])
            if e_meta.get("prompts"):
                prompts["enrich"] = e_meta["prompts"]
            enriched = recipe
        else:
            enriched = await asyncio.to_thread(
                enrich_recipe, recipe,
                timings=timings, prompts=prompts, usage_log=usage_log,
            )
    except Exception as e:
        print(f"[ERROR] enrich_recipe failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        _journal_usage(usage_log, recipe_id=recipe_id, user_id=user_id)
        raise HTTPException(status_code=500, detail=f"Enrichment error: {e}") from e

    timings["total_ms"] = int((time.perf_counter() - t_start) * 1000)
    timings["path"] = "enrich-api" if _USE_ENRICHMENT_API else "enrich-only"
    _journal_usage(usage_log, recipe_id=recipe_id, user_id=user_id)

    print("[OK] Enrichment successful")
    return {
        "success": True,
        "recipe": enriched,
        "_timings": timings,
        "_prompt": prompts,
        "_usage": usage_log,
    }


@app.post("/recipes/measure")
async def measure_recipe_endpoint(request: Request):
    """Ingredient-context-aware measurement conversion for the CURRENT ingredient
    list — backs the editor's "Refresh measurements" button. Stateless: takes
    the ingredients (+ optional prior _measurements to carry exotic resolutions
    forward), runs the deterministic engine with the LLM fallback for misses
    (this is the deliberate, user-clicked moment), and returns _measurements.
    Does NOT save — the form merges the result and the next save persists it."""
    _require_signed_in(request)   # a paid model call; no check before 2026-12-19
    print("[MEASURE] Refresh-measurements endpoint called")
    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad JSON: {e}") from e
    ingredients = payload.get("recipeIngredient") or []
    if not isinstance(ingredients, list) or not ingredients:
        raise HTTPException(status_code=400, detail="recipeIngredient list required")

    recipe_id = payload.get("recipe_id")
    user_id = payload.get("user_id")
    if user_id is None:
        user_id = PLACEHOLDER_USER_ID

    work = {"recipeIngredient": ingredients}
    try:
        from enrich.measurement import convert_recipe_measurements
        meta = await asyncio.to_thread(
            convert_recipe_measurements, work,
            use_llm_fallback=True, prior=payload.get("_measurements"),
        )
    except Exception as e:
        print(f"[ERROR] measure failed: {e}")
        print(f"[ERROR] Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Measurement error: {e}") from e

    _journal_usage(meta.get("usage") or [], recipe_id=recipe_id, user_id=user_id)
    return {
        "success": True,
        "_measurements": work.get("_measurements") or [],
        "counts": meta.get("counts") or {},
    }



def _youtube_link_reject(link: str, fallback_rung: Optional[str]) -> str:
    """The importing page's sentence for a rung-2 video: the written recipe
    should be behind the link; when the video also carries a spoken (or
    commented) recipe, say so — the page offers it as the second action."""
    s = (f"This video's description does not hold the recipe; it links to {link}, "
         f"where the written recipe should be.")
    if fallback_rung == "transcript":
        s += " If that page has no recipe, the video's transcript can be read instead."
    elif fallback_rung == "comment":
        s += " If that page has no recipe, the creator's comment can be read instead."
    return s


@app.post("/stage-markdown")
async def stage_markdown_endpoint(request: Request):
    print("[STAGE] Stage markdown endpoint called")
    payload = await request.json()
    md_text = (payload.get("markdown") or "").strip()
    if not md_text:
        raise HTTPException(status_code=400, detail="markdown is required")

    now = time.time()
    for k in [k for k, v in _staged_markdown.items() if v.get("expires_at", 0) < now]:
        _staged_markdown.pop(k, None)

    token = uuid.uuid4().hex
    # Bookmarklet harvests #_bcc_dish/#_bcc_run from the page URL when
    # the user opened the source from a dish reject row. We pass these
    # through to the form, which uses them to force user_id=0 and stamp
    # _master on save (kind="harvest"). Validate shape but don't enforce
    # values — the save-side gate still requires edit_master perm.
    raw_hints = payload.get("bcc_hints")
    bcc_hints: Optional[dict] = None
    if isinstance(raw_hints, dict):
        cleaned_hints = {}
        for k in ("dish", "run"):
            v = raw_hints.get(k)
            if isinstance(v, str) and v.strip():
                cleaned_hints[k] = v.strip()
        if cleaned_hints.get("dish"):
            bcc_hints = cleaned_hints
    # Typed capture source (intake/capture_sources.py). A Facebook/Instagram/…
    # URL that arrives through the ORDINARY payload (a site whose CSP let the
    # script run) is still that kind of page, so it is stamped here too — the
    # provenance must not depend on which door the grab came through.
    source_url = payload.get("source_url", "")
    yt_extra: dict = {}
    staged_title = payload.get("title", "")
    try:
        from intake import youtube_source
        _is_yt = youtube_source.is_youtube_url(source_url)
    except Exception:
        _is_yt = False
    if _is_yt:
        # A watch page's DOM converted to markdown is player chrome, not the
        # recipe. Climb the LADDER instead (intake/youtube_source.py): server
        # read of the description, transcript, the rung that holds the recipe.
        try:
            yt = await asyncio.to_thread(youtube_source.ladder, source_url)
            yt_extra = yt.capture_extra()
            staged_title = yt.title or staged_title
            if yt.markdown:
                md_text = yt.markdown
            elif yt.rung == "link":
                yt_extra["reject"] = _youtube_link_reject(yt.links[0], yt.fallback_rung)
                if yt.fallback_markdown:
                    md_text = yt.fallback_markdown     # read only if the curator asks
        except Exception as e:  # noqa: BLE001
            print(f"[YOUTUBE] ladder failed on /stage-markdown, keeping the payload: {type(e).__name__}: {e}")
    capture = _capture_meta_for(source_url, via="bookmarklet", **yt_extra)
    _staged_markdown[token] = {
        "markdown": md_text,
        "source_url": source_url,
        "title": staged_title,
        # The bookmarklet uploads the page's hero image bytes to /images
        # from inside the user's authenticated session (paywall-aware),
        # gets back a /generated/<file>.jpg URL, and stashes it here.
        # The form picks it up and uses it as recipe.image[0], replacing
        # whatever external URL the JSON-LD shipped — coopting the
        # source image so we're independent of the source site.
        "local_hero_image_url": (payload.get("local_hero_image_url") or "").strip() or None,
        "bcc_hints": bcc_hints,
        "capture": capture,
        "expires_at": now + _STAGE_TTL_SECONDS,
    }
    print(f"[OK] Staged markdown under token {token[:8]} ({len(md_text)} chars, "
          f"local_hero={'yes' if _staged_markdown[token]['local_hero_image_url'] else 'no'}, "
          f"bcc_hints={bcc_hints or 'none'}, capture={capture['kind'] if capture else 'none'})")
    return {"token": token}


def _attach_youtube_video(recipe: dict, source_url: str, *, title: str = "", channel: str = "") -> None:
    """A recipe whose SOURCE is a YouTube video carries that video in the
    form's video field (VideoObject.embedUrl, see video_lookup) — the source IS
    the video, so no lookup; derived from the id like the form does. Never
    replaces a video the page or the curator already supplied."""
    from video_lookup import youtube_id
    yid = youtube_id(source_url or "")
    cur = recipe.get("video")
    if not yid or (isinstance(cur, dict) and (cur.get("embedUrl") or cur.get("contentUrl"))):
        return
    recipe["video"] = {"@type": "VideoObject", "name": title or recipe.get("name") or "",
                       "contentUrl": f"https://www.youtube.com/watch?v={yid}",
                       "embedUrl": f"https://www.youtube-nocookie.com/embed/{yid}",
                       "thumbnailUrl": f"https://i.ytimg.com/vi/{yid}/hqdefault.jpg",
                       "uploadDate": "", "description": f"by {channel}" if channel else ""}


# Social structures whose source IS a video. A Facebook /reel/, an Instagram
# reel, a TikTok video: the caption we extracted sits under a video, so the
# recipe's video field should say so (curator, 2026-10-28: "it IS a video").
_SOCIAL_VIDEO_STRUCTURES = ("reel", "video", "short")


def _attach_social_video(recipe: dict, source_url: str, capture_meta: Optional[dict],
                         *, title: str = "") -> None:
    """The social counterpart of _attach_youtube_video. The VideoObject carries
    the post URL as contentUrl and the title. Facebook videos and reels also get
    the network's own embedded player as embedUrl (video_lookup.social_embed:
    Facebook 2026-12-19, after a reel grab showed no preview; Instagram and
    TikTok 2026-12-20). A link no player takes stays a plain link, which the form
    opens in a new tab. Never replaces a video the page or the curator already
    supplied."""
    if not capture_meta or not (source_url or "").strip():
        return
    if capture_meta.get("kind") not in ("facebook", "instagram", "tiktok"):
        return
    if (capture_meta.get("structure") or "") not in _SOCIAL_VIDEO_STRUCTURES:
        return
    cur = recipe.get("video")
    if isinstance(cur, dict) and (cur.get("embedUrl") or cur.get("contentUrl")):
        return
    if isinstance(cur, str) and cur.strip():
        return
    from video_lookup import social_embed
    embed = social_embed(source_url) or ""
    recipe["video"] = {"@type": "VideoObject", "name": title or recipe.get("name") or "",
                       "contentUrl": source_url.strip(), "embedUrl": embed, "thumbnailUrl": "",
                       "uploadDate": "", "description": f"{capture_meta.get('label') or ''} "
                                                        f"{capture_meta.get('structure')}".strip()}


def _capture_meta_for(source_url: str, *, via: str, **extra) -> Optional[dict]:
    """The `capture` block stamped on a staged grab and, later, on
    `_source.capture` of the recipe: which typed source, what structure, which
    door it came through. None for an ordinary page."""
    try:
        from intake.capture_sources import classify_capture_url
        s = classify_capture_url(source_url or "")
    except Exception as e:
        print(f"[CAPTURE] classify skipped ({type(e).__name__}: {e})")
        return None
    if not s:
        return None
    meta = {"kind": s.kind, "label": s.label, "structure": s.structure_for(source_url),
            "via": via, "verified": s.verified}
    meta.update({k: v for k, v in extra.items() if v is not None})
    return meta


@app.get("/capture-source")
async def capture_source_endpoint(url: str = ""):
    """What kind of page is this, and what should the person expect? Read by
    the in-progress page (forms/importing.html) the moment it opens, so a
    Facebook grab says "posts are loosely written, check the result" BEFORE the
    result lands rather than after a surprise. `{kind: null}` for an ordinary
    recipe page."""
    from intake.capture_sources import classify_capture_url
    s = classify_capture_url((url or "").strip())
    if not s:
        return {"kind": None}
    return {"kind": s.kind, "label": s.label, "structure": s.structure_for(url),
            "verified": s.verified, "user_note": s.user_note,
            "thin_result_note": s.thin_result_note}


@app.post("/stage-capture")
async def stage_capture_endpoint(request: Request):
    """The CSP fallback's door: a capture made by the bookmark's OWN code (the
    loader) on a page that refused our script and our fetch, handed over through
    the URL fragment of forms/importing.html and posted here same-origin.

    Body: {url, title, text, comments?: [str], local_hero_image_url?, selected?,
    via?: 'loader' | 'payload'}. The text is whatever the loader could read:
    the user's selection when they made one, else the post body, else the
    page. `comments` are the AUTHOR's own comments when the page exposes them
    (Facebook: the recipe is routinely "in the first comment").

    Converts to the ONE staged shape (`_staged_markdown`) that every other grab
    takes, so `/staged-markdown/{token}` → `/extract-from-markdown` is the same
    path with no knowledge of this door. Also pulls outbound links out of the
    comments: when the author's comment is only `Recipe >>>> https://blog…`, the
    recipe's real address is that link, and the importer offers it."""
    return await _stage_capture(await request.json())


async def _stage_capture(payload: dict) -> dict:
    """The staging itself, shared by /stage-capture (the loader's CSP fallback)
    and /stage-share (the iOS Shortcut door, 2026-10-26). Same body, same
    `_staged_markdown` entry, same return shape {token, capture, title}."""
    from intake.capture_sources import (classify_capture_url, build_capture_markdown,
                                        links_in_text)
    url = (payload.get("url") or "").strip()
    text = (payload.get("text") or "").strip()
    if not url or not text:
        raise HTTPException(status_code=400, detail="url and text are required")
    text = text[:30000]
    comments = [str(c)[:3000] for c in (payload.get("comments") or []) if isinstance(c, str) and c.strip()][:3]
    title = (payload.get("title") or "").strip()
    via = (payload.get("via") or "loader").strip()[:16]
    selected = bool(payload.get("selected"))

    source = classify_capture_url(url)
    captured_at = datetime.now(timezone.utc).isoformat()
    yt_extra: dict = {}
    if source and source.kind == "youtube":
        # YouTube: the capture is the description the loader read plus the first
        # comment threads. The LADDER (intake/youtube_source.py) re-reads the
        # watch page server-side for the clean description, fetches the
        # transcript, decides which part holds the recipe, and writes the staged
        # text — or says, politely, that nothing does (capture.reject; the
        # importing page shows it and spends nothing).
        from intake import youtube_source
        try:
            yt = await asyncio.to_thread(youtube_source.ladder, url, description=text, comments=comments)
        except Exception as e:  # noqa: BLE001 — the ladder is a courtesy over the plain capture
            print(f"[YOUTUBE] ladder failed, staging the raw capture: {type(e).__name__}: {e}")
            yt = None
        if yt is not None:
            yt_extra = yt.capture_extra()
            # `links` is passed explicitly below (capped at five); the ladder's
            # copy must not ride in as well. It did on 2026-10-17 (Fallow,
            # Butter Chicken): "got multiple values for keyword argument
            # 'links'" turned every bookmarklet press on a watch page into a
            # 500 while the pasted-URL door, which never calls this, worked.
            yt_extra.pop("links", None)
            title = yt.title or title
            if yt.markdown:
                md_text = yt.markdown
            elif yt.rung == "link" and yt.fallback_markdown:
                md_text = yt.fallback_markdown     # read only if the curator asks
            else:
                md_text = build_capture_markdown(url=url, title=title, text=text, comments=comments,
                                                 captured_at=captured_at, source=source)
            links = list(yt.links)[:5]
            if yt.rung == "link":
                yt_extra["reject"] = _youtube_link_reject(links[0], yt.fallback_rung)
        else:
            md_text = build_capture_markdown(url=url, title=title, text=text, comments=comments,
                                             captured_at=captured_at, source=source)
            links = links_in_text(text, *comments, exclude_source=url)[:5]
    else:
        md_text = build_capture_markdown(url=url, title=title, text=text, comments=comments,
                                         captured_at=captured_at, source=source)
        links = links_in_text(text, *comments, exclude_source=url)[:5]

    # THE PICTURE OF A FACEBOOK / INSTAGRAM POST comes from the post's own link
    # preview, not from the browser's capture. A reel page is a FEED: the DOM
    # holds the neighbouring reels too and no og:image of its own, so the
    # loader's "largest image on the page" was another reel's poster. Verified
    # 2026-11-27 on the three reels saved 11-26: all three carried a stranger's
    # picture (a man with a storage bin on "Greek Baked Omelet"), and one
    # link-preview GET of each reel's address returned the right dish. Same
    # single user-initiated GET the paste door makes (_fetch_share_html); the
    # picture is copied to our store because Meta's image links expire.
    _hero_override = None
    # Bookmarklet doors only: the Shortcut and paste doors read the post's own
    # Open Graph picture already.
    if source and source.kind in ("facebook", "instagram") and via in ("loader", "payload"):
        try:
            _og = _share_text_from_html(await asyncio.to_thread(_fetch_share_html, url))
            if _og.get("image"):
                _hero_override = await asyncio.to_thread(_coopt_remote_image, _og["image"])
            print(f"[CAPTURE] {source.kind} picture from the post's link preview: "
                  f"{'stored ' + _hero_override if _hero_override else 'none found - keeping the capture’s'}")
        except Exception as _he:  # noqa: BLE001 - the picture is a courtesy
            print(f"[CAPTURE] link-preview picture skipped: {type(_he).__name__}: {_he}")

    now = time.time()
    for k in [k for k, v in _staged_markdown.items() if v.get("expires_at", 0) < now]:
        _staged_markdown.pop(k, None)
    token = uuid.uuid4().hex
    capture = _capture_meta_for(url, via=via, selected=selected,
                                chars=len(text), comments=len(comments),
                                links=links or None, **yt_extra)
    if capture is None:
        # An ordinary page whose CSP still refused us (ChatGPT-style). Typed as
        # 'page' so the provenance records the door, with no platform note.
        capture = {"kind": None, "label": "", "structure": "page", "via": via,
                   "selected": selected, "chars": len(text), "comments": len(comments),
                   "links": links or None}
    # The envelope's own title (first caption line when document.title was just
    # the site's name) is what the form should show, not "(20+) Facebook".
    envelope_title = md_text.splitlines()[0].lstrip("# ").strip() if md_text.startswith("#") else title
    _staged_markdown[token] = {
        "markdown": md_text,
        "source_url": url,
        "title": envelope_title or title,
        "local_hero_image_url": (_hero_override
                                 or (payload.get("local_hero_image_url") or "").strip() or None),
        "bcc_hints": None,
        "capture": capture,
        "expires_at": now + _STAGE_TTL_SECONDS,
    }
    print(f"[CAPTURE] staged {token[:8]} kind={capture.get('kind')} "
          f"structure={capture.get('structure')} via={via} selected={selected} "
          f"chars={len(text)} comments={len(comments)} links={len(links)} url={url[:80]}")
    return {"token": token, "capture": capture, "title": envelope_title or title}


def _share_text_from_html(html_text: str) -> dict:
    """What a phone's own fetch of a shared post yields, read without a DOM:
    the Open Graph title, description and picture. Instagram and Facebook put
    the WHOLE caption in og:description, prefixed with the counts
    ('4,268 likes, 66 comments - handle on February 28, 2021: "caption"',
    verified 2026-10-26 on a public reel, anonymous fetch, full 1.9k-char
    caption). `caption` is True only when that shape was found — a login wall
    or a profile page ('104M Followers, 94 Following…') is not a caption."""
    import html as _html
    h = html_text or ""

    def meta(*names: str) -> str:
        for n in names:
            pat = re.escape(n)
            m = (re.search(r'<meta\s+(?:property|name)=["\']' + pat + r'["\']\s+content=["\']([^"\']*)["\']', h, re.I)
                 or re.search(r'<meta\s+content=["\']([^"\']*)["\']\s+(?:property|name)=["\']' + pat + r'["\']', h, re.I))
            if m and m.group(1).strip():
                return _html.unescape(m.group(1)).strip()
        return ""

    title = meta("og:title", "twitter:title")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", h, re.I | re.S)
        title = _html.unescape(m.group(1)).strip() if m else ""
    desc = meta("og:description", "twitter:description", "description")
    image = meta("og:image", "twitter:image")
    author = ""
    caption = ""
    m = re.match(r'^[\d.,]+[KMB]?\s+likes?,\s+[\d.,]+[KMB]?\s+comments?\s+-\s+(.+?)\s+on\s+'
                 r'[A-Z][a-z]+\s+\d{1,2},\s+\d{4}:\s*[“"](.*)[”"]\.?\s*$', desc, re.S)
    if m:
        author, caption = m.group(1).strip(), m.group(2).strip()
    # "Name on Instagram: "caption"" — og:title carries the author when the
    # description shape is not the counts form (older/other post types).
    if not author:
        t = re.match(r'^(.+?)\s+on\s+(?:Instagram|Facebook|Threads):', title)
        if t:
            author = t.group(1).strip()
    return {"title": title, "description": desc, "image": image, "author": author,
            "caption": caption, "has_caption": bool(caption)}


_SHARE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


def _coopt_remote_image(image_url: str) -> Optional[str]:
    """Download one picture and keep it in our image store like an uploaded
    hero. -> our URL, or None on any failure. Used for a post's link-preview
    picture, whose own address is signed and expires."""
    try:
        import requests
        from input.pipeline.image_pipeline import standardize_and_meta
        from input.pipeline.image_store import get_image_store
        if not image_url.startswith(("http://", "https://")):
            return None
        r = requests.get(image_url, headers={"User-Agent": _SHARE_UA}, timeout=30)
        r.raise_for_status()
        raw = r.content
        if not raw or len(raw) > 50 * 1024 * 1024:
            return None
        processed, meta = standardize_and_meta(raw, source_url=image_url, localized=True)
        if not processed:
            return None
        fmt = meta.get("format") or "webp"
        return get_image_store().put(f"heroes/upload_{uuid.uuid4()}.{fmt}", processed,
                                     content_type=f"image/{fmt}")
    except Exception as e:  # noqa: BLE001
        print(f"[CAPTURE] picture not stored ({type(e).__name__}: {e})")
        return None


def _fetch_share_html(url: str) -> str:
    """ONE user-initiated GET of a post the person just shared or pasted — the
    same request a link preview makes, for the Open Graph head only. This is
    the paste door and the one-action Shortcut (neither can fetch on the phone);
    it is not harvest, and the capture ladder never calls it. Empty on failure;
    the caller stages a polite reject."""
    try:
        import requests
        r = requests.get(url, headers={"User-Agent": _SHARE_UA, "Accept-Language": "en-US,en;q=0.9"},
                         timeout=20, allow_redirects=True, stream=True)
        chunks, size = [], 0
        for c in r.iter_content(65536):
            chunks.append(c); size += len(c)
            if size > 3_000_000:
                break
        return b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        print(f"[SHARE] fetch failed {url[:80]}: {type(e).__name__}: {e}")
        return ""


@app.post("/stage-share")
async def stage_share_endpoint(request: Request):
    """The iOS Shortcut door (2026-10-26). The phone's share sheet hands a
    Shortcut the post's URL; the Shortcut fetches that URL itself (the user's
    device, the user's network — never our server reading Meta) and posts
    {url, html, via:'shortcut'} here. We take the caption out of the page's
    Open Graph tags, stage it through the SAME path as every other grab, and
    answer with `open`: the importing page's URL carrying the staged token,
    which the Shortcut's last action opens in Safari.

    Ordinary recipe pages are not staged from the phone's HTML at all: `open`
    is the form's own URL door, whose server-side fetch policy (unblocker,
    Wayback, render) beats a bare phone fetch. A typed source whose caption
    did not come through (login wall) is staged with a polite reject so the
    importing page says what to do instead of spending anything."""
    from urllib.parse import quote
    from intake.capture_sources import classify_capture_url
    from input.pipeline.system_config import public_base_url
    payload = await request.json()
    url = (payload.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    html_text = str(payload.get("html") or "")[:3_000_000]
    base = (public_base_url() or "").rstrip("/")
    form = f"{base}/forms/recipe_form_styled.html"
    importing = f"{base}/forms/importing.html"
    source = classify_capture_url(url)
    if source is None:
        print(f"[SHARE] ordinary page → form URL door: {url[:80]}")
        return {"staged": False, "kind": None, "open": f"{form}?url={quote(url, safe='')}"}

    via = (payload.get("via") or "shortcut").strip()[:16]
    if not html_text:
        # Paste door / one-action Shortcut: nothing fetched on the phone, so
        # make the one request ourselves (see _fetch_share_html).
        html_text = await asyncio.to_thread(_fetch_share_html, url)
    got = _share_text_from_html(html_text)
    title = got["title"] or ""
    if source.kind == "youtube":
        # The ladder re-reads the watch page server-side; the phone's
        # description is only the seed the loader would have read.
        text = got["description"] or got["title"] or f"(shared from {source.label})"
    else:
        text = got["caption"]
    reject = None
    if got["caption"]:
        # The form's title is the caption's first line ("LASAGNA WITH BÉCHAMEL"),
        # not Instagram's og:title wrapper ('Jamie Milne on Instagram: "LASAGNA…').
        first = next((ln.strip() for ln in got["caption"].splitlines() if ln.strip()), "")
        title = first.strip('"“”').strip()[:140] or title
    if not text:
        text = f"(shared from {source.label}; the caption did not come through)"
        reject = (f"{source.label} did not hand the caption to the shortcut — it may want you "
                  f"signed in, or the post may be private. Open the post in Safari and tap the "
                  f"Recipe Grabber bookmark, or share a screenshot of the recipe instead.")
    elif got["author"]:
        text = f"{got['author']}\n\n{text}"
    staged = await _stage_capture({"url": url, "title": title, "text": text, "via": via})
    token = staged["token"]
    if reject:
        entry = _staged_markdown.get(token)
        if entry and isinstance(entry.get("capture"), dict):
            entry["capture"]["reject"] = reject
    print(f"[SHARE] staged {token[:8]} kind={source.kind} caption={'yes' if got['has_caption'] else 'no'} "
          f"html={len(html_text)} url={url[:80]}")
    return {"staged": True, "kind": source.kind, "token": token, "title": staged.get("title"),
            "caption": got["has_caption"],
            "open": f"{importing}?url={quote(url, safe='')}#staged={token}"}


@app.get("/staged-latest")
async def staged_latest_endpoint(request: Request, url: str = ""):
    """Newest un-expired staged token for `url` — how the form finds a grab when
    the token never reached it.

    The bookmarklet opens a popup and navigates it to the form, then delivers the
    token by appending `#staged=…` to the SAME url, which fires `hashchange`
    without reloading. That is a race, and it loses whenever staging finishes
    before the popup has COMMITTED its first navigation: the browser coalesces
    the two same-document navigations, commits the fragment-less one, and the
    token is gone. The form then waits out its full two minutes on a message that
    will never arrive. Reproduced on christinascucina.com 2026-07-31 — the popup
    showed `hash:""` and `history.length:1`, proving the second navigation never
    applied — while healthline.com had succeeded minutes earlier on identical
    code, which is the signature of a race rather than a broken path.

    postMessage cannot rescue it: `window.open('', '_blank')` then navigating
    CROSS-ORIGIN to us severs `window.opener` (verified false in the popup), so
    the two windows share no channel at all. The form has to be able to ask.

    Keyed on the source url the form was opened with, so it retrieves the grab it
    is actually waiting for. This returns only the TOKEN; the content still comes
    from /staged-markdown/{token}. Staged entries are transient, anonymous by
    design and worthless without a session to save them into, so this exposes
    nothing /stage-markdown does not already accept from anyone."""
    want = (url or "").strip()
    if not want:
        raise HTTPException(status_code=400, detail="url required")
    now = time.time()
    best_token, best_exp = None, -1.0
    for tok, entry in _staged_markdown.items():
        if entry.get("expires_at", 0) < now:
            continue
        if (entry.get("source_url") or "").strip() != want:
            continue
        # Newest wins: re-tapping the bookmarklet should supersede the earlier grab.
        if entry["expires_at"] > best_exp:
            best_token, best_exp = tok, entry["expires_at"]
    if not best_token:
        return {"token": None}
    print(f"[STAGE] staged-latest matched {best_token[:8]} for {want[:80]}")
    return {"token": best_token}


@app.get("/staged-markdown/{token}")
async def get_staged_markdown(token: str, request: Request):
    print(f"[STAGE] Retrieving staged markdown for token {token[:8]}")
    entry = _staged_markdown.get(token)
    if not entry or entry.get("expires_at", 0) < time.time():
        raise HTTPException(status_code=404, detail="Token not found or expired")
    return {
        "markdown": entry["markdown"],
        "source_url": entry.get("source_url", ""),
        "title": entry.get("title", ""),
        "local_hero_image_url": entry.get("local_hero_image_url"),
        "bcc_hints": entry.get("bcc_hints"),
        "capture": entry.get("capture"),
    }


# Bookmarklet uploads the screenshot here after html2canvas finishes.
@app.post("/stage-image/{token}")
async def stage_image_endpoint(token: str, request: Request):
    print(f"[STAGE] Stage image for token {token[:8]}")
    entry = _staged_markdown.get(token)
    if not entry or entry.get("expires_at", 0) < time.time():
        raise HTTPException(status_code=404, detail="Token not found or expired")

    payload = await request.json()
    image_b64 = payload.get("image_b64", "")
    if not image_b64:
        raise HTTPException(status_code=400, detail="image_b64 is required")
    entry["image_b64"] = image_b64
    # Bump TTL so the form has time to fetch even if the screenshot took a while.
    entry["expires_at"] = time.time() + _STAGE_TTL_SECONDS
    print(f"[OK] Stored image for token {token[:8]} ({len(image_b64)} chars b64)")

    # ALSO adopt it as the page screenshot for this URL.
    #
    # This image was rendered by html2canvas in the user's OWN browser, inside
    # their own session. The server's headless capture cannot be: it fetches the
    # page anonymously, so on a subscription site it photographs the paywall
    # instead of the recipe. Reported 2026-08-12 on an ATK recipe the curator was
    # logged in to — the saved screenshot showed the paywall overlay, not the page
    # they were looking at.
    #
    # This is the same principle the HERO image already follows a few lines up in
    # stage_markdown_endpoint ("uploads the page's hero image bytes ... from
    # inside the user's authenticated session (paywall-aware)"); the page
    # screenshot simply never adopted it. Doing so also means the bookmarklet path
    # normally needs NO headless capture at all — _attach_page_screenshot's
    # existing "already stored?" short-circuit finds this blob and skips Chromium,
    # which is 5-31s of work that was buying a worse picture.
    try:
        src_url = (entry.get("source_url") or "").strip()
        if src_url:
            import base64 as _b64
            raw_b64 = image_b64.split(",", 1)[1] if image_b64.startswith("data:") else image_b64
            raw = _b64.b64decode(raw_b64)
            from input.pipeline.screenshot_pipeline import (
                _to_blob_jpeg, store_screenshot_blob, crop_above_fold)
            # Two pictures can arrive. `page_b64` is the bookmarklet's capture
            # of the PAGE TOP at viewport width in the headless 1500x800 shape -
            # the same thing the server photographs, so it is adopted as-is
            # (crop_above_fold is a no-op on it and only trims a taller one).
            # `image_b64` is the whole recipe ELEMENT - column-wide, article-tall,
            # kept for the image-extraction fallback. Cropping THAT to the above-
            # fold aspect was the old path and it framed half a page: a 765px
            # column became 765x408 = date, title, one paragraph, hero just below
            # the cut (giallozafferano 2026-10-12, and every bookmarklet capture
            # since 08-13). It stays only as the fallback when no page_b64 came
            # (older loader, phone-width viewport, page-top capture failed).
            page_b64 = payload.get("page_b64") or ""
            blob = None
            which = ""
            if page_b64:
                page_raw = _b64.b64decode(page_b64.split(",", 1)[1]
                                          if page_b64.startswith("data:") else page_b64)
                blob = _to_blob_jpeg(crop_above_fold(page_raw))
                which = "page-top"
            if not blob:
                blob = _to_blob_jpeg(crop_above_fold(raw))
                which = "element crop" + (" (page-top capture unusable)" if page_b64 else " (no page-top capture sent)")
            if blob:
                norm = normalize_url(src_url) or src_url
                shot = store_screenshot_blob(MEDIA_DB_PATH, norm, blob)
                if shot:
                    entry["page_screenshot"] = shot
                    print(f"[SCREENSHOT] adopted the browser-rendered {which} capture "
                          f"({len(blob):,} bytes) as the page screenshot for {norm}")
    except Exception as e:
        # Never fail the upload over this — the vision-extraction fallback still
        # has its image, and the headless capture remains as the backstop.
        print(f"[SCREENSHOT] could not adopt the staged image: {type(e).__name__}: {e}")
    return {"ok": True}


@app.get("/staged-image/{token}")
async def get_staged_image(token: str):
    entry = _staged_markdown.get(token)
    if not entry or entry.get("expires_at", 0) < time.time():
        # 404 means "this screenshot will never arrive" — bookmarklet never
        # staged anything OR the entry expired. Form callers fail fast on 404.
        raise HTTPException(status_code=404, detail="Token not found or expired")
    img = entry.get("image_b64")
    if not img:
        # 425 means "html2canvas is still running on the source page; keep
        # polling." Distinguishing this from 404 lets the form give up
        # immediately when the bookmarklet never ran, instead of waiting
        # out the full poll timeout.
        raise HTTPException(status_code=425, detail="Image not yet available")
    return {"image_b64": img}


print("[DONE] API setup complete!")