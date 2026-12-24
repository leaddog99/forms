"""Domain master — the canonical per-publisher record.

A *domain* (full host, e.g. ``cooking.nytimes.com``) is the entity that owns
everything we know about a source site independent of any single recipe:

  - editorial    display_name, story, logo
  - provenance   country + primary language (a default for the multilingual
                 pipeline's _source.originalLanguage), optional cuisine_focus
                 HINT (NOT authoritative recipe ethnicity — that stays dish-
                 derived; a Greek site can still post a taco)
  - extraction   fetch_strategy / extract_notes — capture hints for the harvest
  - gatekeeping  harvestable (skip a known publisher's refresh); the hard host
                 blocklist moved OUT to system_config `disallowed_domains` (a
                 junk host no longer needs a domains-master row to be blocked)
  - authority    domain_authority (DA is a domain property; metabase_url keeps
                 only the per-URL PA) + da_last_scored
  - ops          notes, timestamps

This is the source of truth (per ``feedback_no_data_in_code``). The shipped
``domain_display_names.json`` is demoted to a one-time BOOTSTRAP SEED — same
relationship ``chapter_classifier.CHAPTERS`` has to the ``chapters`` table.

Keyed on the full host (per the grain decision) so subdomains can carry
distinct display names / extraction tips ("NYT Cooking" vs "The New York
Times"); ``root_domain`` is carried alongside so DA can be shared across a
publisher's subdomains.
"""

from __future__ import annotations

import json
import os
import re
from input.pipeline import db as db_lib
import time
from input.pipeline.db import connect as db_connect
from input.pipeline.db import connect as _connect  # WAL busy_timeout — input/pipeline/db.py
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import Optional

from input.pipeline.url_utils import root_domain

_SEED_PATH = os.path.join(os.path.dirname(__file__), "domain_display_names.json")
_DEFAULT_DB = "recipes.db"

# Editable columns surfaced by the a/c/d editor, in display order. domain
# (PK) + the timestamps are managed, not in this list.
EDITABLE_FIELDS = (
    "display_name",
    "story",
    "logo_url",
    "country",
    "language",
    "cuisine_focus",     # the publisher's cuisine (searchable; was a "hint", now a real field)
    "ethnicity",         # the publisher's cultural origin (optional; not searched yet)
    "fetch_strategy",
    "render_required",   # JS-rendered site → fetch with a real browser (unblocker render=True)
    "url_prefilter",     # 1 = skip non-food URL slugs BEFORE the fetch (shared learned vocabulary,
                         # url_word_class). Column pre-dates this line; first READ by the
                         # publisher harvest 2026-09-10 (bhg.com), form checkbox added same day.
    "score_only",        # harvest MODE: 1 = Curate (score URL-only, pick manually); persists the picker choice
    "aggregator",        # CURATED: thin-wrapper index of other publishers' recipes — never ingest from it
    "extract_notes",
    "domain_authority",
    "da_last_scored",
    "notes",
    "keep_top_n",     # publisher top-N to keep on refresh
    "harvest_records",# records to pull from the SEMrush export on a backlinks_file harvest
    "recipe_path",    # publisher recipe URL path segment (detected, overridable)
    "serp_query",     # VERBATIM Google query for the harvest (overrides recipe_path)
    "search_pages",   # how many SERP pages (~10 results each) to fetch on refresh
    "harvest_source", # discovery source: 'serp' (Google site:) or 'backlinks_file' (SEMrush export)
    "harvestable",    # 0 = no mechanical recipe access; skip publisher refresh
    "candidate",      # 1 = auto-added by the poor-publisher signal, not promoted yet (see _EDITORIAL_COLUMNS)
    "paywall",        # gated premium publisher (FACT: is it gated — not "is it penalized")
    # R4 — HUMAN CAPTURE ONLY. A publisher whose recipe BODY the server can never
    # obtain, however much we spend: 177milkstreet returns title/hero/headnote and
    # then "To access this recipe, you need to be a member." Distinct from
    # `paywall` (which is about SCORING — gated pages earn fewer links, so OU needs
    # the DA haircut) and from `harvestable` (which skips the publisher entirely).
    # Here the URLs are worth discovering, scoring and ranking; only the paid
    # CONTENT fetch is futile. Ingestion happens through the curator's signed-in
    # browser instead. A domain property, not a per-run checkbox, because a
    # per-run choice is one someone has to remember every time — and forgetting it
    # costs a render per URL to rediscover a paywall we already measured.
    "human_capture_only",
    # PAID FIRST (2026-11-21). 1 = skip the free direct fetch for this domain and
    # go straight to the paid unblocker; if that loses, Wayback - never back to
    # direct. For a host whose direct answer is ALWAYS a 429 (cooks.com: 205 of
    # 205), where the 429 pause-and-retry ladder only burns 3-8 minutes per URL.
    # CURATED: the default ladder stays direct-first because a wrong flag is pure
    # spend (see to_markdown/fetch.py, _fetch_ladder).
    "paid_first",
    # WAIT BETWEEN PAGE REQUESTS (2026-11-24). Seconds the harvest pauses before
    # each page request after the first. For a host that serves a few pages and
    # then stops answering (atreatsaffair.com, job 3163). 0 = no wait.
    "fetch_wait_seconds",
    # Deep-enrich outputs the create path and scripts/deep_enrich_borrowed.py
    # write through update_domain(). Both were silently DROPPED until 2026-09-11
    # because they were never registered here — every deep-enriched row carried
    # known_for = '' and enriched_at = NULL (found on the 47 borrowed publishers).
    "known_for",       # JSON list of demand-ranked identity phrases (LLM-authored)
    "enriched_at",     # when the deep enrich last stamped this row (ISO)
    # MIXED MEDIA — the domain's authority is earned by content that is NOT its
    # recipes: a newspaper (washingtonpost), a general forum (wenxuecity), a
    # lifestyle portal (marthastewart), a supermarket chain (ab.gr), a restaurant
    # directory (bostonchefs), a TV personality's site (andrewzimmern). DA is
    # measured across the WHOLE domain, so on these the recipe section is judged
    # against an expectations bar its own news/listings/crafts built — the exact
    # structural fault the paywall haircut corrects, arriving by a different
    # route. Feeds the SAME `pa_gap_v1` calibration.
    #
    # CURATED, never inferred: there is no reliable signal for it. `recipe_path`
    # looks like a proxy and is not — it is set on washingtonpost and epicurious
    # but NOT on marthastewart or bostonglobe, which are as mixed as either.
    #
    # NOT a quality judgment. A pure recipe blog whose pages run below its DA
    # cohort is simply a weaker site and must NOT be flagged — discounting it
    # manufactures a permanent bonus for being mediocre, which is the failure
    # mode paywall_calibration's MIN_EFFECT gate exists to prevent.
    "mixed_media",
    # Curator override for the DA haircut. Setting it flips paywall_adj_source
    # to 'manual', which makes the calibration job leave the row alone; clearing
    # it (blank/None) hands ownership back to the job on its next run.
    "paywall_da_discount_pct",
    "harvest_ttl_days",    # refresh cadence (days) → drives the due-today worklist
    "semrush_report_url",      # the curator's SEMrush link: seeded once at create, hand-editable thereafter
    "trust_extraction",        # 1 = keep candidates past the structure gate + cascade catch → extractor
    "backlinks_dir",       # OPTIONAL per-domain override folder for the SEMrush export
    "exclude_words",       # OPTIONAL per-domain EXCLUSIONARY sections (restaurant/chef/news)
    "profile",             # long researched bio (deep-enrich; curator-editable)
    "brand_authority",     # Moz V3 Brand Authority 0-100 (managed by deep-enrich; overridable)
    "referring_domains",   # Moz V3 referring-domain count (managed; overridable)
    "ranking_keywords",    # JSON list of top keywords the site ranks for (managed)
    "discovery_source",    # where the record came from when borrowed from a list
                           # (e.g. 'punchfork.com/publishers'); blank = ordinary
    "candidate_filter",    # JSON {keep,drop} rule — THE per-domain pre-fetch surface
                           # (docs/candidate-filters.md; supersedes recipe_path+exclude_words)
)


