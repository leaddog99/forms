"""System config — the DB-resident "config file" (the system record).

The apex of the portable-package model (memory/project_system_config.md,
project_portable_package): every customizable knob reaches the app via the DB,
not a source file, so a recipient of the package never edits code. Today's
`bcc_config.json` becomes a bootstrap SEED (memory/feedback_no_data_in_code) —
the table is canonical once seeded.

Shape: key/value rows, one per setting. `value` is JSON-encoded so a setting
keeps its type (bool/int/float/str/list). `type`/`category`/`label`/
`description` drive how the admin editor renders + groups it.

Reads go through `get_setting(key, default)` — cached process-wide and
invalidated on any write, mirroring domains_lib.get_blocked_root_domains. The
cache makes hot-path reads (e.g. a scheduler gate) free.

This first slice ships only the scheduler settings; the rest of bcc_config.json
migrates in incrementally as code touches those keys.
"""
from __future__ import annotations

import json
import sqlite3
from input.pipeline.db import connect as db_connect
from datetime import datetime, timezone
from typing import Any, Optional

# SEED sources for two lists migrated OUT of config.py into this DB-resident record
# (feedback_no_data_in_code). The code lists stay as the diffable bootstrap fallback;
# these references keep the seed in one place instead of re-typing ~158 phrases. Safe
# one-way import — config.py imports no pipeline module (no cycle).
from input.pipeline.config import (
    RECIPE_PHRASES as _RECIPE_PHRASES_SEED,
    _DEFAULT_DISALLOWED_URL_PATH_FRAGMENTS as _URL_PATH_FRAGMENTS_SEED,
    BCC_LINK_DOMAIN as _PUBLIC_HOST_SEED,
)
# Same one-way pattern: dish_class_proposals imports nothing from this module
# at module level (its get_setting import is lazy, inside _prompt) — no cycle.
from intake.products.dish_class_proposals import PROMPT_SEED as _CLASS_PROPOSE_PROMPT_SEED


def _as_origin(host: str) -> str:
    """Normalize a bare host or URL to a scheme-qualified origin, no trailing slash."""
    h = (host or "").strip()
    if h and "://" not in h:
        h = "https://" + h
    return h.rstrip("/")


# ============================================================
#  Bootstrap seed (DEFAULTS) — code constant is seed-only.
#  Each row: key, default value, type, category, label, description.
#  `type` is a UI/rendering hint; the value is always JSON-encoded.
# ============================================================

