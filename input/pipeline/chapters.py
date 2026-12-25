"""Chapter-level OU fit — backbone grade cohort for recipes whose
per-dish cohort is too small (n<25) for a trustworthy fit.

Design context: per-dish exceptionalism fits work great when a dish
refresh produces 25+ qualifying URLs. Niche dishes (Agnolotti, Tourtière,
specific regional variants) end up with cohorts of 5-15 URLs after the
front-end pipeline cuts. The dish-level regression refuses to fit those
(below_min_n) and the recipes land ungraded — em-dash in the UI.

Chapter-level fit fills this gap. Each chapter aggregates the (DA, PA, OU)
of every saved master_recipe in that chapter, fits the same regression
shape used per-dish, and stores the result on a `chapters` table row.
When per-dish grading fails, the grading code falls through to the
chapter cohort. The grade is less editorially precise ("graded against
all Pasta & Noodles recipes" vs "graded against Agnolotti recipes") but
present rather than absent, and the basis block carries the cohort
identity so the UI can label which cohort produced the grade.

The fit math is identical to `intake.build_query_batch._compute_custom_ou`
(linear / quadratic / power, σ_effective with floor). It's duplicated
here to keep this module import-light — the batch path drags in
SerpAPI / Moz / numpy together, while this path only ever needs to
query the DB and do polyfit on a few hundred points.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from input.pipeline import db as db_lib
from input.pipeline.site_names import friendly_site_name
from input.pipeline.url_utils import normalize_url


# Mirror constants from intake.build_query_batch. Keep in sync — if the
# batch path's grade scale changes, this fallback path must change too
# or grades won't compare apples-to-apples.
_MIN_FIT_N = 25
EXC_SIGMA_FLOOR = 0.5
EXC_BASE = 75.0
EXC_SIGMA_MULT = 10.0


def ensure_chapters_table(conn: db_lib.Connection) -> None:
    """Create the chapters table if absent. Idempotent. One row per
    chapter; we don't pre-seed — rows get inserted lazily by
    compute_and_store_chapter_fit when first computed.
    Postgres: the schema is pgmigrate's (translate.py); nothing to create.
    """
    if db_lib.is_pg():
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chapters (
            name              TEXT PRIMARY KEY,
            last_ou_fit       TEXT,
            fit_recipe_count  INTEGER,
            fit_updated_at    TEXT,
            notes             TEXT
        )
        """
    )
    # Top-10 recipes for the chapter (highest OU across its dishes), a JSON
    # snapshot recomputed at fit time. Added via ALTER for pre-existing DBs.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(chapters)").fetchall()}
    if "top_recipes" not in cols:
        conn.execute("ALTER TABLE chapters ADD COLUMN top_recipes TEXT")
    # dish_run_data_points captures the FULL (DA, PA) cohort each dish
    # refresh feeds into _compute_custom_ou — including URLs that later
    # got dropped at the OU floor or failed extraction. That's the
    # statistically correct cohort for chapter-level aggregation: σ and
    # the regression coefficients should reflect the URL universe the
    # dish-level fit actually saw, not the heavily curated "winners"
    # subset that ended up in master_recipes. PK on (dish_name, url) —
    # one row per (dish, URL); replaced wholesale on each refresh of
    # that dish.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dish_run_data_points (
            dish_name   TEXT NOT NULL,
            url         TEXT NOT NULL,
            da          REAL,
            pa          REAL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (dish_name, url)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_drdp_dish ON dish_run_data_points(dish_name)"
    )
    # Migration (2026-08-29): persist the SERP evidence that was previously
    # HELD at harvest and thrown away — google_rank (best position across the
    # dish's query lines) and which query surfaced it. Prompted by
    # thecountrycook.net: Google's #1 for corned beef hash finishing #10 by
    # OU — a fine ranking to DEFEND, but indefensible to leave unanalyzable.
    # Storage only; ranking reads none of it until measurement argues.
    drdp_cols = {r[1] for r in conn.execute("PRAGMA table_info(dish_run_data_points)")}
    if "serp_position" not in drdp_cols:
        conn.execute("ALTER TABLE dish_run_data_points ADD COLUMN serp_position INTEGER")
    if "serp_query" not in drdp_cols:
        conn.execute("ALTER TABLE dish_run_data_points ADD COLUMN serp_query TEXT")
    conn.commit()


def replace_data_points_for_dish(
    conn: db_lib.Connection,
    dish_name: str,
    points: list[tuple[str, float | None, float | None]],
    model_version: Optional[int] = None,
) -> int:
    """Wipe + rewrite the (URL, DA, PA) points for one dish. Called
    after each successful dish refresh's _compute_custom_ou step.

    `points` is a list of (url, da, pa) tuples — exactly the entries
    that fed the regression. None values for DA or PA are accepted
    and stored (filtered out at chapter-fit time).

    `model_version` is the dish_refresh job id that produced this cohort —
    stamped on every row so a point traces back to the job (and thus the
    fit + counts) that scored it. The scoring columns (ou/power/percentiles/
    rank_score/selected) are filled by score_data_points_for_dish next (the
    page score, chapters._score_dish_points).

    Points may be (url, da, pa) — legacy — or (url, da, pa, serp_position,
    serp_query); short tuples store NULL SERP columns."""
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM dish_run_data_points WHERE dish_name = ?", (dish_name,))
    padded = [tuple(p) + (None,) * (5 - len(p)) for p in points]
    conn.executemany(
        "INSERT INTO dish_run_data_points (dish_name, url, da, pa, created_at, "
        "model_version, serp_position, serp_query) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        # Store the NORMALIZED url — the canonical key the rest of the system
        # uses (extract cache PK, master_recipes.url_normalized). Lets the
        # cohort view join master_recipes cleanly for winner thumbnails, and
        # collapses slash/www/tracking variants. (Cohort was already deduped
        # by normalize_url at _multi_query_lookup, so no PK collisions here.)
        [(dish_name, normalize_url(u) or u, da, pa, now_iso, model_version, sp, sq)
         for u, da, pa, sp, sq in padded],
    )
    conn.commit()
    return len(points)


