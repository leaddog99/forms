"""The TBOTB rating (The Best of the Best): the page score as a true percentile.

The page score (chapters.page_score) averages two percentiles, so a 93 beats
about 98% of the book, not 93%. The rating reads that score off the chapter's
own spread of scores (`final` in chapters.score_cuts), so 92 means exactly
"better than 92% of the recipes of this chapter in our cookbook" (curator
2026-12-25). A dish's recipes are all read against the DISH's chapter, on the
dish page and on the recipe's own page, so a recipe never shows two ratings.

ON TRIAL: only the dishes named in the setting `tbotb_rating_dishes` show it;
every other dish shows the page score as before.

The words here are read by the public. They give the ideas and never the
measures, weights or sources behind them (curator 2026-12-25).
"""

from __future__ import annotations

from typing import Optional

LABEL = "TBOTB rating"
SHORT_LABEL = "TBOTB"
LIST_NOTE = "Rated by TBOTB, The Best of the Best."
ABOUT_TITLE = "How TBOTB ratings work"
ABOUT_HTML = (
    "<p><b>TBOTB is The Best of the Best.</b> Every recipe here has already beaten many others "
    "to a place in our cookbook. The rating shows how far it stands out even in that company.</p>"
    "<p><b>We start with what people are cooking.</b> For each dish, we look for the recipes "
    "drawing real interest now.</p>"
    "<p><b>We check that the interest is earned.</b> When others around the web point their own "
    "readers to a recipe, that says something. We look at how many do, and at who they are.</p>"
    "<p><b>Then we level the field.</b> Anything on a famous site gets a head start. We allow for "
    "that, so what counts is the recipe and not the name above it. A gem from a small kitchen can "
    "finish ahead of a household name.</p>"
    "<p><b>What the number means:</b> a 92 stands out more than 92% of the recipes in the same "
    "chapter of our cookbook.</p>"
    "<p>Star ratings tell you what one site’s readers thought. We look across the web, dish by "
    "dish, and we don’t know of anyone else who does it this way. Enjoy!</p>"
)


def applies(dish: Optional[str]) -> bool:
    from input.pipeline.system_config import get_setting
    return bool(dish) and dish in (get_setting("tbotb_rating_dishes", []) or [])


def rating(ref: Optional[dict], final_score: Optional[float]) -> Optional[int]:
    """1..99 (nothing beats 100% of a set it belongs to), or None when the page
    has no score or the cut points were made before they carried `final`."""
    from input.pipeline.chapters import _pct_from_cuts
    if final_score is None or not (ref or {}).get("final"):
        return None
    return round(min(99.0, max(1.0, _pct_from_cuts(ref["final"], float(final_score)))))


def sentence(value: int, chapter: Optional[str], lane: str = "web") -> str:
    """What the number says. Under 50 "better than" would run down a recipe we
    chose ourselves, so it only says what it is compared with."""
    among = f"the {chapter + ' ' if chapter else ''}{'videos' if lane == 'video' else 'recipes'} in our cookbook"
    return f"Better than {value}% of {among}." if value >= 50 else f"Compared with {among}."


def remark(ou_score: float, power_score: float) -> str:
    """One sentence when a recipe is unusual, else "". Written here so the page
    receives the words and never the two figures behind them. At these marks
    about one listed recipe in eleven earns one."""
    if ou_score >= 90 and power_score <= 40:
        return "A real find: a recipe this strong is rare on a site this small."
    if ou_score >= 95:
        return "Exceptional: it draws far more notice than its site alone would explain."
    if power_score >= 90 and ou_score >= 80:
        return "A heavyweight: a well-known site, and one of its standout recipes."
    return ""


def _on_dish_list(conn, recipe_id: str, filed_under: str) -> Optional[tuple]:
    """(dish, final, OU score, power score) from the ranked list of a trial dish
    this recipe is on: the dish it is filed under, else where it scores best."""
    rows = [r for r in conn.execute(
        "SELECT dp.dish_name, dp.rank_score, dp.ou_percentile, dp.power_percentile "
        "FROM master_recipes m JOIN dish_run_data_points dp ON dp.url = m.url_normalized "
        "WHERE m.recipe_id = ? AND m.user_id = 0 AND dp.selected = 1 AND dp.rank_score IS NOT NULL "
        "AND dp.model_version = (SELECT MAX(x.model_version) FROM dish_run_data_points x "
        "WHERE x.dish_name = dp.dish_name)", (recipe_id,)).fetchall() if applies(r[0])]
    return max(rows, key=lambda r: (r[0] == filed_under, r[1]), default=None)


def for_page(conn, recipe_id: str, dish: str, ou, da, pa, lane: str = "web") -> dict:
    """A recipe page's rating: the page score's fields plus `rating`, its stars
    and its words. {} when its dish is not on the trial or it has no score.

    A recipe on a dish's ranked list takes that list's own score, so its page
    and the dish page always agree (the recipe's copy of the figures can be
    older: allrecipes.com's lasagna, 2026-12-25, read 99 on one and 26 on the
    other). One filed under the dish but not on the list is scored from its figures."""
    from input.pipeline.chapters import load_score_cuts, page_score
    from input.pipeline.config import POWER_BLEND_WEIGHT
    from input.pipeline.public_scoring import rating_stars
    listed = _on_dish_list(conn, recipe_id, dish) if recipe_id and lane == "web" else None
    if listed:
        dish = listed[0]
    elif not applies(dish):
        return {}
    row = conn.execute("SELECT chapter FROM dishes WHERE name = ?", (dish,)).fetchone()
    chapter = (row[0] if row else None) or None
    ref = load_score_cuts(conn, chapter, lane)
    if listed and ref:
        s = {"ou_score": float(listed[2]), "power_score": float(listed[3]), "final_score": float(listed[1]),
             "power_weight": round(float(POWER_BLEND_WEIGHT)), "scope": ref["scope"],
             "chapter": ref["chapter"], "pages": ref["n"], "lane": lane}
    else:
        s = page_score(conn, ou, da, pa, chapter, lane=lane)
    value = rating(ref, s.get("final_score"))
    if value is None:
        return {}
    text = sentence(value, s["chapter"], lane)
    if lane == "web":
        text = f"{text} {remark(s['ou_score'], s['power_score'])}".strip()
    return {**s, "rating": value, "stars": rating_stars(value),
            "words": {"label": LABEL, "text": text, "about_title": ABOUT_TITLE, "about": ABOUT_HTML}}
