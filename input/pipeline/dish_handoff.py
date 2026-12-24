"""Hand a recipe on to the more specific dish it belongs to (curator 2026-12-04).

THE FAULT. A refresh of a GENERAL dish trusts the search, and the search for a
bare name returns its most popular version. Cauliflower (job of 2026-12-04)
seated ten winners; seven were roasted cauliflower - each page's own identity
card said "Roasted Cauliflower", and each sat ~0.2 from that dish against ~0.47
from Cauliflower - while Roasted Cauliflower already had a leaf of its own.
Nothing asked. The off-dish guard only rejects a stranger that never names the
dish, and every roasted page names cauliflower. The label rule
(dish_match.label_holder) knows the answer, but it only runs when BOTH dishes
picked the same page, and these two runs shared none.

THE RULE, at seating. The challengers are the catalog's MORE SPECIFIC dishes:
those whose name holds every distinctive word of this one, and more (Roasted
Cauliflower and Cauliflower Soup for Cauliflower; never the reverse, so a
Horiatiki run cannot hand its salad to Greek Salad). A challenger wins only
when the recipe's OWN identity card names it (label_holder's name-exact rule:
likelyDish folded-equal to the dish's name, display name or an alias).

WHY NOT DISTANCE (replayed 2026-12-04 over 769 winners of dishes that have a
more specific sibling): name-exact handed on 59, and they read right - peach
cobblers out of Cobbler, crawfish etouffees, Quiche Lorraine, the seven roasted
cauliflowers. Distance at the label rule's 0.05 margin handed on 23 more, and
below ~0.15 nearly all were wrong (Baked Oatmeal -> Oatmeal Cookies, Creamy
Parmesan Zucchini -> Zucchini Bread, Caramelized Cabbage -> Corned Beef and
Cabbage, Skordalia with Potato -> Bakaliaros Skordalia); above 0.2 it still sent
a Thai YELLOW curry to Thai Red Curry. The label rule's margin was measured on
pages BOTH dishes had already picked - a far stronger prior than "the search
for the general name returned it". Distance is still computed and logged.

A page a challenger wins is not saved AS A WINNER here:
the general dish takes its next candidate (the slot backfills like any other
reject), and the page is recorded here for the winner.

KEPT IN THE LIBRARY (curator "option 4", 2026-12-17). The extraction was paid for,
so the refresh also saves the page as an ordinary library row with no winner
block. The save path matches it (its likelyDish names the child), so it shows at
once as a MEMBER of the child, not a winner; the child's next refresh decides
whether it wins. A page already in the library is left exactly as it is.

THE HAND-OFF. The page does not go straight into the sibling's winners: each
dish ranks its own cohort. It joins the sibling's NEXT refresh as an ordinary
candidate (build_batch `handed`), searched-for or not, and from there takes the
title screen, the recipe check, Moz and the ranking like any search result. It
is offered once; `used_at` records the run that took it.

Setting `dish_sibling_handoff`: off | report | drop (default drop).
"""
from __future__ import annotations

import re
from input.pipeline import db as db_lib
from datetime import datetime, timezone
from typing import Optional

from input.pipeline import dish_match

SETTING = "dish_sibling_handoff"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_table(conn: db_lib.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dish_handoffs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            to_dish         TEXT NOT NULL COLLATE NOCASE,
            from_dish       TEXT NOT NULL COLLATE NOCASE,
            url             TEXT NOT NULL,
            url_normalized  TEXT NOT NULL,
            title           TEXT,
            method          TEXT,       -- label_holder: name-exact | distance
            dist_from       REAL,       -- recipe -> the dish that handed it on
            dist_to         REAL,       -- recipe -> the dish it went to
            created_at      TEXT NOT NULL,
            used_at         TEXT,       -- when a refresh of to_dish took it as a candidate
            used_job_id     INTEGER,
            UNIQUE(to_dish, url_normalized)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dish_handoffs_pending "
                 "ON dish_handoffs(to_dish, used_at)")


def mode(db_path: Optional[str] = None) -> str:
    try:
        from input.pipeline import system_config as _cfg
        v = str(_cfg.get_setting(SETTING, "drop", db_path=db_path) or "drop").strip().lower()
    except Exception:
        v = "drop"
    return v if v in ("off", "report", "drop") else "drop"


def _words(name: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", dish_match._fold_name(name or ""))
            if w not in dish_match._GENERIC_DISH_WORDS}


def name_word_dishes(conn: db_lib.Connection, dish_name: str) -> list[str]:
    """Catalog dishes whose name holds every distinctive word of `dish_name`, and
    more. Roasted Cauliflower and Cauliflower Soup for Cauliflower. A GUESS from
    wording; dish_parents uses it to raise family proposals."""
    mine = _words(dish_name)
    if not mine:
        return []
    out = []
    for (name,) in conn.execute("SELECT name FROM dishes WHERE name <> ? COLLATE NOCASE",
                                (dish_name,)):
        w = _words(name)
        if mine < w:
            out.append(name)
    return out