def _cohort_status_for_reason(reason: str) -> str:
    """Map a save-loop reject `reason` to a short, display-friendly cohort_status.
    These are WHY a scored candidate isn't a winner — so the cohort panel can show
    'not selected — too thin' instead of a high authority score looking like a
    mis-rank (the Cajun seasoning/collection case, 2026-06-15)."""
    r = (reason or "").lower()
    if r.startswith("skip-thin"):
        return "too_thin"
    if r.startswith("extract-miss"):
        return "extract_failed"
    if r.startswith("save-fail"):
        return "save_failed"
    if r.startswith("fetch-fail"):
        return "fetch_failed"
    return "rejected"


def _score_dish_points(conn: db_lib.Connection, dish_name: str,
                       chapter: Optional[str] = None, adjustments: Optional[dict] = None) -> int:
    """Fill ou / power / ou_percentile / power_percentile / rank_score on one
    dish's dish_run_data_points with the page score (chapters.score_pages): the
    book's OU against the paywall-adjusted DA where one applies, power on the
    measured DA+PA, and the OU score, power score and final score against the
    book's pages in the dish's chapter. The same figures every display shows.
    A page without DA and PA gets NULLs. Returns the number scored."""
    from input.pipeline import domains_lib
    if chapter is None:
        ch = conn.execute("SELECT chapter FROM dishes WHERE name = ?", (dish_name,)).fetchone()
        chapter = (ch[0] if ch else None) or None
    if adjustments is None:
        adjustments = domains_lib.get_paywall_da_adjustments(conn) or {}
    pts = []
    for url, da, pa in conn.execute(
        "SELECT url, da, pa FROM dish_run_data_points WHERE dish_name = ?", (dish_name,)
    ).fetchall():
        p = {"url": url, "da": da, "pa": pa, "_da_eff": None}
        if isinstance(da, (int, float)):
            adj = domains_lib.adjustment_for_url(url or "", adjustments)
            pct = float((adj or {}).get("discount_pct") or 0)
            if pct > 0:
                p["_da_eff"] = float(da) * (1.0 - pct / 100.0)
        pts.append(p)
    score_pages(conn, pts, chapter, da_eff_key="_da_eff")
    conn.executemany(
        "UPDATE dish_run_data_points SET ou = ?, power = ?, ou_percentile = ?, "
        "power_percentile = ?, rank_score = ? WHERE dish_name = ? AND url = ?",
        [(None if p["book_ou"] is None else round(p["book_ou"], 4), p["power"],
          p["ou_score"], p["power_score"], p["final_score"], dish_name, p["url"]) for p in pts],
    )
    return sum(1 for p in pts if p["final_score"] is not None)


def score_data_points_for_dish(
    conn: db_lib.Connection,
    dish_name: str,
    selected_urls: "list[str] | tuple[str, ...]" = (),
    reject_reasons: "dict[str, str] | None" = None,
) -> int:
    """Score one dish's stored cohort (_score_dish_points) and flag it:
    `selected` = 1 for the URLs the batch kept as winners, and cohort_status
    saying why each candidate is or is not one. Returns the number scored."""
    n = _score_dish_points(conn, dish_name)
    conn.execute(
        "UPDATE dish_run_data_points SET selected = 0 WHERE dish_name = ?", (dish_name,)
    )
    urls = [normalize_url(u) or u for u in (selected_urls or []) if u]  # match the normalized rows
    if urls:
        marks = ",".join("?" * len(urls))
        conn.execute(
            f"UPDATE dish_run_data_points SET selected = 1 "
            f"WHERE dish_name = ? AND url IN ({marks})",
            (dish_name, *urls),
        )
    # cohort_status: WHY each scored candidate is or isn't a winner, so the cohort
    # panel reads honestly. 'selected' (a saved winner) → a reject reason (too_thin /
    # extract_failed / save_failed / fetch_failed — high-authority pages that lost on
    # quality, not rank) → 'reserve' (scored, ranked below the cut, never attempted).
    # Rebuilt each call so the post-save re-flag (saved winners + rejects) is canonical.
    conn.execute("UPDATE dish_run_data_points SET cohort_status = NULL WHERE dish_name = ?", (dish_name,))
    conn.execute(
        "UPDATE dish_run_data_points SET cohort_status = 'selected' WHERE dish_name = ? AND selected = 1",
        (dish_name,),
    )
    for ru, reason in (reject_reasons or {}).items():
        nu = normalize_url(ru) or ru
        conn.execute(
            "UPDATE dish_run_data_points SET cohort_status = ? "
            "WHERE dish_name = ? AND url = ? AND selected = 0",
            (_cohort_status_for_reason(reason), dish_name, nu),
        )
    conn.execute(
        "UPDATE dish_run_data_points SET cohort_status = 'reserve' "
        "WHERE dish_name = ? AND cohort_status IS NULL AND rank_score IS NOT NULL",
        (dish_name,),
    )
    conn.commit()
    return n


