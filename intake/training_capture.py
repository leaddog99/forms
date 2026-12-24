"""Byproduct training-data capture for the is-recipe classifier.

Every is-recipe decision — dish batch AND domain harvest, both routed through
the canonical ``intake.build_query_batch._is_recipe_filter`` — is logged here
as a labeled sample (input content, heuristic signals, score, decision, reason,
provenance) into a SEPARATE, git-ignored SQLite DB. We accumulate a training
set as a free side effect of running the pipeline. See docs/corpus-ml-strategy.md.

Design rules (the no-regret discipline):
  - APPEND-ONLY and OFF THE HOT PATH: capture is best-effort and never raises.
    A failure here must never break a harvest/batch run.
  - SEPARATE DB (``training.db``, git-ignored): never bloats recipes.db.
  - Stores the CONTENT the filter actually scored (trimmed), so future feature
    sets / embeddings are derivable later. Labels ALONE just re-learn the
    heuristic — keeping the source text is what lets a classifier beat it.
  - Reserves ``human_label`` / ``human_labeled_at`` for curator corrections:
    the gold signal that teaches where the heuristic is WRONG (the leaks).

This module is deliberately self-contained — it imports nothing from the
pipeline, so it can't introduce a circular import and is safe to call from the
filter chokepoint.
"""
from __future__ import annotations

import json
import os
from input.pipeline import db as db_lib
from input.pipeline.db import connect as db_connect
from datetime import datetime, timezone
from pathlib import Path

# Separate, git-ignored store at the repo root (parent of intake/).
_DEFAULT_DB = Path(__file__).resolve().parent.parent / "training.db"
TRAINING_DB_PATH = os.getenv("BCC_TRAINING_DB", str(_DEFAULT_DB))