def _family(conn: db_lib.Connection) -> dict:
    """{dish: parent} over the curator's links (dishes.parent)."""
    return {n: p for n, p in conn.execute("SELECT name, parent FROM dishes WHERE parent IS NOT NULL")}


def descendants(conn: db_lib.Connection, dish_name: str, *, links: Optional[dict] = None) -> set:
    """Every dish under `dish_name` by the parent links, at any depth."""
    links = links if links is not None else _family(conn)
    kids: dict = {}
    for c, p in links.items():
        kids.setdefault(p, set()).add(c)
    out, stack = set(), [dish_name]
    while stack:
        for c in kids.get(stack.pop(), ()):
            if c not in out:
                out.add(c)
                stack.append(c)
    return out


def ancestors(conn: db_lib.Connection, dish_name: str, *, links: Optional[dict] = None) -> set:
    links = links if links is not None else _family(conn)
    out, n = set(), dish_name
    while links.get(n) and links[n] not in out:
        n = links[n]
        out.add(n)
    return out


def more_specific_dishes(conn: db_lib.Connection, dish_name: str) -> list[str]:
    """The dishes a page found by `dish_name`'s refresh may be handed on to.

    DISH PARENTS STEP 4 (2026-12-17). The curator's parent links come first: every
    descendant of this dish. Before this, only the name-word guess decided, so a
    Souvlaki ("Souvlaki (Greece)") refresh could not hand a page to Pork Souvlaki,
    nor Ragù to Bolognese, and would seat those pages on the parent.
    The name-word guess is KEPT for dishes not yet linked (Roasted Broccoli is not
    under Broccoli): a hand-on still needs the page's own likelyDish to NAME the
    challenger (better_home), so a wrong guess about lineage cannot move a page
    the page itself doesn't claim. An ANCESTOR is never a challenger: a page in a
    child's run is not handed UP to its parent."""
    links = _family(conn)
    down = descendants(conn, dish_name, links=links)
    up = ancestors(conn, dish_name, links=links)
    guess = [n for n in name_word_dishes(conn, dish_name) if n not in up and n not in down]
    return sorted(down) + guess


def better_home(conn: db_lib.Connection, rec_vec, dish_name: str, *,
                likely_dish: str = "", siblings: Optional[list] = None) -> Optional[dict]:
    """The more specific dish this recipe's own likelyDish names, or None.
    -> that label_holder verdict (with both distances) plus {"to": name}.
    Distance alone never hands a page on (see the module note)."""
    sibs = siblings if siblings is not None else more_specific_dishes(conn, dish_name)
    if not sibs:
        return None
    if not (likely_dish or "").strip():
        return None
    names = dish_match.name_index(conn)
    hit = names.get(dish_match._fold_name(likely_dish))
    if hit not in sibs:
        return None
    v = dish_match.label_holder(conn, rec_vec, dish_name, hit,
                                likely_dish=likely_dish, names=names)
    if v.get("holder") != hit or v.get("method") != "name-exact":
        return None
    return dict(v, to=hit)


def record(conn: db_lib.Connection, *, to_dish: str, from_dish: str, url: str,
           url_normalized: str, title: str, verdict: dict) -> None:
    ensure_table(conn)
    conn.execute(
        "INSERT INTO dish_handoffs (to_dish, from_dish, url, url_normalized, title, method,"
        " dist_from, dist_to, created_at) VALUES (?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(to_dish, url_normalized) DO UPDATE SET"
        "  from_dish = excluded.from_dish, title = excluded.title, method = excluded.method,"
        "  dist_from = excluded.dist_from, dist_to = excluded.dist_to,"
        "  created_at = excluded.created_at, used_at = NULL, used_job_id = NULL",
        (to_dish, from_dish, url, url_normalized, title or "", verdict.get("method"),
         verdict.get("current"), verdict.get("challenger"), _now()))
    conn.commit()


def pending(conn: db_lib.Connection, dish_name: str) -> list[dict]:
    """Pages handed to `dish_name` that no refresh of it has taken yet."""
    ensure_table(conn)
    return [{"url": r[0], "url_normalized": r[1], "title": r[2], "from_dish": r[3]}
            for r in conn.execute(
                "SELECT url, url_normalized, title, from_dish FROM dish_handoffs"
                " WHERE to_dish = ? AND used_at IS NULL ORDER BY created_at",
                (dish_name,))]


def mark_used(conn: db_lib.Connection, dish_name: str, urls_normalized: list,
              job_id: Optional[int] = None) -> int:
    if not urls_normalized:
        return 0
    ensure_table(conn)
    now = _now()
    n = 0
    for u in urls_normalized:
        n += conn.execute(
            "UPDATE dish_handoffs SET used_at = ?, used_job_id = ?"
            " WHERE to_dish = ? AND url_normalized = ? AND used_at IS NULL",
            (now, job_id, dish_name, u)).rowcount
    conn.commit()
    return n