def backfill_data_points_from_corpus(conn: db_lib.Connection) -> dict:
    """One-shot seed of dish_run_data_points from the data we ALREADY
    have: master_recipes (saved winners) + dish_rejects (URLs that
    made it past Moz but failed extract / save / save-gate). The
    OU-floor drops aren't recoverable retroactively — they were
    discarded after the fit ran in the original refresh — so this
    seed is intentionally incomplete. Live refreshes going forward
    capture the full cohort via replace_data_points_for_dish.
    """
    ensure_chapters_table(conn)
    now_iso = datetime.now(timezone.utc).isoformat()

    # Master recipes — keyed on _master.dish (only top-kind rows have
    # this; harvest / legacy do too but represent the same dish).
    # Postgres: INSERT OR REPLACE replaces the WHOLE row, so the conflict branch
    # resets every column the insert does not name; DISTINCT ON keeps the last
    # row per key (what repeated REPLACEs leave), since ON CONFLICT may not touch
    # a row twice in one statement.
    _replace = """
        ON CONFLICT (dish_name, url) DO UPDATE SET
            da = excluded.da, pa = excluded.pa, created_at = excluded.created_at,
            ou = NULL, power = NULL, ou_percentile = NULL, power_percentile = NULL,
            rank_score = NULL, model_version = NULL, cohort_status = NULL,
            selected = DEFAULT, serp_position = NULL, serp_query = NULL"""
    n_master = conn.execute(db_lib.sql(
        """
        INSERT OR REPLACE INTO dish_run_data_points
            (dish_name, url, da, pa, created_at)
        SELECT
            json_extract(data, '$._master.dish'),
            COALESCE(json_extract(data, '$._source.originalUrl'), url_normalized),
            json_extract(data, '$._scoring.domainAuthority'),
            json_extract(data, '$._scoring.pageAuthority'),
            ?
        FROM master_recipes
        WHERE json_extract(data, '$._master.dish') IS NOT NULL
          -- Algorithmic source only: the OU fit must reflect the organic
          -- SERP authority landscape, NOT editorially curated picks
          -- (editors_choice / legacy). Those are exceptions by design and
          -- would skew the regression baseline.
          AND json_extract(data, '$._master.kind') IN ('top', 'harvest')
          AND json_extract(data, '$._scoring.domainAuthority') IS NOT NULL
          AND json_extract(data, '$._scoring.pageAuthority') IS NOT NULL
        """,
        """
        INSERT INTO dish_run_data_points (dish_name, url, da, pa, created_at)
        SELECT DISTINCT ON (dish_key, u) dish_key, u, domain_authority, page_authority, %s
        FROM (SELECT id, dish_key, domain_authority, page_authority,
                     COALESCE(data #>> '{_source,originalUrl}', url_normalized) AS u
              FROM master_recipes
              WHERE dish_key IS NOT NULL
                AND data #>> '{_master,kind}' IN ('top', 'harvest')
                AND domain_authority IS NOT NULL
                AND page_authority IS NOT NULL) m
        ORDER BY dish_key, u, id DESC
        """ + _replace),
        (now_iso,),
    ).rowcount

    # Dish rejects — captures URLs that survived front-end + Moz but
    # got dropped during extract or save-gate.
    n_rejects = conn.execute(db_lib.sql(
        """
        INSERT OR REPLACE INTO dish_run_data_points
            (dish_name, url, da, pa, created_at)
        SELECT dish_name, url, da, pa, ?
        FROM dish_rejects
        WHERE da IS NOT NULL AND pa IS NOT NULL
        """,
        """
        INSERT INTO dish_run_data_points (dish_name, url, da, pa, created_at)
        SELECT DISTINCT ON (dish_name, url) dish_name, url, da, pa, %s
        FROM dish_rejects
        WHERE da IS NOT NULL AND pa IS NOT NULL
        ORDER BY dish_name, url, id DESC
        """ + _replace),
        (now_iso,),
    ).rowcount

    conn.commit()
    return {"from_master_recipes": n_master, "from_dish_rejects": n_rejects}


def _r_squared(y_actual: np.ndarray, y_predicted: np.ndarray) -> float:
    ss_res = float(np.sum((y_actual - y_predicted) ** 2))
    ss_tot = float(np.sum((y_actual - y_actual.mean()) ** 2))
    if ss_tot <= 0:
        return 0.0
    return 1.0 - (ss_res / ss_tot)


def _fit_da_pa(da_arr: np.ndarray, pa_arr: np.ndarray) -> dict:
    """Run the linear/quadratic/power triple fit and pick best R².
    Returns the same fit-shape dict that
    `intake.build_query_batch._compute_custom_ou` stores on
    `dishes.last_ou_fit` — drop-in compatible with
    `input.pipeline.grading.compute_exceptionalism`.
    """
    n = len(da_arr)

    # Linear
    coeffs_lin = np.polyfit(da_arr, pa_arr, 1)
    pred_lin = np.polyval(coeffs_lin, da_arr)
    r2_lin = _r_squared(pa_arr, pred_lin)

    # Quadratic
    coeffs_quad = np.polyfit(da_arr, pa_arr, 2)
    pred_quad = np.polyval(coeffs_quad, da_arr)
    r2_quad = _r_squared(pa_arr, pred_quad)

    # Power (log-linear)
    pos_mask = (da_arr > 0) & (pa_arr > 0)
    if pos_mask.sum() >= _MIN_FIT_N:
        log_da = np.log(da_arr[pos_mask])
        log_pa = np.log(pa_arr[pos_mask])
        slope, intercept = np.polyfit(log_da, log_pa, 1)
        pwr_a = float(np.exp(intercept))
        pwr_b = float(slope)
        pred_pwr = np.where(
            da_arr > 0,
            pwr_a * (np.maximum(da_arr, 1e-9) ** pwr_b),
            0.0,
        )
        r2_pwr = _r_squared(pa_arr, pred_pwr)
        power_available = True
    else:
        pwr_a, pwr_b, r2_pwr, pred_pwr, power_available = 0.0, 0.0, float("-inf"), None, False

    # Standardized on QUADRATIC to match the batch fit (user call
    # 2026-06-02 — see _compute_custom_ou in build_query_batch). Linear /
    # power are still computed above and reported for transparency, just
    # never chosen; pinning the model keeps chapter and dish grades on the
    # same fixed formula shape and avoids model-flip jitter.
    chosen_name, chosen_r2, chosen_coeffs, chosen_pred = (
        "quadratic", r2_quad, coeffs_quad, pred_quad)

    residuals = pa_arr - chosen_pred
    sigma_observed = float(np.std(residuals, ddof=0))
    sigma_effective = max(sigma_observed, EXC_SIGMA_FLOOR)

    return {
        "used": True,
        "n": n,
        "model": chosen_name,
        "r2_linear": float(r2_lin),
        "r2_quadratic": float(r2_quad),
        "r2_power": float(r2_pwr) if power_available else None,
        "r2_chosen": float(chosen_r2),
        "coefficients": [float(x) for x in chosen_coeffs],
        "sigma_observed": round(sigma_observed, 4),
        "sigma_effective": round(sigma_effective, 4),
        "exc_base": EXC_BASE,
        "exc_sigma_mult": EXC_SIGMA_MULT,
        "exc_sigma_floor": EXC_SIGMA_FLOOR,
    }


