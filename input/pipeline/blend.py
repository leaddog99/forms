"""The ranking: one order for every place that ranks web pages.

The harvest selector (build_query_batch._rank_blended) and the chapter Top-10
order pages with this, so a recipe ranked in two places never disagrees
(memory/feedback_single_path.md).

A page's final score is power_blend_weight% its power score and the rest its OU
score, each 0-100 against the book's web pages in its chapter
(chapters.score_pages; docs/scoring-white-paper.md). Until 2026-12-24 each
signal was a percentile within the pool being ranked (one dish's harvest),
which let power decide the top three: every finalist had a strong OU, so OU
barely separated them (top-3 DA 74 against a pool of 54; 57 scored against the
chapter, 960 dishes).
"""
from __future__ import annotations

from input.pipeline import db as db_lib
from typing import Optional


def rank_by_page_score(
    rows: list[dict],
    chapter: Optional[str],
    conn: db_lib.Connection,
    *,
    da_key: str = "da",
    pa_key: str = "pa",
    da_eff_key: Optional[str] = None,
) -> list[dict]:
    """Return `rows` sorted by final score, best first, each stamped by
    chapters.score_pages (`book_ou`, `power`, `ou_score`, `power_score`,
    `final_score`). Rows without both DA and PA have no score and keep their
    incoming order after every scored row (absent is not zero; the sort is
    stable, so a caller's tie-break order survives). Pure ordering: the caller
    slices top-N and assigns ranks."""
    if not rows:
        return []
    from input.pipeline.chapters import score_pages
    score_pages(conn, rows, chapter, da_key=da_key, pa_key=pa_key, da_eff_key=da_eff_key)
    return sorted(rows, key=lambda r: (r["final_score"] is None, -(r["final_score"] or 0.0)))
