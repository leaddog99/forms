"""Dish library — the dishes table + helpers.

A dish is the unit of curated top-recipe collection. Each row in this
table maps a canonical dish name (e.g. "Spaghetti and Meat Sauce") to
a set of SerpAPI queries that populate it, plus tuning + refresh
metadata.

The dish name is the IMMUTABLE primary key — every recipe in
master_recipes that came from a batch refresh stamps `_master.dish`
with this name, and the delete-and-replace logic uses it as the join
key. Renaming would orphan all those rows; that's why we forbid it
(callers delete + recreate to "rename" — which also deletes the
master rows, intentionally).

Both the admin form-driven refresh button AND the cron-fired
`refresh_due_dishes.py` agent operate on this table:
  - Form: list + create + edit + delete + manual refresh
  - Agent: scans for due dishes (refresh_ttl_days elapsed since
           last_refreshed) and runs each through the same in-process
           build_batch + delete-and-replace as the form.

See memory/project_dish_library.md for the broader design.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from input.pipeline import db as db_lib


def _enable_vec_best_effort(conn: sqlite3.Connection) -> None:
    """Load sqlite-vec on `conn` so the vec-cleanup AFTER DELETE triggers
    can run. Lazy import keeps dishes.py importable without the extension
    (tests, tooling); swallow failures — if vec is truly absent there's
    no index to keep in sync."""
    try:
        from input.pipeline import vector_store
        vector_store.enable_vec(conn)
    except Exception as e:
        print(f"[VEC] enable_vec (dishes delete) skipped: {e}")


def ensure_dishes_table(conn: sqlite3.Connection) -> None:
    """Create the dishes table and its indexes if absent. Idempotent —
    safe to call on every startup. Also runs lightweight ALTER TABLE
    migrations for columns added after the initial schema."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dishes (
            name              TEXT PRIMARY KEY COLLATE NOCASE,
            queries           TEXT NOT NULL,           -- JSON array of strings
            top_n_serpapi     INTEGER NOT NULL DEFAULT 25,
            top_n_final       INTEGER NOT NULL DEFAULT 10,
            refresh_ttl_days  INTEGER DEFAULT 30,      -- NULL = manual-only (agent skips)
            last_refreshed    TEXT,                    -- ISO-8601 UTC; null if never
            last_run_status   TEXT,                    -- 'success' | 'error:<reason>'
            last_run_count    INTEGER,                 -- rows landing in master after refresh
            notes             TEXT,                    -- curator's free-form note
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        )
        """
    )
    # Migration (2026-05-24): add last_run_log_filename. Idempotent —
    # check existing columns and ADD only when absent.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(dishes)")}
    if "last_run_log_filename" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN last_run_log_filename TEXT")
    # The per-dish auto_enrich flag (2026-05-27 .. 2026-10-16) is gone: a dish
    # refresh never enriches at save time (enrichment is its own batch-shaped
    # step). The column is dropped by a one-off with sqlite-vec loaded, NOT
    # here: ALTER TABLE re-validates trg_dish_vec_cleanup, and on a plain
    # connection that is "no such module: vec0" - which took the service down
    # in a restart loop on 2026-10-16. Nothing reads the column any more.
    # Migration (2026-05-27): per-run persistence for OU-fit and the
    # bar-to-beat. Rejects live in their own table (see
    # ensure_dish_rejects_table) — proper rows, indexable by URL,
    # joinable with master_recipes. `last_ou_fit` is the
    # {model, coefficients, n, r2} from _compute_custom_ou so a manual
    # rescore of any URL uses the same formula the batch did.
    # `last_run_bottom_ou` is the OU of the lowest-included URL in
    # the final top-N — the "bar to beat" the form flags each reject
    # against.
    if "last_ou_fit" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN last_ou_fit TEXT")  # JSON
    if "last_run_bottom_ou" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN last_run_bottom_ou REAL")
    # Migration (2026-05-28): cached embedding of `name + queries` used
    # as the cohort-match key for harvest / personal / legacy saves
    # that don't carry an explicit `_master.dish`. embedding_text is
    # the exact string that was embedded — diff against current
    # composition to detect staleness when queries change.
    # See input/pipeline/embeddings.py for details.
    # Migration (2026-08-28): measured cohort evidence for the dish->product
    # pipeline (docs/dish-product-matching.md). JSON stamped by the
    # dish_signals job: term df + lift vs the corpus + example lines, per
    # signal family (ingredients / equipment / provenance).
    if "cohort_signals" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN cohort_signals TEXT")
    if "embedding" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN embedding BLOB")
    if "embedding_text" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN embedding_text TEXT")
    if "embedding_model" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN embedding_model TEXT")
    if "embedding_updated_at" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN embedding_updated_at TEXT")
    # Curator-supplied prose to disambiguate the dish for the embedding
    # matcher. Name + queries alone are often thin ("Pastitsio" → only
    # name-token matches succeed); a one-line description like "Greek
    # baked pasta with cinnamon and tomatoes, layered with bechamel"
    # lets recipes titled "Greek Lasagna with Béchamel" still find the
    # right cohort. Optional — dishes without it fall back to
    # name+queries only.
    if "description" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN description TEXT")
    # Cookbook chapter (one of CHAPTERS in extract.chapter_classifier).
    # Populated by chapter_classifier when the description is
    # generated. Used as a SQL pre-filter in find_best_dish_match —
    # only score against dishes in the recipe's chapter — so the
    # cosine scan stays small as the dish library grows.
    if "chapter" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN chapter TEXT")
    # Identity card (extract.identity_card.generate_identity_card_for_dish
    # output) — structured cohort fingerprint mirroring the recipe-side
    # _identity field. Stored as JSON text. The matcher derives both
    # dish and recipe embed text from the SAME card shape, which
    # gives the cosine a clean apples-to-apples comparison.
    if "identity_card" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN identity_card TEXT")  # JSON
    # Dish competitiveness within its chapter (0-100): how this dish's field
    # clout ranks among its chapter siblings — popular/contested vs niche. A
    # CROSS-dish rollup, so it would go stale if frozen per-refresh; recomputed
    # by the nightly chapter_rollups job, off the hot path.
    if "competitiveness_pct" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN competitiveness_pct REAL")
    # Absolute field clout = avg DA+PA of the dish's kind=top winners. The
    # MEANINGFUL, non-degenerate signal (the percentile collapses to 100/0 in a
    # 2-dish chapter); stored for every dish, even singletons.
    if "field_clout" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN field_clout REAL")
    # Cosmetic display name, decoupled from the immutable `name` join key. `name`
    # stays the key every linkage uses (_master.dish, dish_rejects.dish_name,
    # dish_run_data_points.dish_name) — display_name is purely what's SHOWN, free
    # to edit (e.g. capitalize "dal makhani" -> "Dal Makhani") with zero ripple.
    # Falls back to `name` when blank.
    if "display_name" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN display_name TEXT")
    # ALIASES (JSON array of strings) — other names this exact dish answers to:
    # spelling variants (Lasagne), native/transliterated forms (Kolokithopita),
    # and over-specified identity-card names (Lasagna Bolognese). Matched
    # accent-folded, EXACT-equality only, by dish_match's name-evidence
    # override — never substring/fuzzy (docs/dish-alias-normalization.md is the
    # design; this column is its minimal start, 2026-08-23).
    if "aliases" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN aliases TEXT")  # JSON
    # SOURCE LANGUAGE (ISO 639-1) — the language this dish HARVESTS IN, which is
    # a property of the dish, not of any one query string. NULL/'' = English (the
    # instance's base language), which is the overwhelming majority; set it only
    # for a dish deliberately sourced from foreign-language publishers.
    #
    # Load-bearing today for exactly one thing: it relaxes the min-OU floor, because
    # the OU baseline is calibrated on a US/English corpus and scores foreign
    # publishers negative almost by construction (see _min_ou_filter). Until now
    # that was GUESSED from the query text — `site:.gr` at first, then non-Latin
    # script — and guessing failed the Dan Dan Noodles run, where the query `担担面`
    # tripped neither and both of the run's min-OU drops were its Chinese pages.
    #
    # Deliberately NOT derived from `queries`: a dish can source foreign pages with
    # a Latin-script query ("tonkotsu ramen", "gratin dauphinois"), which no amount
    # of cleverness about the query string can detect. That is the whole reason
    # this is a stored field and not a smarter regex.
    #
    # §7 of docs/dish-variants-membership.md reserves this same column as the hard
    # pre-filter for variant matching (a Greek spanakopita and a US one are
    # identity-degenerate, so the vector cannot separate them). That is NOT built
    # here — this adds the column, the editor control and the harvest behaviour.
    if "source_language" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN source_language TEXT")
    # STORY + COOK'S NOTES (2026-08-31, project_dish_story_ethnicity built at
    # last): dish-level editorial, drafted by ✨ (grounded in cohort signals +
    # winner method text — the domains deep-enrich pattern: LLM fills the FORM,
    # curator reviews, Save persists; never saved unseen). Recipes will inherit
    # unless overridden (render-time, later phase). cook_notes = JSON
    # {"tips": [], "techniques": [], "landmines": []} — landmines mined from
    # where the cohort's recipes actually disagree.
    if "story" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN story TEXT")
        conn.execute("ALTER TABLE dishes ADD COLUMN ethnicity TEXT")
        conn.execute("ALTER TABLE dishes ADD COLUMN origin_region TEXT")
        conn.execute("ALTER TABLE dishes ADD COLUMN cook_notes TEXT")  # JSON
    # EDITORIAL SOURCES (2026-10-16, dish_story.py): each of the four fields
    # carries where it came from — 'curator' (typed/accepted in the editor,
    # stamped by update_dish when the VALUE changes) or 'enrich' (dish_story.fill
    # wrote it: after a refresh, on a save that left it blank, or the sweep).
    # fill() never replaces a curator value. The values that existed before the
    # column did were all curator-saved drafts -> stamped curator once, here.
    if "story_source" not in cols:
        for _f in ("story", "ethnicity", "origin_region", "cook_notes"):
            conn.execute(f"ALTER TABLE dishes ADD COLUMN {_f}_source TEXT")
            _cur = conn.execute(
                f"UPDATE dishes SET {_f}_source = 'curator' "
                f"WHERE {_f} IS NOT NULL AND TRIM({_f}) <> ''")
            print(f"[MIGRATE] dishes.{_f}_source: {_cur.rowcount} existing value(s) stamped curator")
        conn.execute("ALTER TABLE dishes ADD COLUMN editorial_enriched_at TEXT")
    # OPERATIONS profile (2026-09-01, four-channel matcher design): the
    # ACTION+OBJECT+QUALIFIER list the class-matching call extracts from
    # representative recipes, persisted per the derived-values rule
    # (value + method + inputs). Auditable evidence for the junction, and
    # dish data in its own right (cook-view, landmines).
    if "operations" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN operations TEXT")  # JSON
    # CARD THUMBNAIL (2026-09-03): stored per the derived-values rule after the
    # curator called it — "why are we recomputing the thumbnail every time...
    # we should just store it." Deriving on every /dishes load cost 275ms of
    # JSON-parsing 4k master rows PER PAGE LOAD (the iPad "noticeable wait").
    # Written by refresh_preview_images(): per-dish at the end of dish_refresh,
    # full sweep after the nightly dish_rematch, one-time backfill at startup.
    if "preview_image" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN preview_image TEXT")
    # PARENT DISH (2026-12-05, dish parent plan step 1): the general "catch-all"
    # dish this one is a more specific member of (Roasted Cauliflower -> Cauliflower).
    # Holds the parent's `name` (the immutable key); NULL = top of its family. Written
    # ONLY by dish_parents.decide() from a curator-approved proposal, never inferred.
    if "parent" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN parent TEXT")
    # THE DISH'S YOUTUBE SEARCH (2026-12-23, curator: "handled the same way
    # 'foreign' is.. at the 'dish level'"). Replaces the System switches
    # `video_search` and `video_seats`, which applied to every dish alike.
    #   video_search  INTEGER  NULL/1 = search YouTube for this dish, 0 = don't
    #   video_top_n   INTEGER  the most videos kept, from all its lines together
    #                          (NULL = VIDEO_TOP_N_DEFAULT)
    #   video_queries TEXT     JSON rows shaped like `queries` ({q, n, gl, hl,
    #                          q_src}); NULL = derived from the web lines
    #                          (intake.youtube_search.default_lines)
    if "video_search" not in cols:
        conn.execute("ALTER TABLE dishes ADD COLUMN video_search INTEGER")
        conn.execute("ALTER TABLE dishes ADD COLUMN video_top_n INTEGER")
        conn.execute("ALTER TABLE dishes ADD COLUMN video_queries TEXT")
    # last_run_rejects column was briefly added 2026-05-27 then moved
    # to dish_rejects table — column stays nullable + unused for
    # forward-compat with rows created during the brief window.
    ensure_dish_rejects_table(conn)
    ensure_editors_choice_table(conn)
    # The candidate ledger is created with the schema, not lazily on first write:
    # a read surface (the dish/domain forms) must be able to query an empty table
    # rather than 500 because no run has happened yet on this install. It is shared
    # with the publisher harvest, hence the import rather than a local definition.
    try:
        from input.pipeline.candidate_ledger import ensure_candidate_ledger_table
        ensure_candidate_ledger_table(conn)
    except Exception as e:   # never block dish-table setup on it
        print(f"[SCHEMA] candidate ledger table setup skipped: {e}")
    # Index on refresh_ttl_days so the agent's "find due" query is cheap.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dishes_ttl "
        "ON dishes(refresh_ttl_days) WHERE refresh_ttl_days IS NOT NULL"
    )
    conn.commit()


def ensure_dish_rejects_table(conn: sqlite3.Connection) -> None:
    """Create the dish_rejects table if absent. One row per URL that
    made it past the batch's front-end (filter_disallowed +
    is_recipe + Moz scoring) but then failed extract / save / thin-
    gate during the dish refresh.

    Lifecycle:
      - status='new' rows are wiped on each refresh and replaced with
        the current run's rejects.
      - User-marked rows ('recovered', 'skipped', 'unreachable')
        survive across refreshes — institutional memory.
      - If a URL appears in the new run AND has a prior user-marked
        row, the score columns get refreshed but status + notes are
        preserved.

    Indexed by dish_name for fast per-dish fetch + by URL for
    cross-dish JOINs."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dish_rejects (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dish_name       TEXT NOT NULL COLLATE NOCASE,
            url             TEXT NOT NULL,
            reason          TEXT NOT NULL,
            title           TEXT,
            da              REAL,
            pa              REAL,
            ou              REAL,        -- against the run's custom fit
            rank            INTEGER,     -- original SerpAPI rank
            run_started_at  TEXT,        -- ISO ts, ties to the refresh run
            created_at      TEXT NOT NULL
        )
    """)
    # Migration (2026-05-27): user-status tracking. Lets the curator
    # mark each reject as recovered / skipped / unreachable so the
    # next refresh doesn't surface it as a fresh discovery.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(dish_rejects)")}
    if "status" not in cols:
        conn.execute(
            "ALTER TABLE dish_rejects ADD COLUMN status TEXT NOT NULL DEFAULT 'new' "
            "CHECK (status IN ('new', 'recovered', 'skipped', 'unreachable'))"
        )
    if "notes" not in cols:
        conn.execute("ALTER TABLE dish_rejects ADD COLUMN notes TEXT")
    if "marked_at" not in cols:
        conn.execute("ALTER TABLE dish_rejects ADD COLUMN marked_at TEXT")
    # Migration (2026-05-27): Exceptionalism grade per reject row, so
    # the dish form can show "would have graded A-" alongside the
    # existing "would qualify" indicator.
    if "exc_score" not in cols:
        conn.execute("ALTER TABLE dish_rejects ADD COLUMN exc_score REAL")
    if "exc_grade" not in cols:
        conn.execute("ALTER TABLE dish_rejects ADD COLUMN exc_grade TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dish_rejects_dish "
        "ON dish_rejects(dish_name)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dish_rejects_url "
        "ON dish_rejects(url)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dish_rejects_status "
        "ON dish_rejects(status)"
    )
    conn.commit()


# --------------------------------------------------------------------------- #
# Editor's Choice — curator pins (junction-style membership)
# --------------------------------------------------------------------------- #
def ensure_editors_choice_table(conn: sqlite3.Connection) -> None:
    """Curator pins: a (dish, url) membership an admin adds by hand. Each refresh
    INCLUDES these URLs in the dish's candidate pool, so they're scored into the
    ledger like any SerpAPI result and surface in the top-N IF they rank. This is
    a junction-style membership — the pin is a (collection, url) row, NOT a stamp
    on the recipe — which is exactly the shape the future many-to-many 'collections'
    model generalizes. url_normalized is the dedup/JOIN key shared with the ledger
    and master_recipes.url_normalized."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dish_editors_choice (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dish_name       TEXT NOT NULL COLLATE NOCASE,
            url             TEXT NOT NULL,
            url_normalized  TEXT NOT NULL,
            note            TEXT,
            added_at        TEXT NOT NULL,
            UNIQUE(dish_name, url_normalized)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dish_editors_choice_dish "
        "ON dish_editors_choice(dish_name)"
    )
    conn.commit()