def compute_chapter_top_recipes(
    conn: db_lib.Connection, chapter: str, limit: int = 10,
) -> list[dict]:
    """The chapter's `limit` top master_recipes across all its dishes
    (joined via _master.dish → dishes.chapter), ranked by the OU/power
    percentile blend — the same blend the batch selector uses (see
    input.pipeline.blend). A compact snapshot stored on the chapter row at
    fit time, independent of the regression (works even when the chapter
    is below the fit minimum).

    The blend is computed over the whole chapter cohort here (cross-dish),
    which is why we fetch every qualifying row and rank in Python rather
    than ORDER BY in SQL: per-dish `_master.rank` isn't comparable across
    dishes, and the percentile is only meaningful against a fixed cohort."""
    rows = conn.execute(db_lib.sql(
        """
        SELECT mr.recipe_id, mr.data
        FROM master_recipes mr
        JOIN dishes d ON d.name = json_extract(mr.data, '$._master.dish')
        WHERE d.chapter = ?
          AND json_extract(mr.data, '$._scoring.ouScore') IS NOT NULL
        ORDER BY mr.id
        """,
        """
        SELECT mr.recipe_id, mr.data
        FROM master_recipes mr
        JOIN dishes d ON d.name = mr.dish_key
        WHERE d.chapter = %s AND mr.ou_score IS NOT NULL
        ORDER BY mr.id
        """),
        (chapter,),
    ).fetchall()
    cand: list[dict] = []
    for recipe_uuid, dj in rows:
        try:
            d = json.loads(dj)
        except Exception:
            continue
        s = d.get("_scoring") or {}
        m = d.get("_master") or {}
        exc = m.get("exceptionalism") or {}
        src = d.get("_source") or {}
        img = d.get("image")
        cand.append({
            "recipe_id": recipe_uuid,
            "name": d.get("name") or "(no title)",
            "dish": m.get("dish") or "",
            "ou": s.get("ouScore"),
            "da": s.get("domainAuthority"),
            "pa": s.get("pageAuthority"),
            "da_eff": s.get("adjustedDomainAuthority"),
            "grade": exc.get("grade"),
            "site_name": friendly_site_name(
                src.get("siteName"), src.get("originalUrl")),
            "source_url": src.get("originalUrl") or "",
            "preview_image": src.get("previewImage") or "",
            "fallback_image": (img[0] if isinstance(img, list) and img else None),
        })
    # The page score against the chapter's cut points, best first; keep the top
    # `limit`. Stamps book_ou/power/ou_score/power_score/final_score.
    from input.pipeline.blend import rank_by_page_score
    return rank_by_page_score(cand, chapter, conn, da_eff_key="da_eff")[:limit]


def get_chapter_top_recipes(conn: db_lib.Connection, name: str) -> list[dict]:
    """Parsed top-recipes snapshot stored on the chapter row (or [])."""
    row = conn.execute(
        "SELECT top_recipes FROM chapters WHERE name = ?", (name,),
    ).fetchone()
    if not row or not row[0]:
        return []
    try:
        return json.loads(row[0])
    except Exception:
        return []


def compute_and_store_chapter_fit(conn: db_lib.Connection, chapter: str) -> dict:
    """Pull every saved master_recipe in `chapter`, fit the chapter-wide
    OU regression, store on the chapters row. Returns the fit dict (used
    field tells caller whether the fit succeeded).

    When n<_MIN_FIT_N, the fit is skipped and a {used: False, reason:
    'below_min_n'} stub is stored so the grading fallback can read it
    cheaply without re-running the SQL count.
    """
    # Pull (DA, PA) from dish_run_data_points joined to dishes — this
    # is the full URL cohort each dish refresh actually fit against,
    # including URLs later dropped at the OU floor or in extraction.
    # That's what the user flagged: chapter fits were biased by only
    # seeing the saved-winners subset. Now they see the same cohort
    # the per-dish fit did, summed across every dish in the chapter.
    rows = conn.execute(
        """
        SELECT data.da, data.pa
        FROM dish_run_data_points data
        JOIN dishes d ON d.name = data.dish_name
        WHERE d.chapter = ?
          AND data.da IS NOT NULL
          AND data.pa IS NOT NULL
        ORDER BY data.dish_name, data.url   -- fixed order: the fit is reproducible to the last bit
        """,
        (chapter,),
    ).fetchall()

    da_vals: list[float] = []
    pa_vals: list[float] = []
    for da, pa in rows:
        if isinstance(da, (int, float)) and isinstance(pa, (int, float)):
            da_vals.append(float(da))
            pa_vals.append(float(pa))

    n = len(da_vals)
    now_iso = datetime.now(timezone.utc).isoformat()

    if n < _MIN_FIT_N:
        fit = {"used": False, "n": n, "reason": "below_min_n"}
    else:
        fit = _fit_da_pa(np.array(da_vals), np.array(pa_vals))

    # Snapshot the chapter's top-10 recipes by OU at the same time, so the
    # chapter record always carries a current "best of" set.
    ensure_chapters_table(conn)
    top = compute_chapter_top_recipes(conn, chapter, limit=10)

    conn.execute(
        """
        INSERT INTO chapters (name, last_ou_fit, fit_recipe_count, fit_updated_at, top_recipes)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            last_ou_fit      = excluded.last_ou_fit,
            fit_recipe_count = excluded.fit_recipe_count,
            fit_updated_at   = excluded.fit_updated_at,
            top_recipes      = excluded.top_recipes
        """,
        (chapter, json.dumps(fit), n, now_iso, json.dumps(top)),
    )
    conn.commit()
    return fit


