"""domain_scoring.py — scoring a publisher's recipes.

A publisher harvest (collections_lib.harvest_publisher_top) ranks its
candidates, and the cross-publisher leaderboard orders the kept ones, by the
page score every other part of the system uses (chapters.score_pages;
docs/scoring-white-paper.md): the book's OU against the paywall-adjusted DA,
power on the measured DA+PA, each turned into a 0-100 score, and
rank_score = the final score (power_blend_weight% power, the rest OU).

A publisher member has no chapter yet (it is filed when it is extracted), so it
is scored against the whole book's cut points. Inside one publisher DA is
constant, so OU and power both rise with PA and the kept top-N is the same set
raw PA would pick; what the score adds is a number comparable across
publishers.

Until 2026-12-24 this module refit its own PA~DA curve over the corpus and kept
its own percentile sketches (the domain_score_fit table): a fourth OU and a
second percentile scale. Both are gone; one set of numbers runs through the
system. rescore_all_members runs in the nightly chapter rollup and from the
domains page's Rescore button (job type domain_scoring).
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from input.pipeline.db import connect as _connect  # WAL busy_timeout — input/pipeline/db.py

_DEFAULT_DB = "recipes.db"


def _adjusted_da(url: str, da, adjustments: dict):
    """Paywall DA-adjustment (pa_gap_v1) — the DA a gated publisher's walled
    section actually behaves like. The same rule the dish scorer applies
    (chapters._score_dish_points).

    Returns `(effective_da, applied)`. `effective_da` falls back to the MEASURED
    da when nothing applies so the caller's arithmetic is unconditional, while
    `applied` lets it keep the stored field ABSENT rather than echoing the
    measurement back as though it were a judgment
    (memory/feedback_absent_not_zero).

    Resolution walks up the host labels via domains_lib, so a subdomain
    publisher (cooking.nytimes.com) matches its own domains row instead of
    silently missing."""
    if da is None:
        return None, False
    from input.pipeline import domains_lib
    adj = domains_lib.adjustment_for_url(url or "", adjustments or {})
    pct = float((adj or {}).get("discount_pct") or 0)
    if pct <= 0:
        return float(da), False
    return float(da) * (1.0 - pct / 100.0), True


def score_members(members: list[dict], *,
                  conn: Optional[sqlite3.Connection] = None,
                  db_path: str = _DEFAULT_DB) -> list[dict]:
    """Stamp each member dict (needs `url`, `da`, `pa`) with `adjusted_da`,
    `ou` (the book's OU), `power`, `ou_pct` / `power_pct` (the OU and power
    scores, 0-100) and `rank_score` (the final score, 0-100; None without both
    DA and PA). Mutated in place and returned unsorted: the caller slices
    top-N. Pass `conn` to reuse one, or omit and a short-lived `db_path`
    connection reads the cut points and paywall adjustments."""
    if not members:
        return members
    from input.pipeline import domains_lib
    from input.pipeline.chapters import score_pages
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        adj_by_host = domains_lib.get_paywall_da_adjustments(conn)
        for m in members:
            eda, applied = _adjusted_da(m.get("url") or "", m.get("da"), adj_by_host)
            m["adjusted_da"] = round(eda, 4) if applied else None
            # SUPERSEDED by adjusted_da: PA is never rewritten, so this stays NULL.
            m["adjusted_pa"] = None
        score_pages(conn, members, None, da_eff_key="adjusted_da")
    finally:
        if own:
            try:
                conn.close()
            except Exception:
                pass
    for m in members:
        m["ou"] = None if m["book_ou"] is None else round(m["book_ou"], 4)
        m["ou_pct"] = m["ou_score"]
        m["power_pct"] = m["power_score"]
        m["rank_score"] = m["final_score"]
    return members


def rescore_all_members(conn: sqlite3.Connection) -> dict:
    """Rescore EVERY publisher member with the current cut points and re-rank
    within each publisher. `selected` is left untouched: within a publisher the
    score rises with PA, so the winner set does not change; the rank_score value
    and rank order are refreshed. Returns a summary."""
    rows = conn.execute(
        "SELECT collection_type, collection_key, url_normalized, da, pa, traffic "
        "FROM collection_members"
    ).fetchall()
    by_coll: dict[tuple, list[dict]] = {}
    for ct, ck, url, da, pa, traffic in rows:
        by_coll.setdefault((ct, ck), []).append(
            {"url": url, "da": da, "pa": pa, "traffic": traffic})

    updates = []
    for (ct, ck), members in by_coll.items():
        score_members(members, conn=conn)
        # Re-rank within the collection by the new score (NULLs last). Ties broken
        # by traffic, highest first (curator 2026-12-07; selection runs on
        # traffic), then URL so the order is total. "Stable" alone kept the order
        # rows came back in, which SQLite held fixed but Postgres does not (heap
        # order moves after every UPDATE): ~560 tied members swapped ranks a run.
        members.sort(key=lambda m: (m.get("rank_score") is None,
                                    -(m.get("rank_score") or 0.0),
                                    m.get("traffic") is None,
                                    -float(m.get("traffic") or 0.0),
                                    m.get("url") or ""))
        for i, m in enumerate(members, 1):
            updates.append((m.get("adjusted_pa"), m.get("rank_score"), m.get("ou"), i, ct, ck, m["url"]))

    from input.pipeline import db as db_lib
    written = None
    if db_lib.is_pg():
        # One statement, and only the rows whose values moved. The per-row
        # executemany rewrote all ~41k members every run, changed or not: on
        # Postgres every UPDATE is a new row version (+ index entries + WAL), so
        # an unchanged rescore left ~41k dead tuples a week for vacuum
        # (docs/postgres-optimization-log.md F3).
        cols = list(zip(*updates)) if updates else [[]] * 7
        cur = conn.execute(db_lib.sql("", """
            UPDATE collection_members c
               SET adjusted_pa = v.adjusted_pa, rank_score = v.rank_score, ou = v.ou, rank = v.rank
              FROM unnest(%s::double precision[], %s::double precision[], %s::double precision[],
                          %s::integer[], %s::text[], %s::text[], %s::text[])
                   AS v(adjusted_pa, rank_score, ou, rank, ct, ck, url)
             WHERE c.collection_type = v.ct AND c.collection_key = v.ck AND c.url_normalized = v.url
               AND (c.adjusted_pa, c.rank_score, c.ou, c.rank)
                   IS DISTINCT FROM (v.adjusted_pa, v.rank_score, v.ou, v.rank)"""),
            [list(col) for col in cols])
        written = cur.rowcount
    else:
        conn.executemany(
            "UPDATE collection_members SET adjusted_pa = ?, rank_score = ?, ou = ?, rank = ? "
            "WHERE collection_type = ? AND collection_key = ? AND url_normalized = ?",
            updates,
        )
    conn.commit()
    out = {"collections": len(by_coll), "members_rescored": len(updates)}
    if written is not None:
        out["members_changed"] = written
    return out