_EC_COLS = ("id", "dish_name", "url", "url_normalized", "note", "added_at")
_EC_SELECT = "SELECT " + ", ".join(_EC_COLS) + " FROM dish_editors_choice"


def _ec_row(row) -> Optional[dict]:
    return dict(zip(_EC_COLS, row)) if row else None


def add_editors_choice(conn: sqlite3.Connection, dish_name: str, url: str,
                       note: Optional[str] = None) -> dict:
    """Pin a URL to a dish. Idempotent on (dish, normalized url)."""
    from input.pipeline.url_utils import normalize_url
    url = (url or "").strip()
    if not url:
        raise ValueError("url is required")
    norm = normalize_url(url)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO dish_editors_choice (dish_name, url, url_normalized, note, added_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(dish_name, url_normalized) DO UPDATE SET
               url = excluded.url, note = excluded.note""",
        (dish_name, url, norm, note, now),
    )
    conn.commit()
    return get_editors_choice(conn, dish_name, norm)


def get_editors_choice(conn: sqlite3.Connection, dish_name: str,
                       url_normalized: str) -> Optional[dict]:
    return _ec_row(conn.execute(
        _EC_SELECT + " WHERE dish_name = ? AND url_normalized = ?",
        (dish_name, url_normalized)).fetchone())


def list_editors_choice(conn: sqlite3.Connection, dish_name: str) -> list[dict]:
    """All pins for a dish, newest first."""
    return [_ec_row(r) for r in conn.execute(
        _EC_SELECT + " WHERE dish_name = ? ORDER BY added_at DESC", (dish_name,))]


def remove_editors_choice(conn: sqlite3.Connection, dish_name: str,
                          url_normalized: str) -> int:
    """Unpin. Returns rows deleted (0 or 1)."""
    n = conn.execute(
        "DELETE FROM dish_editors_choice WHERE dish_name = ? AND url_normalized = ?",
        (dish_name, url_normalized)).rowcount
    conn.commit()
    return n


def editors_choice_urls(conn: sqlite3.Connection, dish_name: str) -> list[str]:
    """The pinned URLs (original form) for a dish — added to the batch candidate
    pool on refresh so they're scored alongside the SerpAPI results."""
    return [r[0] for r in conn.execute(
        "SELECT url FROM dish_editors_choice WHERE dish_name = ?", (dish_name,))]


def replace_rejects_for_dish(conn: sqlite3.Connection, dish_name: str,
                              rejects: list[dict],
                              run_started_at: Optional[str] = None) -> int:
    """Merge the new run's rejects into dish_rejects, preserving user
    annotations. Returns count of rows inserted or updated.

    Algorithm:
      1. Delete all status='new' rows for this dish (untouched rejects
         from the previous run that the user never acted on).
      2. For each reject in the new batch:
         - If a row already exists for (dish, url) AND its status is
           non-'new': UPDATE the score / reason / rank / run_started_at
           columns to reflect the latest values. Preserve status,
           notes, marked_at — that's the user's institutional memory.
         - Else: INSERT with status='new'.

    Net effect: user-marked rows (recovered / skipped / unreachable)
    survive across refreshes and never re-surface as fresh discoveries,
    while their scores keep updating so the form's "would qualify"
    badge stays accurate."""
    # Step 1: drop unmarked rejects from the previous run.
    conn.execute(
        "DELETE FROM dish_rejects WHERE dish_name = ? AND status = 'new'",
        (dish_name,),
    )
    # Step 2: build a lookup of the surviving (marked) URLs.
    existing_rows = conn.execute(
        "SELECT url FROM dish_rejects WHERE dish_name = ?",
        (dish_name,),
    ).fetchall()
    existing_urls = {r[0] for r in existing_rows}

    now = datetime.now(timezone.utc).isoformat()
    rts = run_started_at or now
    count = 0
    for r in rejects:
        url = r.get("url")
        if url in existing_urls:
            # User-marked row — refresh score columns but keep status.
            conn.execute(
                "UPDATE dish_rejects SET reason = ?, title = ?, "
                "da = ?, pa = ?, ou = ?, rank = ?, run_started_at = ?, "
                "exc_score = ?, exc_grade = ? "
                "WHERE dish_name = ? AND url = ?",
                (
                    r.get("reason"),
                    r.get("title"),
                    r.get("da"),
                    r.get("pa"),
                    r.get("ou"),
                    r.get("rank"),
                    rts,
                    r.get("exc_score"),
                    r.get("exc_grade"),
                    dish_name,
                    url,
                ),
            )
        else:
            conn.execute(
                "INSERT INTO dish_rejects (dish_name, url, reason, title, "
                "da, pa, ou, rank, run_started_at, created_at, status, "
                "exc_score, exc_grade) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)",
                (
                    dish_name,
                    url,
                    r.get("reason"),
                    r.get("title"),
                    r.get("da"),
                    r.get("pa"),
                    r.get("ou"),
                    r.get("rank"),
                    rts,
                    now,
                    r.get("exc_score"),
                    r.get("exc_grade"),
                ),
            )
        count += 1
    conn.commit()
    return count


def update_reject_status(conn: sqlite3.Connection, reject_id: int,
                         status: str, notes: Optional[str] = None) -> Optional[dict]:
    """Update a single reject's user-status + notes. Returns the
    updated row dict, or None if reject_id doesn't exist. Raises
    ValueError on invalid status."""
    valid = {"new", "recovered", "skipped", "unreachable"}
    if status not in valid:
        raise ValueError(f"status must be one of {sorted(valid)}; got {status!r}")
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "UPDATE dish_rejects SET status = ?, notes = ?, marked_at = ? "
        "WHERE id = ?",
        (status, (notes or None), now, reject_id),
    )
    if cur.rowcount == 0:
        return None
    conn.commit()
    row = conn.execute(
        "SELECT id, dish_name, url, reason, title, da, pa, ou, rank, "
        "run_started_at, created_at, status, notes, marked_at, "
        "exc_score, exc_grade "
        "FROM dish_rejects WHERE id = ?",
        (reject_id,),
    ).fetchone()
    return {
        "id": row[0], "dish_name": row[1], "url": row[2], "reason": row[3],
        "title": row[4], "da": row[5], "pa": row[6], "ou": row[7],
        "rank": row[8], "run_started_at": row[9], "created_at": row[10],
        "status": row[11], "notes": row[12], "marked_at": row[13],
        "exc_score": row[14], "exc_grade": row[15],
    }