# THE PAGE SCORE (curator 2026-12-24). A web page is judged on two figures, each
# put on a 0-100 scale as its percentile among the book's web pages in its
# chapter, and one final score from them:
#   OU score     where its OU (paywall-adjusted where measured) ranks
#   power score  where its power (DA + PA) ranks
#   final        power_blend_weight% power, the rest OU (today 30 / 70)
# The book (master_recipes) is the reference because that is what a reader
# compares a page with; ranked within one dish's harvest pool instead, power
# decided the top three (top-3 DA 74 against 57 measured this way, 960 dishes).
#
# Cut points: for each chapter, the figure at every whole percentile 1..99 of
# its book pages (chapters.score_cuts, rebuilt by the nightly chapter_rollups
# job). A chapter with fewer pages than score_pct_min_chapter_n uses the whole
# book's. A page's percentile is read off them by straight-line interpolation
# between the two cut points it falls between. Measured, not a bell curve: both
# figures lean left, and a mean-and-spread estimate is 2-3 points off at the top.
#
# VIDEOS (curator 2026-12-25: the 0-100 score is THE score) are scored the same
# way against the book's VIDEOS: OU is the video's OU (video_ou.py), power is
# its video PA + channel DA. Same rule, same chapter threshold: a chapter has
# its own video cut points once it holds score_pct_min_chapter_n scored videos,
# and reads every video in the book until then, so the scale moves to chapters
# by itself as the library grows. Kept beside the web cuts under "video".
_VIDEO_OU_JSON = ("COALESCE(NULLIF(data #> '{_master,video,ou}', 'null'::jsonb), "
                  "data #> '{_source,capture,video,ou}')")
_LANE_FIGURES = {     # lane -> SELECT of (id, chapter, ou, power, stored ou score, stored power score)
    "web": ("SELECT id, chapter, effective_ou_score, power, stored_ou_pct, stored_power_pct "
            "FROM master_recipes WHERE source_class = 'web' "
            "AND effective_ou_score IS NOT NULL AND power IS NOT NULL"),
    "video": ("SELECT id, chapter, (v #>> '{ou}')::float, (v #>> '{pa}')::float + (v #>> '{da}')::float, "
              "stored_ou_pct, stored_power_pct FROM (SELECT id, chapter, stored_ou_pct, stored_power_pct, "
              f"{_VIDEO_OU_JSON} AS v FROM master_recipes WHERE source_class = 'video') x"),
}
SCORE_CUTS_METHOD = ("book web pages; OU = effective OU (paywall-adjusted where "
                     "measured), power = DA + PA; cut points at percentiles 1..99")


def _cut_points(values: list[float]) -> list[float]:
    """The value at each whole percentile 1..99 (linear between ranks)."""
    arr = np.sort(np.asarray(values, dtype=float))
    return [round(float(x), 3) for x in np.percentile(arr, range(1, 100))]


def _cuts_of(scope: str, ous: list[float], powers: list[float]) -> dict:
    """One set's cut points: OU, power, and `final`, those of its pages' own
    final scores, which the TBOTB rating reads (tbotb_rating.py)."""
    ou, power = _cut_points(ous), _cut_points(powers)
    finals = [_final(_pct_from_cuts(ou, o), _pct_from_cuts(power, p)) for o, p in zip(ous, powers)]
    return {"scope": scope, "n": len(ous), "ou": ou, "power": power, "final": _cut_points(finals)}


def _lane_cuts(conn: db_lib.Connection, lane: str, min_n: int) -> dict:
    """One lane's cut points: `whole` (every scored row of the lane, None when
    there are none), `own` (chapter -> its cut points, chapters holding `min_n`
    or more) and `chapters` (every chapter seen)."""
    by_chapter: dict[str, tuple[list[float], list[float]]] = {}
    all_ou: list[float] = []
    all_pw: list[float] = []
    for _id, chapter, ou, pw, _o, _p in conn.execute(_LANE_FIGURES[lane]).fetchall():
        if ou is None or pw is None:
            continue
        all_ou.append(float(ou))
        all_pw.append(float(pw))
        if chapter:
            o, p = by_chapter.setdefault(chapter, ([], []))
            o.append(float(ou))
            p.append(float(pw))
    return {
        "whole": _cuts_of("all", all_ou, all_pw) if all_ou else None,
        "own": {ch: _cuts_of("chapter", o, p) for ch, (o, p) in by_chapter.items() if len(o) >= min_n},
        "chapters": list(by_chapter),
    }