def _canon_host(host: str) -> str:
    """Canonical host key: lowercase, no scheme, no path/query, no port, no
    leading dot, no ``www.``. Tolerates a pasted URL or trailing slash so the
    create form is forgiving about what the curator types."""
    h = (host or "").strip().lower()
    if "://" in h:
        h = h.split("://", 1)[1]
    h = h.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]  # drop path/query/frag
    h = h.split(":", 1)[0]                                    # drop :port
    h = h.lstrip(".")
    if h.startswith("www."):
        h = h[4:]
    return h


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Denormalized recipe counts — STORED on the row (refreshed on access /
# domain-form open) so the list can show them at a glance. The recipe LISTS
# themselves are never stored — they're computed live by recipes_for_domain.
_COUNT_COLUMNS = {
    "master_recipe_count": "INTEGER NOT NULL DEFAULT 0",
    "user_recipe_count": "INTEGER NOT NULL DEFAULT 0",
    "counts_updated_at": "TEXT",
}

# Paywall PA-calibration (shift-and-scale remap of a gated publisher's PA to its
# free-equivalent). SUPERSEDED 2026-08-12 by the paywall_da_* columns below and
# by input/pipeline/paywall_calibration.py; these columns are retained read-only
# so historic calibrations stay inspectable. Nothing writes them any more.
_PAYWALL_COLUMNS = {
    "paywall": "INTEGER NOT NULL DEFAULT 0",        # 1 = gated premium publisher
    "pa_cal_mean": "REAL",                          # this publisher's recipe-PA mean
    "pa_cal_std": "REAL",                           # ...std (spread)
    "pa_cal_n": "INTEGER",                          # sample size behind the calibration
    "pa_cal_free_mean": "REAL",                     # matched-DA free PA mean (target)
    "pa_cal_free_std": "REAL",                      # ...std
    "pa_cal_at": "TEXT",                            # when calibrated (ISO)
    # How many top recipes to KEEP (mark selected) on a publisher refresh — the
    # domains-page analog of a dish's top_n_final. Default 10, curator-overridable.
    "keep_top_n": "INTEGER NOT NULL DEFAULT 10",
    # How many records to pull from the SEMrush export file on a backlinks_file
    # harvest (the form's "Records to pull from file"). A harvest knob like
    # keep_top_n/search_pages; PERSISTED so it sticks across edits/reloads (was
    # read only at refresh time and reset to 100 each load). Default 100.
    "harvest_records": "INTEGER NOT NULL DEFAULT 100",
    # ── Paywall DA-adjustment (pa_gap_v1, 2026-08-12) ──────────────────────────
    # SUPERSEDES the pa_cal_* shift-and-scale above. That remap rewrote PA — the
    # one thing we actually measured — by dividing a publisher's WITHIN-site PA
    # spread by a free reference σ pooled across a DA±8 window. The pooled σ
    # carries BETWEEN-site variance, so the ratio was apples-to-oranges: it drove
    # the slope to its 2.0 cap and manufactured a Boston Globe OU of +31.7 when
    # the highest OU ever observed in 4,896 master rows is +25.4.
    #
    # The real mismatch is the BAR, not the page. DA is measured across the whole
    # domain — bostonglobe.com is DA 91 on the strength of free news — while the
    # recipe sits behind the wall. So we hold a gated page to an expectations bar
    # set by an ungated domain. Fix the bar: discount DA, leave PA alone.
    #
    # The discount is a JUDGMENT and is stored as one — never overwriting
    # `domain_authority`, and always beside the method id and the inputs that
    # produced it, so a later method change can't silently re-mean old rows.
    "paywall_da_discount_pct": "REAL",   # % haircut applied to measured DA
    "paywall_da_adjusted": "REAL",       # the resulting DA (derived, for display)
    "paywall_adj_method": "TEXT",        # formula id, e.g. 'pa_gap_v1'
    "paywall_adj_inputs": "TEXT",        # JSON: every input behind the number
    "paywall_adj_n": "INTEGER",          # sample size (thin => low confidence)
    "paywall_adj_at": "TEXT",            # when computed (ISO)
    # WHO set the discount. 'measured' = computed by the calibration job and
    # owned by it; 'manual' = a curator disagreed with the computed number and
    # set it by hand. The job REFUSES to overwrite a manual row — without this
    # marker a hand-set value would survive exactly until the next scheduled
    # run and then vanish with no trace, which is worse than not allowing the
    # override at all.
    "paywall_adj_source": "TEXT",        # 'measured' | 'manual'
    # WHY a flagged publisher has no discount. Written for EVERY flagged
    # publisher on every run, not just the adjusted ones: 'no adjustment' has
    # four distinct causes (not starved / too few rows / gap inside the noise /
    # never harvested) and they call for different actions. Without this they
    # are indistinguishable from a publisher nothing ever looked at.
    "paywall_adj_status": "TEXT",        # adjusted | inconclusive | low_confidence | no_rows | no_penalty | no_free_reference | manual
    "paywall_adj_note": "TEXT",          # one-line human-readable reason
    # The publisher's recipe URL path segment (e.g. 'recipes', 'recipe', 'cooking').
    # NOT assumed — detected per publisher (collections_lib.detect_recipe_path) and
    # stored here, curator-overridable. '' = not yet detected.
    "recipe_path": "TEXT NOT NULL DEFAULT ''",
    # VERBATIM Google query for the publisher harvest (e.g. 'site:bostonglobe.com
    # recipe'). When set, it's run as-is via SerpAPI and OVERRIDES recipe_path — the
    # curator owns the Google syntax. '' = fall back to recipe_path detection.
    "serp_query": "TEXT NOT NULL DEFAULT ''",
    # 1 = this publisher has a mechanical way to enumerate recipes (refresh runs).
    # 0 = no mechanical access (no clean index / JS-only / hard paywall) → refresh
    # skips it so it doesn't pollute the list. Curator-set.
    "harvestable": "INTEGER NOT NULL DEFAULT 1",
    # SERP search depth on refresh: how many ~10-result pages to fetch (= discover_n
    # /10). More pages = more candidates + (Scale SERP) more credits + slower when
    # the recipe-check fetches each. Default 4 (~40 candidates).
    "search_pages": "INTEGER NOT NULL DEFAULT 4",
    # Discovery source for the publisher harvest: 'serp' (Google site: search) or
    # 'backlinks_file' (local SEMrush export, ranked by referring domains — the better
    # method for big sites with NO clean recipe subdir, where site: scatters and most
    # candidates are rejects). Curator-set; PERSISTED so the choice sticks across edits
    # / reloads (was previously read only at refresh time and lost). Default 'serp'.
    "harvest_source": "TEXT NOT NULL DEFAULT 'backlinks_file'",  # SEMrush export is the default pick (curator 2026-09-11); existing DBs keep the old column default, so create_domain sets it explicitly
    # SEMrush Rank — global ordinal by organic search TRAFFIC (rank 1 = most
    # traffic), looked up from the semrush_ranks reference table (see
    # input/pipeline/semrush_ranks.py). An independent traffic-authority signal
    # alongside DA/PA. NULL when the domain isn't in the (top-N, per-region) file.
    # Stamped at create + by refresh_all_semrush_ranks; NOT hand-edited (managed,
    # like the recipe counts) → kept out of EDITABLE_FIELDS. The corpus-relative
    # "rank the rank" is DERIVED, never stored (adding one domain reshuffles all).
    "semrush_rank": "INTEGER",
    "semrush_rank_at": "TEXT",   # when the rank was last stamped (ISO)
    # HOME-MARKET TRAFFIC (curator 12-04). semrush_rank above is the US file's; a
    # Greek publisher is absent from it, or ranked on the wrong country. These are
    # Semrush's figures in the publisher's OWN database (market = 'gr', 'us', …):
    # monthly Google visits to the whole site, keywords it ranks for, its rank in
    # that country. Copied from the semrush_ranks reference rows of that region by
    # stamp_market_traffic. Not compared with semrush_rank (different countries).
    "market_db": "TEXT",
    "market_traffic": "INTEGER",
    "market_keywords": "INTEGER",
    "market_rank": "INTEGER",
    "market_traffic_at": "TEXT",
}

# Harvest scheduling — the SEMrush human-workflow loop (docs/semrush-harvest-
# scheduling.md). A "harvest" of a domain is the semi-automated SEMrush export:
# the system tells the curator WHICH domains are due, hands them a one-click deep-
# link into SEMrush, they press Run + Save the export to Downloads / the export
# folder, the domain's Refresh reads it directly by its `{domain}` filename prefix
# (backlinks_file pipeline), and on success we stamp `last_harvested_at` → the derived
# `next_harvest_at` rolls forward → the row drops off the "Due today" worklist.
# All on the domain row — NO separate task table (per the curator: "just a
# different view of the data incl. the scheduling stuff in the domain record").
_SCHEDULE_COLUMNS = {
    # When this domain's recipes were last successfully (re)harvested (ISO). NULL =
    # never harvested → "new" on the worklist. MANAGED (stamped by mark_harvested on
    # a successful backlinks_file ingest), not hand-edited.
    "last_harvested_at": "TEXT",
    # Per-domain refresh cadence in days (default ~quarterly). next_harvest_at =
    # last_harvested_at + this. Curator-overridable, like search_pages.
    "harvest_ttl_days": "INTEGER NOT NULL DEFAULT 90",
    # The editable one-click deep-link that opens SEMrush at THIS domain's Indexed-
    # Pages report (subfolder filter pre-applied) — the hotlink the curator clicks
    # from the worklist, then just presses Run + Export. '' = not captured yet (the
    # worklist still lists the domain; the link is just absent). Curator-owned, like
    # serp_query, so a SEMrush URL re-skin is a per-row field edit, not a code change.
    "semrush_report_url": "TEXT NOT NULL DEFAULT ''",
    # OPTIONAL per-domain override folder for THIS domain's SEMrush export. Blank =
    # use the configured inbox folder (system_config.semrush_inbox_dir → Downloads).
    # The harvest reads the file DIRECTLY from here — no copy into input/.
    "backlinks_dir": "TEXT NOT NULL DEFAULT ''",
    # OPTIONAL per-domain EXCLUSIONARY section words (comma/space-separated, e.g.
    # "restaurant chef news holiday event jobs"). A URL whose path has a SECTION matching
    # one is skipped outright — this site's taxonomy says it's not a recipe — overriding
    # any incidental food word (/restaurant/coppa/). PER-DOMAIN, never global. See
    # url_word_lists.url_excluded_by_domain.
    "exclude_words": "TEXT NOT NULL DEFAULT ''",
}

_RENDER_COLUMNS = {
    # JS-rendered publisher hint. 1 = the article body is injected client-side, so a
    # static (render=False) fetch sees only the nav shell and the is-recipe verify
    # under-scores real recipes (Boston Globe). When set, the harvest fetches this
    # domain with a real browser (unblocker render=True) up front instead of paying a
    # wasted plain pass first. AUTO-LEARNED: the harvest sets it the first time a
    # render-escalation rescues a recipe here; also curator-editable. Needs an
    # unblocker-capable fetch_strategy + BYOK creds to take effect.
    "render_required": "INTEGER NOT NULL DEFAULT 0",
    # When render_required was last auto-learned by a render-escalation (ISO). MANAGED.
    "render_learned_at": "TEXT",
    # Harvest MODE persistence: 1 = the curator's default for this domain is the
    # "Curate · score & pick" mode (score every candidate URL-only, select nothing,
    # skip auto-extract). It's what distinguishes Curate from Blocked (both use
    # fetch_strategy=unblocker), so without persisting it the Curate choice was lost
    # on save. Editable via the harvest-mode picker; the form's Save now stores it.
    "score_only": "INTEGER NOT NULL DEFAULT 0",
    # CURATED: skip the direct fetch, paid unblocker first, then Wayback.
    "paid_first": "INTEGER NOT NULL DEFAULT 0",
    # CURATED: AVERAGE seconds to wait between page requests on a harvest; each
    # pause is random between 0.5x and 1.5x of it. 0 = none.
    "fetch_wait_seconds": "REAL NOT NULL DEFAULT 0",
}

# Editorial provenance the curator can set (optional). cuisine_focus already lives in
# the base CREATE; ethnicity (cultural origin) is added here so PRE-EXISTING DBs migrate.
_EDITORIAL_COLUMNS = {
    "ethnicity": "TEXT",
    # CANDIDATE (2026-11-30). 1 = the row was minted by refresh_poor_publisher_flags
    # for a host nobody curated: it exists to hold the poor-publisher flag, not as
    # a publisher. Such rows had been landing in the domain list looking like
    # publishers awaiting a harvest (45 arrived on 11-28/29 alone). A candidate is
    # left OUT of list_domains by default, so it is in no sort, no worklist and no
    # rank; the domains page shows candidates only in their own view, where the
    # curator promotes one (candidate = 0, harvestable = 1) or leaves it.
    "candidate": "INTEGER NOT NULL DEFAULT 0",
    # LEARNED WAIT (2026-11-30). When a harvest's burst of direct fetches gets the
    # host to answer 403, the fetcher derives a wait between pages and stores it
    # in fetch_wait_seconds (only where that was 0), with HOW it was derived here:
    # the method id, its inputs as JSON, and when. A value the curator typed has
    # no method. See to_markdown/fetch.py, _learn_pace.
    "fetch_wait_method": "TEXT NOT NULL DEFAULT ''",
    "fetch_wait_inputs": "TEXT NOT NULL DEFAULT ''",
    "fetch_wait_learned_at": "TEXT",
}

# Deep-enrich fields (Moz V3 FACTS + LLM-research STORY). The short `story` stays a
# 1-2 sentence blurb; `profile` is the long researched bio. `brand_authority` /
# `referring_domains` come from Moz V3 (input/pipeline/moz_v3.py); `ranking_keywords`
# is a JSON list [{keyword, volume, rank}] of what the publisher ranks for (grounds the
# LLM story in what they're genuinely authoritative on). See extract/domain_enrich.py
# deep_enrich_domain + project_domain_master.
_ENRICH_COLUMNS = {
    # TRUST EXTRACTION: this publisher embeds real recipes in an unconventional structure
    # (no "Ingredients" header, in article prose — e.g. Boston Globe) that the cheap
    # is-recipe gate + LLM cascade wrongly drop, but the full EXTRACTOR decodes fine. When
    # 1, the harvest KEEPS this domain's candidates past the structure gate AND the cascade
    # poor_quality/not_recipe CATCH, so they reach the extractor. Safe when paired with a
    # SEMrush URL filter (pre-narrows to recipe URLs). See build_query_batch + isrecipe_cascade.
    "trust_extraction": "INTEGER NOT NULL DEFAULT 0",
    "profile": "TEXT NOT NULL DEFAULT ''",
    "brand_authority": "INTEGER",
    "referring_domains": "INTEGER",
    "ranking_keywords": "TEXT NOT NULL DEFAULT ''",   # JSON list
    # Demand-ranked "best known for" phrases (JSON list of strings) — the deep
    # enrich distills the ranking-keyword pills into what the site is genuinely
    # best known for. Planned: its own embedding in recipe space (see memory
    # project_domain_known_for) so recipe commentary can cite the site's identity.
    "known_for": "TEXT NOT NULL DEFAULT ''",
    "enriched_at": "TEXT",                            # when deep-enrich last ran (ISO)
}

# SEMrush deep-link builder fields (per-domain) — used to GENERATE the Top-Pages /
# Organic-Pages report URL with an Advanced Filter, so the exported page list is
# PRE-FILTERED (e.g. keyword containing "Recipe") before it ever reaches our own
# filters. The report is the ORGANIC pages view (what a domain ranks for in organic
# search — excludes paid/promoted); toppages is an alias of organic/pages (same data).
#
# REMOVED 2026-08-12: the six advanced-filter columns (semrush_db,
# semrush_search_type, semrush_filter_{word,field,include,criterion}) that fed the
# URL generator. They existed to build SEMrush's Advanced Filter from per-domain
# config, and the generator re-derived semrush_report_url on every read — which
# silently reverted any hand-built link. The workflow is now two modes: take the
# seeded default, or paste a URL built in the SEMrush UI. See
# seed_semrush_pages_url for the full argument.
_SEMRUSH_FILTER_COLUMNS = {
    # ── OBTAINABILITY (R3, 2026-08-13) ───────────────────────────────────────
    # The axis `paywall` could not express. Measured 2026-08-13:
    # cooking.nytimes.com and 177milkstreet.com carry IDENTICAL flags
    # (paywall=1, unblocker, render_required=1) and cost 1.1 vs 54 unblocker
    # calls per saved recipe. `paywall` is a BUSINESS fact — is this publisher
    # gated. Whether we can actually obtain the recipe is a TECHNICAL fact, it
    # is orthogonal, and it is the one that should drive spending.
    #
    # MEASURED, never curated: set from run outcomes, so ATK and Milk Street
    # differ by evidence rather than by a hand-written special case. A per-domain
    # exception drifts; a measured capability maintains itself.
    #
    # 'never' gates FETCHING ONLY, never membership — the publisher keeps its
    # DA/PA and stays scoreable, rankable and linkable. We stop trying to hold
    # its recipes; we do not stop pointing at them.
    # unknown|direct|wayback|unblocker|unblocker_render|never
    # `wayback` means the LIVE page is unreachable and only the archive worked —
    # a materially different state from `direct`, because the content is a dated
    # snapshot and any URL without one is lost outright. It was previously
    # recorded as `direct`, since the verdict came from the CONFIGURED fetch flag
    # rather than the transport actually used.
    "content_obtainable": "TEXT NOT NULL DEFAULT 'unknown'",
    "obtainable_at": "TEXT",           # when last determined (ISO)
    "obtainable_n": "INTEGER",         # saves behind a positive verdict
    "obtainable_tried": "INTEGER",     # attempts behind it — n/tried is the YIELD
    "obtainable_streak": "INTEGER NOT NULL DEFAULT 0",  # consecutive runs that saved NOTHING
    # MEASURED by the acquisition ledger (input/pipeline/acquisition.py,
    # 2026-09-10): the technique that last obtained one of this publisher's
    # pages, and when. Shown on the domain form and the extract record so a
    # curator sees HOW a site is being read, not just whether. Phase 4 adds
    # the learned per-domain policy beside it.
    "acquire_last_technique": "TEXT",
    "acquire_last_at": "TEXT",
    # R4. CURATED, unlike the measured columns above — it is a decision ("stop
    # paying to find out") that the measurement informs but does not make. The
    # harvest still discovers, scores and ranks; only the paid content fetch is
    # skipped, and ingestion routes to the curator's signed-in browser.
    "human_capture_only": "INTEGER NOT NULL DEFAULT 0",
    # CURATED. 1 = an AGGREGATOR: its recipe pages are thin wrappers pointing
    # at the real publisher (punchfork.com, job 1911, 2026-09-10: 13 render
    # credits for pages that never carry directions, five "recipes" whose
    # single step read "See full directions at…", and one of them ADOPTED the
    # Allrecipes master row by URL and overwrote the real recipe). Shut down
    # at every door: no ingesting refresh, dropped from dish harvests before
    # any fetch, and a save from its pages is refused. Its value is the
    # pointer to the real publisher — following those is a later build.
    "aggregator": "INTEGER NOT NULL DEFAULT 0",
    # CURATED. 1 = the domain's authority is earned by non-recipe content, so its
    # recipe pages are judged against a bar they did not build. Widens the
    # pa_gap_v1 calibration beyond gated publishers — same fault, different cause.
    # See the EDITABLE_FIELDS entry for why this cannot be inferred.
    "mixed_media": "INTEGER NOT NULL DEFAULT 0",
    # VESTIGIAL LATCH, kept deliberately and pinned to 1 on every row. Nothing
    # regenerates semrush_report_url any more, so this flag no longer decides
    # anything — it stays as a belt-and-braces guard in case a generation path
    # survived the removal, and so a re-introduced generator would find every
    # existing row already opted out. Drop it once that confidence is earned.
    "semrush_url_uncoupled": "INTEGER NOT NULL DEFAULT 1",
}

# Poor-publisher signal (2026-07-08). The is-recipe LLM cascade tags harvest pages
# recipe|not_recipe|poor_quality; a domain whose pages are repeatedly poor_quality
# (a messy source we can't extract cleanly) is a POOR PUBLISHER. We roll the cascade
# verdicts up per domain (from training.db) and, past a sample+fraction threshold,
# flag it here so the harvest STOPS paying the per-page LLM cascade for its pages and
# the curator can review it. MANAGED (recomputed by refresh_poor_publisher_flags), not
# hand-edited → kept out of EDITABLE_FIELDS.
# Where a domain record CAME FROM when it was not hand-entered or harvest-
# discovered: a discovery list we borrowed (first use 2026-09-10: the 59 DA>=50
# publishers on punchfork.com/publishers). Free text naming the source, so the
# list can show "discovered via …" as an orange dot and the curator can judge
# the batch as a batch. Blank = the ordinary case.
_DISCOVERY_COLUMNS = {
    "discovery_source": "TEXT",
}

_QUALITY_COLUMNS = {
    "poor_quality_flag": "INTEGER NOT NULL DEFAULT 0",   # 1 = flagged poor publisher
    "poor_quality_rate": "REAL",                         # fraction of poor_quality verdicts
    "poor_quality_samples": "INTEGER",                   # cascade-classified pages behind it
    "poor_quality_flagged_at": "TEXT",                   # when last (re)computed (ISO)
}


# MEASURED by the harvest pre-flight (preflight_domain, 2026-09-11): is the
# publisher still there at all? 'parked' = a registrar/ad lander answers every
# path (the domain expired); 'unreachable' = DNS/connection failure; 'ok' = a
# real page came back; 'blocked' = a bot wall on the homepage (the ladder's
# job, not a death). aprettylifeinthesuburbs.com (job 1941) spent 44 unblocker
# units on a lander before anyone looked — the check runs BEFORE any paid fetch.
_SITE_STATUS_COLUMNS = {
    "site_status": "TEXT",
    "site_checked_at": "TEXT",
    "site_check_detail": "TEXT",
}


def ensure_domains_table(conn: db_lib.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS domains (
            domain              TEXT PRIMARY KEY,
            root_domain         TEXT NOT NULL DEFAULT '',
            display_name        TEXT NOT NULL DEFAULT '',
            story               TEXT,
            logo_url            TEXT,
            country             TEXT,
            language            TEXT,
            cuisine_focus       TEXT,
            ethnicity           TEXT,
            fetch_strategy      TEXT NOT NULL DEFAULT 'plain',
            extract_notes       TEXT,
            allowed             INTEGER NOT NULL DEFAULT 1,
            domain_authority    REAL,
            da_last_scored      TEXT,
            notes               TEXT,
            master_recipe_count INTEGER NOT NULL DEFAULT 0,
            user_recipe_count   INTEGER NOT NULL DEFAULT 0,
            counts_updated_at   TEXT,
            created_at          TEXT NOT NULL DEFAULT '',
            updated_at          TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # Migrate pre-existing tables that lack the count columns.
    have = {r[1] for r in conn.execute("PRAGMA table_info(domains)")}
    for col, decl in _COUNT_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    # Paywall PA-calibration (2026-06-16): premium/gated publishers earn far less
    # PAGE authority than free sites at the same DA, so OU penalizes them unfairly.
    # We store a per-publisher shift-and-scale calibration so the scorer can remap
    # their PA to a free-equivalent. `paywall=1` flags a gated premium publisher;
    # pa_cal_* are this publisher's own PA mean/std/n; pa_cal_free_* are the matched-
    # DA free reference at calibration time. SUPERSEDED — see paywall_da_* above.
    # NOTE (2026-08-12): the pa_cal_* half of this block is SUPERSEDED by the
    # paywall_da_* columns in the same dict — see the comment there. The old
    # columns stay readable so historic calibrations remain inspectable.
    for col, decl in _PAYWALL_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    # Harvest-scheduling columns (the SEMrush human-workflow loop).
    for col, decl in _SCHEDULE_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _RENDER_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _EDITORIAL_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _ENRICH_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _SEMRUSH_FILTER_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _QUALITY_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _SITE_STATUS_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    for col, decl in _DISCOVERY_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE domains ADD COLUMN {col} {decl}")
    # Candidate-filter rule (docs/candidate-filters.md, built 2026-09-01):
    # the ONE per-domain pre-fetch surface. On first migration, port the two
    # legacy per-domain mechanisms into it as curator-authored conditions —
    # recipe_path (13 domains) becomes a keep, exclude_words (1) becomes
    # drops — so their intent survives in the surface that replaces them.
    if "candidate_filter" not in have:
        conn.execute("ALTER TABLE domains ADD COLUMN candidate_filter TEXT NOT NULL DEFAULT ''")
        ported = 0
        for host, rp, ew in conn.execute(
                "SELECT domain, recipe_path, exclude_words FROM domains "
                "WHERE COALESCE(recipe_path,'') != '' OR COALESCE(exclude_words,'') != ''"):
            rule = {"keep": [], "drop": []}
            seg = (rp or "").strip().strip("/").split("/")[0]
            if seg:
                rule["keep"].append({"field": "url_path", "criterion": "starts with",
                                     "value": f"/{seg}", "author": "curator"})
            for w in (ew or "").replace(",", " ").split():
                rule["drop"].append({"field": "url_path", "criterion": "containing",
                                     "value": f"/{w.strip().strip('/')}", "author": "curator"})
            if rule["keep"] or rule["drop"]:
                conn.execute("UPDATE domains SET candidate_filter = ? WHERE domain = ?",
                             (json.dumps(rule), host))
                ported += 1
        if ported:
            print(f"[DOMAINS] candidate_filter: ported {ported} legacy recipe_path/"
                  f"exclude_words rule(s) as curator-authored conditions")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_domains_root ON domains(root_domain)"
    )
    conn.commit()


def set_paywall_calibration(conn, domain, *, da=None, pa_mean, pa_std, pa_n,
                            free_mean, free_std, paywall=True):
    """Store/refresh a premium publisher's PA-calibration on its domains row
    (creating a minimal row if absent). Recomputed by the harvester; read by the
    scorer to remap gated PA to free-equivalent."""
    ensure_domains_table(conn)
    host = _canon_host(domain)
    now = _now()
    if not domain_exists(conn, host):
        conn.execute(
            "INSERT INTO domains (domain, root_domain, created_at, updated_at) VALUES (?,?,?,?)",
            (host, root_domain(host) or host, now, now),
        )
    sets = ["paywall = ?", "pa_cal_mean = ?", "pa_cal_std = ?", "pa_cal_n = ?",
            "pa_cal_free_mean = ?", "pa_cal_free_std = ?", "pa_cal_at = ?", "updated_at = ?"]
    params = [1 if paywall else 0, pa_mean, pa_std, pa_n, free_mean, free_std, now, now]
    if da is not None:
        sets.append("domain_authority = ?"); params.append(da)
    params.append(host)
    conn.execute(f"UPDATE domains SET {', '.join(sets)} WHERE domain = ?", params)
    conn.commit()


def get_paywall_calibrations(conn=None, db_path: str = _DEFAULT_DB) -> list:
    """Flagged premium publishers with a usable calibration — for the scorer AND
    the batch winner-selector. Returns dicts {domain, da, pa_mean, pa_std,
    free_mean, free_std}; only rows with a positive pa_cal_std (a real spread to
    scale against) and a solid sample (n>=15). Pass a `conn`, or omit it to open
    `db_path` (lets build_query_batch read it connection-free)."""
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        if own:
            ensure_domains_table(conn)
        rows = conn.execute(
            "SELECT domain, domain_authority, pa_cal_mean, pa_cal_std, "
            "pa_cal_free_mean, pa_cal_free_std FROM domains "
            "WHERE paywall = 1 AND pa_cal_mean IS NOT NULL AND pa_cal_std > 0 "
            "AND pa_cal_free_mean IS NOT NULL AND pa_cal_free_std IS NOT NULL "
            # Ignore thin/unreliable calibrations (e.g. a publisher with too few
            # discovered recipe pages) so the remap only fires on solid samples.
            "AND COALESCE(pa_cal_n, 0) >= 15"
        ).fetchall()
        return [{"domain": r[0], "da": r[1], "pa_mean": r[2], "pa_std": r[3],
                 "free_mean": r[4], "free_std": r[5]} for r in rows]
    except Exception:
        return []
    finally:
        if own:
            try:
                conn.close()
            except Exception:
                pass


def set_paywall_da_adjustment(conn, domain, *, discount_pct, da_adjusted,
                              method, inputs, n, note=None):
    """Persist a publisher's DA haircut TOGETHER with the method and inputs that
    produced it. `domain_authority` (the Moz measurement) is deliberately not
    touched: the measured DA is a fact, the discount is our judgment about how
    much of that domain-wide authority the gated section actually inherits, and
    the two must stay separately readable."""
    ensure_domains_table(conn)
    host = _canon_host(domain)
    now = _now()
    if not domain_exists(conn, host):
        conn.execute(
            "INSERT INTO domains (domain, root_domain, created_at, updated_at) VALUES (?,?,?,?)",
            (host, root_domain(host) or host, now, now),
        )
    conn.execute(
        "UPDATE domains SET paywall_da_discount_pct = ?, paywall_da_adjusted = ?, "
        "paywall_adj_method = ?, paywall_adj_inputs = ?, paywall_adj_n = ?, "
        "paywall_adj_source = 'measured', paywall_adj_status = 'adjusted', "
        "paywall_adj_note = ?, paywall_adj_at = ?, updated_at = ? WHERE domain = ?",
        (discount_pct, da_adjusted, method, json.dumps(inputs, sort_keys=True),
         n, note, now, now, host),
    )
    conn.commit()


def clear_paywall_da_adjustment(conn, domain, *, status=None, note=None, n=None) -> None:
    """Drop a publisher's DA adjustment (the paywall flag was wrong, or the
    evidence no longer supports a haircut). Clears to NULL, not 0 — an absent
    adjustment must not read as 'measured, and it came out zero'.

    `status`/`note` record WHY there is no adjustment, so 'not starved',
    'too few rows', 'inside the noise' and 'never harvested' stay tellable
    apart on the domain record instead of all rendering as a blank field."""
    ensure_domains_table(conn)
    conn.execute(
        "UPDATE domains SET paywall_da_discount_pct = NULL, paywall_da_adjusted = NULL, "
        "paywall_adj_method = NULL, paywall_adj_inputs = NULL, paywall_adj_n = ?, "
        "paywall_adj_source = ?, paywall_adj_status = ?, paywall_adj_note = ?, "
        "paywall_adj_at = ?, updated_at = ? WHERE domain = ?",
        (n, "measured" if status else None, status, note, _now(), _now(),
         _canon_host(domain)),
    )
    conn.commit()


# How many consecutive zero-save runs before we stop fetching a publisher. Two,
# not one: a single bad run is a bad export, an outage, or a site change. Two in
# a row is a property of the publisher.
OBTAINABLE_FAIL_STREAK = 2


def record_acquisition_outcome(conn, domain: str, *, attempted: int, saved: int,
                               method: str) -> dict:
    """Learn whether this publisher's recipes can actually be obtained, from what
    a run just did. Called once per publisher refresh.

    `method` is how the run fetched ('direct' | 'unblocker' | 'unblocker_render').
    A save PROVES obtainability by that method. A run that attempted real
    extractions and saved NOTHING is evidence against; `OBTAINABLE_FAIL_STREAK`
    consecutive such runs marks the domain `never`.

    Deliberately asymmetric: one success clears the streak instantly, because
    obtainability is proven by a single existence case, while impossibility can
    only ever be inferred from repetition. Cheaper to re-try a recovered
    publisher than to permanently write off a working one.
    """
    ensure_domains_table(conn)
    host = _canon_host(domain)
    # Create a minimal row if absent, mirroring set_paywall_da_adjustment. Without
    # this the UPDATE below silently matches zero rows and the fail streak never
    # advances — the verdict would reset on every run and `never` could never be
    # reached. (Caught by the state-machine test, where two zero-save runs both
    # reported streak=1.)
    now0 = _now()
    if not domain_exists(conn, host):
        conn.execute(
            "INSERT INTO domains (domain, root_domain, created_at, updated_at) VALUES (?,?,?,?)",
            (host, root_domain(host) or host, now0, now0))
        conn.commit()
    row = get_domain(conn, host) or {}
    prev = (row.get("content_obtainable") or "unknown").lower()
    streak = int(row.get("obtainable_streak") or 0)
    now = _now()

    if saved > 0:
        verdict, streak = (method or "unknown"), 0
        pct = (100.0 * saved / attempted) if attempted else 0.0
        # YIELD, not just the verdict. One save proves obtainability, so a
        # publisher that yields 1 of 17 reads "obtainable" — technically true and
        # practically useless. 177milkstreet did exactly that at 54 unblocker
        # calls per save. Recording saved/tried lets the record say "works, badly"
        # instead of forcing that into a binary it does not fit, and leaves the
        # write-off decision with a human who can see the number.
        note = f"{saved} of {attempted} extracted via {method} ({pct:.0f}% yield)"
    elif attempted <= 0:
        # Nothing was even tried (score-only, or everything cut before extract).
        # Not evidence either way — leave the verdict and the streak alone.
        return {"domain": host, "content_obtainable": prev, "streak": streak,
                "changed": False, "note": "no extraction attempted"}
    else:
        streak += 1
        verdict = "never" if streak >= OBTAINABLE_FAIL_STREAK else prev
        note = (f"0 of {attempted} extracted (streak {streak}/{OBTAINABLE_FAIL_STREAK})")

    conn.execute(
        "UPDATE domains SET content_obtainable = ?, obtainable_at = ?, "
        "obtainable_n = ?, obtainable_tried = ?, obtainable_streak = ?, "
        "updated_at = ? WHERE domain = ?",
        (verdict, now,
         saved if saved > 0 else row.get("obtainable_n"),
         attempted if saved > 0 else row.get("obtainable_tried"),
         streak, now, host))
    conn.commit()
    return {"domain": host, "content_obtainable": verdict, "streak": streak,
            "saved": saved, "tried": attempted,
            "changed": verdict != prev, "note": note}


def content_obtainable(conn, domain: str) -> str:
    """'unknown' | a working method | 'never'. Read before spending on fetches."""
    try:
        row = conn.execute("SELECT content_obtainable FROM domains WHERE domain = ?",
                           (_canon_host(domain),)).fetchone()
    except Exception:
        return "unknown"
    return ((row[0] if row else None) or "unknown").lower()


def human_capture_only(conn, domain: str) -> bool:
    """R4 — is this publisher's recipe BODY unobtainable by the server at any price?

    True means: discover, score and rank its URLs as normal, but never spend a
    fetch trying to ingest one. 177milkstreet returns title, hero, headnote and
    then "To access this recipe, you need to be a member" — measured yield 1 of 9
    (11%), and the one that worked had its method above the paywall.

    Checked at the two places money is spent: the harvest's winner-extract loop
    and /domains/<d>/process-selected. Falls OPEN (False) on any error — a
    lookup failure must not silently stop a publisher being harvested.
    """
    try:
        row = conn.execute("SELECT human_capture_only FROM domains WHERE domain = ?",
                           (_canon_host(domain),)).fetchone()
    except Exception:
        return False
    return bool(row and row[0])


# Longest hint we will paste into an extraction prompt. Generous enough for real
# publisher guidance, short enough that a field someone pasted an essay (or a
# whole page) into cannot quietly dominate the system prompt.
EXTRACT_HINT_MAX_CHARS = 1200

# A hint that is only a URL is not guidance — `extract_notes` has been used as a
# scratchpad (cooking.nytimes.com holds a pasted SEMrush link), and pasting that
# into an extraction prompt would be worse than sending nothing.
_URLISH_RE = re.compile(r"^\s*<?https?://\S+>?\s*$", re.IGNORECASE)


def extract_hint_for_url(url_or_host: str, db_path: str = _DEFAULT_DB) -> str:
    """Publisher-specific extraction guidance for this URL, or '' when none.

    `extract_notes` has existed since the table was created, is described in this
    module's own header as "capture hints for the harvest", is editable in the
    domain form — and until now was read by NOTHING. This is the read side.

    The text goes into the extraction system prompt as publisher context. It is
    prose written by the curator for the model, deliberately not a mini-language:
    the same free-text-hint shape the review extractors already use per source
    ([[project_review_extractor_variants]]).

    Resolves by walking UP the host labels, because `domains` is keyed at
    full-host grain while a recipe URL may sit on a subdomain — the same walk
    `adjustment_for_url` does, and the reason an equality check silently matched
    0 of NYT's rows.

    Never raises: a hint is an enhancement, and a lookup failure must not stop an
    extraction that would otherwise succeed.
    """
    try:
        host = _canon_host(url_or_host)
        if not host:
            return ""
        labels = host.split(".")
        candidates = [".".join(labels[i:]) for i in range(max(1, len(labels) - 1))]
        # db_connect, not sqlite3: on Postgres the hint must come from the live
        # domains table, not the frozen recipes.db file.
        with db_connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as conn:
            for cand in candidates:
                row = conn.execute(
                    "SELECT extract_notes FROM domains WHERE domain = ?", (cand,)
                ).fetchone()
                note = (row[0] or "").strip() if row else ""
                if not note or _URLISH_RE.match(note):
                    continue
                return note[:EXTRACT_HINT_MAX_CHARS]
    except Exception:
        return ""
    return ""


def paywall_adjustment_is_manual(conn, domain) -> bool:
    """True when a curator owns this publisher's discount. The calibration job
    checks this before writing: a hand-set value that the next scheduled run
    silently reverts is worse than no override at all."""
    try:
        row = conn.execute(
            "SELECT paywall_adj_source FROM domains WHERE domain = ?",
            (_canon_host(domain),)).fetchone()
    except Exception:
        return False
    return bool(row and (row[0] or "").lower() == "manual")


def get_paywall_da_adjustments(conn=None, db_path: str = _DEFAULT_DB) -> dict:
    """{host: {discount_pct, da_adjusted, method, n, inputs}} for every publisher
    carrying a DA adjustment. Keyed by the domains row's own FULL-HOST key, which
    is what `adjustment_for_url` resolves against."""
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        if own:
            ensure_domains_table(conn)
        rows = conn.execute(
            "SELECT domain, paywall_da_discount_pct, paywall_da_adjusted, "
            "paywall_adj_method, paywall_adj_n, paywall_adj_inputs FROM domains "
            "WHERE paywall_da_discount_pct IS NOT NULL AND paywall_da_discount_pct > 0"
        ).fetchall()
        out = {}
        for r in rows:
            try:
                inputs = json.loads(r[5]) if r[5] else {}
            except Exception:
                inputs = {}
            out[r[0]] = {"discount_pct": r[1], "da_adjusted": r[2],
                         "method": r[3], "n": r[4], "inputs": inputs}
        return out
    except Exception:
        return {}
    finally:
        if own:
            try:
                conn.close()
            except Exception:
                pass


def adjustment_for_url(url_or_host: str, adjustments: dict) -> Optional[dict]:
    """Resolve a URL (or host) to its publisher adjustment, walking UP the label
    chain: cooking.nytimes.com → nytimes.com → com, first match wins.

    Why not a plain equality check on `_scoring.rootDomain`: that field holds the
    APEX ('nytimes.com') while `domains` is canonical at FULL-HOST grain
    ('cooking.nytimes.com'), and there is no domains row for the apex. Measured
    2026-08-12, that grain mismatch meant the paywall flag on cooking.nytimes.com
    matched exactly 0 of its 89 master rows — the adjustment would have silently
    no-opped for every subdomain publisher. So resolve from the URL's real host,
    which is the fact, rather than from the derived apex.
    """
    if not adjustments:
        return None
    host = _canon_host(url_or_host)
    if not host:
        return None
    labels = host.split(".")
    for i in range(len(labels) - 1):
        hit = adjustments.get(".".join(labels[i:]))
        if hit:
            return hit
    return None


def seed_domains(conn: db_lib.Connection) -> int:
    """One-time bootstrap from the shipped JSON name map. INSERT OR IGNORE so
    curator edits to the table are never clobbered on a later boot (same as
    the chapters seed). Returns the number of rows inserted."""
    ensure_domains_table(conn)
    try:
        with open(_SEED_PATH, encoding="utf-8") as f:
            seed = json.load(f)
    except Exception:
        return 0
    now = _now()
    inserted = 0
    for raw_host, name in seed.items():
        host = _canon_host(raw_host)
        if not host:
            continue
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO domains
                (domain, root_domain, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (host, root_domain(host) or host, name, now, now),
        )
        inserted += cur.rowcount or 0
    conn.commit()
    invalidate_cache()
    return inserted


# --- Harvest scheduling (the SEMrush human-workflow worklist) -----------------
# A domain is part of the SEMrush manual flow when its discovery source is the
# backlinks file OR it carries a captured SEMrush report URL. For those, we derive
# the schedule on read (never stored — adding a domain or editing a TTL can't leave
# it stale, exactly like bcc_rank and the dish next_run_at).

def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def semrush_pages_base_url() -> str:
    """Base SEMrush report URL the deep-link builder targets (params added in code, so
    NO `{domain}` here). Default = the Top-Pages / Organic-Pages report (organic-search
    demand; excludes paid). Config-overridable (system_config `semrush_pages_base_url`);
    e.g. flip to `.../analytics/organic/pages/` — same organic data, different path."""
    from input.pipeline import system_config
    return (system_config.get_setting(
        "semrush_pages_base_url",
        "https://www.semrush.com/analytics/toppages/") or "").strip()


def seed_semrush_pages_url(host: str) -> str:
    """The starting SEMrush Top-Pages link for a NEWLY created domain — written
    once, at create, and thereafter owned by the curator.

    Deliberately the simplest URL that works: db + host + searchType, no filter.
    The previous version built SEMrush's Advanced Filter from six per-domain
    columns, and that was a mistake in two ways. It could not express what the
    SEMrush UI can (multi-condition AND filters), so complex publishers —
    cooking.nytimes.com and the like — always ended up hand-built anyway. And it
    RE-DERIVED the URL on every read, so a hand-tuned link silently reverted:
    measured 2026-08-12, several rows carried `db=gr` while every row's
    `semrush_db` said `us`, meaning the generator rewrote those Greek reports to
    the US database each time the form displayed them.

    The workflow is therefore two modes and no third: take this default, or
    build the query in SEMrush and paste the URL in. Copy-paste already
    expresses everything the generator was trying to reach, at no risk of an
    undocumented filter code quietly filtering the wrong column.
    """
    from urllib.parse import urlencode
    host = (host or "").strip()
    base = semrush_pages_base_url()
    if not host or not base:
        return ""
    return base.split("?")[0] + "?" + urlencode(
        {"db": "us", "q": host, "searchType": "domain"})


def _derive_schedule(d: dict) -> None:
    """Stamp DERIVED harvest-schedule fields onto a domain dict in place:
      (semrush_report_url is NOT derived here any more — it is a stored,
       curator-owned value; see the note in the body.)
      - next_harvest_at : last_harvested_at's date + harvest_ttl_days (None if the
                          domain isn't SEMrush-managed; '' last → never)
      - harvest_status  : 'new' (never harvested) | 'due' (next <= today) | 'ok'
                          | None (not part of the SEMrush flow)
      - harvest_due     : bool — convenience for the worklist filter
    next_harvest is date-grain (the cadence is days); a missing/garbage timestamp
    reads as 'new' rather than raising."""
    # Worklist membership = the SEMrush backlinks-file flow ONLY. Deliberately NOT
    # keyed on semrush_report_url — that link exists for every domain, so keying on
    # it would put the whole corpus on the worklist.
    managed = d.get("harvest_source") == "backlinks_file"
    # semrush_report_url is NO LONGER derived here. It used to be regenerated on
    # every read from six per-domain filter columns, which meant a curator's
    # hand-built URL was silently overwritten by a worse one the moment the form
    # displayed it. It is now a plain stored value: seeded once at create
    # (seed_semrush_pages_url) and owned by the curator from then on. The 2026-08-12
    # migration materialized the last derived value into the column for all 322
    # rows, so nothing was lost when the generator went away.
    d["next_harvest_at"] = None
    d["harvest_status"] = None
    d["harvest_due"] = False
    if not managed:
        return
    last = (d.get("last_harvested_at") or "").strip()
    if not last:
        d["harvest_status"] = "new"
        d["harvest_due"] = True
        return
    try:
        ttl = int(d.get("harvest_ttl_days") or 90)
        nxt = (datetime.fromisoformat(last).date()
               + timedelta(days=ttl)).isoformat()
    except Exception:
        d["harvest_status"] = "new"
        d["harvest_due"] = True
        return
    d["next_harvest_at"] = nxt
    if nxt <= _today():
        d["harvest_status"] = "due"
        d["harvest_due"] = True
    else:
        d["harvest_status"] = "ok"


def mark_harvested(conn: db_lib.Connection, domain: str,
                   when: Optional[str] = None) -> None:
    """Stamp a successful harvest → resets the derived next_harvest_at and drops the
    domain off the worklist. Called by the publisher_refresh job on a successful
    backlinks_file ingest (covers BOTH the manual refresh button and the watched-
    inbox path). Best-effort; never raises into the job."""
    host = _canon_host(domain)
    try:
        ensure_domains_table(conn)
        conn.execute("UPDATE domains SET last_harvested_at = ? WHERE domain = ?",
                     (when or _now(), host))
        conn.commit()
        invalidate_cache()
    except Exception:
        pass


def preflight_domain(domain: str, conn: Optional[db_lib.Connection] = None,
                     *, timeout: int = 15) -> dict:
    """ONE free direct fetch of the homepage before a harvest spends anything.

    Returns {"status": 'ok'|'parked'|'unreachable'|'blocked', "detail": str,
             "dead": bool}. Stamps site_status / site_checked_at /
    site_check_detail on the row; a 'parked' verdict ALSO sets harvestable=0
    and appends a dated note (the curator's standing rule: a dead domain is not
    harvestable). Writes one acquisition-ledger row so the spend report sees
    the check. Never raises — a pre-flight failure must not stop a harvest;
    only a positive death verdict does (the CALLER aborts on `dead`)."""
    host = _canon_host(domain)
    status, detail = "ok", ""
    url = f"https://{host}/"
    try:
        from to_markdown.fetch import fetch_with_ua_fallback, parked_reason, blocked_reason
        # Fallbacks, in order, before a death verdict: the www. host (2026-12-01:
        # delallo.com's bare name refuses the TLS handshake on its BigCommerce host,
        # and its http:// redirects straight back to that, while www.delallo.com
        # answers 200; _canon_host strips www., so the bare name is all we had),
        # then bare http (some old blogs never got a certificate).
        resp, e1 = None, None
        for _try in (url, f"https://www.{host}/", f"http://{host}/"):
            try:
                resp, _ua = fetch_with_ua_fallback(_try, timeout=timeout)
                url = _try
                break
            except Exception as e:
                if e1 is None:
                    e1 = e
        if resp is None:
            resp = getattr(e1, "response", None)
            if resp is None:
                status, detail = "unreachable", f"{type(e1).__name__}: {str(e1)[:160]}"
        if status == "ok" and resp is not None:
            p = parked_reason(resp)
            if p:
                status, detail = "parked", p
            else:
                b = blocked_reason(resp)
                if b:
                    status, detail = "blocked", b
                else:
                    detail = f"{resp.status_code} {len(resp.text or '')} bytes"
        try:
            from input.pipeline import acquisition as _acq
            _acq.record(url, "direct", ok=(status == "ok"), rung=0,
                        reason="" if status == "ok" else detail,
                        status_code=getattr(resp, "status_code", None) if status != "unreachable" else None,
                        notes="preflight", stamp_domain=False)
        except Exception:
            pass
    except Exception as e:                                       # pragma: no cover
        detail = f"preflight skipped: {type(e).__name__}: {e}"
        print(f"[DOMAIN] {host}: {detail}")
        return {"status": "ok", "detail": detail, "dead": False}
    dead = status in ("parked", "unreachable")
    own = conn is None
    if own:
        conn = _connect(_DEFAULT_DB)
    try:
        ensure_domains_table(conn)
        now = _now()
        conn.execute("UPDATE domains SET site_status = ?, site_checked_at = ?, "
                     "site_check_detail = ?, updated_at = ? WHERE domain = ?",
                     (status, now, detail[:300], now, host))
        if status == "parked":
            row = conn.execute("SELECT harvestable, notes FROM domains WHERE domain = ?",
                               (host,)).fetchone()
            if row is not None and int(row[0] or 0) != 0:
                note = ((row[1] or "").rstrip()
                        + "\n\n" + f"DEAD {now[:10]} — pre-flight found a PARKED domain ({detail}). "
                          "Marked not harvestable automatically; the Wayback rung is the only "
                          "remaining source.")
                conn.execute("UPDATE domains SET harvestable = 0, notes = ? WHERE domain = ?",
                             (note, host))
        conn.commit()
    except Exception as e:
        print(f"[DOMAIN] {host}: pre-flight stamp failed: {type(e).__name__}: {e}")
    finally:
        if own:
            conn.close()
    return {"status": status, "detail": detail, "dead": dead}


def mark_render_required(domain: str, conn: Optional[db_lib.Connection] = None,
                         db_path: str = _DEFAULT_DB) -> None:
    """Auto-learn the JS-rendered hint: the first time a render-escalation rescues a
    recipe on this domain, flag it so future harvests fetch it with a real browser up
    front (skipping the wasted plain pass). Idempotent — only writes if not already
    set. Best-effort; never raises into a job. Pass a `conn`, or omit to open
    `db_path` (lets the out-of-process harvest call it connection-free)."""
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        ensure_domains_table(conn)
        host = _canon_host(domain)
        row = conn.execute("SELECT render_required FROM domains WHERE domain = ?",
                           (host,)).fetchone()
        if row is None or row[0]:           # absent row, or already flagged → nothing to do
            return
        conn.execute("UPDATE domains SET render_required = 1, render_learned_at = ?, "
                     "updated_at = ? WHERE domain = ?", (_now(), _now(), host))
        conn.commit()
        invalidate_cache()
    except Exception:
        pass
    finally:
        if own:
            conn.close()


def learn_fetch_wait(domain: str, seconds: float, *, method: str, inputs: dict,
                     db_path: str = _DEFAULT_DB) -> bool:
    """Store a wait between page requests that a run LEARNED for this host, with
    the method and inputs that produced it. Only where the row exists and its
    fetch_wait_seconds is 0: a value the curator set is never overwritten.
    Returns whether a row was written. Opens its own connection (it is called
    from the fetch thread pool); never raises."""
    conn = None
    try:
        host = _canon_host(domain)
        conn = _connect(db_path)
        ensure_domains_table(conn)
        cur = conn.execute(
            "UPDATE domains SET fetch_wait_seconds = ?, fetch_wait_method = ?, "
            "fetch_wait_inputs = ?, fetch_wait_learned_at = ?, updated_at = ? "
            "WHERE domain = ? AND COALESCE(fetch_wait_seconds, 0) = 0",
            (float(seconds), method, json.dumps(inputs), _now(), _now(), host))
        conn.commit()
        if cur.rowcount:
            invalidate_cache()
            print(f"[DOMAINS] {host}: learned a {seconds}s wait between page requests "
                  f"({method}); stored for the next harvest")
        return bool(cur.rowcount)
    except Exception as e:
        print(f"[DOMAINS] learned wait for {domain} not stored: {type(e).__name__}: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def harvest_worklist(conn: db_lib.Connection) -> list[dict]:
    """The "Due today" worklist: every SEMrush-managed, allowed domain that is NEW
    (never harvested) or DUE/overdue, each carrying its deep-link + schedule fields.
    Ordered new-first, then by oldest next_harvest_at (most overdue first). A plain
    view over the domains rows — no separate table."""
    out = [d for d in list_domains(conn)
           if d.get("allowed") and d.get("harvest_due")]
    out.sort(key=lambda d: (d.get("harvest_status") != "new",
                            d.get("next_harvest_at") or ""))
    return out


def list_domains(conn: db_lib.Connection, include: str = "publishers") -> list[dict]:
    """`include`: 'publishers' (default) = every row EXCEPT candidates;
    'candidates' = only the rows the poor-publisher signal minted and nobody has
    promoted; 'all' = both (the domains page, which keeps them in separate views).
    The default leaves candidates out so no caller lists, ranks or schedules them
    by accident."""
    ensure_domains_table(conn)
    conn.row_factory = db_lib.Row
    where = {"publishers": "WHERE COALESCE(candidate, 0) = 0",
             "candidates": "WHERE COALESCE(candidate, 0) = 1",
             "all": ""}.get(include, "WHERE COALESCE(candidate, 0) = 0")
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM domains {where} ORDER BY domain COLLATE NOCASE"
    ).fetchall()]
    # Derive bcc_rank = the corpus-relative ordinal ("rank the rank"): order the
    # ALLOWED domains that HAVE a semrush_rank by it asc, assign 1..N. Blocked
    # domains (allowed=0) and null-rank domains get None. Computed here (not
    # stored) so adding/blocking a domain can't leave it stale.
    ranked = sorted(
        (d for d in rows if d.get("semrush_rank") is not None and d.get("allowed")
         and not d.get("candidate")),
        key=lambda d: d["semrush_rank"],
    )
    for i, d in enumerate(ranked, 1):
        d["bcc_rank"] = i
    # LIVE extract counts, batched: one GROUP BY per recipe table on the
    # generated source_host column (indexed). The STORED count columns are
    # refresh-on-access (stamped when a domain's recipes panel is opened) and
    # measured 2026-08-28 to disagree with reality at the zero boundary for
    # 69 of 392 domains — a domain never opened in the form showed 0 with
    # real rows behind it. The list response reports the live truth; the
    # stored columns stay for server paths that read the DB directly.
    live_m = dict(conn.execute(
        "SELECT source_host, COUNT(*) FROM master_recipes "
        "WHERE source_host IS NOT NULL AND source_host != '' GROUP BY source_host"))
    live_u = dict(conn.execute(
        "SELECT source_host, COUNT(*) FROM recipes "
        "WHERE source_host IS NOT NULL AND source_host != '' GROUP BY source_host"))
    for d in rows:
        d.setdefault("bcc_rank", None)
        _derive_schedule(d)
        m = live_m.get(d["domain"], 0)
        u = live_u.get(d["domain"], 0)
        d["master_recipe_count"] = m
        d["user_recipe_count"] = u
        # No extract has EVER run for this domain: no kept rows from either
        # flow (dish/Google harvests land in the tables above) and no
        # completed SEMrush backlinks-file ingest (that flow stamps
        # last_harvested_at even when it keeps zero rows — a run that kept
        # nothing still ran). Blocked domains (allowed=0 — youtube, facebook…)
        # are excluded: they will never be extracted BY DESIGN, and the flag
        # is a to-do marker, not a fact sheet (9 of the 61 were blocked).
        d["never_extracted"] = (
            bool(d.get("allowed")) and not d.get("candidate")
            and m == 0 and u == 0
            and not (d.get("last_harvested_at") or "").strip())
    return rows


def get_domain(conn: db_lib.Connection, domain: str) -> Optional[dict]:
    ensure_domains_table(conn)
    conn.row_factory = db_lib.Row
    row = conn.execute(
        "SELECT * FROM domains WHERE domain = ?", (_canon_host(domain),)
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["bcc_rank"] = _semrush_rank_local(conn, d)
    _derive_schedule(d)
    return d


def rule_defaults_for_da(da) -> dict:
    """The curator's publisher-sizing rule (2026-09-10), constants from System →
    Limits: keep_top_n = (DA − offset) rounded DOWN to a 10, floored at 10 and
    capped; harvest_records = keep × multiplier; harvest_ttl_days = the default.
    Returns {} when DA is unknown (nothing to derive from). Fills BLANKS at create
    and answers the form's "apply DA rule" click — never overwrites a stored
    value on its own ([[feedback_materialize_stored_not_derived]])."""
    from input.pipeline.system_config import get_setting
    try:
        da = float(da)
    except (TypeError, ValueError):
        return {}
    offset = int(get_setting("domain_keep_da_offset", 30) or 30)
    cap = int(get_setting("domain_keep_cap", 50) or 50)
    per = int(get_setting("domain_records_per_keep", 6) or 6)
    ttl = int(get_setting("domain_harvest_ttl_default_days", 180) or 180)
    keep = int(max(10, min(cap, ((da - offset) // 10) * 10)))
    # Mid-band override (curator 2026-09-11): a DA strictly between the band
    # bounds (default 55 < DA < 60) would round down to 20 under the tens rule;
    # the curator wants those sites at 25 — a half step the rounding cannot give.
    band_lo = float(get_setting("domain_keep_band_lo", 55) or 0)
    band_hi = float(get_setting("domain_keep_band_hi", 60) or 0)
    band_n = int(get_setting("domain_keep_band_n", 25) or 0)
    if band_n and band_lo < da < band_hi:
        keep = min(cap, band_n)
    return {"keep_top_n": keep, "harvest_records": keep * per, "harvest_ttl_days": ttl}


def domain_exists(conn: db_lib.Connection, domain: str) -> bool:
    ensure_domains_table(conn)
    return bool(conn.execute(
        "SELECT 1 FROM domains WHERE domain = ?", (_canon_host(domain),)
    ).fetchone())


def create_domain(conn: db_lib.Connection, domain: str, fields: dict) -> dict:
    """Insert a curator-created domain row. Raises ValueError on a blank or
    duplicate host. Unknown keys in `fields` are ignored."""
    host = _canon_host(domain)
    if not host:
        raise ValueError("Domain (host) is required")
    ensure_domains_table(conn)
    if domain_exists(conn, host):
        raise ValueError(f"Domain '{host}' already exists")
    now = _now()
    payload = {k: fields.get(k) for k in EDITABLE_FIELDS if k in fields}
    payload.setdefault("display_name", "")
    # Discovery source defaults to the SEMrush export, not Google. The column's
    # own DEFAULT can't be changed on a live SQLite table, so set it here.
    if not (payload.get("harvest_source") or "").strip():
        payload["harvest_source"] = "backlinks_file"
    # New-record defaults from System → Limits (the curator's rule). DA is
    # usually unknown here — the create endpoint applies the keep/records part
    # once the auto-enrich stamps one — but the refresh TTL needs no DA.
    if not payload.get("harvest_ttl_days"):
        try:
            from input.pipeline.system_config import get_setting
            payload["harvest_ttl_days"] = int(get_setting("domain_harvest_ttl_default_days", 180) or 180)
        except Exception:
            pass
    if payload.get("domain_authority") is not None:
        for k, v in rule_defaults_for_da(payload["domain_authority"]).items():
            if not payload.get(k):
                payload[k] = v
    cols = ["domain", "root_domain", "created_at", "updated_at", *payload.keys()]
    vals = [host, root_domain(host) or host, now, now, *payload.values()]
    conn.execute(
        f"INSERT INTO domains ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' * len(cols))})",
        vals,
    )
    # Seed the SEMrush link ONCE, here, if the curator didn't supply one. From
    # this point the column is theirs: nothing regenerates it, so a hand-built
    # URL for an awkward publisher survives every later save.
    if not (payload.get("semrush_report_url") or "").strip():
        seeded = seed_semrush_pages_url(host)
        if seeded:
            conn.execute("UPDATE domains SET semrush_report_url = ? WHERE domain = ?",
                         (seeded, host))
    conn.commit()
    stamp_semrush_rank(conn, host)   # look up + persist the new domain's SEMrush rank
    invalidate_cache()
    return get_domain(conn, host)


def update_domain(conn: db_lib.Connection, domain: str, fields: dict) -> dict:
    """Patch an existing row. Only keys in EDITABLE_FIELDS are written."""
    host = _canon_host(domain)
    if not domain_exists(conn, host):
        raise ValueError(f"Domain '{host}' not found")
    sets = {k: fields[k] for k in EDITABLE_FIELDS if k in fields}
    if not sets:
        return get_domain(conn, host)

    # Same failure class as the paywall guard below: a stale form (loaded
    # before a backfill, or before another writer set the field) saves a BLANK
    # over a real URL — measured 2026-08-30, splendidtable.org lost its seeded
    # link minutes after the backfill wrote it, just by an open form saving.
    # Blank + stored value -> the form is saying nothing; keep what's there
    # (protects hand-tuned URLs too). Blank + stored blank -> self-heal to the
    # generated default (the coupled mode's meaning of "no URL").
    if "semrush_report_url" in sets and not (sets["semrush_report_url"] or "").strip():
        _cur_url = (conn.execute(
            "SELECT semrush_report_url FROM domains WHERE domain = ?",
            (host,)).fetchone() or [""])[0] or ""
        if _cur_url.strip():
            sets.pop("semrush_report_url", None)
            print(f"[DOMAIN] {host}: ignored blank semrush_report_url — keeping the stored link")
        else:
            seeded = seed_semrush_pages_url(host)
            if seeded:
                sets["semrush_report_url"] = seeded
                print(f"[DOMAIN] {host}: blank semrush_report_url re-seeded to the default")

    # A curator touching the discount takes OWNERSHIP of it. Stamp the row
    # 'manual' so the calibration job skips it; clearing the field hands it back
    # to the job. Done here rather than in the form so the guarantee holds for
    # every writer of update_domain, not just the one UI that happens to exist.
    if "paywall_da_discount_pct" in sets:
        raw = sets["paywall_da_discount_pct"]
        manual = raw not in (None, "")
        # A BLANK does not always mean "clear it". The domain form renders this
        # input only when the stored adjustment is MANUAL — a measured one shows
        # as read-only text — so every save of a CALIBRATED publisher posts an
        # empty string. Treating that as an instruction silently destroyed the
        # calibration: shop.legalseafoods.com lost a 68.4% discount that way 19
        # minutes after it was computed, just by the record being opened.
        #
        # Clearing is only meaningful against a manual override — the one case
        # where a value was actually on screen to be cleared. A blank against a
        # measured adjustment is the form saying nothing, so say nothing back.
        # That holds for a measured verdict with NO discount too (no penalty,
        # inconclusive, low confidence): its pct is NULL but its status and note
        # are a measurement, and a blank wiped them on every save (12-23).
        _cur = get_domain(conn, host) or {} if not manual else {}
        if not manual and (_cur.get("paywall_adj_source") or "") != "manual":
            sets.pop("paywall_da_discount_pct", None)
            if _cur.get("paywall_adj_status"):
                print(f"[DOMAIN] {host}: ignored blank paywall_da_discount_pct — "
                      f"keeping the measured verdict ({_cur.get('paywall_adj_status')})")
            raw = manual = None
    if "paywall_da_discount_pct" in sets:
        try:
            pct = float(raw) if manual else None
        except (TypeError, ValueError):
            # `from None`: float()'s own message quotes the bad string back at the
            # curator, which is noise next to what they actually need to do.
            raise ValueError(
                "paywall_da_discount_pct must be a number, or blank to clear") from None
        if manual and not (0 < pct < 100):
            raise ValueError("paywall_da_discount_pct must be between 0 and 100 (exclusive)")
        sets["paywall_da_discount_pct"] = pct
        sets["paywall_adj_source"] = "manual" if manual else None
        sets["paywall_adj_status"] = "manual" if manual else None
        sets["paywall_adj_note"] = (
            "Set by hand; the calibration job will not overwrite it. "
            "Clear this field to return the publisher to automatic calibration."
            if manual else None)
        sets["paywall_adj_method"] = "manual" if manual else None
        sets["paywall_adj_at"] = _now()
        # The measured DA is a fact and is never rewritten; recompute the
        # DERIVED adjusted DA so the stored pair can't disagree with itself.
        row = get_domain(conn, host) or {}
        da = row.get("domain_authority")
        sets["paywall_da_adjusted"] = (
            round(float(da) * (1.0 - pct / 100.0), 2)
            if (manual and isinstance(da, (int, float)) and da) else None)

    # DA is a PAID Moz measurement and it goes stale, so when it changes, record
    # when. The domain form has always rendered a "DA scored <date>" pill from
    # `da_last_scored` — and nothing ever wrote the column, so the pill could not
    # appear on any of 326 rows. Stamping here is what makes the existing UI real.
    # Only on an actual CHANGE: re-saving the form with the same number is not a
    # rescore, and stamping it would quietly reset the staleness clock.
    if "domain_authority" in sets:
        _prev = (get_domain(conn, host) or {}).get("domain_authority")
        _new = sets["domain_authority"]
        try:
            _changed = (_new is not None) and (
                _prev is None or abs(float(_new) - float(_prev)) > 1e-9)
        except (TypeError, ValueError):
            _changed = _new != _prev
        if _changed:
            sets["da_last_scored"] = _now()

    sets["updated_at"] = _now()
    assignments = ", ".join(f"{k} = ?" for k in sets)
    conn.execute(
        f"UPDATE domains SET {assignments} WHERE domain = ?",
        (*sets.values(), host),
    )
    conn.commit()
    invalidate_cache()
    if "paywall_da_discount_pct" in sets:
        # The scorers cache adjustments per process; without this the running
        # server keeps applying the OLD discount until it restarts.
        try:
            from input.pipeline.url_scoring import reset_paywall_cache
            reset_paywall_cache()
        except Exception:
            pass
    return get_domain(conn, host)


def delete_domain(conn: db_lib.Connection, domain: str) -> bool:
    host = _canon_host(domain)
    ensure_domains_table(conn)
    cur = conn.execute("DELETE FROM domains WHERE domain = ?", (host,))
    conn.commit()
    invalidate_cache()
    return bool(cur.rowcount)


# --- SEMrush traffic rank -----------------------------------------------
# A domain's global SEMrush Rank (organic-traffic ordinal) is looked up from the
# semrush_ranks reference table and STORED on the row (a snapshot, stable until a
# refresh). The corpus-relative local rank ("rank the rank") is DERIVED on read.

def stamp_semrush_rank(conn: db_lib.Connection, domain: str,
                       region: str = "us") -> Optional[int]:
    """Look up `domain`'s SEMrush rank in the reference table and persist it on
    its domains row. Returns the rank (or None when the domain isn't in the file).
    Best-effort — never raises if the ranks table is empty/absent."""
    from input.pipeline import semrush_ranks
    host = _canon_host(domain)
    try:
        row = semrush_ranks.get_rank(conn, host, region=region)
    except Exception:
        return None
    rank = row.get("rank") if row else None
    try:
        ensure_domains_table(conn)
        conn.execute(
            "UPDATE domains SET semrush_rank = ?, semrush_rank_at = ? WHERE domain = ?",
            (rank, _now(), host),
        )
        conn.commit()
    except Exception:
        pass
    return rank


def stamp_market_traffic(conn: db_lib.Connection, domain: str, region: str) -> Optional[dict]:
    """Copy `domain`'s semrush_ranks row for `region` (its home market) onto its
    domains row as market_db / market_traffic / market_keywords / market_rank.
    Returns the row copied, or None when there is no such row."""
    host = _canon_host(domain)
    ensure_domains_table(conn)
    r = conn.execute(
        "SELECT rank, organic_keywords, organic_traffic FROM semrush_ranks"
        " WHERE domain = ? AND region = ?", (host, region)).fetchone()
    if not r:
        return None
    conn.execute(
        "UPDATE domains SET market_db = ?, market_traffic = ?, market_keywords = ?,"
        " market_rank = ?, market_traffic_at = ? WHERE domain = ?",
        (region, r[2], r[1], r[0], _now(), host))
    conn.commit()
    invalidate_cache()
    return {"region": region, "rank": r[0], "keywords": r[1], "traffic": r[2]}


def refresh_all_semrush_ranks(conn: db_lib.Connection, region: str = "us") -> dict:
    """Re-stamp every domain's semrush_rank from the current semrush_ranks table —
    run after importing a fresh ranks file. Matched by the domain's exact host OR
    its two-part root (so subdomains inherit their root's rank). Returns
    {matched, total}. The two-part-root match is fiddly in pure SQL, so we build
    the rank map once and match in Python via lookup_keys — ~270 rows, trivial."""
    from input.pipeline import semrush_ranks
    ensure_domains_table(conn)
    semrush_ranks.ensure_semrush_ranks_table(conn)
    now = _now()
    rank_by_domain = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT domain, rank FROM semrush_ranks WHERE region = ?", (region,)
        ).fetchall()
    }
    matched = total = 0
    for (host,) in conn.execute("SELECT domain FROM domains").fetchall():
        total += 1
        rank = None
        for key in semrush_ranks.lookup_keys(host):
            if key in rank_by_domain:
                rank = rank_by_domain[key]
                break
        conn.execute(
            "UPDATE domains SET semrush_rank = ?, semrush_rank_at = ? WHERE domain = ?",
            (rank, now, host),
        )
        if rank is not None:
            matched += 1
    conn.commit()
    invalidate_cache()
    return {"matched": matched, "total": total, "region": region}


def _semrush_rank_local(conn: db_lib.Connection, row: dict) -> Optional[int]:
    """BCC rank for a domain row: how it ranks among ONLY our ALLOWED domains
    that carry a SEMrush rank (1 = most-traffic publisher). DERIVED, not stored.
    Blocked domains (allowed=0) keep their raw semrush_rank but get no BCC rank —
    they aren't sourcing targets, so they'd only skew the ladder."""
    rank = row.get("semrush_rank")
    if rank is None or not row.get("allowed"):
        return None
    n = conn.execute(
        "SELECT COUNT(*) FROM domains "
        "WHERE allowed = 1 AND semrush_rank IS NOT NULL AND semrush_rank < ?",
        (rank,),
    ).fetchone()[0]
    return int(n) + 1


def recipes_for_domain(conn: db_lib.Connection, domain: str) -> dict:
    """Live lookup of the recipes sourced from a domain, split master vs user.

    Returns ``{"master": {"count", "items"}, "user": {"count", "items"}}``
    where each item is ``{recipe_id, name}`` (lightweight — enough to fill a
    browse dropdown). Matches on the recipe's canonical HOST (derived from
    url_normalized, falling back to _source.originalUrl), consistent with the
    full-host grain of the domain master.

    Side effect: STORES the two counts (and counts_updated_at) on the domain
    row so the list view can show them without recomputing. The LISTS are not
    stored — they're cheap to recompute and would drift.
    """
    from input.pipeline.site_names import host_from_url

    host = _canon_host(domain)
    result = {
        "master": {"count": 0, "items": []},
        "user": {"count": 0, "items": []},
    }
    for tbl, bucket in (("master_recipes", "master"), ("recipes", "user")):
        try:
            # Cheap pass: pull ONLY recipe_id + url_normalized (no ~19KB data blob).
            # Match the host off url_normalized; rows with an empty url_normalized
            # fall back to the source URL's host (older rows predating the url
            # backfill — 38 such rows still carry _source.originalUrl). The data
            # blob is then parsed ONLY for candidates (matches + the few empties),
            # not the whole table — the audit's 960-blob scan → ~matches+empties.
            id_rows = conn.execute(
                f"SELECT recipe_id, url_normalized FROM {tbl}"
            ).fetchall()
        except Exception:
            continue
        match_ids: list = []      # url_normalized host == this domain
        fallback_ids: list = []   # empty url_normalized → check _source.originalUrl
        for recipe_id, url_norm in id_rows:
            h = host_from_url(url_norm or "")
            if h == host:
                match_ids.append(recipe_id)
            elif not h:
                fallback_ids.append(recipe_id)
        items = []
        need = match_ids + fallback_ids
        if need:
            mset = set(match_ids)
            placeholders = ",".join("?" * len(need))
            for recipe_id, dj in conn.execute(
                f"SELECT recipe_id, data FROM {tbl} WHERE recipe_id IN ({placeholders})",
                need,
            ):
                try:
                    d = json.loads(dj)
                except Exception:
                    d = {}
                if recipe_id in mset:
                    items.append({"recipe_id": recipe_id, "name": d.get("name") or "(no title)"})
                else:  # empty url_normalized — match on the source URL's host
                    fh = host_from_url((d.get("_source") or {}).get("originalUrl") or "")
                    if fh == host:
                        items.append({"recipe_id": recipe_id, "name": d.get("name") or "(no title)"})
        items.sort(key=lambda x: x["name"].lower())
        result[bucket]["items"] = items
        result[bucket]["count"] = len(items)

    # Persist the counts (refresh-on-access). Best-effort; never raises.
    try:
        ensure_domains_table(conn)
        if domain_exists(conn, host):
            conn.execute(
                "UPDATE domains SET master_recipe_count = ?, user_recipe_count = ?, "
                "counts_updated_at = ? WHERE domain = ?",
                (result["master"]["count"], result["user"]["count"], _now(), host),
            )
            conn.commit()
    except Exception:
        pass

    result["domain"] = host
    return result


# --- display-name cache for the hot resolver path -----------------------
# friendly_site_name() runs on every save and every master-list row, so it
# can't open a connection per call. Cache the {host: display_name} map for
# allowed-or-not rows (display is independent of the allow flag) and let the
# CRUD writers above invalidate it.

_DISPLAY_CACHE: Optional[dict] = None
_BLOCKED_CACHE: Optional[set] = None
_POLICY_CACHE: Optional[dict] = None     # host/root -> (strategy, render_required, paid_first)
_POLICY_CACHE_AT = 0.0                   # time.monotonic() of the last load
_POLICY_CACHE_TTL_S = 60.0
_POOR_CACHE: Optional[set] = None
_TRUST_CACHE: Optional[set] = None


def invalidate_cache() -> None:
    global _DISPLAY_CACHE, _BLOCKED_CACHE, _POLICY_CACHE, _POOR_CACHE, _TRUST_CACHE
    _POLICY_CACHE = None
    _DISPLAY_CACHE = None
    _BLOCKED_CACHE = None
    _POOR_CACHE = None
    _TRUST_CACHE = None


def get_trust_extraction_hosts(db_path: str = _DEFAULT_DB) -> set:
    """Cached set of hosts+roots flagged `trust_extraction = 1` — publishers whose real
    recipes have an unconventional structure the cheap is-recipe gate/cascade wrongly drop
    but the extractor decodes. The harvest keeps their candidates past the structure gate +
    cascade catch. CRUD writers invalidate the cache."""
    global _TRUST_CACHE
    if _TRUST_CACHE is None:
        hosts: set = set()
        try:
            with _connect(db_path) as conn:
                ensure_domains_table(conn)
                for dom, root in conn.execute(
                    "SELECT domain, root_domain FROM domains WHERE trust_extraction = 1"
                ):
                    if dom:
                        hosts.add(dom.lower())
                    if root:
                        hosts.add(root.lower())
        except Exception:
            pass
        _TRUST_CACHE = hosts
    return _TRUST_CACHE


def parse_serp_exclusions(db_path: str = _DEFAULT_DB) -> tuple[set, list]:
    """Parse the editable `serp_exclusions` system_config list into
    (domains, terms). A line containing a dot is a DOMAIN (drives the SERP
    `-site:` exclusion AND the downstream domain filter); any other line is a
    bare TERM (`-term`, SERP-query only). Lenient: strips a stray leading '-'
    or 'site:', drops blank/`#` lines, accepts comma or newline separators.
    Returns (set(), []) on any error."""
    try:
        from input.pipeline import system_config as cfg
        raw = cfg.get_setting("serp_exclusions", "", db_path=db_path) or ""
    except Exception:
        return set(), []
    domains: set = set()
    terms: list = []
    for line in str(raw).replace(",", "\n").splitlines():
        s = line.strip().lstrip("-").strip()
        if s.lower().startswith("site:"):
            s = s[5:].strip()
        if not s or s.startswith("#"):
            continue
        if "." in s:
            d = s.lower()
            if d.startswith("www."):
                d = d[4:]
            domains.add(d)
        else:
            terms.append(s)
    return domains, terms


# --- FETCH POLICY: how may we go and get a page from this domain? ---------------
# ONE answer, read by every caller that fetches (the single-recipe extract, the
# publisher refresh, the dish batch, domain enrichment, screenshots) and by the
# fetch ladder itself. Until 2026-11-21 each of those re-derived it from the
# domain row with its own copy of the rules, and they had drifted: the extract
# and the screenshot honoured 'skip', the dish batch did not look at the
# strategy at all, and `paid_first` was known only to the ladder.

# Strategies under which the SERVER never fetches, so nothing is ever paid for.
NEVER_FETCH_STRATEGIES = ("skip", "bookmarklet_only")

# The kinds of run that have a "use the paid fetch as a fallback" setting
# (system_config `<run>_unblocker_fallback`, all default ON: the ladder tries
# the free direct fetch first, so the paid tier only costs on pages that lost).
FALLBACK_RUNS = ("extract", "publisher", "dish")


@dataclass(frozen=True)
class FetchPolicy:
    """How a page from one domain may be fetched.

    strategy    the curated `fetch_strategy` ('plain' when the domain has no row)
    unblocker   the paid unblocker may be used when the free fetch loses
    render      the page needs a real browser (`render_required`, learned or curated)
    paid_first  skip the free fetch and start at the paid one (`paid_first`, curated)
    """
    strategy: str = "plain"
    unblocker: bool = False
    render: bool = False
    paid_first: bool = False

    @property
    def never_fetch(self) -> bool:
        return self.strategy in NEVER_FETCH_STRATEGIES

    @property
    def render_eligible(self) -> bool:
        """May a harvest spend a rendered fetch to rescue a would-be drop?"""
        return self.render or self.strategy == "unblocker"


def _policy_rows(db_path: str = _DEFAULT_DB) -> dict:
    """host -> (strategy, render_required, paid_first) for every domain whose
    policy is not the default, keyed by both its host and its root. Cached;
    CRUD writers and mark_render_required invalidate it. A job process reads it
    once per run. Also re-read after a minute: a job process can LEARN a
    policy (mark_render_required) that the long-lived API process, which
    extracts single recipes, would otherwise not see until its next restart."""
    global _POLICY_CACHE, _POLICY_CACHE_AT
    if _POLICY_CACHE is None or time.monotonic() - _POLICY_CACHE_AT > _POLICY_CACHE_TTL_S:
        rows: dict = {}
        try:
            with _connect(db_path) as conn:
                ensure_domains_table(conn)
                for dom, root, strat, rend, paid in conn.execute(
                    "SELECT domain, root_domain, fetch_strategy, render_required, paid_first "
                    "FROM domains WHERE fetch_strategy <> 'plain' OR render_required = 1 "
                    "OR paid_first = 1"
                ):
                    val = ((strat or "plain").strip() or "plain", bool(rend), bool(paid))
                    # The host's own row wins over a sibling's claim on the shared root.
                    if root:
                        rows.setdefault(root.lower(), val)
                    if dom:
                        rows[dom.lower()] = val
        except Exception:
            # A locked DB must not pin an empty policy: serve the last good one.
            return _POLICY_CACHE or {}
        _POLICY_CACHE, _POLICY_CACHE_AT = rows, time.monotonic()
    return _POLICY_CACHE


def unblocker_fallback(run: Optional[str], db_path: str = _DEFAULT_DB) -> bool:
    """Is the paid fetch a default fallback for this kind of run?"""
    if run not in FALLBACK_RUNS:
        return False
    try:
        from input.pipeline.system_config import get_setting
        return bool(get_setting(f"{run}_unblocker_fallback", True, db_path=db_path))
    except Exception:
        return True


def fetch_policy(url_or_host: str, *, run: Optional[str] = None,
                 db_path: str = _DEFAULT_DB) -> FetchPolicy:
    """THE fetch policy for a URL (or bare host).

    `run` names the kind of run asking ('extract' | 'publisher' | 'dish'), which
    decides whether the paid fetch is on by default for a domain that has not
    opted in: an 'unblocker' strategy always enables it, a never-fetch strategy
    never does, anything else follows that run's fallback setting. With
    run=None only the domain's own opt-in counts.

    Falls back to the plain default policy on any lookup problem — a fetch must
    not fail because the policy could not be read."""
    host = _canon_host(url_or_host)
    try:
        rows = _policy_rows(db_path)
        hit = rows.get(host) or rows.get((root_domain(host) or "").lower())
    except Exception:
        hit = None
    strategy, render, paid_first = hit or ("plain", False, False)
    unblocker = strategy == "unblocker" or (
        strategy not in NEVER_FETCH_STRATEGIES and unblocker_fallback(run, db_path))
    return FetchPolicy(strategy=strategy, unblocker=unblocker, render=render,
                       paid_first=paid_first)


def get_poor_publisher_hosts(db_path: str = _DEFAULT_DB) -> set:
    """Cached set of hosts+roots flagged POOR publishers (poor_quality_flag = 1). Used
    by the is-recipe LLM cascade to SKIP the per-page classify for a domain we've already
    judged a messy source — stop re-paying to relearn it. CRUD writers +
    refresh_poor_publisher_flags invalidate it."""
    global _POOR_CACHE
    if _POOR_CACHE is None:
        hosts: set = set()
        try:
            with _connect(db_path) as conn:
                ensure_domains_table(conn)
                for dom, root in conn.execute(
                    "SELECT domain, root_domain FROM domains WHERE poor_quality_flag = 1"
                ):
                    if dom:
                        hosts.add(dom.lower())
                    if root:
                        hosts.add(root.lower())
        except Exception:
            pass
        _POOR_CACHE = hosts
    return _POOR_CACHE


def refresh_poor_publisher_flags(conn: Optional[db_lib.Connection] = None,
                                 db_path: str = _DEFAULT_DB, *,
                                 min_samples: Optional[int] = None,
                                 threshold: Optional[float] = None) -> dict:
    """Roll the is-recipe LLM cascade's per-page verdicts (from the git-ignored
    training.db) up per HOST and (re)set each domain's poor_quality_* columns. Keyed on
    the URL host across EVERY source (dish batches AND publisher harvests) — a messy
    source is a messy source wherever it shows up. A host with at least `min_samples`
    cascade-classified pages whose poor_quality FRACTION is >= `threshold` is flagged a
    poor publisher (poor_quality_flag = 1) — EXCEPT a curated `paywall = 1` domain, which is
    EXEMPT (its stubs read poor_quality because they're GATED, not messy) — auto-creating a
    minimal domains row if absent (mirrors set_paywall_calibration) so the flag persists + the
    curator can review it; a host that already HAS a row also gets its rate/samples refreshed
    (and cleared to 0 if it no longer crosses). Thresholds default from system_config
    (poor_publisher_min_samples / poor_publisher_threshold). Best-effort; returns a summary
    {flagged:[...], exempted_paywall:[...], scored:int, min_samples, threshold} ({} on error). Pass a
    `conn`, or omit to open `db_path` (lets the out-of-process harvest call it
    connection-free)."""
    if min_samples is None or threshold is None:
        try:
            from input.pipeline import system_config as cfg
            if min_samples is None:
                min_samples = int(cfg.get_setting("poor_publisher_min_samples", 8) or 8)
            if threshold is None:
                threshold = float(cfg.get_setting("poor_publisher_threshold", 0.5) or 0.5)
        except Exception:
            pass
    min_samples = int(min_samples if min_samples is not None else 5)
    threshold = float(threshold if threshold is not None else 0.5)

    def _host(u: str) -> str:
        try:
            h = u.split("//", 1)[1].split("/", 1)[0].lower() if "//" in u else ""
            return h[4:] if h.startswith("www.") else h
        except Exception:
            return ""

    # Aggregate cascade verdicts per URL HOST from training.db (every source).
    try:
        from intake.training_capture import TRAINING_DB_PATH
        tconn = db_connect(TRAINING_DB_PATH, timeout=5.0)
        try:
            rows = tconn.execute(
                "SELECT url, shadow_verdict FROM is_recipe_samples "
                "WHERE shadow_verdict IS NOT NULL AND url IS NOT NULL"
            ).fetchall()
        finally:
            tconn.close()
    except Exception:
        return {}
    counts: dict = {}   # canon host -> [n, poor]
    for url, verdict in rows:
        dom = _canon_host(_host(url or ""))
        if not dom:
            continue
        c = counts.setdefault(dom, [0, 0])
        c[0] += 1
        if verdict == "poor_quality":
            c[1] += 1
    own = conn is None
    if own:
        conn = _connect(db_path)
    flagged, scored = [], 0
    minted: list = []
    try:
        ensure_domains_table(conn)
        now = _now()
        exempted = []
        # Every host's paywall flag in one read, not one lookup per host
        # (postgres log F4). The loop only inserts hosts absent from this map.
        paywall = {d: p for d, p in conn.execute("SELECT domain, paywall FROM domains")}
        for dom, (n, poor) in counts.items():
            rate = (poor / n) if n else 0.0
            flag = 1 if (n >= min_samples and rate >= threshold) else 0
            exists = dom in paywall
            row = (paywall[dom],) if exists else None
            # PAYWALL EXEMPTION: a gated publisher's pages fetch as STUBS and get tagged
            # poor_quality — that's the PAYWALL, not a messy source. Never flag a paywall=1
            # domain (we'd wrongly suppress its cascade); still record the rate for the
            # curator's visibility. (An auto-created host is never paywalled, so this only
            # spares curated paywall publishers like Milk Street.)
            if flag and exists and row[0]:
                flag = 0
                exempted.append(dom)
            if not exists:
                if not flag:
                    continue   # don't mint rows for unknown hosts that aren't poor
                # A CANDIDATE, not a publisher (2026-11-30): not harvestable, kept
                # out of every list but its own, with the default SEMrush link so
                # the curator can look at the site's pages before promoting it.
                conn.execute(
                    "INSERT INTO domains (domain, root_domain, display_name, notes, "
                    "candidate, harvestable, semrush_report_url, created_at, updated_at) "
                    "VALUES (?, ?, '', ?, 1, 0, ?, ?, ?)",
                    (dom, root_domain(dom) or dom,
                     "auto-added: poor-publisher signal (is-recipe cascade)",
                     seed_semrush_pages_url(dom), now, now),
                )
                minted.append(dom)
            conn.execute(
                "UPDATE domains SET poor_quality_flag = ?, poor_quality_rate = ?, "
                "poor_quality_samples = ?, poor_quality_flagged_at = ? WHERE domain = ?",
                (flag, round(rate, 4), n, now, dom),
            )
            scored += 1
            if flag:
                flagged.append(dom)
        conn.commit()
        invalidate_cache()
        # A quick authority score for each new candidate, so its row in the
        # candidates view says how big the site is. After the commit: the lookup
        # is a network call and must not hold the write open. Best-effort.
        for dom in minted:
            stamp_quick_authority(conn, dom)
    except Exception:
        return {}
    finally:
        if own:
            conn.close()
    return {"flagged": flagged, "exempted_paywall": exempted, "scored": scored,
            "min_samples": min_samples, "threshold": threshold}


def stamp_quick_authority(conn, domain: str) -> Optional[float]:
    """Look up ONE site's Domain Authority (one Moz site-metrics row) and store it
    with da_last_scored, only where the row has none. For candidate rows: enough
    to judge whether the site is worth promoting, without the full deep enrich.
    Returns the score, or None when the lookup gave nothing. Never raises."""
    try:
        host = _canon_host(domain)
        row = conn.execute("SELECT domain_authority FROM domains WHERE domain = ?",
                           (host,)).fetchone()
        if row is None or row[0] is not None:
            return row[0] if row else None
        from input.pipeline import moz_v3
        m = moz_v3.site_metrics(root_domain(host) or host) or {}
        da = m.get("domain_authority")
        if da is None:
            return None
        conn.execute("UPDATE domains SET domain_authority = ?, da_last_scored = ?, "
                     "updated_at = ? WHERE domain = ? AND domain_authority IS NULL",
                     (float(da), _now(), _now(), host))
        conn.commit()
        invalidate_cache()
        return float(da)
    except Exception as e:
        print(f"[DOMAINS] quick authority for {domain} skipped: {type(e).__name__}: {e}")
        return None


def is_aggregator(conn, domain: str) -> bool:
    """Curated flag: the site is an index of other publishers' recipes (thin
    wrappers, directions never on the page). Read at every door that would
    ingest from it. False for an unknown host."""
    try:
        ensure_domains_table(conn)
        row = conn.execute("SELECT aggregator FROM domains WHERE domain = ?",
                           (_canon_host(domain),)).fetchone()
        return bool(row and int(row[0] or 0))
    except Exception:
        return False


def get_aggregator_root_domains(db_path: str = _DEFAULT_DB) -> set:
    """Root domains of every curated aggregator — the batch SERP filter drops
    their URLs BEFORE any fetch (reason 'aggregator-host'). Degrades to empty."""
    try:
        with _connect(db_path) as conn:
            ensure_domains_table(conn)
            rows = conn.execute("SELECT root_domain, domain FROM domains WHERE aggregator = 1").fetchall()
        return {(r[0] or root_domain(r[1]) or r[1]).lower() for r in rows if (r[0] or r[1])}
    except Exception:
        return set()


def get_blocked_root_domains(db_path: str = _DEFAULT_DB) -> set:
    """Set of blocked root domains: the editable system_config `disallowed_domains`
    list UNIONed with the `serp_exclusions` textarea's domain lines. Used by the batch
    SERP filter at root-domain grain, BEFORE any fetch. Both sources are DB-resident +
    curator-editable — no code change, and (unlike the retired ``domains.allowed = 0``
    flag this replaced) no per-publisher domains-master row is needed to block a junk
    host. Read fresh through system_config's own write-invalidated cache, so edits take
    effect without a restart. Degrades to whatever it can read on error."""
    blocked: set = set()
    try:
        from input.pipeline import system_config as cfg
        raw = cfg.get_setting("disallowed_domains", [], db_path=db_path) or []
        if isinstance(raw, str):                    # tolerate a text/newline value
            raw = raw.replace(",", "\n").splitlines()
        for item in raw:
            h = _canon_host(str(item))
            if not h:
                continue
            blocked.add(h)
            r = (root_domain(h) or "").lower()
            if r:
                blocked.add(r)
    except Exception:
        pass
    try:
        extra, _ = parse_serp_exclusions(db_path)
    except Exception:
        extra = set()
    return blocked | extra


def seed_disallowed_domains(conn: db_lib.Connection, hosts) -> int:
    """Seed the batch's hardcoded disallowed list into the table as
    ``allowed = 0`` rows so the table becomes the source of truth. Existing
    rows are forced to allowed=0 (a curator can re-allow later). Returns the
    number of rows touched."""
    ensure_domains_table(conn)
    now = _now()
    n = 0
    for raw in hosts:
        host = _canon_host(raw)
        if not host:
            continue
        if domain_exists(conn, host):
            conn.execute(
                "UPDATE domains SET allowed = 0, updated_at = ? WHERE domain = ?",
                (now, host),
            )
        else:
            conn.execute(
                """
                INSERT INTO domains (domain, root_domain, display_name, allowed,
                                     notes, created_at, updated_at)
                VALUES (?, ?, '', 0, 'seeded from disallowed list', ?, ?)
                """,
                (host, root_domain(host) or host, now, now),
            )
        n += 1
    conn.commit()
    invalidate_cache()
    return n


def get_display_map(db_path: str = _DEFAULT_DB) -> dict:
    """Cached {host: display_name} for every domain row with a name. Seeds
    the table from JSON on first use if it's empty. Falls back to the raw
    JSON map if the DB is unavailable so the resolver never hard-fails."""
    global _DISPLAY_CACHE
    if _DISPLAY_CACHE is not None:
        return _DISPLAY_CACHE
    try:
        with _connect(db_path) as conn:
            ensure_domains_table(conn)
            row = conn.execute("SELECT COUNT(*) FROM domains").fetchone()
            if not row or row[0] == 0:
                seed_domains(conn)
            rows = conn.execute(
                "SELECT domain, display_name FROM domains "
                "WHERE display_name != ''"
            ).fetchall()
        _DISPLAY_CACHE = {d: n for d, n in rows}
    except Exception:
        try:
            with open(_SEED_PATH, encoding="utf-8") as f:
                _DISPLAY_CACHE = {_canon_host(k): v for k, v in json.load(f).items()}
        except Exception:
            _DISPLAY_CACHE = {}
    return _DISPLAY_CACHE
