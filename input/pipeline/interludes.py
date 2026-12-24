"""interludes.py - the INTERLUDE: a standalone, reusable feature that sits between a
cookbook's chapters ("A Taste of Crete", "The Ikaria Table", "Easter").

Curator 2026-12-03: "is an interlude its own object.. feels to me like it should be and
a cookbook points to it.. we can have ai gen interludes based on a schema and they could
be reused or even swapped in and out." So an interlude is NOT a flag on a cuisine and NOT
a row inside one book: it is its own record, and a cookbook (later: `cookbook_items`,
an ordered list of sections and interludes) points to it. One interlude can sit in many
books and be swapped for another without touching either.

SUBJECT - what it is about, one of:
    cuisine   a regional cuisine (Cretan): intro grounded in the cuisine's details,
              dishes from the dishes linked to it and the cuisines beneath it
    place     a place with no cuisine of its own (Ikaria, Santorini): dishes tied to the
              place and the places within it
    occasion  a feast or season (Easter, Lent): free text, optionally within a cuisine
              (Greek Easter), whose dishes are then the candidates
    theme     anything else ("The Ikaria longevity table"): same as occasion

CONTENT - title, subtitle, intro (2-4 paragraphs), a sidebar (a titled box: a custom, a
pantry note, a festival), an image, and an ORDERED list of dishes, each with a one-line
reason it is here. input/pipeline/interlude_writer.py drafts all of it from the subject;
the draft saves nothing until the curator saves (then `source` = 'curator').

Tables are new (never ALTERs dishes or master_recipes, which carry vec triggers);
`ensure_tables` never commits when they exist (the places.py rule).
"""
from __future__ import annotations

import re
from input.pipeline import db as db_lib
import unicodedata
from datetime import datetime, timezone
from typing import Optional

SUBJECTS = ("cuisine", "place", "occasion", "theme")
SOURCES = ("enrich", "curator")
_TABLES = ("interludes", "interlude_dishes")
_COLS = ("key, title, subtitle, subject_kind, cuisine_key, place_key, subject_text, intro, sidebar_title, "
         "sidebar, image_url, notes, source, model, drafted_at, created_at, updated_at")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_tables(conn: db_lib.Connection) -> None:
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?)", _TABLES)}
    if have == set(_TABLES):
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS interludes (
            key           TEXT PRIMARY KEY,     -- stable slug from the first title: 'a-taste-of-crete'
            title         TEXT NOT NULL,
            subtitle      TEXT,
            subject_kind  TEXT NOT NULL,        -- cuisine | place | occasion | theme
            cuisine_key   TEXT,                 -- when subject_kind = 'cuisine'  (cuisines.key)
            place_key     TEXT,                 -- when subject_kind = 'place'    (places.key)
            subject_text  TEXT,                 -- when occasion | theme: 'Easter', 'Lent'
            intro         TEXT,                 -- 2-4 paragraphs
            sidebar_title TEXT,
            sidebar       TEXT,                 -- the boxed aside
            image_url     TEXT,
            notes         TEXT,                 -- staff notes, never published
            source        TEXT,                 -- 'enrich' (model draft saved by a job) | 'curator'
            model         TEXT,                 -- the model of the last draft used
            drafted_at    TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS interlude_dishes (
            interlude_key TEXT NOT NULL,
            dish_name     TEXT NOT NULL,        -- dishes.name (the immutable join key)
            position      INTEGER NOT NULL,
            blurb         TEXT,                 -- one line: why this dish is here
            created_at    TEXT NOT NULL,
            PRIMARY KEY (interlude_key, dish_name)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_interlude_dishes_dish ON interlude_dishes(dish_name)")
    conn.commit()


def _row(r) -> dict:
    return dict(zip([c.strip() for c in _COLS.split(",")], r))


def _subject_name(conn, d: dict) -> Optional[str]:
    if d["subject_kind"] == "cuisine" and d.get("cuisine_key"):
        r = conn.execute("SELECT name FROM cuisines WHERE key = ?", (d["cuisine_key"],)).fetchone()
        return r[0] if r else d["cuisine_key"]
    if d["subject_kind"] == "place" and d.get("place_key"):
        r = conn.execute("SELECT name FROM places WHERE key = ?", (d["place_key"],)).fetchone()
        return r[0] if r else d["place_key"]
    return d.get("subject_text")


def dishes(conn: db_lib.Connection, key: str) -> list[dict]:
    ensure_tables(conn)
    rows = conn.execute("""
        SELECT i.dish_name, d.display_name, d.chapter, i.position, i.blurb, d.preview_image,
               d.name IS NOT NULL
        FROM interlude_dishes i LEFT JOIN dishes d ON d.name = i.dish_name
        WHERE i.interlude_key = ? ORDER BY i.position""", (key,)).fetchall()
    return [{"dish": r[0], "display_name": r[1] or r[0], "chapter": r[2], "position": r[3], "blurb": r[4],
             "image": r[5], "exists": bool(r[6])} for r in rows]


def get(conn: db_lib.Connection, key: str) -> Optional[dict]:
    ensure_tables(conn)
    r = conn.execute(f"SELECT {_COLS} FROM interludes WHERE key = ?", ((key or "").strip().lower(),)).fetchone()
    if not r:
        return None
    d = _row(r)
    d["subject_name"] = _subject_name(conn, d)
    d["dishes"] = dishes(conn, d["key"])
    return d


def list_all(conn: db_lib.Connection) -> list[dict]:
    ensure_tables(conn)
    n = dict(conn.execute("SELECT interlude_key, COUNT(*) FROM interlude_dishes GROUP BY interlude_key"))
    out = []
    for r in conn.execute(f"SELECT {_COLS} FROM interludes ORDER BY title COLLATE NOCASE"):
        d = _row(r)
        out.append({"key": d["key"], "title": d["title"], "subtitle": d["subtitle"],
                    "subject_kind": d["subject_kind"], "subject_name": _subject_name(conn, d),
                    "cuisine_key": d["cuisine_key"], "place_key": d["place_key"],
                    "source": d["source"], "has_intro": bool(d["intro"]), "dishes": n.get(d["key"], 0),
                    "updated_at": d["updated_at"]})
    return out


def make_key(conn: db_lib.Connection, title: str) -> str:
    plain = unicodedata.normalize("NFKD", title or "")
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch)).lower()
    base = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:60].strip("-") or "interlude"
    key, n = base, 2
    while conn.execute("SELECT 1 FROM interludes WHERE key = ?", (key,)).fetchone():
        key, n = f"{base}-{n}", n + 1
    return key