def list_rejects_for_dish(conn: sqlite3.Connection, dish_name: str) -> list[dict]:
    """Return all rejects for a dish, ordered status-then-OU:
    'new' rows first (actionable), then marked rows (recovered /
    skipped / unreachable) so user-decided items don't crowd the
    fresh-actionable ones. Within a status group: OU descending."""
    rows = conn.execute(
        "SELECT id, url, reason, title, da, pa, ou, rank, "
        "run_started_at, created_at, status, notes, marked_at, "
        "exc_score, exc_grade "
        "FROM dish_rejects WHERE dish_name = ? "
        "ORDER BY CASE status WHEN 'new' THEN 0 ELSE 1 END, "
        "         ou DESC NULLS LAST, id",
        (dish_name,),
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r[0],
            "url": r[1],
            "reason": r[2],
            "title": r[3],
            "da": r[4],
            "pa": r[5],
            "ou": r[6],
            "rank": r[7],
            "run_started_at": r[8],
            "created_at": r[9],
            "status": r[10] or "new",
            "notes": r[11],
            "marked_at": r[12],
            "exc_score": r[13],
            "exc_grade": r[14],
        })
    return out


# ── query ROWS ──────────────────────────────────────────────────────────────
# A dish's queries were a flat list of strings with ONE select size
# (top_n_serpapi) applied to every one, and the SERP locale hardcoded to
# gl=us/hl=en in _serpapi_lookup. Two things that cost us:
#   - some search terms deserve a much larger select than others
#   - a dish could not combine, say, a Greek-locale query with a US one
#
# So a query becomes a ROW carrying its own select size and locale:
#
#     {"q": "γιουβαρλάκια αυγολέμονο", "n": 120, "gl": "gr", "hl": "el"}
#
# `n` = None means "use the dish's top_n_serpapi", which keeps that column
# meaningful as the default rather than orphaning it. gl/hl = None follows the
# SAME contract: "use the dish's source_language", resolved at refresh time by
# resolve_query_locales — so defaults are stored as None, never baked in.
#
# gl and hl are SEPARATE fields, not one "country". They are separate Google
# parameters and they genuinely diverge: gl=gr/hl=el gets Greek-language
# results, gl=gr/hl=en gets English-language pages that rank in Greece. The
# domains table already models country and language separately for the same
# reason.
#
# They are also NOT expressible as `site:.gr` in the query text. A TLD filter
# restricts which DOMAINS may appear; gl selects which Google index answers.
# Measured 2026-08-08: 10 of the 14 Greek publishers in the corpus are not on
# a .gr TLD — including akispetretzikis.com (DA 59, 21 master recipes) — so
# `site:.gr` silently excludes most of the Greek corpus while gl=gr does not.
# Anyone wanting the TLD restriction as well just keeps writing it in `q`,
# which still passes to Google verbatim.
#
# Storage is lazily migrated: a bare string coerces to a row on read, so no
# backfill and no schema change. Mixed old/new rows in the table are fine.
DEFAULT_GL = "us"
DEFAULT_HL = "en"
_CODE_RE = re.compile(r"^[a-z]{2}$")

# gl for languages whose obvious country code differs (hl=el -> gl=gr, etc.).
# Everything else maps language -> same-code country, which is right for the
# fr/it/es/de/pt class this exists for. A language with no entry AND no
# same-code country (hi, he, fa, ur, bn, vi, ta ...) used to pass the LANGUAGE
# code as gl, which Scale SERP rejects outright: Butter Chicken's Hindi line
# (gl=hi, 2026-10-17) returned "'gl' parameter is invalid" and the refresh found
# zero candidates. Where one language has several home countries the entry is
# the largest Google market for it (ar -> eg), which a line can always override.
_GL_FOR_LANG = {"el": "gr", "en": "us", "ja": "jp", "zh": "cn", "ko": "kr",
                "da": "dk", "sv": "se", "cs": "cz", "uk": "ua",
                "hi": "in", "ta": "in", "te": "in", "mr": "in", "gu": "in", "kn": "in",
                "ml": "in", "pa": "in", "bn": "bd", "ur": "pk", "he": "il", "fa": "ir",
                "ar": "eg", "vi": "vn", "nb": "no", "nn": "no", "et": "ee", "sl": "si",
                "sq": "al", "sr": "rs", "ka": "ge", "hy": "am", "ms": "my", "tl": "ph", "sw": "ke",
                "af": "za", "ca": "es", "eu": "es", "gl": "es", "cy": "gb", "ga": "ie"}

# ISO 3166-1 alpha-2, the universe Google's `gl` draws from (Scale SERP's own
# list is 240 of these). A `gl` outside it is a language code in the wrong
# field, and the validator says so instead of letting the provider reject it.
_ISO_COUNTRIES = frozenset("""
ad ae af ag ai al am ao aq ar as at au aw ax az ba bb bd be bf bg bh bi bj bl bm bn bo bq br bs bt bv bw by bz
ca cc cd cf cg ch ci ck cl cm cn co cr cu cv cw cx cy cz de dj dk dm do dz ec ee eg eh er es et fi fj fk fm fo fr
ga gb gd ge gf gg gh gi gl gm gn gp gq gr gs gt gu gw gy hk hm hn hr ht hu id ie il im in io iq ir is it je jm jo jp
ke kg kh ki km kn kp kr kw ky kz la lb lc li lk lr ls lt lu lv ly ma mc md me mf mg mh mk ml mm mn mo mp mq mr ms mt
mu mv mw mx my mz na nc ne nf ng ni nl no np nr nu nz om pa pe pf pg ph pk pl pm pn pr ps pt pw py qa re ro rs ru rw
sa sb sc sd se sg sh si sj sk sl sm sn so sr ss st sv sx sy sz tc td tf tg th tj tk tl tm tn to tr tt tv tw tz ua ug
um us uy uz va vc ve vg vi vn vu wf ws ye yt za zm zw
""".split())


def resolve_query_locales(rows: list[dict], source_language) -> list[dict]:
    """Fill each row's None gl/hl with CONCRETE values at RUN time.

    Successor to apply_locale_defaults (the moules fix, 2026-08-25), which
    stamped source_language onto rows AT SAVE — that baked the language in
    and, because a stamped `us/en` was indistinguishable from an explicit
    one, an explicit English line on a Greek dish was inexpressible. Now
    None means "follow the dish" (exactly like `n` = None follows
    top_n_serpapi) and is STORED as None; this resolver runs at refresh:

      hl = row's own hl, else the dish's source_language, else en
      gl = row's own gl, else the country implied by the resolved hl

    So changing a dish's Sources-in retargets every default row on its
    next run — nothing to re-stamp — while an explicit locale, including
    an explicit us/en, is never overridden. Returns the same row dicts
    (mutated) for chaining."""
    lang = (str(source_language or "").strip().lower())
    if not _CODE_RE.match(lang):
        lang = DEFAULT_HL
    for r in rows:
        hl = r.get("hl") or lang
        r["hl"] = hl
        r["gl"] = r.get("gl") or _GL_FOR_LANG.get(hl, hl)
    return rows


def normalize_query_rows(raw) -> list[dict]:
    """Coerce whatever is stored/posted into canonical query rows.

    Accepts a list mixing bare strings (the legacy shape) and dicts, or a
    single string. Unknown keys are dropped; `query`/`text` alias `q`,
    `top_n` aliases `n`, `country`/`language` alias `gl`/`hl` so a caller
    using the UI's vocabulary still lands correctly.

    Pure and total: never raises, never consults config. Validation of
    bounds belongs to the validators, which own the error messages.
    """
    if isinstance(raw, (str, dict)):
        raw = [raw]
    out: list[dict] = []
    for item in raw or []:
        if isinstance(item, str):
            q, n, gl, hl = item, None, None, None
        elif isinstance(item, dict):
            q = item.get("q", item.get("query", item.get("text", "")))
            n = item.get("n", item.get("top_n"))
            gl = item.get("gl", item.get("country"))
            hl = item.get("hl", item.get("language"))
        else:
            continue
        q = str(q or "").strip()
        if not q:
            continue
        try:
            n = int(n) if n not in (None, "") else None
        except (TypeError, ValueError):
            n = None
        # None/blank = "follow the dish" (source_language → locale), resolved
        # at run time by resolve_query_locales — the same contract as n=None.
        gl = (str(gl).strip().lower() or None) if gl not in (None, "") else None
        hl = (str(hl).strip().lower() or None) if hl not in (None, "") else None
        # `keep` = RESERVED WINNER SLOTS for this line (the language-tax fix,
        # 2026-08-30): this many of top_n_final seats go to this line's own
        # candidates, ranked among themselves — because a French page loses
        # the global PA race to the anglophone link graph, not on merit.
        # None/0 = unreserved (every prior row behaves exactly as before).
        keep = item.get("keep", item.get("reserve")) if isinstance(item, dict) else None
        try:
            keep = int(keep) if keep not in (None, "") else None
        except (TypeError, ValueError):
            keep = None
        if keep is not None and keep <= 0:
            keep = None
        # `q_src` = the English the curator typed before the row editor translated
        # it into the line language (2026-10-10, Pizza Sauce → 'salsa per pizza').
        # Provenance only: the search runs `q` verbatim; q_src is shown on the form
        # and in the refresh log so a translated line is never mistaken for a typo.
        q_src = item.get("q_src") if isinstance(item, dict) else None
        q_src = (str(q_src).strip() or None) if q_src not in (None, "") else None
        if q_src is not None and q_src.lower() == str(q).strip().lower():
            q_src = None
        out.append({"q": q, "n": n, "gl": gl, "hl": hl, "keep": keep, "q_src": q_src})
    return out