SYSTEM_DEFAULTS: list[dict] = [
    # --- Affiliate ------------------------------------------------------------------
    # These live HERE, not in .env, and not in code. They are not secrets — every one of
    # them is visible in every link we publish — so .env, which exists for credentials and
    # is gitignored, is the wrong home semantically. They are per-INSTANCE business config:
    # a self-hoster ships their own tags exactly as they ship their own public_base_url
    # (memory/project_portable_package — the code never changes, the system record defines
    # the instance). And they are the curator's to edit in the admin UI, not a developer's
    # to edit in a file.
    {
        "key": "amazon_tracking_id",
        "value": "mbg99-20",
        "type": "string",
        "category": "Affiliate",
        "label": "Amazon Associates tracking ID (this property)",
        "description": "The tag applied to Amazon buy links. Amazon exposes TWO ids in "
                       "SiteStripe: the Store ID (the account) and a Tracking ID (a channel "
                       "under it). Both credit the same account, but the tracking ID is how "
                       "Amazon reports WHICH PROPERTY earned a sale — so each property uses "
                       "its own, and `ascsubtag` identifies the placement within it. Public "
                       "by nature: it appears in every published link.",
    },
    {
        "key": "amazon_store_id",
        "value": "leaddogventur-20",
        "type": "string",
        "category": "Affiliate",
        "label": "Amazon Associates store ID (account default)",
        "description": "The account's primary tag. Recorded for reference and as a fallback; "
                       "published links normally use the per-property tracking ID instead, "
                       "so revenue stays attributable to a property.",
    },
    {
        "key": "affiliate_subtag_enabled",
        "value": True,
        "type": "bool",
        "category": "Affiliate",
        "label": "Add a placement subtag to affiliate links",
        "description": "Appends `ascsubtag=<placement>` to Amazon links — a free-form string "
                       "Amazon echoes back in the Associates report, so a sale can be traced "
                       "to the surface that earned it (brief, recipe, rail) rather than only "
                       "to Amazon. Off = links carry the tag alone.",
    },
    {
        "key": "public_base_url",
        "value": _as_origin(_PUBLIC_HOST_SEED),
        "type": "string",
        "category": "Branding",
        "label": "Public base URL (externally reachable)",
        "description": "The externally-reachable origin of this app — e.g. the "
                       "Cloudflare tunnel host. Bookmarklets run on a third-party "
                       "(retailer/recipe) page and POST here, and the install page "
                       "bakes it into the loader, so a self-hoster ships their own "
                       "host with no code change. Seeded from bcc_link_domain; "
                       "scheme optional (https assumed).",
    },
    {
        "key": "share_shortcut_url",
        "value": "",
        "type": "string",
        "category": "Branding",
        "label": "iOS share-sheet Shortcut (iCloud link)",
        "description": "The 'Save Recipe' iOS Shortcut, once built on a phone per "
                       "forms/shortcut_install.html and shared as an iCloud link "
                       "(Shortcuts → share → Copy iCloud Link). Empty until then; when "
                       "set, the install page offers a one-tap 'Get the shortcut'.",
    },
    {
        "key": "scheduler_enabled",
        "value": True,
        "type": "bool",
        "category": "Scheduler",
        "label": "Auto-refresh scheduler enabled",
        "description": "Master on/off for unattended dish refreshes. When off, "
                       "`python -m jobs schedule` does nothing (manual Run still works).",
    },
    {
        "key": "scheduler_interval_hours",
        "value": 6,
        "type": "int",
        "category": "Scheduler",
        "label": "Scheduler interval (hours)",
        "description": "Minimum hours between scheduler passes. The OS heartbeat "
                       "fires hourly; a pass is skipped until this many hours have "
                       "elapsed since the last one. Per-dish timing still obeys each "
                       "dish's Refresh TTL.",
    },
    {
        "key": "scheduler_last_tick_at",
        "value": None,
        "type": "string",
        "category": "Scheduler",
        "label": "Last scheduler pass (UTC)",
        "description": "Stamped by the scheduler after each real pass. Read-only; "
                       "drives the interval gate.",
    },
    {
        "key": "rollups_last_run_at",
        "value": None,
        "type": "string",
        "category": "Scheduler",
        "label": "Last chapter-rollups pass (UTC)",
        "description": "Stamped after the nightly cross-dish rollup (dish "
                       "competitiveness). Read-only; gates the ~daily rollup that "
                       "rides the hourly scheduler heartbeat.",
    },
    # --- Images: standardization knobs for the coopt/upload pipeline ---
    {
        "key": "image_webp_quality",
        "value": 82,
        "type": "int",
        "category": "Images",
        "label": "WebP quality",
        "description": "Quality (1–95) for standardized hero/cooped images, stored as "
                       "WebP since 2026-09-30 (the same 82 f2n uses). Measured on 30 "
                       "real thumbnails at 1500×1000: JPEG 85 ≈ 242 KB, WebP 82 ≈ 158 KB. "
                       "Higher = sharper + bigger.",
    },
    {
        "key": "photo_dish_crop",
        "value": True,
        "type": "bool",
        "category": "Images",
        "label": "Cut the dish photo out of a photographed page",
        "description": "When a recipe is extracted from a photo of a cookbook page, look for "
                       "the printed photograph of the finished dish and use it as the recipe's "
                       "main image (one extra model call per photo). A chef's portrait or a "
                       "partly visible photo is never used. Off = the main image is left empty. "
                       "The page photo itself always goes in the Screenshot box.",
    },
    {
        "key": "image_hero_max_px",
        "value": 1600,
        "type": "int",
        "category": "Images",
        "label": "Hero image max edge (px)",
        "description": "A user's hero image is resized PRESERVING its whole "
                       "frame + orientation (no crop), scaled down so the longest "
                       "edge is at most this many pixels. Small images are never "
                       "upscaled. (The corpish-thumbnail crop below is separate.)",
    },
    {
        "key": "image_landscape_target",
        "value": "1500x1000",
        "type": "string",
        "category": "Images",
        "label": "Landscape target (WxH)",
        "description": "Exact pixel size landscape-ish images are center-cropped + "
                       "scaled to. 3:2 is the cookbook standard.",
    },
    {
        "key": "image_portrait_target",
        "value": "1000x1500",
        "type": "string",
        "category": "Images",
        "label": "Portrait target (WxH)",
        "description": "Exact pixel size portrait images are center-cropped + scaled to.",
    },
    {
        "key": "image_gen_model",
        "value": "gpt-image-2.5-flare",
        "type": "string",
        "category": "Images",
        "label": "Image generation model",
        "description": "The OpenAI Images API model id the recipe editor's Generate button "
                       "calls (image_gen_openai.py reads this on every call — no restart). "
                       "Vendors retire these without warning: gpt-image-1 was shut down "
                       "2026-10-23 and every Generate failed silently for two weeks; "
                       "gpt-image-1-mini / 1.5 go 2026-12-01. Current ids (2026-11-09): "
                       "gpt-image-2.5-flare (fast, everyday), gpt-image-2.5-sunburst (most "
                       "capable), gpt-image-2.6-flare, gpt-image-2.6-sunburst. Check "
                       "developers.openai.com/api/docs/models when a generation fails with "
                       "'model does not exist'.",
    },
    {
        "key": "interlude_writer_model",
        "value": "claude-sonnet-5",
        "type": "string",
        "category": "AI models",
        "label": "Interlude drafting model",
        "description": "The Anthropic model id that drafts a cookbook interlude (title, introduction, "
                       "sidebar, chosen dishes) from its cuisine, place or occasion, in the Interludes "
                       "editor (input/pipeline/interlude_writer.py reads this on every call).",
    },
    {
        "key": "cuisine_writer_model",
        "value": "claude-sonnet-5",
        "type": "string",
        "category": "AI models",
        "label": "Cuisine details model",
        "description": "The Anthropic model id that drafts a cuisine's details (summary, "
                       "introduction, history, ingredients...) from its Wikipedia article, in "
                       "the Cuisines editor and the cuisine_details batch "
                       "(input/pipeline/cuisine_details.py reads this on every call). Change it "
                       "here when the vendor retires an id.",
    },
    {
        "key": "recipe_reader_model",
        "value": "claude-haiku-5-5",
        "type": "string",
        "category": "AI models",
        "label": "Recipe page reader",
        "description": ("Reads a fetched page into a recipe (extract/markdown_to_recipe.py). Haiku 5.5, thinking off, "
                       "matched Haiku 4.5 on 19 of 20 pages at a ninth of the cost (test 2026-12-21). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "identity_card_model",
        "value": "claude-haiku-5-5",
        "type": "string",
        "category": "AI models",
        "label": "Identity card",
        "description": ("Writes a recipe's identity card: dish, cuisine, region (extract/identity_card.py). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "equipment_model",
        "value": "claude-haiku-5-5",
        "type": "string",
        "category": "AI models",
        "label": "Equipment list",
        "description": ("Lists a recipe's equipment and matches each tool to a product class (enrich/equipment.py). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "dish_title_screen_model",
        "value": "claude-haiku-5-5",
        "type": "string",
        "category": "AI models",
        "label": "Dish title screen",
        "description": ("Decides whether a search result's title is the dish being refreshed (intake/dish_title_screen.py). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "chapter_model",
        "value": "gpt-6-luna",
        "type": "string",
        "category": "AI models",
        "label": "Cookbook chapter",
        "description": ("Files a recipe under a cookbook chapter when the keyword rules cannot "
                       "(extract/chapter_classifier.py). An OpenAI id (gpt-...) is answered by OpenAI. "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "translation_model",
        "value": "gpt-6.1-terra",
        "type": "string",
        "category": "AI models",
        "label": "Translation",
        "description": ("Translates foreign-language pages and their titles into English (intake/translate.py). "
                       "gpt-6.1-terra translated dish names better than Haiku 4.5 and kept the original "
                       "title (test 2026-12-21). " "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "dish_description_model",
        "value": "claude-opus-4-8",
        "type": "string",
        "category": "AI models",
        "label": "Dish description writer",
        "description": ("Writes a dish's description from its saved recipes (extract/dish_signal.py). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "dish_description_check_model",
        "value": "claude-sonnet-5-5",
        "type": "string",
        "category": "AI models",
        "label": "Dish description check",
        "description": ("Checks that a dish's description still fits its saved recipes (extract/dish_signal.py). "
                       "Sonnet 5.5 gave Opus 4.8's verdict on 15 of 15 dishes (test 2026-12-21). "
                       "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    {
        "key": "video_check_model",
        "value": "gpt-6.1-terra",
        "type": "string",
        "category": "AI models",
        "label": "Video recipe check",
        "description": ("Checks a recipe taken from a video against what the video says "
                       "(input/pipeline/video_method_check.py). With the v3 rules gpt-6.1-terra "
                       "matched hand-checked verdicts as well as Opus 4.8 on 12 videos, at a ninth "
                       "of the cost (test 2026-12-21). " "Read on every call (llm.model_for), so a change here needs no restart. "),
    },
    # --- Limits: hard caps that protect against fat-finger / runaway cost ---
    {
        "key": "dish_max_serpapi",
        "value": 200,
        "type": "int",
        "category": "Limits",
        "label": "Max SerpAPI candidates per query",
        "description": "Hard cap on a dish's top_n_serpapi. Creating/editing a dish "
                       "above this is rejected, and a refresh clamps to it — guards "
                       "against e.g. an accidental 2550 asking SerpAPI for 2550 rows.",
    },
    {
        "key": "dish_max_final",
        "value": 200,
        "type": "int",
        "category": "Limits",
        "label": "Max kept winners per dish",
        "description": "Hard cap on a dish's top_n_final (selected rows). Same "
                       "enforcement as the SerpAPI cap.",
    },
    # --- The NEW-DISH PROFILE (curator, 2026-09-19). One definition, read by the
    # dish editor's Add form, the coverage page's "+ dish" link and POST /dishes'
    # fallbacks. It used to live in three places that disagreed: the coverage page
    # hard-coded 40/15/180, the editor's bare Add form 25/10, the API 25/10.
    {
        "key": "dish_default_top_n_serpapi",
        "value": 40,
        "type": "int",
        "category": "Limits",
        "label": "New dish: default results per search line",
        "description": "Pre-fills 'Default results per line' on the Add-a-dish form and "
                       "is the API's fallback when a create omits it. 40 = four pages of "
                       "Google per line; measured 2026-09-19, only 29% of winners come "
                       "from page one. Existing dishes keep their own stored value.",
    },
    {
        "key": "dish_default_top_n_final",
        "value": 10,     # curator 2026-11-24 (was 15)
        "type": "int",
        "category": "Limits",
        "label": "New dish: default kept winners",
        "description": "Pre-fills 'Kept winners' on the Add-a-dish form and is the API's "
                       "fallback when a create omits it. Existing dishes keep their own.",
    },
    {
        "key": "dish_default_query_patterns",
        "value": ["{name}", "{name} Recipe"],
        "type": "list",
        "category": "Limits",
        "label": "New dish: default Google search lines",
        "description": "One search line per entry, `{name}` replaced by the dish name as "
                       "soon as it is typed on the Add-a-dish form. The lines stay "
                       "editable, and follow the name until you edit them by hand.",
    },
    {
        "key": "dish_refresh_ttl_default_days",
        "value": 180,
        "type": "int",
        "category": "Limits",
        "label": "Default refresh TTL for a new dish (days)",
        "description": "Pre-fills 'Refresh TTL' on the new-dish form and is the API's "
                       "fallback when a create omits it. The scheduler re-runs a dish "
                       "this many days after its last refresh (curator, 2026-09-10: the "
                       "June dishes came due at 90 — 'hard to believe it's been ninety "
                       "days' — 180 is the new default). Existing dishes keep their own "
                       "stored TTL; blank on a dish = manual-only.",
    },
    {
        "key": "dish_max_refresh_ttl_days",
        "value": 365,
        "type": "int",
        "category": "Limits",
        "label": "Max refresh TTL per dish (days)",
        "description": "Hard cap on a dish's Refresh TTL. Creating/editing above this is "
                       "rejected and the form's spinner stops here — guards against a "
                       "typo like 1180 for 180 (Stuffed Mushrooms, 2026-09-10).",
    },
    # --- Publisher sizing: the curator's DA rule (stated 2026-09-10) ---
    # keep_top_n = (DA - offset) rounded DOWN to a 10, floored at the column
    # default (10), capped; records to extract = keep x multiplier; refresh TTL
    # default. Applied at CREATE once the auto-enrich stamps a DA, and from the
    # domain form's "apply DA rule" control. A curator's stored value is never
    # overwritten on a schedule — the rule fills BLANKS and answers a click.
    # 429 = "slow down", not "go away". Five hosts in two days (healthyfitnessmeals,
    # connoisseurusveg, 40aprons, chewoutloud, babaganosh) each rate-limited a burst
    # of ~270 direct requests/min for 45-60 s, and every URL inside that window went
    # to the PAID unblocker (67 units) although direct worked again a minute later.
    # A pause at the first 429, then a direct retry, costs nothing (curator 2026-09-11).
    {
        "key": "direct_429_pause_s",
        "value": 60,
        "type": "int",
        "category": "Limits",
        "label": "Rate-limit pause (seconds)",
        "description": "When a publisher answers a direct fetch with HTTP 429, wait this "
                       "long and retry direct before paying the unblocker. A Retry-After "
                       "header wins when the site sends one. Doubles on each further 429 "
                       "in the same run. 0 disables the pause (old behaviour: escalate at once).",
    },
    {
        "key": "direct_block_after_ok",
        "value": 5,
        "type": "int",
        "category": "Limits",
        "label": "Refusal counts as a rate limit after this many clean pages",
        "description": "When a publisher has already served this many pages by direct fetch "
                       "in the same run and then answers 403, the 403 is treated as a rate "
                       "limit: pause and retry direct before paying the unblocker. A 403 from "
                       "a site that has served nothing direct is still a block. 0 disables it.",
    },
    {
        "key": "direct_block_pause_s",
        "value": 120,
        "type": "int",
        "category": "Limits",
        "label": "Pause after a mid-run refusal (seconds)",
        "description": "How long to wait before retrying direct after such a 403. Doubles on "
                       "each further refusal in the same run, up to 10 minutes. The run then "
                       "keeps a short wait between pages and stores it on the domain.",
    },
    {
        "key": "direct_429_retries",
        "value": 2,
        "type": "int",
        "category": "Limits",
        "label": "Rate-limit direct retries",
        "description": "How many paused direct retries a URL gets after a 429 before the "
                       "ladder escalates to the unblocker / Wayback. Paid once per host per "
                       "run: after one URL waits them all out and is still refused, later "
                       "URLs on that host do not pause again.",
    },
    {
        "key": "dish_name_spellcheck",
        "value": True,
        "type": "bool",
        "category": "Search",
        "label": "Check a new dish's name for typos",
        "description": "When a dish is being added, one small model call reads the name and, if it "
                       "looks misspelled, suggests the correction before the dish is created (a dish's "
                       "name cannot be changed afterwards). The curator can use the suggestion or "
                       "create the name as typed. Foreign and regional names are left alone.",
    },
    {
        "key": "dish_description_search",
        "value": True,
        "type": "bool",
        "category": "Search",
        "label": "Search the web before describing a new dish",
        "description": "A dish's one-line description is what its matching profile is built from. "
                       "With this on, a new dish's first search line is run once (one results page) "
                       "and the description is written from what the results say, instead of from "
                       "the dish name alone. Off = the older name-only description.",
    },
    {
        "key": "dish_description_check",
        "value": True,
        "type": "bool",
        "category": "Search",
        "label": "Check a dish's description against its recipes after a refresh",
        "description": "After a refresh, one model call compares the dish's description with the "
                       "recipes it now holds. A real disagreement (wrong cuisine, ingredient or "
                       "technique) is shown on the dish page as a suggestion. Nothing is changed "
                       "until the curator accepts it.",
    },
    {
        "key": "dish_refresh_extract_workers",
        "value": 3,
        "type": "int",
        "category": "Search",
        "label": "Recipes a dish refresh extracts at the same time",
        "description": "When a refresh saves its winners, this many pages are fetched, read and "
                       "(for a foreign page) translated side by side. They are still judged and "
                       "saved one at a time, in rank order. 1 = one page at a time, as before.",
    },
    {
        "key": "dish_title_screen",
        "value": "drop",
        "type": "string",
        "category": "Search",
        "label": "Title screen on dish search results",
        "description": "Before any page is fetched, one model call reads every search result's title "
                       "and drops those that plainly name another dish (chicken cacciatore in a veal "
                       "cacciatore run) or are not a recipe at all. drop = drop them; report = print "
                       "what it would drop and drop nothing; off = do not run it. Titles that do not "
                       "say enough are always kept.",
    },
    {
        "key": "dish_sibling_handoff",
        "value": "drop",
        "type": "string",
        "category": "Search",
        "label": "Hand recipes on to a more specific dish",
        "description": "When a refresh of a general dish (Cauliflower) is about to save a page that "
                       "describes itself as a more specific dish in the catalog (its own dish line "
                       "says Roasted Cauliflower), the page is not saved here; "
                       "the next candidate takes the seat, and the page joins that dish's candidates "
                       "for its next refresh. drop = do that; report = print what it would hand on "
                       "and save it anyway; off = do not check.",
    },
    {
        "key": "video_lane_read_max",
        "value": 40,
        "type": "int",
        "category": "Limits",
        "label": "Video results read per dish refresh",
        "description": "A dish refresh reads the watch page of up to this many YouTube results "
                       "(best Google position first) to see which carry a written recipe, and "
                       "records what it finds. About one second each, nothing paid. The videos "
                       "only reads them; 'Video seats per dish' decides how many are kept. "
                       "0 turns the reading off.",
    },
    {
        "key": "video_seats",
        "value": 3,
        "type": "int",
        "category": "Limits",
        "label": "Video seats per dish",
        "description": "After a dish refresh has saved its web winners, up to this many videos "
                       "that carry a recipe are extracted and saved as video recipes for the "
                       "dish, the strongest against its own channel first (see 'Video ranking'). "
                       "Three kinds qualify: the whole recipe is written under the video; the "
                       "ingredient list is written and the method is spoken; or, when 'Spoken-only "
                       "videos' is on, nothing is written and the whole recipe is read from the "
                       "captions. Anything spoken must pass the method check. They never take a "
                       "web seat. Each costs one extraction, like a web page. 0 = keep none.",
    },
    {
        "key": "video_admit_spoken_only",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "Spoken-only videos",
        "description": "On (curator 2026-12-17): a video with nothing written under it but with "
                       "captions can take a video seat. Its whole recipe, ingredients and method, "
                       "is read from what the cook says, and it must pass the method check like "
                       "any spoken method. Off: such videos are not considered (the rule from "
                       "2026-11-24 to 2026-12-17).",
    },
    {
        "key": "social_listen",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "Listen to social videos",
        "description": "On (curator 2026-12-20): when an Instagram reel is imported and its caption "
                       "is too short to hold a recipe (a Stanley Tucci minestrone reel's whole "
                       "caption was 'minestrone.'), the video is downloaded once, listened to on "
                       "this machine (voicekit, no audio leaves it, no charge), deleted, and the "
                       "transcript is extracted with the caption. Words the listener was unsure of "
                       "are marked '(?)'. A YouTube video is listened to only when you ask, from "
                       "the 'Listen to the video' button on a live import whose video holds no "
                       "written recipe; never in a dish batch. Off: the caption is all there is.",
    },
    {
        "key": "listen_max_minutes",
        "value": 20,
        "type": "int",
        "category": "Limits",
        "label": "Listen to videos up to N minutes",
        "description": "A video longer than this is not listened to (a social reel, or a YouTube "
                       "video when you press 'Listen to the video' on an import). On this machine "
                       "a minute of video takes about 10 seconds to hear.",
    },
    {
        "key": "social_listen_max_caption_chars",
        "value": 600,
        "type": "int",
        "category": "Limits",
        "label": "Listen when the caption is under",
        "description": "Characters. A caption at least this long is taken to hold the recipe in "
                       "writing, and the video is not listened to (a written recipe beats a heard "
                       "one). 0 = always listen.",
    },
    {
        "key": "video_allow_shorts",
        "value": False,
        "type": "bool",
        "category": "Limits",
        "label": "Shorts in the video lane",
        "description": "Off (curator 2026-12-17: \"no shorts\"): a video of three minutes or less "
                       "takes no video seat, whatever is written under it - a clip that short "
                       "teaches too little to be a library recipe. On: Shorts are judged like any "
                       "other video (they cannot be scored against their channel, so they rank "
                       "after the scored ones).",
    },
    {
        "key": "video_rank_by_channel",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "Video ranking: against the video's own channel",
        "description": "On (curator 2026-12-17): the videos that clear the views bar are taken in "
                       "order of how each does against its own channel's typical video (its views "
                       "per day divided by the median views per day of the channel's recent "
                       "uploads, read free from the channel's Videos tab and kept for 30 days). "
                       "3.0 = three times what that channel usually gets. A video whose channel "
                       "cannot be measured goes after the measured ones. Off: most views per day "
                       "first, as before. Views per day still decide who clears the bar.",
    },
    {
        "key": "video_min_views_per_day",
        "value": 10,
        "type": "int",
        "category": "Limits",
        "label": "Video floor: views per day",
        "description": "A video with fewer views per day than this takes no video seat, however "
                       "good its recipe; neither does one whose page does not state its views. "
                       "Views per day = total views divided by days since it was published. "
                       "Of the first 49 recipe videos read, 14 were under 10 a day and the next "
                       "lowest was 27. 0 turns the floor off. Since 2026-11-28 this is the fixed "
                       "minimum under the per-dish bar below. Since 2026-12-21 it also sets the "
                       "smallest channel the video OU judges: a channel whose typical video gets "
                       "fewer views a day than this gets no OU (10 = DA 20).",
    },
    {
        "key": "health_on_demand_tables",
        "value": ["dishes", "dish_keywords", "collection_members", "page_fetch_cache"],
        "type": "list",
        "category": "Scheduler",
        "label": "Morning check: tables written only when you run something",
        "description": "Tables written only when you add dishes or harvest a publisher, not by "
                       "anything scheduled. The 06:00 check expects a table written on most "
                       "days to be written every day; on a day with no new dishes or harvests "
                       "these are quiet, so it notes them instead of reporting a problem.",
    },
    {
        "key": "video_min_age_days",
        "value": 14,
        "type": "int",
        "category": "Limits",
        "label": "Video score: ignore uploads younger than N days",
        "description": "A new upload's first days inflate its views per day (a video read at 2 "
                       "days old showed 17,591 a day; about 1,200 a month later). Uploads younger "
                       "than this are left out of a channel's typical figure, and a video read "
                       "this young gets no PA or OU. Changing it applies to channels as they are "
                       "next measured (their figure is kept 30 days) and to the next refit.",
    },
    {
        "key": "video_ou_shrink_n",
        "value": 25,
        "type": "int",
        "category": "Limits",
        "label": "Video OU: videos a chapter needs to trust its own line",
        "description": "The video OU compares each video with a line fitted for its dish's "
                       "chapter. A small chapter's line is blended with the line over all "
                       "chapters: with this many videos it counts half, with fewer it leans on "
                       "the all-chapters line, with many more it is nearly its own. Applies at "
                       "the next refit (python -m input.pipeline.video_ou all).",
    },
    {
        "key": "dish_refresh_log_detail_file",
        "value": True,
        "type": "bool",
        "category": "General",
        "label": "Dish refresh log: keep the technical detail in a separate file",
        "description": "On: a dish refresh's log walks through its steps, and the internals of "
                       "fetching, reading and saving each page (a dozen lines per page) go to a "
                       "second file beside it, named in the log's first lines. Off: everything "
                       "is written to the one log, as before 2026-11-28.",
    },
    {
        "key": "video_min_views_pct_of_typical",
        "value": 50,
        "type": "int",
        "category": "Limits",
        "label": "Video bar: percent of the dish's typical video",
        "description": "Videos are taken most watched first until the video places are filled. This "
                       "decides where that stops: a video needs at least this percent of the views "
                       "per day of the dish's typical video. Typical = the median of every video "
                       "read for the dish whose title is about the dish, including those with "
                       "nothing written under them. So a widely watched dish sets a high bar and "
                       "an obscure one a low bar. Never lower than the fixed floor above; with "
                       "fewer than 5 such videos only the fixed floor applies. 0 = use the fixed "
                       "floor alone.",
    },
    {
        "key": "caption_wait_seconds",
        "value": 20,
        "type": "int",
        "category": "Limits",
        "label": "Wait between video caption reads (average seconds, randomised)",
        "description": "A video's captions are read from YouTube once and then kept. Reads that "
                       "do go to YouTube are spaced by this many seconds on average (each wait is "
                       "random, between half and one and a half times this), across every job on "
                       "this machine. YouTube refused all caption requests on 2026-11-24 after a "
                       "day of rapid reading. 0 = no wait.",
    },
    {
        "key": "paid_outage_recheck_minutes",
        "value": 30,
        "type": "int",
        "category": "Limits",
        "label": "Paid fetch service out of plan quota: try it again after (minutes)",
        "description": "When the paid fetch service refuses the ACCOUNT (plan quota reached, "
                       "billing), every job stops using it, says so in its log, and the health "
                       "check reports it. After this many minutes the next job tries once more: "
                       "an answer clears the outage, a refusal pauses it again. Added 2026-12-21 "
                       "after a used-up plan cost 323 qualifying pages in one day unnoticed.",
    },
    {
        "key": "video_search",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "Search YouTube for each dish",
        "description": "Each dish refresh searches YouTube itself with the dish's lines (its web "
                       "lines without search operators, one per language), about 20 videos a "
                       "line. Shorts, uploads younger than the minimum age and videos under the "
                       "views floor are set aside from the results page without being read. "
                       "Replaced 2026-12-21 the Google search limited to YouTube (English only, "
                       "run only when the web results held few videos). Off = the lane sees only "
                       "the videos the web searches happen to return.",
    },
    {
        "key": "youtube_search_paid_fallback",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "YouTube search: retry through the paid unblocker when YouTube refuses",
        "description": "A refused YouTube search is tried once more through the paid service, up "
                       "to the cap below each run. Measured 2026-12-21: one results page is 1.45 MB "
                       "through it (about 1.5 cents at ~$10/GB), the same as a recipe page, and "
                       "search grows with dishes, not recipes. Off = a refused search loses that "
                       "dish's video search for the run. To re-examine with a month of data.",
    },
    {
        "key": "youtube_search_paid_max_per_run",
        "value": 20,
        "type": "int",
        "category": "Limits",
        "label": "YouTube search: paid retries allowed in one run",
        "description": "The most YouTube searches one job may retry through the paid service "
                       "(20 = about 30 MB, 30 cents, at worst). 0 = none.",
    },
    {
        "key": "caption_paid_fallback",
        "value": True,
        "type": "bool",
        "category": "Limits",
        "label": "Read captions through the paid unblocker when YouTube refuses",
        "description": "When YouTube refuses a caption request, retry once through the paid "
                       "unblocker (about three paid requests per video). Off = a refused read "
                       "returns nothing; a dish then keeps the videos it already has.",
    },
    {
        "key": "video_method_check",
        "value": "drop",
        "type": "string",
        "category": "Limits",
        "label": "Method check on videos with a spoken method",
        "description": "A video whose ingredients are written and whose method is spoken has its "
                       "method written by us from the captions. Before it takes a video seat, a "
                       "second model call compares that method with the captions, strictly: the "
                       "video is a cook seriously teaching the recipe (not comedy, a food-travel "
                       "piece or a meme, however popular), every written ingredient is used, "
                       "cooking steps carry a time, temperature or cue that was said, the method "
                       "is complete, nothing was added. drop = a video that fails "
                       "(or cannot be checked) takes no seat; report = record the verdict and seat "
                       "it anyway; off = do not run it. One extra model call per such video.",
    },
    {
        "key": "host_giveup_after",
        "value": 3,
        "type": "int",
        "category": "Limits",
        "label": "Give up on a host after N lost URLs in a row",
        "description": "Within one run, after this many URLs in a row from the same host lose "
                       "every live fetch (free and paid), the run stops trying that host live "
                       "and sends its remaining URLs straight to the web archive. Any live "
                       "success resets the count. 0 disables.",
    },
    {
        "key": "domain_keep_band_lo",
        "value": 55,
        "type": "int",
        "category": "Limits",
        "label": "Publisher keep rule: mid-band low DA (exclusive)",
        "description": "Sites with DA strictly ABOVE this and strictly BELOW the band "
                       "high get the band's fixed Keep top N instead of the tens rule "
                       "(curator 2026-09-11: 55 < DA < 60 → 25).",
    },
    {
        "key": "domain_keep_band_hi",
        "value": 60,
        "type": "int",
        "category": "Limits",
        "label": "Publisher keep rule: mid-band high DA (exclusive)",
        "description": "Upper bound of the mid band (exclusive). DA 60 itself follows "
                       "the tens rule (→ 30).",
    },
    {
        "key": "domain_keep_band_n",
        "value": 25,
        "type": "int",
        "category": "Limits",
        "label": "Publisher keep rule: mid-band Keep top N",
        "description": "Keep top N for sites inside the mid band. 0 disables the band.",
    },
    {
        "key": "domain_keep_da_offset",
        "value": 30,
        "type": "int",
        "category": "Limits",
        "label": "Publisher keep rule: DA minus",
        "description": "A publisher's Keep top N defaults to (DA − this), rounded down to "
                       "the nearest 10. Taste of Home at DA 84 → 50. Ties the number of "
                       "recipes a site contributes to its power (curator, 2026-09-10).",
    },
    {
        "key": "domain_keep_cap",
        "value": 50,
        "type": "int",
        "category": "Limits",
        "label": "Publisher keep rule: cap",
        "description": "Ceiling on the rule's Keep top N. The very best sites (NYT "
                       "Cooking, Allrecipes) are set above it by hand — 'these are the "
                       "best recipes from the best sites so they get extra entries'.",
    },
    {
        "key": "domain_records_per_keep",
        "value": 6,
        "type": "int",
        "category": "Limits",
        "label": "Publisher records to extract per kept recipe",
        "description": "Records to pull from the SEMrush export (the harvest pool) "
                       "default to Keep top N × this. Cookpad: keep 50 → 250 records.",
    },
    {
        "key": "domain_harvest_ttl_default_days",
        "value": 180,
        "type": "int",
        "category": "Limits",
        "label": "Default refresh TTL for a new publisher (days)",
        "description": "Pre-fills 'Refresh every' on a new domain record. Existing "
                       "records keep their stored value.",
    },
    # --- Matching: recipe -> canonical-dish vector NN at save time ---
    {
        "key": "dish_match_max_distance",
        "value": 0.85,
        "type": "float",
        "category": "Matching",
        "label": "Dish match cutoff (L2 distance)",
        "description": "A user recipe is a CONFIDENT match to its nearest dish "
                       "when their embeddings are within this L2 distance. Lower = "
                       "stricter. 0.85 (≈ cosine 0.64) catches compound names like "
                       "'Shrimp Risotto' (0.82) while excluding true non-matches "
                       "(≥0.98). Validated: real matches ≤0.25 or ~0.82, non-matches ≥0.98.",
    },
    # --- Search: how the dish front-end builds the Google/SerpAPI query ---
    {
        "key": "serp_exclude_blocklist",
        "value": True,
        "type": "bool",
        "category": "Search",
        "label": "Exclude blocklist domains in the query",
        "description": "Append the domain blocklist as Google `-site:` exclusions so "
                       "the SERP itself filters known clutter (social/aggregators) — "
                       "Google fills those slots with usable recipe sites, giving fewer "
                       "rejects and more keeps. Only -site: is spliced; search terms are "
                       "untouched. filter_disallowed still runs as the safety net.",
    },
    {
        "key": "serp_max_exclusions",
        "value": 18,
        "type": "int",
        "category": "Search",
        "label": "Max query exclusions",
        "description": "Cap on how many exclusions (domains + terms) are appended "
                       "to a query — Google's query length is finite.",
    },
    {
        "key": "serp_exclusions",
        "value": ("facebook.com\ninstagram.com\nlinkedin.com\npinterest.com\n"
                  "reddit.com\ntiktok.com\ntwitter.com\nwikipedia.org\nyoutube.com\n"
                  "roundup"),
        "type": "text",
        "category": "Search",
        "label": "SERP query exclusions (one per line)",
        "description": "The editable exclusion list appended to every dish query. A "
                       "line with a dot is a DOMAIN (→ Google -site:, and also dropped "
                       "downstream by filter_disallowed); any other line is a bare TERM "
                       "(→ -term, removed from the SERP only). Domains kill social/"
                       "aggregator clutter; terms kill listicles (roundup). NOTE: bare "
                       "terms like 'best'/'top' also appear in legit single-recipe "
                       "titles, so they can drop good results — use with care.",
    },
    {
        "key": "serp_page_retries",
        "value": 3,
        "type": "int",
        "category": "Search",
        "label": "SERP page fetch attempts (transient-error retries)",
        "description": "How many times to fetch a single SERP page before giving up on it. "
                       "A transient ReadTimeout/ConnectionError on one page used to abandon "
                       "the whole pagination, silently truncating a deep query (e.g. 20 of a "
                       "target 75). Retrying rides out a network blip. 1 = no retry (old "
                       "behavior).",
    },
    {
        "key": "serp_page_retry_backoff",
        "value": 2.0,
        "type": "float",
        "category": "Search",
        "label": "SERP page retry backoff (seconds)",
        "description": "Seconds to wait between retry attempts for a timed-out SERP page.",
    },
    # --- Harvest: the SEMrush human-workflow loop (docs/semrush-harvest-scheduling.md) ---
    {
        "key": "semrush_indexed_pages_url_template",
        "value": ("https://www.semrush.com/analytics/organic/pages/"
                  "?q={domain}&searchType=domain"),
        "type": "string",
        "category": "Harvest",
        "label": "SEMrush Top-Pages URL template",
        "description": "The deep-link the worklist opens to land you on a domain's "
                       "SEMrush Organic Research → Pages report (Top Pages by TRAFFIC — our "
                       "default export), ready to Export. `{domain}` is substituted per row. "
                       "A domain's own `semrush_report_url` (if set) overrides this. Edit "
                       "here if SEMrush re-skins its URLs. (Old backlinks-pages report was "
                       "/analytics/backlinks/pages/?…sort_field=domainsnum.)",
    },
    {
        "key": "semrush_inbox_dir",
        "value": "",
        "type": "string",
        "category": "Harvest",
        "label": "SEMrush export folder",
        "description": "Folder the harvest searches for saved SEMrush exports "
                       "(alongside input/semrush and any per-domain override). "
                       "Blank = the OS Downloads folder.",
    },
    {
        "key": "url_prefilter_dish_batch",
        "value": True,
        "type": "bool",
        "category": "Harvest",
        "label": "URL pre-filter on the dish SERP batch",
        "description": "Skip SERP results whose URL path names no food/recipe word BEFORE "
                       "fetching, using the self-learning word lists (url_word_class). "
                       "Proven ~0.2% false-drop on the corpus (foreign-script slugs only). "
                       "Publisher harvests use the per-domain `url_prefilter` flag instead.",
    },
    {
        "key": "playwright_browsers_path",
        "value": "",
        "type": "string",
        "category": "Screenshots",
        "label": "Playwright browsers path (override)",
        "description": "Folder where Playwright's headless-Chromium browsers are installed. "
                       "Blank = auto-detect the standard per-user install locations (incl. "
                       "every Windows profile, so a LocalSystem service still finds them). "
                       "Set only if your browsers live somewhere non-standard — no "
                       "machine-specific service-env editing needed (portable).",
    },
    {
        "key": "screenshot_nav_timeout_ms",
        "value": 25000,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshot navigation timeout (ms)",
        "description": "Hard per-capture timeout so a hung page can't stall a harvest. Default 25000.",
    },
    {
        "key": "screenshot_parallel",
        "value": 4,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshots shot at once (batch)",
        "description": "How many pages a batch (the screenshot refresh job) shoots at the same "
                       "time, all in one headless browser. Default 4. Raise it on a machine "
                       "with spare memory; 1 = one page at a time.",
    },
    {
        "key": "screenshot_settle_ms",
        "value": 1500,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshot settle delay (ms)",
        "description": "Wait after domcontentloaded for JS widgets to render before the shot. "
                       "Default 1500 (enough for most async content, short enough to beat a "
                       "paywall modal).",
    },
    {
        "key": "screenshot_viewport_w",
        "value": 1500,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshot viewport width (px)",
        "description": "Headless viewport width. Default 1500 (matches the landscape thumbnail target).",
    },
    {
        "key": "screenshot_viewport_h",
        "value": 900,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshot viewport height (px)",
        "description": "Headless viewport height. Default 900.",
    },
    {
        "key": "screenshot_capture_height",
        "value": 800,
        "type": "int",
        "category": "Screenshots",
        "label": "Screenshot capture height (px)",
        "description": "Above-fold capture window height (masthead through intro). Default 800.",
    },
    {
        "key": "page_cache_enabled",
        "value": True,
        "type": "bool",
        "category": "Harvest",
        "label": "Harvest raw-page cache",
        "description": "Cache the raw fetched page during a publisher harvest so the "
                       "is-recipe filter and the winner-extract share ONE fetch (no "
                       "double-fetch / double unblocker credit) and re-harvests within "
                       "the TTL skip the network. Stored in page_cache.db, or in the main database on Postgres. "
                       "Off = always re-fetch (the old behavior).",
    },
    {
        "key": "page_cache_retain_days",
        "value": 30.0,
        "type": "float",
        "category": "Harvest",
        "label": "Harvest page-cache RETENTION (days)",
        "description": "How long a cached raw page is KEPT on disk before the nightly "
                       "purge deletes it. Distinct from the TTL above, which only decides "
                       "how long a page is still SERVED. Nothing deleted rows until "
                       "2026-08-22, when the cache had reached 1.28 GB. Default 30 — six "
                       "times the TTL, so raising the TTL cannot silently discard pages "
                       "that would then have been serveable.",
    },
    {
        "key": "page_cache_ttl_days",
        "value": 5.0,
        "type": "float",
        "category": "Harvest",
        "label": "Harvest page-cache TTL (days)",
        "description": "How long a cached raw page stays fresh before a harvest re-fetches "
                       "it. Default 5.",
    },
    {
        "key": "semrush_export_patterns",
        "value": ["{domain}*[Pp]ages*.xlsx",
                  "*.{domain}*[Pp]ages*.xlsx",
                  "*_{domain}*[Pp]ages*.xlsx"],
        "type": "list",
        "category": "Harvest",
        "label": "SEMrush export filename patterns",
        "description": "Glob patterns (one per line, `{domain}` substituted) used to FIND a "
                       "publisher's SEMrush page export in the inbox/Downloads folder. The "
                       "reader auto-detects the FORMAT from the columns, so these can be "
                       "broad. Edit here if SEMrush changes its export filenames — no code "
                       "change. A per-domain exact file path overrides this entirely.",
    },
    {
        "key": "url_prefilter_explore_rate",
        "value": 0.08,
        "type": "float",
        "category": "Harvest",
        "label": "URL pre-filter ε-exploration rate",
        "description": "Fraction (0-1) of would-be url-prefilter SKIPS that are verified "
                       "anyway (fetched + scored) to mint UNBIASED is-recipe training "
                       "labels in the region the filter skips — without it the classifier "
                       "trains only on survivors and re-learns the filter's blind spots. "
                       "0 disables. Costs ~rate × (skipped count) extra fetches.",
    },
    {
        "key": "keyword_prescreen_default",
        "value": False,
        "type": "bool",
        "category": "Harvest",
        "label": "Keyword pre-screen (LLM) on publisher harvests",
        "description": "Before the per-URL fetch+translate, run ONE batched Haiku pass that "
                       "judges each candidate recipe-vs-not from its URL slug + SEMrush Top "
                       "Keyword, and drop the confident non-recipes pre-fetch. Big win on "
                       "non-English MIXED publishers (tips/guides interleaved with recipes) "
                       "where the post-fetch path is a full-page translation (~40s/URL). "
                       "Negative-only + conservative → minimal false drops; ε-exploration "
                       "reuses the url-prefilter rate. See docs/keyword-prescreen.md.",
    },
    {
        "key": "is_recipe_cascade_mode",
        "value": "off",
        "type": "string",
        "category": "Harvest",
        "label": "Is-recipe LLM cascade mode (off | shadow | decide)",
        "description": "Cheap Haiku three-way pass (recipe|not_recipe|poor_quality) over the GRAY "
                       "ZONE (content-bearing candidates with NO schema.org/Recipe), on recipe-"
                       "anchored snippets. 'off' = never run. 'shadow' = classify + RECORD the "
                       "verdict next to the heuristic's in training.db but do NOT change keep/drop "
                       "(measure + mint gold labels; review in ⋮ admin → Labeling). 'decide' = also "
                       "APPLY the asymmetric override: rescue a heuristic-drop the LLM calls 'recipe' "
                       "(~77% precision) and drop a heuristic-keep it calls poor_quality/not_recipe "
                       "(~88%); training still records the heuristic label. See docs/is-recipe-classifier.md.",
    },
    {
        "key": "filter_translate_max_chars",
        "value": 6000,
        "type": "int",
        "category": "Harvest",
        "label": "Filter-stage translation cap (chars)",
        "description": "Max characters of a non-English page sent to the FILTER's translate "
                       "(keep-vs-drop phrase score). Extraction re-translates the FULL page, so "
                       "this never affects final recipe quality — it only bounds the per-URL "
                       "filter cost (translation latency ≈ output tokens). Lower = faster but "
                       "risks dropping a recipe whose ingredients/method sit past the cut "
                       "(long-intro blogs). 0 = no cap (translate the whole page).",
    },
    {
        "key": "render_escalate_thin_chars",
        "value": 3500,
        "type": "int",
        "category": "Harvest",
        "label": "Render-escalation thin-content threshold (chars)",
        "description": "A would-be-dropped page whose PLAIN fetch returned FEWER than this "
                       "many characters looks like a JS shell (nav only, body injected client-"
                       "side) → worth re-fetching with a real browser (unblocker render=True). "
                       "A page that returned MORE is genuinely not a recipe, not a shell, so "
                       "rendering it again would only burn a credit. Default 3500.",
    },
    {
        "key": "render_escalate_probe",
        "value": True,
        "type": "bool",
        "category": "Harvest",
        "label": "Render-escalation PROBE of unlearned domains",
        "description": "Break the chicken-and-egg: normally only a domain already flagged "
                       "render_required (or unblocker) may render-escalate, so a FRESH JS site "
                       "(e.g. delish.com) is never rescued and never learned. When on, a would-"
                       "be-dropped THIN stub on a not-yet-eligible domain still gets one render "
                       "attempt; a success auto-learns the domain (render_required) so future "
                       "runs render it up front. Bounded by the per-domain cap below.",
    },
    {
        "key": "render_escalate_probe_max",
        "value": 3,
        "type": "int",
        "category": "Harvest",
        "label": "Render-escalation probe cap (per domain per run)",
        "description": "Most probe renders a not-yet-learned domain may spend in one filter "
                       "run before giving up — so a genuinely-thin non-recipe site can't burn "
                       "many credits confirming it's not a recipe. One success is enough to "
                       "auto-learn the domain. 0 disables probing.",
    },
    {
        "key": "poor_publisher_min_samples",
        "value": 8,
        "type": "int",
        "category": "Harvest",
        "label": "Poor-publisher flag: min classified samples",
        "description": "A host needs at least this many LLM-cascade-classified pages (across ALL "
                       "sources — dish batches AND harvests, from training.db) before it can be "
                       "flagged a POOR publisher. Guards against flagging on a tiny sample.",
    },
    {
        "key": "poor_publisher_threshold",
        "value": 0.6,
        "type": "float",
        "category": "Harvest",
        "label": "Poor-publisher flag: poor_quality fraction",
        "description": "When a domain's fraction of cascade 'poor_quality' verdicts reaches this "
                       "(0-1) over at least the min-samples above, flag it a poor publisher: the "
                       "harvest STOPS paying the per-page LLM cascade for its pages (they fall "
                       "back to the heuristic) and the domain is badged for curator review. "
                       "Default 0.5.",
    },
    {
        "key": "disallowed_domains",
        "value": ["youtube.com", "facebook.com", "reddit.com", "twitter.com",
                  "pinterest.com", "tiktok.com", "linkedin.com", "wikipedia.org"],
        "type": "list",
        "category": "Harvest",
        "label": "Disallowed domains (hard blocklist)",
        "description": "Root domains dropped from EVERY harvest/batch BEFORE any fetch (at "
                       "root-domain grain), unioned with the SERP exclusions' domain lines. "
                       "Social/aggregator/encyclopedia hosts whose pages use recipe vocabulary "
                       "but aren't recipes. Replaces the old per-domain `allowed=0` flag — one "
                       "editable list, no domains-master row needed to block a junk host.",
    },
    {
        "key": "disallowed_url_path_fragments",
        "value": _URL_PATH_FRAGMENTS_SEED,
        "type": "list",
        "category": "Harvest",
        "label": "Disallowed URL-path fragments",
        "description": "URL-path SUBSTRINGS that mark a roundup/article/news page rather than a "
                       "single recipe, dropped from every batch BEFORE any fetch (e.g. "
                       "'/articles/', '/roundup', '/buying-guide' — the "
                       "americastestkitchen.com/articles/24-the-best-beef-stew pattern that "
                       "survives phrase scoring because narrative articles use recipe "
                       "vocabulary). Matched as a lowercase substring of the full URL, so "
                       "anchor them with slashes to avoid hitting a recipe slug. The sibling "
                       "of 'disallowed_domains' (which blocks whole hosts).",
    },
    {
        "key": "recipe_phrases",
        "value": _RECIPE_PHRASES_SEED,
        "type": "list",
        "category": "Harvest",
        "label": "Recipe-phrase detection list (English / base is_recipe score)",
        "description": "The ~158 phrases the English/base is-recipe HEURISTIC counts to score a "
                       "page (a page scoring >= the is_recipe threshold is a candidate). One "
                       "phrase per line. IMPORTANT: leading/trailing SPACES are SIGNIFICANT and "
                       "preserved — ' ounce' (with the space) avoids matching 'announce', "
                       "'yield ' avoids 'yielding'; do NOT trim them. Entries are matched as a "
                       "lowercase substring, so keep them specific enough to not fire in "
                       "narrative prose (bare ' cup' / single spice names were pruned for that "
                       "reason — quantified/anchored forms like '1/2 cup', 'squeeze of' stay). "
                       "NON-ENGLISH pages do NOT use this list; each language has its own "
                       "recipe_phrases/<lang>.json, regenerated from this one by "
                       "scripts/translate_recipe_phrases.py — re-run that after editing here.",
    },
    {
        "key": "dish_class_propose_prompt",
        "value": _CLASS_PROPOSE_PROMPT_SEED,
        "type": "text",
        "category": "Commerce",
        "label": "Dish→class proposal prompt (✨ Propose)",
        "description": "The FULL prompt template the dish→product-class proposer sends "
                       "(one Sonnet call per dish). Placeholders are substituted at run "
                       "time and must be kept verbatim: [[DISH]], [[CHAPTER]], "
                       "[[DESCRIPTION]], [[COHORT_N]], [[INGREDIENT_SIGNALS]], "
                       "[[EQUIPMENT_SIGNALS]], [[ETHNICITIES]], [[REGIONS]], "
                       "[[METHOD_TEXT]], [[CLASS_REGISTRY]]. Everything else — the rules, "
                       "the sellability policy, tiers, the JSON contract — is editable "
                       "text. The parser expects a JSON array with the documented keys, "
                       "so keep the output-format section intact in spirit. Edits apply "
                       "on the next Propose run, no restart.",
    },
    {
        "key": "structure_ingredient_markers",
        "value": ["ingredients"],
        "type": "list",
        "category": "Harvest",
        "label": "Structure gate — ingredient section markers (English)",
        "description": "Header words that mark the INGREDIENTS section for the free is-recipe "
                       "structural gate (base/English). A real recipe has BOTH an ingredients "
                       "AND a method section. Non-English sites carry their own markers in their "
                       "recipe_phrases/<lang>.json 'sections' block.",
    },
    {
        "key": "structure_method_markers",
        "value": ["instructions", "directions", "method", "preparation", "steps"],
        "type": "list",
        "category": "Harvest",
        "label": "Structure gate — method section markers (English)",
        "description": "Header words that mark the METHOD/directions section for the structural "
                       "is-recipe gate (base/English). If none is present, the verb fallback "
                       "below can still satisfy the method side.",
    },
    {
        "key": "structure_method_verbs",
        "value": ["preheat", "combine", "mix", "stir", "whisk", "bake", "boil", "simmer",
                  "fold", "knead", "pour", "cook", "roast", "saute", "chop", "slice", "dice",
                  "mince", "melt", "beat", "blend", "grease", "drain", "season", "sprinkle",
                  "spread", "cover", "remove", "transfer", "serve", "reduce", "garnish",
                  "marinate", "refrigerate", "chill", "grill", "fry", "steam", "toss",
                  "brush", "strain", "spoon", "layer", "dissolve", "scrape"],
        "type": "list",
        "category": "Harvest",
        "label": "Structure gate — method verbs (header-less fallback, English)",
        "description": "Imperative cooking verbs. Many blog recipes write the method as prose "
                       "with NO 'Directions/Method' header; a cluster of at least the minimum "
                       "(below) DISTINCT verbs stands in for the missing header, so the cheap "
                       "heuristic keeps header-less recipes (that still have an ingredients "
                       "section) without paying the LLM. Word-boundary matched; accent-free.",
    },
    {
        "key": "structure_method_verb_min",
        "value": 4,
        "type": "int",
        "category": "Harvest",
        "label": "Structure gate — min distinct method verbs",
        "description": "How many DISTINCT method verbs (from the list above) count as a "
                       "header-less method section. Higher = stricter (fewer false keeps, more "
                       "reliance on the LLM); lower = more recall. Default 4.",
    },
    {
        "key": "is_recipe_structure_min_ingredients",
        "value": 5,
        "type": "int",
        "category": "Harvest",
        "label": "Is-recipe verdict — min ingredients to accept on structure",
        "description": "When the recipe-phrase score misses its threshold, an EXTRACTED recipe "
                       "with a name, at least this many ingredients and at least the minimum "
                       "steps (below) is still accepted, with the basis recorded "
                       "(_scoring.recipeVerdictBasis = structure). The phrase list is written-"
                       "recipe vocabulary; a spoken transcript or an OCR'd card does not use it. "
                       "The score itself is stored as measured either way.",
    },
    {
        "key": "is_recipe_structure_min_steps",
        "value": 3,
        "type": "int",
        "category": "Harvest",
        "label": "Is-recipe verdict — min steps to accept on structure",
        "description": "The step half of the structural acceptance above.",
    },
    {
        "key": "snippet_recipe_anchors",
        "value": ["ingredients", "instructions", "directions", "method:", "method ",
                  "prep time", "cook time", "total time", "yield", "servings", "serves",
                  "preheat"],
        "type": "list",
        "category": "Harvest",
        "label": "Recipe-region snippet anchors",
        "description": "Markers used to find WHERE the recipe region begins when excerpting a "
                       "page for the LLM cascade / Labeling UI — so the model sees the "
                       "ingredient/step region, not the page header. The earliest match wins.",
    },
    {
        "key": "snippet_lead_chars",
        "value": 80,
        "type": "int",
        "category": "Harvest",
        "label": "Recipe-region snippet lead-in (chars)",
        "description": "How many characters of context to include BEFORE the recipe anchor in "
                       "an excerpt (snapped to a word boundary). Small by design — the bulk of "
                       "the window is the recipe text AFTER the anchor (the caller's max_chars, "
                       "e.g. 1600 for the LLM cascade). Not the window size.",
    },
    {
        "key": "snippet_comment_markers",
        "value": ["leave a reply", "leave a comment", "leave a review", "post a comment",
                  "comments are closed", "your email address will not be published",
                  "required fields are marked", "related posts", "related recipes",
                  "you may also like", "post navigation", "join the conversation",
                  "write a review", "rate this recipe"],
        "type": "list",
        "category": "Harvest",
        "label": "Comment-section boundary markers (recipe back-anchor)",
        "description": "A blog page runs [intro] → [recipe] → [comments]. When NO recipe anchor "
                       "is found (a header-less recipe buried under a long intro), the excerpt "
                       "falls back to the window ENDING at the earliest of these comment/footer "
                       "markers — 'scrolling back' from the comments to catch the recipe — "
                       "instead of handing the LLM the intro prose.",
    },
    # --- Mail -----------------------------------------------------------------------
    # The CREDENTIALS live in .env (SMTP_HOST/PORT and the two user/pass pairs) because
    # they are secrets. These are not: a from-address appears in the header of every
    # message we send. They are per-instance business config a self-hoster replaces with
    # their own, exactly like public_base_url. See input/pipeline/mailer.py.
    {
        "key": "mail_enabled",
        "value": True,
        "type": "bool",
        "category": "Mail",
        "label": "Sending enabled",
        "description": "Master kill switch for ALL outbound mail. Off means send_mail() "
                       "refuses and says so — useful while testing, and the first thing to "
                       "flip if a loop starts mailing people.",
    },
    {
        "key": "mail_from_transactional",
        "value": "noreply@bestcooksclub.com",
        "type": "string",
        "category": "Mail",
        "label": "From address — transactional",
        "description": "Sender for verification, password reset and anything a person is "
                       "waiting on. Must be at a domain verified with the mail provider, or "
                       "DKIM will not sign and the message will fail DMARC.",
    },
    {
        "key": "mail_from_bulk",
        "value": "digest@bestcooksclub.com",
        "type": "string",
        "category": "Mail",
        "label": "From address — bulk",
        "description": "Sender for digests, newsletters and follow alerts. Kept separate from "
                       "the transactional address so complaint reputation stays apart; give it "
                       "its own sending SUBDOMAIN once volume justifies warming a second one.",
    },
    {
        "key": "mail_from_name",
        "value": "Best Cooks Club",
        "type": "string",
        "category": "Mail",
        "label": "From display name",
        "description": "The human-readable name beside the address. Blank sends the bare "
                       "address.",
    },
    {
        "key": "customer_base_url",
        "value": "https://bestcooksclub.com",
        "type": "string",
        "category": "Mail",
        "label": "Customer-facing base URL (for emailed links)",
        "description": "Where links in customer email point. NOT public_base_url — that is "
                       "the admin/curator host (recipes.tbotb.com), and a verification link "
                       "sent there would 404 for the customer it was sent to, because "
                       "host_gate serves the admin surface on one hostname and the customer "
                       "surface on the other. Any path used in an email must also be "
                       "allowlisted in host_gate.py or the link is dead on arrival.",
    },
    {
        "key": "mail_daily_cap",
        "value": 5000,
        "type": "int",
        "category": "Mail",
        "label": "Daily send cap",
        "description": "Upper bound on messages per day, as a runaway guard rather than a "
                       "quota — a bug that mails every subscriber in a loop should hit a wall "
                       "here long before it hits the provider's plan limit.",
    },
    # --- Recipe list: what Clear in the editor's search box resets to -------
    # The system's defaults; a user's own (users.search_defaults, set in the
    # users editor) override them field by field. GET /search-defaults merges.
    {
        "key": "search_default_sort",
        "value": "updated_desc",
        "type": "string",
        "category": "Recipe list",
        "label": "Default sort of the recipe list",
        "description": "The sort Clear resets the recipe editor's search box to, for a user "
                       "who has not chosen their own. One of the list's sort keys: "
                       "updated_desc, created_desc, name_asc, score_desc, ou_desc, pa_desc, power_desc, "
                       "chapter_asc, quality, hotlist.",
    },
    {
        "key": "search_default_source",
        "value": "",
        "type": "string",
        "category": "Recipe list",
        "label": "Default source lane of the recipe list",
        "description": "web, video or social; blank for every source. Same fallback rule as "
                       "the default sort.",
    },
]

_SEED_BY_KEY = {d["key"]: d for d in SYSTEM_DEFAULTS}


# ============================================================
#  Schema + seed
# ============================================================

def ensure_system_config_table(conn: sqlite3.Connection) -> None:
    """Create the system_config table if absent and seed any missing default
    rows. Idempotent — safe on every startup. Seeding only INSERTs keys that
    don't exist yet, so it never clobbers a curator's edited value."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS system_config (
            key         TEXT PRIMARY KEY,
            value       TEXT,                         -- JSON-encoded (typed)
            type        TEXT NOT NULL DEFAULT 'string',
            category    TEXT NOT NULL DEFAULT 'General',
            label       TEXT,
            description TEXT,
            updated_at  TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_system_config_category "
        "ON system_config(category)"
    )
    now = datetime.now(timezone.utc).isoformat()
    # One read of every row's metadata; only rows whose metadata differs from
    # the seed are rewritten (postgres log F9: this runs on every process
    # start, and used to re-stamp all ~100 rows each time).
    existing = {r[0]: tuple(r[1:]) for r in conn.execute(
        "SELECT key, type, category, label, description FROM system_config")}
    for d in SYSTEM_DEFAULTS:
        if d["key"] in existing:
            # Backfill metadata (label/desc/type/category) so doc edits to the
            # seed reach already-seeded rows, WITHOUT touching the value.
            meta = (d["type"], d["category"], d.get("label"), d.get("description"))
            if existing[d["key"]] == meta:
                continue
            conn.execute(
                "UPDATE system_config SET type=?, category=?, label=?, description=? "
                "WHERE key=?",
                (d["type"], d["category"], d.get("label"), d.get("description"), d["key"]),
            )
            continue
        conn.execute(
            "INSERT INTO system_config (key, value, type, category, label, description, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (d["key"], json.dumps(d["value"]), d["type"], d["category"],
             d.get("label"), d.get("description"), now),
        )
    conn.commit()
    _invalidate_cache()


# ============================================================
#  Cached read / write
# ============================================================

# Process-wide cache: key -> decoded value. Populated lazily, dropped on any
# write. None means "not loaded yet" (distinct from an empty dict).
_cache: Optional[dict[str, Any]] = None


def _invalidate_cache() -> None:
    global _cache
    _cache = None


def _load_cache(db_path: str) -> dict[str, Any]:
    global _cache
    if _cache is not None:
        return _cache
    out: dict[str, Any] = {}
    try:
        with db_connect(db_path) as conn:
            for key, value_json in conn.execute("SELECT key, value FROM system_config"):
                try:
                    out[key] = json.loads(value_json) if value_json is not None else None
                except Exception:
                    out[key] = value_json  # tolerate a non-JSON legacy value
    except Exception as e:
        # Table may not exist yet (very early boot) — fall back to seed defaults.
        print(f"[SYSCONFIG] cache load failed ({e}); using seed defaults")
        return {k: d["value"] for k, d in _SEED_BY_KEY.items()}
    _cache = out
    return out


def get_setting(key: str, default: Any = None, *, db_path: Optional[str] = None) -> Any:
    """Read a setting (cached). Falls back to the seed default, then `default`.

    db_path defaults to the same literal save_recipe_api.DB_PATH holds
    ("recipes.db", CWD-relative). It used to LAZY-IMPORT the app to read that
    constant — and importing the app runs its full startup (2s of setup, and
    historically the in-flight-jobs wipe that hit jobs 784 and 822 before the
    PID-liveness check defanged it). An import that heavy to read an 11-char
    string was the standing "import-resets-jobs landmine"; this default
    defuses the most-travelled path onto it. Keep the two literals in step if
    DB_PATH ever moves."""
    if db_path is None:
        db_path = "recipes.db"  # == save_recipe_api.DB_PATH, without the import
    cache = _load_cache(db_path)
    if key in cache:
        return cache[key]
    if key in _SEED_BY_KEY:
        return _SEED_BY_KEY[key]["value"]
    return default


def seed_value(key: str) -> Any:
    """The value SYSTEM_DEFAULTS seeds `key` with (None for an unknown key)."""
    return _SEED_BY_KEY.get(key, {}).get("value")


def public_base_url() -> str:
    """The externally-reachable origin clients (bookmarklets, permalinks) target.
    Reads system_config.public_base_url (canonical), normalized to a scheme-qualified
    origin; falls back to the bcc_link_domain seed. Empty string only if nothing is set."""
    return _as_origin(get_setting("public_base_url", _PUBLIC_HOST_SEED))


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    """Upsert a setting's value (JSON-encoded) and invalidate the cache. Carries
    the seed's type/category/label/description for a brand-new key so the admin
    UI can still render it."""
    now = datetime.now(timezone.utc).isoformat()
    seed = _SEED_BY_KEY.get(key, {})
    conn.execute(
        """
        INSERT INTO system_config (key, value, type, category, label, description, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
        (key, json.dumps(value), seed.get("type", "string"),
         seed.get("category", "General"), seed.get("label"),
         seed.get("description"), now),
    )
    conn.commit()
    _invalidate_cache()


def list_settings(conn: sqlite3.Connection,
                  category: Optional[str] = None) -> list[dict]:
    """All settings (optionally one category), decoded, for the admin editor.
    Ordered by category then key for stable grouping."""
    sql = "SELECT key, value, type, category, label, description, updated_at FROM system_config"
    args: list = []
    if category is not None:
        sql += " WHERE category = ?"
        args.append(category)
    sql += " ORDER BY category, key"
    out: list[dict] = []
    for key, value_json, type_, cat, label, desc, updated in conn.execute(sql, args):
        try:
            value = json.loads(value_json) if value_json is not None else None
        except Exception:
            value = value_json
        out.append({
            "key": key, "value": value, "type": type_, "category": cat,
            "label": label, "description": desc, "updated_at": updated,
        })
    return out