def recompute_chapter_score_cuts(conn: db_lib.Connection) -> dict:
    """Rebuild every chapter's OU and power cut points (chapters.score_cuts).
    Each row also carries the whole book's, for a page with no chapter."""
    from input.pipeline.system_config import get_setting
    if db_lib.is_pg():
        conn.execute("ALTER TABLE chapters ADD COLUMN IF NOT EXISTS score_cuts TEXT")
    else:
        ensure_chapters_table(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(chapters)").fetchall()}
        if "score_cuts" not in cols:
            conn.execute("ALTER TABLE chapters ADD COLUMN score_cuts TEXT")
    min_n = int(get_setting("score_pct_min_chapter_n", 300) or 300)
    web = _lane_cuts(conn, "web", min_n)
    if not web["whole"]:
        return {"chapters_own": 0, "pages": 0}
    video = _lane_cuts(conn, "video", min_n) if db_lib.is_pg() else {"whole": None, "own": {}}
    now_iso = datetime.now(timezone.utc).isoformat()
    for chapter in sorted(set(web["chapters"]) | set(video.get("chapters") or [])):
        payload = {"method": SCORE_CUTS_METHOD, "computed_at": now_iso, "min_n": min_n,
                   "chapter": web["own"].get(chapter) or web["whole"], "all": web["whole"]}
        if video["whole"]:
            payload["video"] = {"chapter": video["own"].get(chapter) or video["whole"],
                                "all": video["whole"]}
        # UPDATE only: the chapters table is the source of truth for which
        # chapters exist, so a stale or deleted chapter name still carried by
        # some recipe must not be re-created here (its pages read the whole
        # book's cut points through load_score_cuts' fallback).
        conn.execute(
            "UPDATE chapters SET score_cuts = ? WHERE name = ?",
            (json.dumps(payload), chapter),
        )
    conn.commit()
    return {"chapters_own": len(web["own"]), "chapters_thin": len(web["chapters"]) - len(web["own"]),
            "pages": web["whole"]["n"], "min_n": min_n,
            "videos": (video["whole"] or {}).get("n", 0), "video_chapters_own": len(video["own"])}


def _pct_from_cuts(cuts: list[float], x: float) -> float:
    """0..100: where x falls among the 99 cut points, interpolated."""
    if x >= cuts[-1]:
        return 100.0 if x > cuts[-1] else 99.0
    if x < cuts[0]:
        return 0.0
    i = int(np.searchsorted(cuts, x, side="left"))   # cuts[i] is the figure at percentile i+1
    if i == 0:
        return 1.0
    lo, hi = cuts[i - 1], cuts[i]
    return i + (x - lo) / (hi - lo) if hi > lo else float(i + 1)


def load_score_cuts(conn: db_lib.Connection, chapter: Optional[str], lane: str = "web") -> Optional[dict]:
    """The cut points a page in `chapter` is scored against: the chapter's own,
    or the whole book's for a thin, unknown or missing chapter; `lane` "video"
    reads the video cut points. None until a chapter rollup has made them."""
    try:
        own = conn.execute("SELECT score_cuts FROM chapters WHERE name = ? AND score_cuts IS NOT NULL",
                           (chapter or "",)).fetchone()
        row = own or conn.execute(
            "SELECT score_cuts FROM chapters WHERE score_cuts IS NOT NULL LIMIT 1").fetchone()
    except Exception:
        return None             # column not added yet: no rollup has run
    if not row:
        return None
    p = json.loads(row[0])
    if lane != "web":
        p = p.get(lane)
        if not p:
            return None
    ref = dict(p["chapter"] if own else p["all"])
    ref["chapter"] = chapter if ref["scope"] == "chapter" else None
    return ref


def book_ou(da: float, pa: float, da_eff: Optional[float] = None) -> float:
    """The book's OU for a page: its PA above the bar for a site of its DA
    (url_scoring.ou_bar, one formula for every site), against the paywall-
    adjusted DA where one applies. Power keeps the measured DA."""
    from input.pipeline.url_scoring import ou_bar
    return float(pa) - ou_bar(float(da_eff if da_eff is not None else da))


def _final(ou_s: float, pw_s: float) -> float:
    from input.pipeline.config import POWER_BLEND_WEIGHT
    w = float(POWER_BLEND_WEIGHT) / 100.0
    return (1 - w) * ou_s + w * pw_s


def score_pages(conn: db_lib.Connection, rows: list[dict], chapter: Optional[str], *,
                da_key: str = "da", pa_key: str = "pa",
                da_eff_key: Optional[str] = None) -> Optional[dict]:
    """Stamp each row with `book_ou`, `power`, `ou_score`, `power_score` and
    `final_score` (0-100; all None for a row without both DA and PA: absent is
    not zero). Returns the cut points used, or None when there are none yet, in
    which case the rows' own figures are the reference (scope 'pool') so a
    fresh install still ranks."""
    ref = load_score_cuts(conn, chapter)
    for r in rows:
        da, pa = r.get(da_key), r.get(pa_key)
        if isinstance(da, (int, float)) and isinstance(pa, (int, float)):
            r["book_ou"] = book_ou(da, pa, r.get(da_eff_key) if da_eff_key else None)
            r["power"] = float(da) + float(pa)
        else:
            r["book_ou"] = r["power"] = None
    measured = [r for r in rows if r["book_ou"] is not None]
    if ref is None and len(measured) >= 2:
        ref = {"scope": "pool", "chapter": None, "n": len(measured),
               "ou": _cut_points([r["book_ou"] for r in measured]),
               "power": _cut_points([r["power"] for r in measured])}
    for r in rows:
        if ref is None or r["book_ou"] is None:
            r["ou_score"] = r["power_score"] = r["final_score"] = None
            continue
        ou_s = _pct_from_cuts(ref["ou"], r["book_ou"])
        pw_s = _pct_from_cuts(ref["power"], r["power"])
        r["ou_score"], r["power_score"] = round(ou_s, 1), round(pw_s, 1)
        r["final_score"] = round(_final(ou_s, pw_s), 2)
    return ref


def page_score(conn: db_lib.Connection, ou: Optional[float], da: Optional[float],
               pa: Optional[float], chapter: Optional[str], lane: str = "web") -> dict:
    """One page's three 0-100 scores from its stored OU (paywall-adjusted where
    measured), DA and PA, read off its chapter's cut points; for a video
    (`lane`), its video OU, channel DA and video PA. {} when a figure
    is missing (absent is not zero) or no rollup has run yet."""
    from input.pipeline.config import POWER_BLEND_WEIGHT
    if not all(isinstance(v, (int, float)) for v in (ou, da, pa)):
        return {}
    ref = load_score_cuts(conn, chapter, lane)
    if not ref:
        return {}
    ou_s = _pct_from_cuts(ref["ou"], float(ou))
    pw_s = _pct_from_cuts(ref["power"], float(da) + float(pa))
    return {
        "ou_score": round(ou_s, 1),
        "power_score": round(pw_s, 1),
        "final_score": round(_final(ou_s, pw_s), 1),
        "power_weight": round(float(POWER_BLEND_WEIGHT)),
        "scope": ref["scope"],
        "chapter": ref["chapter"],
        "pages": ref["n"],
        "lane": lane,
    }


def restamp_book_scores(conn: db_lib.Connection, *, tolerance: float = 0.5) -> dict:
    """Re-read every stored page score off the current cut points, so every
    display shows one set of numbers (curator 2026-12-24): each dish's stored
    cohort (dish_run_data_points), each chapter's top-10 snapshot, the book's
    recipes, web and video (_scoring.ouPercentile / powerPercentile, the OU and power scores)
    and the publisher members (domain_scoring.rescore_all_members). A book
    recipe is rewritten only when a score moved by `tolerance` or more, so a
    night's small drift in the cut points does not rewrite 23,000 rows.
    Run by the nightly chapter_rollups job, after recompute_chapter_score_cuts."""
    from input.pipeline import domain_scoring, domains_lib
    out: dict = {}
    adjustments = domains_lib.get_paywall_da_adjustments(conn) or {}
    chapter_of = {n: ch for n, ch in conn.execute("SELECT name, chapter FROM dishes").fetchall()}

    dishes = [d for (d,) in conn.execute("SELECT DISTINCT dish_name FROM dish_run_data_points").fetchall()]
    out["dish_points"] = sum(
        _score_dish_points(conn, d, chapter_of.get(d) or "", adjustments) for d in dishes)
    out["dishes"] = len(dishes)

    chapters_with_dishes = sorted({ch for ch in chapter_of.values() if ch})
    for ch in chapters_with_dishes:
        top = compute_chapter_top_recipes(conn, ch, limit=10)
        conn.execute("UPDATE chapters SET top_recipes = ? WHERE name = ?", (json.dumps(top), ch))
    out["chapter_top_lists"] = len(chapters_with_dishes)

    changes = []
    unscored = []       # a video whose OU a refit or re-read took away: its score goes too
    for lane in ("web", "video") if db_lib.is_pg() else ("web",):
        refs: dict = {}
        before = len(changes)
        for rid, ch, ou, pw, old_ou, old_pw in conn.execute(_LANE_FIGURES[lane]).fetchall():
            if ou is None or pw is None:
                if old_ou is not None or old_pw is not None:
                    unscored.append((rid,))
                continue
            key = ch or ""
            if key not in refs:
                refs[key] = load_score_cuts(conn, ch, lane)
            ref = refs[key]
            if not ref:
                continue
            ou_s = round(_pct_from_cuts(ref["ou"], float(ou)), 1)
            pw_s = round(_pct_from_cuts(ref["power"], float(pw)), 1)
            if (old_ou is None or old_pw is None
                    or abs(ou_s - float(old_ou)) >= tolerance or abs(pw_s - float(old_pw)) >= tolerance):
                changes.append((ou_s, pw_s, rid))
        out[f"{lane}_recipes_changed"] = len(changes) - before
    if unscored:
        conn.executemany("UPDATE master_recipes SET data = data #- '{_scoring,ouPercentile}' "
                         "#- '{_scoring,powerPercentile}' WHERE id = ?", unscored)
        out["videos_unscored"] = len(unscored)
    if changes:
        conn.executemany(db_lib.sql(
            "UPDATE master_recipes SET data = json_set(data, '$._scoring.ouPercentile', ?, "
            "'$._scoring.powerPercentile', ?) WHERE id = ?",
            "UPDATE master_recipes SET data = jsonb_set(jsonb_set(data, '{_scoring,ouPercentile}', "
            "to_jsonb(%s::double precision)), '{_scoring,powerPercentile}', "
            "to_jsonb(%s::double precision)) WHERE id = %s"),
            changes)
    conn.commit()

    out["publishers"] = domain_scoring.rescore_all_members(conn)
    return out


def get_chapter_fit(conn: db_lib.Connection, chapter: str) -> Optional[dict]:
    """Return the stored fit dict for a chapter (or None if no row yet).
    Caller checks `fit['used']` before using; below_min_n fits won't
    grade anything."""
    row = conn.execute(
        "SELECT last_ou_fit FROM chapters WHERE name = ?", (chapter,),
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def list_chapters_with_status(
    conn: db_lib.Connection,
    canonical_names: list[str],
) -> list[dict]:
    """For the chapters admin page sidebar. Returns one entry per
    canonical chapter (whether or not the chapters row exists yet) with
    the fit status + live recipe count joined in.

    Each entry:
        {
          name, last_ou_fit, fit_recipe_count, fit_updated_at,
          current_recipe_count, fit_status: 'graded'|'below_min_n'|'never'
        }
    """
    ensure_chapters_table(conn)
    # The chapters TABLE is the source of truth for which chapters exist.
    # Seed canonical (classifier-taxonomy) names lacking a row so the DB
    # stays authoritative — chapter data lives in the DB, not only in code.
    conn.executemany(db_lib.sql(
        "INSERT OR IGNORE INTO chapters (name) VALUES (?)",
        "INSERT INTO chapters (name) VALUES (%s) ON CONFLICT (name) DO NOTHING"),
        [(n,) for n in canonical_names if n != "Uncertain"],
    )
    conn.commit()
    # One pass: pull every row from the chapters table + every chapter's
    # current recipe count from master_recipes.
    fit_rows = {
        r[0]: r for r in conn.execute(
            "SELECT name, last_ou_fit, fit_recipe_count, fit_updated_at, notes "
            "FROM chapters"
        ).fetchall()
    }
    count_rows = {
        r[0]: r[1] for r in conn.execute(db_lib.sql(
            "SELECT json_extract(data, '$.classification.chapter') AS chapter, "
            "COUNT(*) FROM master_recipes "
            "WHERE chapter IS NOT NULL GROUP BY chapter",
            "SELECT chapter, COUNT(*) FROM master_recipes "
            "WHERE chapter IS NOT NULL GROUP BY chapter")
        ).fetchall()
    }
    # Iterate the TABLE (now seeded with canonical names + any curator-created
    # chapters), not the code constant — the DB is the source of truth.
    out: list[dict] = []
    for name in fit_rows.keys():
        if name == "Uncertain":
            continue
        fit_row = fit_rows.get(name)
        if fit_row:
            _, raw_fit, n, updated, notes = fit_row
            try:
                fit = json.loads(raw_fit) if raw_fit else None
            except Exception:
                fit = None
        else:
            fit = None
            n = None
            updated = None
            notes = None
        if fit is None:
            status = "never"
        elif fit.get("used"):
            status = "graded"
        else:
            status = "below_min_n"
        out.append({
            "name": name,
            "last_ou_fit": fit,
            "fit_recipe_count": n,
            "fit_updated_at": updated,
            "current_recipe_count": int(count_rows.get(name, 0)),
            "fit_status": status,
            "notes": notes,
        })
    # Sort: graded first (most useful at top), then below_min_n (close
    # to graded), then never (no data yet). Within each bucket, by name.
    status_order = {"graded": 0, "below_min_n": 1, "never": 2}
    out.sort(key=lambda c: (status_order[c["fit_status"]], c["name"]))
    return out


def get_chapter_detail(conn: db_lib.Connection, name: str) -> Optional[dict]:
    """Full detail blob for one chapter, used by the detail panel."""
    fit_row = conn.execute(
        "SELECT name, last_ou_fit, fit_recipe_count, fit_updated_at, notes "
        "FROM chapters WHERE name = ?",
        (name,),
    ).fetchone()
    current_n = conn.execute(db_lib.sql(
        "SELECT COUNT(*) FROM master_recipes "
        "WHERE json_extract(data, '$.classification.chapter') = ?",
        "SELECT COUNT(*) FROM master_recipes WHERE chapter = %s"),
        (name,),
    ).fetchone()[0]
    if fit_row:
        _, raw_fit, fit_n, updated, notes = fit_row
        try:
            fit = json.loads(raw_fit) if raw_fit else None
        except Exception:
            fit = None
    else:
        fit = None
        fit_n = None
        updated = None
        notes = None
    if fit is None:
        status = "never"
    elif fit.get("used"):
        status = "graded"
    else:
        status = "below_min_n"
    return {
        "name": name,
        "last_ou_fit": fit,
        "fit_recipe_count": fit_n,
        "fit_updated_at": updated,
        "current_recipe_count": int(current_n),
        "fit_status": status,
        "notes": notes,
    }


def update_chapter_notes(
    conn: db_lib.Connection, name: str, notes: Optional[str],
) -> None:
    """Set or clear the curator's notes on a chapter row. Creates the
    row with a no-fit stub if it doesn't exist (so notes survive even
    on chapters that haven't been fit yet)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO chapters (name, notes, fit_updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(name) DO UPDATE SET notes = excluded.notes",
        (name, notes, now_iso),
    )
    conn.commit()


def chapter_exists(conn: db_lib.Connection, name: str) -> bool:
    """True if a row for this chapter exists in the chapters table (the
    source of truth for which chapters exist)."""
    return bool(conn.execute(
        "SELECT 1 FROM chapters WHERE name = ?", ((name or "").strip(),),
    ).fetchone())


def create_chapter(
    conn: db_lib.Connection, name: str, notes: Optional[str] = None,
) -> None:
    """Insert a new curator-created chapter row. Raises ValueError on a
    blank name or a duplicate. A fresh chapter starts unfit (no recipes
    classified into it yet) until populated + refreshed."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Chapter name is required")
    ensure_chapters_table(conn)
    if chapter_exists(conn, name):
        raise ValueError(f"Chapter '{name}' already exists")
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO chapters (name, notes, fit_updated_at) VALUES (?, ?, ?)",
        (name, (notes or None), now_iso),
    )
    conn.commit()