def video_lines(dish: dict) -> list[dict]:
    """The YouTube lines a dish searches, locales resolved: its own
    (`video_query_rows`, set on the dish form) or, when it has none, its web
    lines without search operators, one per language
    (intake.youtube_search.default_lines). [{q, n, gl, hl, q_src}]."""
    own = dish.get("video_query_rows")
    if own:
        return resolve_query_locales([dict(r) for r in own], dish.get("source_language"))
    from intake.youtube_search import default_lines
    web = resolve_query_locales([dict(r) for r in (dish.get("query_rows") or [])], dish.get("source_language"))
    return [dict(r, n=None, q_src=None) for r in default_lines(web)]


def line_key(row: dict) -> str:
    """Identity of ONE search line: its text AND its locale.

    Query TEXT is not identity in a blended dish: "Pasta al Forno" (us/en) and
    "Pasta al Forno" (it/it, keep=5) are two lines with one text. Reserved seats
    were keyed on the text, so English pages found by the US line spent the
    Italian line's seats - job #2050 gave all 5 "Italian" seats to American
    blogs (found 2026-09-18). The default locale keeps the bare text, so every
    single-locale dish reads exactly as before."""
    q = (row.get("q") or "").strip()
    gl = (row.get("gl") or "us").lower()
    hl = (row.get("hl") or "en").lower()
    return q if (gl, hl) == ("us", "en") else f"{q} [gl={gl} hl={hl}]"


def max_ttl_days() -> int:
    """Hard cap on refresh_ttl_days (System → Limits, dish_max_refresh_ttl_days).
    A typo of 1180 for 180 sat on Stuffed Mushrooms until 2026-09-10."""
    try:
        from input.pipeline import system_config as _cfg
        return int(_cfg.get_setting("dish_max_refresh_ttl_days", 365))
    except Exception:
        return 365


def query_texts(rows) -> list[str]:
    """Just the query strings, in order — the LEGACY projection.

    Every existing consumer (compose_dish_text, dish_signal, identity_card,
    build_query_batch) does `str(q)` over this list. Handing them a dict
    would stringify it into the embedding text and silently stale every dish
    vector, so `row_to_dict` keeps serving strings under `queries` and
    publishes the rows separately. Consumers move over one at a time.
    """
    return [r["q"] for r in normalize_query_rows(rows)]


def validate_query_rows(raw, *, max_n: Optional[int] = None) -> list[dict]:
    """Normalize + validate. Raises ValueError; endpoints turn that into 400."""
    if not isinstance(raw, (list, str, dict)) or (isinstance(raw, list) and not raw):
        raise ValueError("queries must be a non-empty array")
    rows = normalize_query_rows(raw)
    if not rows:
        raise ValueError("queries must contain at least one non-empty query")
    for r in rows:
        if r["n"] is not None:
            if r["n"] <= 0:
                raise ValueError(f"select size for {r['q']!r} must be positive")
            if max_n is not None and r["n"] > max_n:
                raise ValueError(
                    f"select size {r['n']} for {r['q']!r} exceeds the max of "
                    f"{max_n} (raise it in System → Limits)")
        for field in ("gl", "hl"):
            if r[field] is not None and not _CODE_RE.match(r[field]):
                raise ValueError(
                    f"{field} for {r['q']!r} must be a two-letter code "
                    f"(got {r[field]!r}) — store the CODE, not a display name")
        if r["gl"] is not None and r["gl"] not in _ISO_COUNTRIES:
            hint = _GL_FOR_LANG.get(r["gl"])
            raise ValueError(
                f"gl for {r['q']!r} is {r['gl']!r}, which is not a country - it looks like "
                f"the language code in the country field"
                + (f"; the country for hl={r['gl']} is {hint!r}" if hint else "")
                + " (Scale SERP rejects the whole search when gl is not a country)")
        if r.get("keep") is not None and r["keep"] > 50:
            raise ValueError(
                f"reserved slots for {r['q']!r} ({r['keep']}) look like a typo "
                f"— reservations are a handful of winner seats, not a pool size")
    return rows


def row_to_dict(row: tuple) -> dict:
    """Convert a SELECT * row into the dict shape every endpoint returns.

    `queries` is stored as a JSON string in SQLite; we materialize it to
    a list here so the API surfaces a real array. Adds a derived
    `is_due` field based on refresh_ttl_days + last_refreshed, and a
    derived `last_run_log_url` for the form's "View latest log" link.

    Emits BOTH shapes during the rollout: `queries` stays a list of plain
    strings for the four existing consumers, and `query_rows` carries the
    canonical rows (select size + locale). See normalize_query_rows.
    """
    (name, queries_json, top_n_serpapi, top_n_final, ttl_days,
     last_refreshed, last_run_status, last_run_count, notes,
     created_at, updated_at, last_run_log_filename,
     last_ou_fit, last_run_bottom_ou, description, chapter,
     embedding_text, embedding_model, embedding_updated_at,
     identity_card_json, competitiveness_pct, field_clout, display_name,
     source_language, aliases_json, story, ethnicity, origin_region,
     cook_notes_json, preview_image, story_source, ethnicity_source,
     origin_region_source, cook_notes_source, editorial_enriched_at, parent,
     video_search, video_top_n, video_queries_json) = row
    try:
        queries_raw = json.loads(queries_json) if queries_json else []
    except Exception:
        queries_raw = []
    query_rows = normalize_query_rows(queries_raw)
    queries = [r["q"] for r in query_rows]
    try:
        video_raw = (video_queries_json if isinstance(video_queries_json, list)
                     else json.loads(video_queries_json) if video_queries_json else None)
    except Exception:
        video_raw = None
    video_rows = normalize_query_rows(video_raw) if video_raw else None
    try:
        ou_fit = json.loads(last_ou_fit) if last_ou_fit else None
    except Exception:
        ou_fit = None
    try:
        identity_card = json.loads(identity_card_json) if identity_card_json else None
    except Exception:
        identity_card = None
    try:
        aliases = json.loads(aliases_json) if aliases_json else []
        if not isinstance(aliases, list):
            aliases = []
    except Exception:
        aliases = []
    return {
        "name": name,
        "queries": queries,          # legacy projection: plain strings
        "query_rows": query_rows,    # canonical: {q, n, gl, hl}
        "top_n_serpapi": top_n_serpapi,
        "top_n_final": top_n_final,
        "refresh_ttl_days": ttl_days,
        "last_refreshed": last_refreshed,
        "last_run_status": last_run_status,
        "last_run_count": last_run_count,
        "notes": notes,
        "created_at": created_at,
        "updated_at": updated_at,
        "is_due": is_due(ttl_days, last_refreshed),
        "next_run_at": next_run_at(ttl_days, last_refreshed),
        "last_run_log_filename": last_run_log_filename,
        "last_run_log_url": f"/logs/{last_run_log_filename}" if last_run_log_filename else None,
        "last_ou_fit": ou_fit,
        "last_run_bottom_ou": last_run_bottom_ou,
        "description": description,
        "chapter": chapter,
        # Embedding cache metadata (not the BLOB itself — 6KB of binary
        # is useless to the client). The text + model + timestamp let
        # the dish form show "this is what we fed the embedder, on
        # this date, with this model" so the curator can verify
        # matching is using the description they wrote.
        "embedding_text": embedding_text,
        "embedding_model": embedding_model,
        "embedding_updated_at": embedding_updated_at,
        "identity_card": identity_card,
        "competitiveness_pct": competitiveness_pct,
        "field_clout": field_clout,
        # Cosmetic label; `name` is the key. Resolved here so every reader gets a
        # ready-to-show value without repeating the fallback.
        "display_name": (display_name or "").strip() or name,
        "display_name_set": bool((display_name or "").strip()),
        # '' rather than None: the editor's <select> matches on string equality,
        # and "not stated" is a real, selectable option rather than a missing one.
        "source_language": (source_language or "").strip().lower(),
        # Other names this dish answers to — feeds the matcher's name-exact
        # override (an alias claims recipes as strongly as the name itself).
        "aliases": aliases,
        # Dish-level editorial (2026-08-31): drafted by ✨, curator-owned.
        "story": story or "",
        "ethnicity": ethnicity or "",
        "origin_region": origin_region or "",
        "cook_notes": _decode_cook_notes(cook_notes_json),
        # Where each editorial field came from: 'curator' | 'enrich' | None (blank).
        # See dish_story.py — fill() never replaces a curator value.
        "story_source": story_source,
        "ethnicity_source": ethnicity_source,
        "origin_region_source": origin_region_source,
        "cook_notes_source": cook_notes_source,
        "editorial_enriched_at": editorial_enriched_at,
        "preview_image": preview_image,
        # PARENT DISH (dish parent plan, 2026-12-05): the parent's immutable `name`,
        # None = top of its family. Written only through dish_parents.decide()/unlink().
        "parent": parent,
        # The dish's YouTube search: on unless switched off; the most videos kept;
        # its own lines (None = the web lines without operators, which the dish
        # endpoint shows as `video_queries_default`).
        "video_search": video_search is None or bool(video_search),
        "video_top_n": video_top_n,
        "video_top_n_effective": video_top_n or VIDEO_TOP_N_DEFAULT,
        "video_query_rows": video_rows,
        # rejects fetched on-demand via /dishes/<name>/rejects
    }


def _decode_cook_notes(raw) -> dict:
    try:
        d = json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