def _check_subject(conn, kind: str, cuisine_key, place_key, subject_text) -> tuple:
    if kind not in SUBJECTS:
        raise ValueError(f"subject must be one of {SUBJECTS}")
    if kind == "cuisine":
        ck = (cuisine_key or "").strip().lower()
        if not ck or not conn.execute("SELECT 1 FROM cuisines WHERE key = ?", (ck,)).fetchone():
            raise ValueError("choose the cuisine this interlude is about")
        return ck, None, None
    if kind == "place":
        pk = (place_key or "").strip().lower()
        if not pk or not conn.execute("SELECT 1 FROM places WHERE key = ?", (pk,)).fetchone():
            raise ValueError("choose the place this interlude is about")
        return None, pk, None
    st = (subject_text or "").strip()
    if not st:
        raise ValueError(f"say which {kind} this interlude is about")
    # an occasion or theme may name the cuisine it belongs to (Greek Easter): context + dishes
    ck = (cuisine_key or "").strip().lower() or None
    if ck and not conn.execute("SELECT 1 FROM cuisines WHERE key = ?", (ck,)).fetchone():
        raise ValueError(f"no cuisine with key {ck!r}")
    return ck, None, st


def upsert(conn: db_lib.Connection, *, key: Optional[str], title: str, subject_kind: str,
           cuisine_key: Optional[str] = None, place_key: Optional[str] = None,
           subject_text: Optional[str] = None, subtitle: Optional[str] = None, intro: Optional[str] = None,
           sidebar_title: Optional[str] = None, sidebar: Optional[str] = None, image_url: Optional[str] = None,
           notes: Optional[str] = None, source: str = "curator", model: Optional[str] = None,
           dishes_list: Optional[list] = None, commit: bool = True) -> dict:
    """Create (key=None: made from the title) or update an interlude. `dishes_list`
    ([{dish, blurb}] in order) replaces the dish list when given."""
    ensure_tables(conn)
    title = (title or "").strip()
    if not title:
        raise ValueError("an interlude needs a title")
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    ck, pk, st = _check_subject(conn, subject_kind, cuisine_key, place_key, subject_text)
    clean = lambda v: (str(v).strip() or None) if v is not None else None  # noqa: E731
    now = _now()
    key = (key or "").strip().lower()
    if key and conn.execute("SELECT 1 FROM interludes WHERE key = ?", (key,)).fetchone():
        conn.execute("""UPDATE interludes SET title=?, subtitle=?, subject_kind=?, cuisine_key=?, place_key=?,
                        subject_text=?, intro=?, sidebar_title=?, sidebar=?, image_url=?, notes=?, source=?,
                        model=coalesce(?, model), updated_at=? WHERE key=?""",
                     (title, clean(subtitle), subject_kind, ck, pk, st, clean(intro), clean(sidebar_title),
                      clean(sidebar), clean(image_url), clean(notes), source, model, now, key))
    else:
        key = key or make_key(conn, title)
        conn.execute("""INSERT INTO interludes (key, title, subtitle, subject_kind, cuisine_key, place_key,
                        subject_text, intro, sidebar_title, sidebar, image_url, notes, source, model,
                        drafted_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (key, title, clean(subtitle), subject_kind, ck, pk, st, clean(intro), clean(sidebar_title),
                      clean(sidebar), clean(image_url), clean(notes), source, model,
                      now if model else None, now, now))
    if dishes_list is not None:
        set_dishes(conn, key, dishes_list, commit=False)
    if commit:
        conn.commit()
    return get(conn, key)


def set_dishes(conn: db_lib.Connection, key: str, items: list, *, commit: bool = True) -> list[dict]:
    """Replace the interlude's dishes with `items` ([{dish, blurb}] or names), in order.
    A dish that is not in the dishes table is refused (the join key must be real)."""
    ensure_tables(conn)
    rows, seen = [], set()
    for it in items or []:
        name = (it.get("dish") if isinstance(it, dict) else it) or ""
        blurb = (it.get("blurb") if isinstance(it, dict) else None) or None
        r = conn.execute("SELECT name FROM dishes WHERE name = ? COLLATE NOCASE", (str(name).strip(),)).fetchone()
        if not r:
            raise ValueError(f"no dish {name!r}")
        if r[0].lower() in seen:
            continue
        seen.add(r[0].lower())
        rows.append((key, r[0], len(rows) + 1, (str(blurb).strip() or None) if blurb else None, _now()))
    conn.execute("DELETE FROM interlude_dishes WHERE interlude_key = ?", (key,))
    conn.executemany("INSERT INTO interlude_dishes (interlude_key, dish_name, position, blurb, created_at) "
                     "VALUES (?,?,?,?,?)", rows)
    if commit:
        conn.commit()
    return dishes(conn, key)


def candidates(conn: db_lib.Connection, *, subject_kind: str, cuisine_key: Optional[str] = None,
               place_key: Optional[str] = None) -> list[dict]:
    """Dishes the subject already reaches: a cuisine's links (it and the cuisines beneath
    it), or a place's dishes (it and the places within it). Occasions and themes have none:
    the curator picks."""
    if subject_kind in ("cuisine", "occasion", "theme") and cuisine_key:
        from input.pipeline import cuisines as C
        seen, out = set(), []
        for l in C.links_for(conn, cuisine_key, etype="dish", include_descendants=True):
            k = l["entity_key"].lower()
            if k not in seen:
                seen.add(k)
                out.append({"dish": l["entity_key"], "display_name": l.get("display_name") or l["entity_key"],
                            "chapter": l.get("chapter"), "confirmed": l.get("confirmed")})
        if subject_kind == "cuisine":
            # a regional cuisine's dishes often sit on its PLACES (Crete) before anyone links
            # them to the cuisine (Cretan): bring those in too, after the cuisine's own
            from input.pipeline import places as P
            for (pk,) in conn.execute("SELECT place_key FROM cuisine_places WHERE cuisine_key = ?",
                                      (cuisine_key,)).fetchall():
                if pk in ("gr", "cy") and C.children(conn, cuisine_key):
                    continue      # a country-wide place adds every dish of the country: skip for a parent cuisine
                for d in P.dishes_for_place(conn, pk):
                    k = d["dish"].lower()
                    if k not in seen:
                        seen.add(k)
                        out.append({"dish": d["dish"], "display_name": d["display_name"], "chapter": d["chapter"],
                                    "confirmed": d["confirmed"]})
        return out
    if subject_kind == "place" and place_key:
        from input.pipeline import places as P
        seen, out = set(), []
        for d in P.dishes_for_place(conn, place_key):
            k = d["dish"].lower()
            if k not in seen:
                seen.add(k)
                out.append({"dish": d["dish"], "display_name": d["display_name"], "chapter": d["chapter"],
                            "confirmed": d["confirmed"]})
        return out
    return []


def delete(conn: db_lib.Connection, key: str) -> bool:
    """Remove an interlude and its dish list (the dishes stay). Once cookbooks point at
    interludes, an interlude a cookbook uses will be refused here."""
    ensure_tables(conn)
    key = (key or "").strip().lower()
    if not conn.execute("SELECT 1 FROM interludes WHERE key = ?", (key,)).fetchone():
        return False
    conn.execute("DELETE FROM interlude_dishes WHERE interlude_key = ?", (key,))
    conn.execute("DELETE FROM interludes WHERE key = ?", (key,))
    conn.commit()
    return True