def delete_chapter(conn: db_lib.Connection, name: str) -> None:
    """Delete a curator-created chapter row. GUARD: refuse if any dish still
    points to it — that would orphan those dishes and their recipes. The caller
    separately blocks built-in taxonomy chapters (a code-constant chapter would
    remain 'known' after the row is gone). Raises ValueError if the chapter is
    absent or still has dishes."""
    name = (name or "").strip()
    ensure_chapters_table(conn)
    if not chapter_exists(conn, name):
        raise ValueError(f"Chapter '{name}' not found")
    n = conn.execute(
        "SELECT COUNT(*) FROM dishes WHERE chapter = ?", (name,)
    ).fetchone()[0]
    if n:
        raise ValueError(
            f"{n} dish{'es' if n != 1 else ''} still point to this chapter — "
            f"reassign or delete them first")
    conn.execute("DELETE FROM chapters WHERE name = ?", (name,))
    conn.commit()


def backfill_all_chapters(conn: db_lib.Connection, chapter_names: list[str]) -> dict:
    """One-pass recompute of every chapter's fit. Returns a summary
    dict {chapter: {n, used, reason?}} — caller can log it or stash on
    the per-job result blob.

    Called: (1) at boot when the chapters table is empty (one-time
    seed); (2) on demand from an admin endpoint when a chapter looks
    stale; (3) by a nightly cron once the chapters table earns enough
    recipes for a meaningful refresh."""
    ensure_chapters_table(conn)
    out: dict[str, dict] = {}
    for ch in chapter_names:
        fit = compute_and_store_chapter_fit(conn, ch)
        out[ch] = {
            "n": fit.get("n"),
            "used": fit.get("used"),
            "reason": fit.get("reason"),
            "model": fit.get("model"),
        }
    return out