_SELECT_ALL_COLS = (
    "name, queries, top_n_serpapi, top_n_final, refresh_ttl_days, "
    "last_refreshed, last_run_status, last_run_count, notes, "
    "created_at, updated_at, last_run_log_filename, "
    "last_ou_fit, last_run_bottom_ou, description, chapter, "
    "embedding_text, embedding_model, embedding_updated_at, identity_card, "
    "competitiveness_pct, field_clout, display_name, source_language, aliases, "
    "story, ethnicity, origin_region, cook_notes, preview_image, "
    "story_source, ethnicity_source, origin_region_source, cook_notes_source, "
    "editorial_enriched_at, parent, video_search, video_top_n, video_queries"
)


def recompute_competitiveness(conn: sqlite3.Connection) -> dict:
    """Nightly chapter rollup: for every chapter, rank its dishes by field clout
    (avg DA+PA of their kind=top winners) and store each dish's in-chapter
    percentile (0-100) on dishes.competitiveness_pct. high = a popular/contested
    dish, low = niche. This is a CROSS-dish aggregate — it drifts whenever any
    sibling refreshes — so it lives OFF the hot refresh path, recomputed whole
    here. Singleton chapters get NULL (a percentile of one is meaningless).
    Returns {chapters, dishes_updated}."""
    # Each dish is ranked in ITS OWN chapter (dishes.chapter), over all its top
    # winners. Until 2026-12-04 this grouped by each winner's own classified
    # chapter, so a dish with winners in two chapters (Agnolotti: 15 in Pasta &
    # Noodles, 1 in Soups & Stews) came back as two groups: its clout was written
    # once per group, the last write won in whatever order GROUP BY returned
    # (1,333 groups for 883 dishes), and the stray winner entered the dish into
    # the other chapter's percentile ranking too.
    rows = conn.execute(db_lib.sql(
        "SELECT d.chapter, d.name, "
        # NO COALESCE TO 0. An unmeasured winner used to contribute 0 to its
        # dish's field clout, dragging the average down and making the dish read
        # as quieter/nicher than it is — which then propagates to
        # competitiveness_pct and the authority commentary. `da + pa` is NULL
        # when either side is, and AVG ignores NULLs, so those rows are
        # excluded from the mean instead of counted as zero. A dish whose
        # winners are ALL unmeasured yields NULL and is skipped below, which is
        # the honest outcome: no clout figure, rather than a clout of 0.
        # (curator 2026-08-06: empty stats stay out of aggregates.)
        "AVG(json_extract(m.data,'$._scoring.domainAuthority') "
        "  + json_extract(m.data,'$._scoring.pageAuthority')) AS avg_power "
        "FROM master_recipes m JOIN dishes d ON d.name = m.dish_key "
        "WHERE json_extract(m.data,'$._master.kind') = 'top' "
        "  AND d.chapter IS NOT NULL "
        "GROUP BY d.chapter, d.name",
        # Postgres: the generated columns (same values).
        "SELECT d.chapter, d.name, AVG(m.domain_authority + m.page_authority) "
        "FROM master_recipes m JOIN dishes d ON d.name = m.dish_key "
        "WHERE m.master_kind = 'top' AND d.chapter IS NOT NULL "
        "GROUP BY d.chapter, d.name")
    ).fetchall()
    by_chapter: dict[str, list] = {}
    for chapter, dish, ap in rows:
        if dish is None or ap is None:
            continue
        by_chapter.setdefault(chapter, []).append((dish, float(ap)))

    # A within-chapter percentile is only meaningful with enough dishes — in a
    # 2-dish chapter `below/(n-1)*100` collapses to a meaningless 100/0. So always
    # store the ABSOLUTE field clout (avg winner DA+PA), but only assign the
    # popular/niche percentile at or above this floor; below it a dish carries its
    # clout but no rank (the UI shows clout + "too few dishes to rank").
    MIN_RANK = 4
    chapters_done = dishes_updated = 0
    ranked: set = set()
    for chapter, members in by_chapter.items():
        # Compared at 6 decimals: two dishes with the same mean must tie whatever
        # order the engine summed their winners in (SQLite and Postgres differ in
        # the last bit).
        powers = [round(ap, 6) for _d, ap in members]
        rankable = len(members) >= MIN_RANK
        for dish, ap in members:
            pct = None
            if rankable:
                below = sum(1 for p in powers if p < round(ap, 6))
                pct = round(below / (len(powers) - 1) * 100, 1)
            conn.execute(
                "UPDATE dishes SET field_clout = ?, competitiveness_pct = ? WHERE name = ?",
                (round(ap, 1), pct, dish))
            dishes_updated += 1
            ranked.add(dish)
        if rankable:
            chapters_done += 1
    # A dish with no measured top winner left (all unmeasured, or its winners
    # moved to another dish) has no clout figure: clear it rather than leave the
    # last one standing (2026-12-04; it used to keep a stale value forever).
    stale = [n for (n,) in conn.execute(
        "SELECT name FROM dishes WHERE field_clout IS NOT NULL OR competitiveness_pct IS NOT NULL")
        if n not in ranked]
    for n in stale:
        conn.execute("UPDATE dishes SET field_clout = NULL, competitiveness_pct = NULL WHERE name = ?", (n,))
    conn.commit()
    return {"chapters": chapters_done, "dishes_updated": dishes_updated, "dishes_cleared": len(stale)}


def list_dishes(conn: sqlite3.Connection) -> list[dict]:
    """Return all dishes, newest first by created_at."""
    rows = conn.execute(
        f"SELECT {_SELECT_ALL_COLS} FROM dishes ORDER BY created_at DESC"
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def _best_images_sql(one_dish: bool):
    """The per-dish thumbnail query, rows of (dish, img, rank). SQLite scans every
    candidate and the caller's loop keeps, per dish, the lowest rank (missing =
    9999; ties to the first row, i.e. the lowest id) with a non-blank image.
    Postgres makes that same pick in SQL and returns one row per dish, so the
    loop just copies it, from the card_image / master_rank generated columns
    (pgmigrate) so the scan never opens the JSON."""
    lite = ("""
        SELECT json_extract(data, '$._master.dish') AS dish,
               COALESCE(
                   NULLIF(json_extract(data, '$._source.previewImage'), ''),
                   json_extract(data, '$.image[0]')
               ) AS img,
               COALESCE(CAST(json_extract(data, '$._master.rank') AS INTEGER), 9999) AS rank
        FROM master_recipes
        WHERE json_extract(data, '$._master.dish') IS NOT NULL
""" + (" AND dish_key = ?" if one_dish else ""))
    return db_lib.sql(
        lite,
        f"""
        SELECT DISTINCT ON (dish_key) dish_key, card_image, COALESCE(master_rank, 9999) AS rank
        FROM master_recipes
        WHERE dish_key IS NOT NULL{" AND dish_key = %s" if one_dish else ""}
          AND card_image IS NOT NULL AND card_image <> ''
        ORDER BY dish_key, rank, id
        """)


def representative_images(conn: sqlite3.Connection) -> dict:
    """{dish_name: image_url} — each dish's card image DERIVED from its recipes (the
    recipe table), not a stored column. For each dish, picks the best-RANKED master
    recipe (`_master.rank`) that actually HAS an image, preferring the cooped og-thumb
    (`_source.previewImage`) over the hotlinked schema.org `image[0]`.

    Phase 0 of docs/recipe-table-backed-lists.md — reads straight from `master_recipes`
    via `_master.dish`, NOT the `dish_run_data_points` ledger (that join over every
    run's rows × JSON-extracting big blobs cost ~18s; this single scan is ~70ms and
    covers legacy dishes too). `_master.rank`/`kind='top'` is the denormalized label the
    top-recipes tiles deliberately distrust for RANKING, but for a thumbnail it's fine —
    any decent top recipe's hero. No denormalized `dishes.image` data is introduced."""
    sql = _best_images_sql(False)
    try:
        best: dict = {}   # dish -> (rank, img)
        for dish, img, rank in conn.execute(sql).fetchall():
            if not dish or not img:
                continue
            if dish not in best or rank < best[dish][0]:
                best[dish] = (rank, img)
        return {dish: rank_img[1] for dish, rank_img in best.items()}
    except Exception as e:
        print(f"[dishes] representative_images failed: {e}")
        return {}


def refresh_preview_images(conn: sqlite3.Connection, only_dish: str | None = None,
                           log=print) -> int:
    """MATERIALIZE the derived card thumbnail into dishes.preview_image.

    2026-09-03 curator call ("why are we recomputing the thumbnail every time…
    we should just store it"): the per-load derivation cost 275ms of JSON-parsing
    ~4k master rows on EVERY /dishes fetch. The value is still 100% derived from
    master_recipes (same pick: best-ranked master with an image, og-thumb over
    hotlink) — it is just derived at WRITE time now, at the three moments the
    inputs can change: the end of a dish_refresh (that dish only), after the
    nightly dish_rematch sweep (rows move between dishes), and the one-time
    startup backfill. Prints every row it changes (bulk-UPDATE visibility rule).

    Returns the number of dish rows updated. `only_dish` scopes both the scan
    (via the indexed dish_key generated column) and the writes to one dish."""
    sql = _best_images_sql(bool(only_dish))
    args: tuple = (only_dish,) if only_dish else ()
    best: dict = {}   # dish -> (rank, img)
    for dish, img, rank in conn.execute(sql, args):
        if not dish or not img:
            continue
        if dish not in best or rank < best[dish][0]:
            best[dish] = (rank, img)

    where, wargs = ("WHERE name = ?", (only_dish,)) if only_dish else ("", ())
    changed = 0
    for name, stored in conn.execute(
            f"SELECT name, preview_image FROM dishes {where}", wargs):
        new = (best.get(name) or (None, None))[1]
        if new != stored:
            conn.execute("UPDATE dishes SET preview_image = ? WHERE name = ?",
                         (new, name))
            changed += 1
            log(f"[dishes] preview_image {name!r}: "
                f"{(stored or '(none)')[:60]} -> {(new or '(none)')[:60]}")
    if changed:
        conn.commit()
    return changed


def get_dish(conn: sqlite3.Connection, name: str) -> Optional[dict]:
    """Look up by name (case-insensitive — table uses COLLATE NOCASE)."""
    row = conn.execute(
        f"SELECT {_SELECT_ALL_COLS} FROM dishes WHERE name = ?",
        (name,),
    ).fetchone()
    return row_to_dict(row) if row else None


def dish_limits():
    """(max_serpapi_per_query, max_final) hard caps from the DB system config
    (default 200 each). Guards against an accidental fat-finger — e.g. tabbing
    past the 25 default and typing 50 yields 2550, which would ask SerpAPI for
    2550 rows PER QUERY and blow up cost + rate limits. Editable in System →
    Limits."""
    max_serp = max_final = 200
    try:
        from input.pipeline import system_config as cfg
        max_serp = int(cfg.get_setting("dish_max_serpapi", 200))
        max_final = int(cfg.get_setting("dish_max_final", 200))
    except Exception:
        pass
    return max_serp, max_final


def validate_create_payload(payload: dict) -> tuple[str, list[str], int, int, Optional[int], Optional[str], Optional[str]]:
    """Validate a POST /dishes body. Returns (name, queries, top_n_serpapi,
    top_n_final, refresh_ttl_days, notes, description).
    Raises ValueError on any problem; the endpoint converts that to a 400."""
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValueError("name is required and must be non-empty")
    _max_serp, _max_final = dish_limits()
    # Accepts BOTH the legacy array-of-strings and the canonical rows, so an
    # un-migrated client keeps posting strings and gets default locale + the
    # dish's top_n_serpapi. Returns rows; create_dish stores them.
    queries = validate_query_rows(payload.get("query_rows", payload.get("queries")),
                                  max_n=_max_serp)
    # Omitted counts fall back to the NEW-DISH PROFILE in the system record
    # (dish_default_top_n_*), the same numbers the Add form pre-fills - not the
    # 25/10 that used to be hard-coded here and disagreed with the coverage page.
    def _profile(key: str, fallback: int) -> int:
        try:
            from input.pipeline import system_config as _cfgp
            return int(_cfgp.get_setting(key, fallback) or fallback)
        except Exception:
            return fallback
    top_n_serpapi = int(payload.get("top_n_serpapi") or _profile("dish_default_top_n_serpapi", 40))
    if top_n_serpapi <= 0:
        raise ValueError("top_n_serpapi must be positive")
    if top_n_serpapi > _max_serp:
        raise ValueError(f"top_n_serpapi {top_n_serpapi} exceeds the max of {_max_serp} "
                         f"(raise it in System → Limits)")
    top_n_final = int(payload.get("top_n_final") or _profile("dish_default_top_n_final", 15))
    if top_n_final <= 0:
        raise ValueError("top_n_final must be positive")
    if top_n_final > _max_final:
        raise ValueError(f"top_n_final {top_n_final} exceeds the max of {_max_final} "
                         f"(raise it in System → Limits)")

    if "refresh_ttl_days" in payload:
        ttl_raw = payload.get("refresh_ttl_days")
    else:
        # Omitted entirely: the admin-editable default (System → Limits).
        try:
            from input.pipeline import system_config as _cfg
            ttl_raw = _cfg.get_setting("dish_refresh_ttl_default_days", 180)
        except Exception:
            ttl_raw = 180
    if ttl_raw is None or ttl_raw == "":
        ttl: Optional[int] = None
    else:
        ttl = int(ttl_raw)
        if ttl <= 0:
            raise ValueError("refresh_ttl_days must be positive or null")
        if ttl > max_ttl_days():
            raise ValueError(f"refresh_ttl_days {ttl} exceeds the max of {max_ttl_days()} "
                             f"(raise it in System → Limits)")

    notes = payload.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError("notes must be a string or null")
    notes = (notes or None) if notes is None else notes.strip() or None

    description = payload.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be a string or null")
    description = (description.strip() or None) if isinstance(description, str) else None

    return name, queries, top_n_serpapi, top_n_final, ttl, notes, description


def create_dish(conn: sqlite3.Connection, *,
                name: str,
                queries: list[str],
                top_n_serpapi: int = 25,
                top_n_final: int = 10,
                refresh_ttl_days: Optional[int] = -1,
                notes: Optional[str] = None,
                description: Optional[str] = None) -> dict:
    """Insert a new dish. Raises sqlite3.IntegrityError on name
    collision (caller maps to 409). Returns the created dict.

    `queries` accepts either shape — the validator hands us canonical rows,
    but scripts and tests call this directly with plain strings. Normalizing
    here means the column only ever holds rows.
    """
    now = datetime.now(timezone.utc).isoformat()
    # -1 = not given: the admin default (System -> Limits), the same one the
    # create form and endpoint use. It was a hard 30 here, so dishes made by
    # scripts got a 30-day TTL while form-made ones got 180 (curator 12-20:
    # "all ttls should be 180"). None still means manual-only.
    if refresh_ttl_days == -1:
        try:
            from input.pipeline import system_config as _cfg
            refresh_ttl_days = int(_cfg.get_setting("dish_refresh_ttl_default_days", 180))
        except Exception:
            refresh_ttl_days = 180
    rows = normalize_query_rows(queries)
    conn.execute(
        "INSERT INTO dishes (name, queries, top_n_serpapi, top_n_final, "
        "refresh_ttl_days, notes, created_at, updated_at, description) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, json.dumps(rows, ensure_ascii=False), top_n_serpapi, top_n_final,
         refresh_ttl_days, notes, now, now, description),
    )
    conn.commit()
    created = get_dish(conn, name)  # round-trip so we return the canonical shape
    _refresh_dish_embedding(conn, created)
    return created