# Cap stored content so a pathological page can't bloat a row, but generous
# enough that the ingredient/direction vocabulary the phrase scorer keys on is
# preserved (disk is cheap; lost signal isn't).
_CONTENT_CAP = 50_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS is_recipe_samples (
    sample_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at      TEXT NOT NULL,   -- ISO-8601 UTC
    url              TEXT,
    title            TEXT,
    content          TEXT,            -- trimmed visible text the filter scored
    content_chars    INTEGER,
    lang_code        TEXT,
    has_jsonld       INTEGER,         -- 0/1 schema.org/Recipe present
    translated       INTEGER,         -- 0/1 filter-stage translation used
    recipe_score     REAL,            -- phrase score (or JSON-LD pass score)
    threshold        REAL,            -- IS_RECIPE_THRESHOLD at capture time
    decision         TEXT,            -- 'kept' | 'dropped'  (the heuristic LABEL)
    reason           TEXT,            -- json-ld | phrase-score | collection-title | fetch-failed | ...
    source           TEXT,            -- 'dish_batch' | 'domain_harvest' | ...
    provenance       TEXT,            -- JSON: {dish/domain, ...}
    explore          INTEGER DEFAULT 0,-- 1 = ε-exploration: a would-be url-prefilter SKIP
                                       -- that we verified anyway, so this row is an
                                       -- UNBIASED label in the region the filter skips.
    human_label      TEXT,            -- NULLABLE gold correction: 'recipe' | 'not_recipe'
    human_labeled_at TEXT,
    human_note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_isr_decision ON is_recipe_samples(decision);
CREATE INDEX IF NOT EXISTS idx_isr_human    ON is_recipe_samples(human_label);
CREATE INDEX IF NOT EXISTS idx_isr_source   ON is_recipe_samples(source);
"""

_COLUMNS = (
    "captured_at,url,title,content,content_chars,lang_code,has_jsonld,"
    "translated,recipe_score,threshold,decision,reason,source,provenance,explore,"
    "human_label,human_labeled_at,human_note,shadow_verdict,shadow_reason"
)


def _connect() -> db_lib.Connection:
    conn = db_connect(TRAINING_DB_PATH, timeout=5.0)
    if getattr(conn, "is_postgres", False):
        return conn                  # Postgres (db.PG_FILES): pgmigrate's schema
    conn.executescript(_SCHEMA)  # idempotent self-install
    # Additive migrations (each ALTER is a no-op if the column already exists).
    for ddl in (
        "ALTER TABLE is_recipe_samples ADD COLUMN explore INTEGER DEFAULT 0",
        "ALTER TABLE is_recipe_samples ADD COLUMN shadow_verdict TEXT",  # cascade shadow: 'keep'|'drop'
        "ALTER TABLE is_recipe_samples ADD COLUMN shadow_reason TEXT",   # one-line LLM rationale
        "ALTER TABLE is_recipe_samples ADD COLUMN embedding BLOB",       # persisted vector (corpus-ml)
        "ALTER TABLE is_recipe_samples ADD COLUMN embedding_model TEXT",
    ):
        try:
            conn.execute(ddl)
        except db_lib.OperationalError:
            pass
    return conn


def ensure_table() -> None:
    """Create the table/indexes if needed (idempotent, best-effort)."""
    try:
        _connect().close()
    except Exception:
        pass


def _reason_for(entry: dict, decision: str) -> str:
    if entry.get("jsonld_recipe"):
        return "json-ld"
    if decision == "dropped":
        return entry.get("_dropped_reason") or "dropped"
    return "phrase-score"


def capture_samples(kept, dropped, *, source="unknown", provenance=None,
                    threshold=None) -> int:
    """Append one labeled sample per entry: ``kept`` -> 'kept', ``dropped`` ->
    'dropped'. Reads filter fields off each entry dict, including the transient
    ``_cap_text`` the filter stashed (the content it scored).

    Best-effort: never raises. Returns the number of rows written (0 on any
    failure, so the caller can log/ignore without a guard of its own).
    """
    try:
        prov_json = json.dumps(provenance, ensure_ascii=False) if provenance else None
        now = datetime.now(timezone.utc).isoformat()
        rows = []
        for decision, entries in (("kept", kept or []), ("dropped", dropped or [])):
            for e in entries:
                if not isinstance(e, dict):
                    continue
                # NUL characters (scrape junk) dropped: Postgres text rejects them, and a
                # rejected insert would lose the whole batch (capture never raises).
                content = (e.get("_cap_text") or "").replace("\x00", "")[:_CONTENT_CAP]
                rows.append((
                    now,
                    e.get("url"),
                    e.get("title"),
                    content,
                    len(content),
                    e.get("_lang"),
                    1 if e.get("jsonld_recipe") else 0,
                    1 if e.get("_translated_for_filter") else 0,
                    e.get("recipe_score"),
                    threshold,
                    decision,
                    _reason_for(e, decision),
                    source,
                    prov_json,
                    1 if e.get("_explore") else 0,
                    None, None, None,   # human_label, human_labeled_at, human_note
                    e.get("_shadow_verdict"), e.get("_shadow_reason"),  # cascade shadow (best-effort)
                ))
        if not rows:
            return 0
        conn = _connect()
        try:
            from input.pipeline import db as db_lib
            conn.executemany(db_lib.sql(
                f"INSERT INTO is_recipe_samples ({_COLUMNS}) VALUES ({','.join('?' * 20)})",
                f"INSERT INTO is_recipe_samples ({_COLUMNS}) VALUES ({','.join(['%s'] * 20)})"),
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return len(rows)
    except Exception as ex:  # logging must never break the pipeline
        try:
            print(f"  [training-capture] skipped ({type(ex).__name__}: {ex})")
        except Exception:
            pass
        return 0


def stats() -> dict:
    """Quick counts for verification: total + by decision/source/human_labeled."""
    try:
        conn = _connect()
        try:
            cur = conn.cursor()
            total = cur.execute("SELECT COUNT(*) FROM is_recipe_samples").fetchone()[0]
            by_decision = dict(cur.execute(
                "SELECT decision, COUNT(*) FROM is_recipe_samples GROUP BY decision"
            ).fetchall())
            by_source = dict(cur.execute(
                "SELECT source, COUNT(*) FROM is_recipe_samples GROUP BY source"
            ).fetchall())
            human = cur.execute(
                "SELECT COUNT(*) FROM is_recipe_samples WHERE human_label IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        return {"db": TRAINING_DB_PATH, "total": total,
                "by_decision": by_decision, "by_source": by_source,
                "human_labeled": human}
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}", "db": TRAINING_DB_PATH}


# --------------------------------------------------------------------------
# Human-correction UI support (the gold-label workflow). Curators review the
# captured samples and correct the heuristic where it's wrong → `human_label`.
# See forms/training.html + the /training/is-recipe/* endpoints.
# --------------------------------------------------------------------------

_LIST_COLUMNS = (
    "sample_id, captured_at, url, title, content_chars, lang_code, has_jsonld, "
    "translated, recipe_score, threshold, decision, reason, source, provenance, explore, "
    "human_label, human_labeled_at, human_note, shadow_verdict, shadow_reason"
)

# Structural markers that LOCATE the recipe body inside a full-page text dump so
# the snippet can skip the site chrome (nav / cookie banner / subscribe / byline)
# that otherwise fills the first few hundred chars of every page. Deliberately
# includes terms PRUNED from RECIPE_PHRASES (e.g. "ingredients") — here they're
# snippet ANCHORS for legibility, not scoring signals. Captured content is
# lowercased, so these are lowercase.
# SEED only — the live lists are system_config (snippet_recipe_anchors /
# snippet_comment_markers), curator-editable per feedback_no_data_in_code. These
# tuples are the bootstrap fallback (pre-seed boot / config unreachable) and the
# values shipped in SYSTEM_DEFAULTS. Captured content is lowercased → lowercase here.
_SNIPPET_ANCHORS_SEED = (
    "ingredients", "instructions", "directions", "method:", "method ",
    "prep time", "cook time", "total time", "yield", "servings", "serves",
    "preheat",
)
_COMMENT_MARKERS_SEED = (
    "leave a reply", "leave a comment", "leave a review", "post a comment",
    "comments are closed", "your email address will not be published",
    "required fields are marked", "related posts", "related recipes",
    "you may also like", "post navigation", "join the conversation",
    "write a review", "rate this recipe",
)


def _cfg_list(key: str, seed) -> tuple:
    """A system_config LIST setting as a lowercased tuple, falling back to `seed`.
    Lazy runtime import so this module keeps its no-import-time-cycle property."""
    try:
        from input.pipeline import system_config as _sc
        v = _sc.get_setting(key, None)
        if isinstance(v, str):
            v = v.replace(",", "\n").splitlines()
        if v:
            out = tuple(str(x).strip().lower() for x in v if str(x).strip())
            if out:
                return out
    except Exception:
        pass
    return tuple(seed)


def _cfg_int(key: str, seed: int) -> int:
    """A system_config INT setting, falling back to `seed`. Best-effort, at-runtime."""
    try:
        from input.pipeline import system_config as _sc
        v = _sc.get_setting(key, None)
        return int(v) if v is not None else seed
    except Exception:
        return seed


def _earliest(content: str, markers) -> int:
    """Position of the earliest of `markers` in `content` (-1 if none)."""
    pos = -1
    for m in markers:
        i = content.find(m)
        if i != -1 and (pos == -1 or i < pos):
            pos = i
    return pos


def _smart_snippet(content: str, max_chars: int = 400) -> str:
    """A RECIPE-RELEVANT window of the captured (lowercased) page text. Anchors on the
    earliest structural recipe marker so the reader sees the ingredient/step region, not
    the page header. When NO anchor is present (a header-less recipe buried under a long
    intro), fall back to the window ENDING at the comments section — the recipe sits just
    above the comments on a blog page — instead of the intro prefix. Only if there's no
    comments boundary either do we return the head (itself a weak "not a recipe" tell)."""
    if not content:
        return ""
    pos = _earliest(content, _cfg_list("snippet_recipe_anchors", _SNIPPET_ANCHORS_SEED))
    if pos == -1:
        # LAST RESORT: 'scroll back' from the comments boundary to the recipe above it.
        cpos = _earliest(content, _cfg_list("snippet_comment_markers", _COMMENT_MARKERS_SEED))
        if cpos > max_chars:
            start = max(0, cpos - max_chars)
            sp = content.find(" ", start)
            if sp != -1 and sp < cpos:
                start = sp + 1
            return "…" + content[start:cpos]
        return content[:max_chars]
    # Small lead-in so the window starts a few words BEFORE the anchor (context) — the
    # bulk of the window is the max_chars of recipe text AFTER the anchor. Configurable.
    lead = _cfg_int("snippet_lead_chars", 80)
    start = max(0, pos - lead)
    if start > 0:  # snap to a word boundary so we don't cut mid-word
        sp = content.find(" ", start)
        start = sp + 1 if (sp != -1 and sp < pos) else start
    snip = content[start:start + max_chars]
    return ("…" + snip) if start > 0 else snip


def _matched_phrases(content: str, limit: int = 30) -> list:
    """The RECIPE_PHRASES actually present in the captured text — the exact
    evidence the heuristic score is built from. A page dense with these
    ("prep time", "1/2 cup", "preheat the", "bake for") is obviously a recipe;
    an empty list is the strongest "not a recipe" tell. Ordered by RECIPE_PHRASES
    so the high-signal structural markers come first. Best-effort: never raises."""
    if not content:
        return []
    try:
        from input.pipeline.validators import recipe_phrases
        phrases = recipe_phrases()   # LIVE system_config list (seed-fallback), whitespace intact
    except Exception:
        return []
    seen, out = set(), []
    for p in phrases:
        if p in content:
            t = p.strip()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
                if len(out) >= limit:
                    break
    return out


_COUNT_CAP = 1000   # list_samples: totals above this are reported as "1000+"


def list_samples(*, limit=50, offset=0, search=None, decision=None,
                 source=None, label=None, has_content=False, snippet_chars=400,
                 sort="recent", shadow=None) -> dict:
    """Page of samples for the correction UI + a short content snippet. Filters:
    ``search`` (url/title/content substring), ``decision`` ('kept'|'dropped'),
    ``source``, ``label`` ('unlabeled'|'labeled'|'recipe'|'not_recipe'), and
    ``has_content`` (True = only rows the filter actually scored text for — hides
    fetch-failed and the pre-fetch collection-title drops, i.e. the rows not
    worth correcting).

    ``sort``: 'recent' (default, newest first) or 'borderline' — orders by
    distance from the decision threshold (``ABS(recipe_score - threshold)``
    ascending) so the most UNCERTAIN rows (score ≈ threshold) come first and the
    JSON-LD certainties (score 100) sink. This is uncertainty sampling: the rows
    where the heuristic is most likely WRONG are the highest-value to label.
    Returns ``{total, rows}`` (``total`` = rows matching the filter).
    """
    try:
        from input.pipeline import db as db_lib
        pg = db_lib.is_pg()
        ph = "%s" if pg else "?"
        where, params = [], []
        if has_content:
            where.append("content_chars > 0")
        if search:
            # Postgres: lower() LIKE, which the trigram indexes serve (pgmigrate
            # PG_EXTRA_INDEX_SQL), instead of ILIKE, which is 3x slower and can't.
            where.append("(lower(url) LIKE lower(%s) OR lower(title) LIKE lower(%s) "
                         "OR lower(content) LIKE lower(%s))" if pg else
                         "(url LIKE ? OR title LIKE ? OR content LIKE ?)")
            like = f"%{search}%"
            params += [like, like, like]
        if decision in ("kept", "dropped"):
            where.append(f"decision = {ph}")
            params.append(decision)
        if source:
            where.append(f"source = {ph}")
            params.append(source)
        if label == "unlabeled":
            where.append("human_label IS NULL")
        elif label == "labeled":
            where.append("human_label IS NOT NULL")
        elif label in ("recipe", "not_recipe", "poor_quality"):
            where.append(f"human_label = {ph}")
            params.append(label)
        # Shadow (LLM cascade) filters: 'any' = has a shadow verdict; 'disagree' =
        # the LLM's verdict contradicts the heuristic's keep/drop (the review queue).
        # Shadow verdict is three-way (recipe|not_recipe|poor_quality); keep-equivalent
        # is ONLY 'recipe' (both not_recipe and poor_quality mean drop).
        if shadow == "any":
            where.append("shadow_verdict IS NOT NULL")
        elif shadow == "disagree":
            where.append("shadow_verdict IS NOT NULL AND "
                         "((decision='kept' AND shadow_verdict <> 'recipe') OR "
                         " (decision='dropped' AND shadow_verdict = 'recipe'))")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        # 'borderline' = uncertainty sampling: nearest the threshold first. Rows
        # with no score/threshold (pre-fetch drops, legacy) go last; recency
        # breaks ties.
        if sort == "borderline":
            order_by = ("ORDER BY (recipe_score IS NULL OR threshold IS NULL) ASC, "
                        "ABS(recipe_score - threshold) ASC, sample_id DESC")
        else:
            order_by = "ORDER BY sample_id DESC"
        conn = _connect()
        conn.row_factory = db_lib.Row
        try:
            # CAPPED count (postgres log F8): an exact COUNT of a common search
            # term ("chicken" matches 80k of 142k rows) re-reads ~1 GB of page
            # text, 14 s, and the page re-asked it on every scroll. Nothing shows
            # the number before the end of the list, where the client already
            # holds the exact count (its offset); `total_capped` says the true
            # total is larger than `total`.
            count_sql = (f"SELECT COUNT(*) FROM (SELECT 1 FROM is_recipe_samples {clause} "
                         f"LIMIT {_COUNT_CAP + 1}) s")
            page_sql = (f"SELECT {_LIST_COLUMNS}, content AS _content "
                        f"FROM is_recipe_samples {clause} "
                        f"{order_by} LIMIT {ph} OFFSET {ph}")
            if pg:                   # written for Postgres above: sent untranslated
                count_sql, page_sql = db_lib.sql("", count_sql), db_lib.sql("", page_sql)
            total = conn.execute(count_sql, params).fetchone()[0]
            rows = conn.execute(page_sql, [*params, int(limit), int(offset)]).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            d = dict(r)
            content = d.pop("_content", "") or ""
            # Surface the recipe EVIDENCE, not the page chrome: a recipe-anchored
            # snippet + the matched recipe phrases the score is built from.
            d["snippet"] = _smart_snippet(content, int(snippet_chars))
            d["matched_phrases"] = _matched_phrases(content)
            out.append(d)
        return {"total": min(total, _COUNT_CAP), "total_capped": total > _COUNT_CAP,
                "rows": out}
    except Exception as ex:
        return {"total": 0, "rows": [], "error": f"{type(ex).__name__}: {ex}"}


def set_human_label(sample_id, label, note=None) -> dict:
    """Set or clear the curator's correction on one sample. ``label`` ∈
    {'recipe', 'not_recipe'} to set, or None/'' to clear. Returns the updated
    {sample_id, human_label, human_labeled_at, human_note} (or {'error': ...})."""
    try:
        label = (label or "").strip().lower() or None
        if label not in (None, "recipe", "not_recipe", "poor_quality"):
            return {"error": f"invalid label {label!r} (recipe|not_recipe|poor_quality|null)"}
        conn = _connect()
        conn.row_factory = db_lib.Row
        try:
            if label is None:
                conn.execute(
                    "UPDATE is_recipe_samples SET human_label=NULL, "
                    "human_labeled_at=NULL, human_note=NULL WHERE sample_id=?",
                    (int(sample_id),),
                )
            else:
                conn.execute(
                    "UPDATE is_recipe_samples SET human_label=?, "
                    "human_labeled_at=?, human_note=? WHERE sample_id=?",
                    (label, datetime.now(timezone.utc).isoformat(), note,
                     int(sample_id)),
                )
            conn.commit()
            row = conn.execute(
                "SELECT sample_id, human_label, human_labeled_at, human_note "
                "FROM is_recipe_samples WHERE sample_id=?", (int(sample_id),)
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return {"error": f"sample {sample_id} not found"}
        return dict(row)
    except Exception as ex:
        return {"error": f"{type(ex).__name__}: {ex}"}


if __name__ == "__main__":  # `python -m intake.training_capture` -> print stats
    import pprint
    pprint.pprint(stats())