def _refresh_dish_embedding(conn: sqlite3.Connection, dish_row: Optional[dict]) -> None:
    """Bring the dish's vector back in step with the row that was just written.

    This lives HERE, at the write, and not in the HTTP endpoints where it used
    to sit. `compose_dish_text` is built from name + description + queries (or
    the identity_card), so any write can invalidate the vector — and an
    invariant that each caller has to remember is one a caller eventually
    forgets. It already had: only the two endpoints re-embedded, so a script,
    a job or the jobs CLI editing a dish left `dishes.embedding` and
    `dishes_vec` describing the OLD queries, silently, with no error to notice.

    Cheap to call unconditionally: `ensure_dish_embedding` is content-addressed
    (it compares the stored `embedding_text` against the freshly composed text)
    so an update that did not change the embed text costs one string compare and
    no API call. Best-effort by design — a dish write must not fail because the
    embedding provider is down; the staleness check will catch it on the next
    write, and scripts/check_embeddings.py is the backstop.
    """
    if not dish_row:
        return
    try:
        from input.pipeline.embeddings import ensure_dish_embedding
        ensure_dish_embedding(conn, dish_row)
    except Exception as e:
        print(f"[EMBED] dish {dish_row.get('name')!r} re-embed failed: "
              f"{type(e).__name__}: {e}")


# The fields PATCH is allowed to update. `name` is intentionally absent —
# it's the join key into master_recipes._master.dish, so renaming would
# orphan recipes. To "rename", caller deletes + recreates (which deletes
# the master rows too — intentional cascade).
_PATCHABLE = {
    # `queries` = the legacy array of strings; `query_rows` = the canonical
    # {q, n, gl, hl}. Both accepted, both write the same column.
    "queries", "query_rows", "top_n_serpapi", "top_n_final",
    "refresh_ttl_days", "notes",
    "description", "display_name", "source_language", "aliases",
    "story", "ethnicity", "origin_region", "cook_notes",
    "video_search", "video_top_n", "video_query_rows",
}

# Videos a dish keeps from all its YouTube lines together, when it states no
# number of its own (curator 2026-12-23: "default to 5").
VIDEO_TOP_N_DEFAULT = 5
# The most a dish may keep; each kept video is extracted (a model call) and,
# when spoken, method-checked (another).
VIDEO_TOP_N_MAX = 20
# Results one YouTube line may look at. One results page holds about 20; more
# come 20 at a time, as when scrolling. Past ~60 they are rarely about the dish.
VIDEO_LINE_MAX = 60

# ISO 639-1 codes the translator can actually handle — _LANG_NAMES in
# intake/translate.py is the source of truth; '' clears the field back to
# "not stated". Validated rather than free-text because a typo'd 'ch' would
# silently read as foreign and lift the OU floor on an English dish.
def _source_langs() -> set:
    from intake.translate import _LANG_NAMES
    return {"en", *_LANG_NAMES}


_SOURCE_LANGS = _source_langs()


def update_dish(conn: sqlite3.Connection, name: str, patch: dict) -> Optional[dict]:
    """Apply a partial update to a dish row. Returns the updated dict, or
    None if the row doesn't exist. Raises ValueError on field-validation
    failures."""
    existing = get_dish(conn, name)
    if existing is None:
        return None

    sets: list[str] = []
    params: list = []

    _max_serp, _max_final = dish_limits()

    # `query_rows` wins when present (the canonical shape); `queries` remains
    # accepted so the current editor, which posts plain strings, keeps working.
    # NOTE for the UI phase: a client that posts bare strings RESETS n/gl/hl to
    # their defaults, because a string carries no locale to preserve. Harmless
    # today — nothing can author a non-default row yet — but the editor must
    # send query_rows in the same release that lets a curator set them.
    if "query_rows" in patch or "queries" in patch:
        raw = patch.get("query_rows", patch.get("queries"))
        rows = validate_query_rows(raw, max_n=_max_serp)
        # Stored AS POSTED — None gl/hl means "follow the dish" and is kept
        # None (resolve_query_locales fills it at refresh time). No save-time
        # stamping any more: a later Sources-in change retargets default rows
        # automatically on their next run, and an explicit locale — including
        # an explicit us/en on a foreign dish — survives every edit.
        sets.append("queries = ?")
        params.append(json.dumps(rows, ensure_ascii=False))
    if "top_n_serpapi" in patch:
        v = int(patch["top_n_serpapi"])
        if v <= 0:
            raise ValueError("top_n_serpapi must be positive")
        if v > _max_serp:
            raise ValueError(f"top_n_serpapi {v} exceeds the max of {_max_serp} "
                             f"(raise it in System → Limits)")
        sets.append("top_n_serpapi = ?")
        params.append(v)

    if "top_n_final" in patch:
        v = int(patch["top_n_final"])
        if v <= 0:
            raise ValueError("top_n_final must be positive")
        if v > _max_final:
            raise ValueError(f"top_n_final {v} exceeds the max of {_max_final} "
                             f"(raise it in System → Limits)")
        sets.append("top_n_final = ?")
        params.append(v)

    if "refresh_ttl_days" in patch:
        raw = patch["refresh_ttl_days"]
        if raw is None or raw == "":
            sets.append("refresh_ttl_days = NULL")
        else:
            v = int(raw)
            if v <= 0:
                raise ValueError("refresh_ttl_days must be positive or null")
            if v > max_ttl_days():
                raise ValueError(f"refresh_ttl_days {v} exceeds the max of {max_ttl_days()} "
                                 f"(raise it in System → Limits)")
            sets.append("refresh_ttl_days = ?")
            params.append(v)

    if "notes" in patch:
        n = patch["notes"]
        if n is None:
            sets.append("notes = NULL")
        else:
            if not isinstance(n, str):
                raise ValueError("notes must be a string or null")
            stripped = n.strip()
            if stripped:
                sets.append("notes = ?")
                params.append(stripped)
            else:
                sets.append("notes = NULL")

    if "description" in patch:
        d = patch["description"]
        if d is None:
            sets.append("description = NULL")
        else:
            if not isinstance(d, str):
                raise ValueError("description must be a string or null")
            stripped = d.strip()
            if stripped:
                sets.append("description = ?")
                params.append(stripped)
            else:
                sets.append("description = NULL")
        # THE DESCRIPTION DRIVES THE IDENTITY CARD (2026-11-27). The card is what a
        # recipe is matched against, and it is generated from the description
        # ("Curator description: ..."). A curator who corrects the description
        # ("Sauce Jean Vignard is not a brown sauce") must get a card that agrees,
        # so a changed description drops the card; the embedding refresh at the
        # end of this function regenerates it from the new words. A CLEARED
        # description is regenerated too, which is the "try again" button.
        _new_desc = (d or "").strip() if isinstance(d, str) else ""
        if _new_desc != (existing.get("description") or "").strip():
            sets.append("identity_card = NULL")

    if "display_name" in patch:
        dn = patch["display_name"]
        if dn is None:
            sets.append("display_name = NULL")
        else:
            if not isinstance(dn, str):
                raise ValueError("display_name must be a string or null")
            stripped = dn.strip()
            # Blank or identical to the key -> store NULL so it falls back to name.
            if stripped and stripped != name:
                sets.append("display_name = ?")
                params.append(stripped)
            else:
                sets.append("display_name = NULL")

    # Editorial fields: the editor posts all four on every Save, so the source
    # stamp moves only when the VALUE moves — an untouched enrich-written story
    # stays 'enrich'; a typed or edited one becomes 'curator'; a cleared one
    # loses its stamp (and is blank again for dish_story.fill to refill).
    for _f in ("story", "ethnicity", "origin_region"):
        if _f in patch:
            v = patch[_f]
            if v is None or (isinstance(v, str) and not v.strip()):
                sets.append(f"{_f} = NULL")
                sets.append(f"{_f}_source = NULL")
            elif isinstance(v, str):
                sets.append(f"{_f} = ?")
                params.append(v.strip())
                if v.strip() != (existing.get(_f) or "").strip():
                    sets.append(f"{_f}_source = 'curator'")
            else:
                raise ValueError(f"{_f} must be a string or null")

    if "cook_notes" in patch:
        # {"tips": [...], "techniques": [...], "landmines": [...]} — each a
        # list of strings. Blank/None clears; unknown keys rejected so a
        # typo'd section never silently vanishes.
        cn = patch["cook_notes"]
        if cn is None or cn == {} or cn == "":
            sets.append("cook_notes = NULL")
        else:
            if not isinstance(cn, dict):
                raise ValueError("cook_notes must be an object or null")
            bad = set(cn.keys()) - {"tips", "techniques", "landmines"}
            if bad:
                raise ValueError(f"cook_notes: unknown sections {sorted(bad)}")
            clean = {}
            for k in ("tips", "techniques", "landmines"):
                items = [str(x).strip() for x in (cn.get(k) or []) if str(x).strip()]
                if items:
                    clean[k] = items
            if clean:
                sets.append("cook_notes = ?")
                params.append(json.dumps(clean, ensure_ascii=False))
                if clean != (existing.get("cook_notes") or {}):
                    sets.append("cook_notes_source = 'curator'")
            else:
                sets.append("cook_notes = NULL")
                sets.append("cook_notes_source = NULL")

    if "aliases" in patch:
        # Other names this dish answers to. Feeds name_index -> the matcher's
        # name-exact override, so an alias claims recipes exactly as strongly
        # as the dish's own name — that's the point (a likelyDish of
        # 'Spaghetti alla Nerano' routes to 'alla Nerano'). Accepts a list of
        # strings or one newline/comma-separated string; blank/None clears.
        raw = patch["aliases"]
        if raw is None:
            items = []
        elif isinstance(raw, str):
            items = [p.strip() for chunk in raw.splitlines()
                     for p in chunk.split(",")]
        elif isinstance(raw, list):
            items = [str(p).strip() for p in raw]
        else:
            raise ValueError("aliases must be a list, a string, or null")
        seen: set = set()
        cleaned = []
        for a in items:
            if not a or a.lower() == name.lower() or a.lower() in seen:
                continue
            seen.add(a.lower())
            cleaned.append(a)
        if cleaned:
            sets.append("aliases = ?")
            params.append(json.dumps(cleaned, ensure_ascii=False))
        else:
            sets.append("aliases = NULL")

    if "video_search" in patch:
        sets.append("video_search = ?")
        params.append(1 if bool(patch["video_search"]) else 0)
    if "video_top_n" in patch:
        raw = patch["video_top_n"]
        if raw is None or raw == "":
            sets.append("video_top_n = NULL")
        else:
            v = int(raw)
            if not 1 <= v <= VIDEO_TOP_N_MAX:
                raise ValueError(f"videos kept must be 1 to {VIDEO_TOP_N_MAX}")
            sets.append("video_top_n = ?")
            params.append(v)
    if "video_query_rows" in patch:
        raw = patch["video_query_rows"]
        if raw is None or raw == [] or raw == "":
            # Cleared -> the lines are derived from the web lines again.
            sets.append("video_queries = NULL")
        else:
            rows = validate_query_rows(raw, max_n=VIDEO_LINE_MAX)
            for r in rows:
                r.pop("keep", None)   # no reserved seats on the video side
            sets.append("video_queries = ?")
            params.append(json.dumps(rows, ensure_ascii=False))

    if "source_language" in patch:
        sl = patch["source_language"]
        if sl is None or (isinstance(sl, str) and not sl.strip()):
            # Explicitly cleared -> back to inferring from the query text.
            sets.append("source_language = NULL")
        else:
            if not isinstance(sl, str):
                raise ValueError("source_language must be a string or null")
            code = sl.strip().lower()[:2]
            if code not in _SOURCE_LANGS:
                raise ValueError(
                    f"source_language {sl!r} is not a supported ISO 639-1 code "
                    f"({', '.join(sorted(_SOURCE_LANGS))})")
            sets.append("source_language = ?")
            params.append(code)

    extras = set(patch.keys()) - _PATCHABLE
    if extras:
        raise ValueError(f"non-patchable fields in body: {sorted(extras)}")

    if not sets:
        # No updatable fields supplied — return the existing row unchanged.
        return existing

    sets.append("updated_at = ?")
    params.append(datetime.now(timezone.utc).isoformat())
    params.append(name)

    conn.execute(
        f"UPDATE dishes SET {', '.join(sets)} WHERE name = ?",
        params,
    )
    conn.commit()
    updated = get_dish(conn, name)
    # Deliberately AFTER the write and NOT on the no-op early return above: a
    # patch that changed nothing cannot have staled the vector.
    _refresh_dish_embedding(conn, updated)
    return updated


def delete_dish(conn: sqlite3.Connection, name: str) -> bool:
    """Delete a dish row + its dish_rejects rows. Returns True if the
    dish row was removed.

    NOTE: this does NOT yet cascade-delete the dish's top-kind rows in
    master_recipes — that's done by the in-process refresh logic when
    #3 lands. For now the dish row goes; any existing master rows
    stamped with `_master.dish == name` (if/when they exist) stay
    until the next batch refresh. Tracked in project_dish_library.md.
    """
    # Load sqlite-vec so the trg_dish_vec_cleanup AFTER DELETE trigger
    # (which deletes the dishes_vec row) can run; without the module
    # loaded the DELETE below would fail. Best-effort — if the extension
    # is genuinely absent there's no vec table to keep in sync anyway.
    _enable_vec_best_effort(conn)
    # Wipe the per-run reject rows first so they don't dangle pointing
    # at a deleted dish.
    conn.execute("DELETE FROM dish_rejects WHERE dish_name = ?", (name,))
    # Its place links go with it (input/pipeline/places.py): a link to a dish that
    # no longer exists would still be counted under its region.
    try:
        from input.pipeline import places as _places
        _places.unlink_all_for_dish(conn, name, commit=False)   # one transaction with the dish row
    except Exception as _pe:
        print(f"[DISH-DELETE] place links for {name!r} not removed: {type(_pe).__name__}: {_pe}")
    cur = conn.execute("DELETE FROM dishes WHERE name = ?", (name,))
    conn.commit()
    return cur.rowcount > 0


def is_due(refresh_ttl_days: Optional[int], last_refreshed: Optional[str]) -> bool:
    """True when an auto-refresh agent should pick this dish up.

    Rules:
      - refresh_ttl_days is None → manual-only; never due automatically.
      - last_refreshed is None → never run; always due.
      - now - last_refreshed >= ttl_days → due.
    """
    if refresh_ttl_days is None:
        return False
    if not last_refreshed:
        return True
    try:
        last = datetime.fromisoformat(last_refreshed.replace("Z", "+00:00"))
    except Exception:
        return True  # malformed timestamp → safer to refresh
    age_days = (datetime.now(timezone.utc) - last).total_seconds() / 86400.0
    return age_days >= refresh_ttl_days


def next_run_at(refresh_ttl_days: Optional[int],
                last_refreshed: Optional[str]) -> Optional[str]:
    """The ISO-8601 UTC timestamp this dish is next DUE for an auto-refresh,
    or None when it has no automatic schedule. Derived (not stored) so it can
    never drift from the cadence — the same single-source-of-truth treatment
    as `is_due`, which it mirrors:

      - refresh_ttl_days is None  → manual-only; no scheduled run → None.
      - last_refreshed is None    → never run; due now → returns 'now'.
      - else                      → last_refreshed + refresh_ttl_days.

    The scheduler (`find_due_dishes`) decides due-ness off `is_due`; this is the
    human-facing "next run: …" date surfaced at the dish level. A malformed
    last_refreshed reads as due-now (mirrors is_due's safer-to-refresh fallback).
    """
    if refresh_ttl_days is None:
        return None
    now = datetime.now(timezone.utc)
    if not last_refreshed:
        return now.isoformat()
    try:
        last = datetime.fromisoformat(last_refreshed.replace("Z", "+00:00"))
    except Exception:
        return now.isoformat()
    return (last + timedelta(days=refresh_ttl_days)).isoformat()


def find_due_dishes(conn: sqlite3.Connection) -> list[dict]:
    """Return all dishes whose auto-refresh is due. Used by the cron-fired
    refresh_due_dishes.py agent. Filters out refresh_ttl_days IS NULL
    (manual-only) at the SQL layer; final due check is in Python."""
    rows = conn.execute(
        f"SELECT {_SELECT_ALL_COLS} FROM dishes "
        f"WHERE refresh_ttl_days IS NOT NULL "
        f"ORDER BY last_refreshed IS NULL DESC, last_refreshed ASC"
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        d = row_to_dict(r)
        if d["is_due"]:
            out.append(d)
    return out


def retire_master_membership(conn: sqlite3.Connection, *, marker: str, value: str,
                             other_marker: str, remove_fields: list,
                             also_match: tuple = None,
                             url_normalized: str = None) -> tuple:
    """TYPED-BLOCK lifecycle on the single master (the shared inline reference count).
    A recipe row carries up to two membership blocks — a dish block (`_master.dish`)
    and a domain block (`_master.publisher`). To retire one owner's claim, CLEAR that
    owner's block and drop the row ONLY when no other block remains. One copy of this
    logic, called by BOTH the dish refresh and the publisher refresh.

    For every master row whose `_master.<marker>` == value (optionally also matching
    `also_match`=(field, val), e.g. ('kind','top') to spare pinned rows): remove
    `remove_fields` from `_master`; if `_master.<other_marker>` is still set, KEEP the
    row (now owned by the other type); else DELETE it. The trg_master_vec_cleanup
    AFTER DELETE trigger drops each deleted row's vector, so we load sqlite-vec first.
    `marker`/`other_marker`/`also_match[0]` are code-literals; values are bound.
    Returns (cleared, deleted)."""
    import json as _json
    _enable_vec_best_effort(conn)
    # Postgres (2026-12-05 cut-over): the f-string hid this json_extract from the
    # port census, so every dish refresh died here after its paid search + Moz.
    # Native jsonb path text; `data` comes back as a dict there.
    pg = db_lib.is_pg()
    if pg:
        where = f"data #>> '{{_master,{marker}}}' = %s"
    else:
        where = f"json_extract(data, '$._master.{marker}') = ?"
    params = [value]
    if also_match:
        where += (f" AND data #>> '{{_master,{also_match[0]}}}' = %s" if pg
                  else f" AND json_extract(data, '$._master.{also_match[0]}') = ?")
        params.append(also_match[1])
    # Optional SINGLE-ROW scope. Retiring a whole membership is the batch case
    # (a dish refresh clearing all its kind='top' rows); revoking one Editor's
    # Choice award must touch exactly the one URL, so it passes this. Omitted =
    # unchanged behaviour for every existing caller.
    if url_normalized:
        where += " AND url_normalized = %s" if pg else " AND url_normalized = ?"
        params.append(url_normalized)
    select = f"SELECT id, data, url_normalized, updated_at FROM master_recipes WHERE {where}"
    if pg:
        from input.pipeline.pg_compat import Native
        select = Native(select)
    rows = conn.execute(select, params).fetchall()
    cleared = deleted = 0
    from input.pipeline import recipe_carry
    for rid, data, url_norm, row_updated_at in rows:
        try:
            d = data if isinstance(data, dict) else _json.loads(data)
        except Exception:
            continue
        m = d.get("_master") or {}
        if m.get(other_marker):          # other block present → keep, clear ours
            for f in remove_fields:
                m.pop(f, None)
            d["_master"] = m
            # `_master` alone, not the whole document (postgres log F6).
            conn.execute(db_lib.sql(
                "UPDATE master_recipes SET data = json_set(data, '$._master', json(?)) WHERE id = ?",
                "UPDATE master_recipes SET data = jsonb_set(data, '{_master}', %s::jsonb) "
                "WHERE id = %s"), (_json.dumps(m), rid))
            cleared += 1
        else:                            # last block → drop the row (vec trigger cleans)
            # Park what only the row holds (story, editorial, edited wording) by
            # address first, so a re-save of this URL gets it back (recipe_carry.py).
            try:
                recipe_carry.park(conn, url_norm or "", d, row_updated_at or "")
            except Exception as e:
                print(f"[CARRY] could not park {url_norm!r} (deleting anyway): {e}")
            conn.execute("DELETE FROM master_recipes WHERE id = ?", (rid,))
            deleted += 1
    conn.commit()
    return cleared, deleted


def delete_master_rows_for_dish(conn: sqlite3.Connection, dish_name: str,
                                kind: str = "top") -> int:
    """Retire a dish's master rows (clear the dish block; drop the row only if no
    domain block remains). Spares editors_choice/legacy via the kind filter. Thin
    wrapper over the shared retire_master_membership; returns rows actually deleted."""
    _cleared, deleted = retire_master_membership(
        conn, marker="dish", value=dish_name, other_marker="publisher",
        remove_fields=["dish", "exceptionalism"], also_match=("kind", kind))
    return deleted


def orphan_master_rows_for_dish(conn: sqlite3.Connection, dish_name: str,
                                kind: str = "top",
                                url_normalized: Optional[str] = None) -> tuple:
    """Release a deleted dish's master rows instead of deleting them
    (2026-08-30, curator call). These recipes passed the is-recipe gate, Moz
    scoring and a paid extract — corpus assets, and the resolution ladder
    already treats a loose nearest as evidence. Deleting them on a dish
    delete burned content the rematch would happily re-home (the duplicate-
    dish merges were exactly this: the surviving twin WANTS the rows).

    - publisher also claims the row -> clear just the dish fields (unchanged
      from the retire behavior);
    - dish-only row -> strip the whole `_master` block, KEEP the row. Its
      dish_effective falls to the match/nearest rungs immediately (or NULL
      until the next rematch stamps `_match`), and the sweep adopts it into
      the nearest surviving dish.
    The vec-index dish label is refreshed from `_match` so the KNN filter
    never reads the dead dish name. NOTE: the dish REFRESH keeps its
    delete-and-replace (delete_master_rows_for_dish) — last month's losers
    must not linger; this is for DELETING THE DISH ITSELF.

    `url_normalized` scopes it to ONE row (dish parents step 5, 2026-12-14:
    releasing a parent's winner that names a more specific child dish; the
    rest of the parent's winners stay).
    Returns (kept_publisher, orphaned)."""
    from input.pipeline import vector_store
    from input.pipeline.embeddings import bytes_to_vec
    params = [dish_name, kind]
    sqlite_sql = ("SELECT id, data, embedding FROM master_recipes WHERE "
                  "json_extract(data, '$._master.dish') = ? AND "
                  "json_extract(data, '$._master.kind') = ?")
    pg_sql = ("SELECT id, data, embedding FROM master_recipes WHERE "
              "dish_key = %s AND master_kind = %s")
    if url_normalized:
        sqlite_sql += " AND url_normalized = ?"
        pg_sql += " AND url_normalized = %s"
        params.append(url_normalized)
    rows = conn.execute(db_lib.sql(sqlite_sql, pg_sql), params).fetchall()
    kept = orphaned = 0
    for rid, data, blob in rows:
        try:
            # Postgres can hand the jsonb column back already parsed.
            d = data if isinstance(data, dict) else json.loads(data)
        except Exception:
            continue
        m = d.get("_master") or {}
        if m.get("publisher"):
            for f in ("dish", "exceptionalism"):
                m.pop(f, None)
            d["_master"] = m
            kept += 1
        else:
            d.pop("_master", None)
            orphaned += 1
        # Only the `_master` key changes (postgres log F6).
        if "_master" in d:
            conn.execute(db_lib.sql(
                "UPDATE master_recipes SET data = json_set(data, '$._master', json(?)) WHERE id = ?",
                "UPDATE master_recipes SET data = jsonb_set(data, '{_master}', %s::jsonb) "
                "WHERE id = %s"), (json.dumps(d["_master"]), rid))
        else:
            conn.execute(db_lib.sql(
                "UPDATE master_recipes SET data = json_remove(data, '$._master') WHERE id = ?",
                "UPDATE master_recipes SET data = data - '_master' WHERE id = %s"), (rid,))
        if blob is not None:
            try:
                ch = ((d.get("classification") or {}).get("chapter") or None)
                match_dish = ((d.get("_match") or {}).get("dish") or None)
                vector_store.upsert_recipe_vector(
                    conn, rid, bytes_to_vec(blob), chapter=ch, dish=match_dish)
            except Exception:
                pass                     # index heals on the next rematch write
    conn.commit()
    return kept, orphaned


def record_run_result(conn: sqlite3.Connection, name: str, *,
                      status: str, count: Optional[int] = None,
                      log_filename: Optional[str] = None,
                      ou_fit: Optional[dict] = None,
                      rejects: Optional[list] = None,
                      bottom_ou: Optional[float] = None,
                      preserve_outcome: bool = False,
                      preserve_schedule: bool = False) -> None:
    """Stamp a refresh run's outcome on the dish row. Called by both the
    /dishes/<name>/refresh endpoint and the agent. `status` is
    'success' or 'error:<short-reason>'. `log_filename` is the basename
    of the per-run log file under forms/logs/; the form turns it into
    a /logs/<filename> link.

    `ou_fit` is the {model, coefficients, n, r2} dict from
    `_compute_custom_ou` — persisted so manual single-URL rescoring
    (a rejected URL the user later bookmarklets) uses the same formula
    the batch did. `bottom_ou` is the OU of the lowest-included URL
    in the final top-N (so the form can flag "would have qualified"
    on each reject). `rejects`, when supplied, replaces the dish's
    rows in dish_rejects (per-run state, no history kept)."""
    import json as _json
    now = datetime.now(timezone.utc).isoformat()
    # Build the SET clause dynamically so we always include the new
    # per-run fields (even when None — clears them from the last run).
    # A run that never reached the save loop (cancel, pre-save failure) left
    # the prior winners standing — `preserve_outcome` keeps the prior
    # count/fit/bottom-OU on the row so the list doesn't read '0 kept' over 15
    # real winners (Apple Cake, 2026-08-30). `preserve_schedule` keeps
    # last_refreshed so a cancelled run doesn't push next_run_at a full TTL
    # out for doing nothing. Status/log always stamp — the cancel IS the last
    # run's story.
    fields = [
        ("last_run_status", status),
        ("updated_at", now),
    ]
    if not preserve_schedule:
        fields.insert(0, ("last_refreshed", now))
    if not preserve_outcome:
        fields += [
            ("last_run_count", count),
            ("last_ou_fit", _json.dumps(ou_fit) if ou_fit is not None else None),
            ("last_run_bottom_ou", bottom_ou),
        ]
    if log_filename is not None:
        fields.insert(-1, ("last_run_log_filename", log_filename))
    set_clause = ", ".join(f"{k} = ?" for k, _ in fields)
    params = [v for _, v in fields] + [name]
    conn.execute(f"UPDATE dishes SET {set_clause} WHERE name = ?", params)
    # Replace dish_rejects rows in the same connection so it's
    # transactional with the dishes-row update.
    if rejects is not None:
        replace_rejects_for_dish(conn, name, rejects, run_started_at=now)
    conn.commit()
