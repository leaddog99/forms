"""Places: ONE controlled list of where food comes from, and the links from dishes to it.

Why this exists (curator, 2026-11-28: "we need to control location better since
we've been making it up as we go"). Location lived in two free-text fields a model
filled in dish by dish: 293 distinct `dishes.origin_region` values across 860
dishes, 228 of them used once; Italy written 50 ways, the United States 64. Nothing
could list "the dishes of Epirus", and recipes inherited the spellings.

Two tables, no new column on `dishes`:

  places        the list. A place is entered once, with one spelling, at one of
                three levels - country > region > locality (Greece > Epirus >
                Metsovo) - or as a `diaspora` place (a cuisine cooked abroad).
                `key` is a stable slug and never shown; `name` is what people see.

  dish_places   the links. MANY-TO-MANY on purpose: Kreatopita is claimed by both
                Epirus and Kefalonia; Kontosouvli is national and a Metsovo
                signature. Each link says what kind it is (`role`), what it rests
                on (`basis`, `evidence`), and whether the curator has accepted it
                (`confirmed`). A link a model or a tally proposed is stored
                unconfirmed: it is a suggestion until a person says so.

A dish linked to a locality belongs to that locality's region and country too:
`dishes_for_place` rolls descendants up, so linking to "Metsovo" is enough.

`dishes.origin_region` and `dishes.ethnicity` are untouched. They remain the
sentence a person reads; nothing should sort, filter or inherit from them once a
dish has links here.
"""
from __future__ import annotations

import json
from input.pipeline import db as db_lib
from datetime import datetime, timezone
from typing import Optional

KINDS = ("country", "region", "locality", "diaspora")
# What may sit inside what: a kind -> the kinds its parent may be.
_CHILD_OF = {"region": ("country",), "locality": ("region", "country"), "diaspora": ("country",)}
# origin     the dish comes from this place
# signature  made more widely, but this place's version is the one it is known by
# also       also a recognised local dish here; neither of the above
ROLES = ("origin", "signature", "also")
# Who or what stands behind a link.
BASES = ("curator", "articles", "model", "field")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_places_tables(conn: db_lib.Connection) -> None:
    """Idempotent. Creates only its own two tables (never ALTERs `dishes`).

    NEVER COMMITS when the tables already exist (audit 2026-11-28): every function
    here calls this first, and a commit would end the CALLER's transaction part-way
    - delete_dish removes a dish's rejects, its place links and the dish row as
    one unit, and an early commit left a dish alive with its rejects gone when the
    last step failed."""
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('places', 'dish_places')")}
    if have == {"places", "dish_places"}:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS places (
            key         TEXT PRIMARY KEY,           -- stable slug: 'gr', 'gr-epirus', 'gr-epirus-metsovo'
            name        TEXT NOT NULL,              -- the one spelling people see
            kind        TEXT NOT NULL,              -- country | region | locality | diaspora
            parent_key  TEXT REFERENCES places(key),
            also_known  TEXT,                       -- JSON list of other names ('Ipiros', 'Ήπειρος')
            notes       TEXT,
            sort_order  INTEGER,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        )
        """)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dish_places (
            dish_name   TEXT NOT NULL,              -- dishes.name (the immutable join key)
            place_key   TEXT NOT NULL REFERENCES places(key),
            role        TEXT NOT NULL,              -- origin | signature | also
            basis       TEXT NOT NULL,              -- curator | articles | model | field
            evidence    TEXT,                       -- what it rests on, in words
            confirmed   INTEGER NOT NULL DEFAULT 0, -- 1 = the curator accepted it
            note        TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (dish_name, place_key)
        )
        """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dish_places_place ON dish_places(place_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_places_parent ON places(parent_key)")
    conn.commit()


def _place_row(r) -> dict:
    key, name, kind, parent, also, notes, order = r
    try:
        aka = json.loads(also) if also else []
    except Exception:
        aka = []
    return {"key": key, "name": name, "kind": kind, "parent_key": parent,
            "also_known": aka if isinstance(aka, list) else [], "notes": notes, "sort_order": order}


_PLACE_COLS = "key, name, kind, parent_key, also_known, notes, sort_order"


def get_place(conn: db_lib.Connection, key: str) -> Optional[dict]:
    ensure_places_tables(conn)
    r = conn.execute(f"SELECT {_PLACE_COLS} FROM places WHERE key = ?", (key,)).fetchone()
    return _place_row(r) if r else None


def upsert_place(conn: db_lib.Connection, *, key: str, name: str, kind: str,
                 parent_key: Optional[str] = None, also_known: Optional[list] = None,
                 notes: Optional[str] = None, sort_order: Optional[int] = None) -> dict:
    """Create a place or update its details. Raises ValueError on a bad kind, a
    missing parent, a level that does not fit under its parent, or a name another
    place already uses under the same parent (one spelling, entered once)."""
    ensure_places_tables(conn)
    key, name = (key or "").strip().lower(), (name or "").strip()
    if not key or not name:
        raise ValueError("a place needs a key and a name")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if kind == "country":
        if parent_key:
            raise ValueError("a country has no parent")
    else:
        parent = get_place(conn, parent_key or "")
        if parent is None:
            raise ValueError(f"{kind} {name!r} needs an existing parent place (got {parent_key!r})")
        allowed = {"region": ("country",), "locality": ("region", "country"), "diaspora": ("country",)}[kind]
        if parent["kind"] not in allowed:
            raise ValueError(f"a {kind} cannot sit under a {parent['kind']}")
    # A place that already holds others cannot become a level they do not fit
    # under (Epirus made a town would leave Metsovo a town inside a town).
    for child_name, child_kind in conn.execute("SELECT name, kind FROM places WHERE parent_key = ?", (key,)):
        if kind not in _CHILD_OF.get(child_kind, ()):
            raise ValueError(f"{name!r} cannot become a {kind}: it holds {child_name!r}, a {child_kind}. "
                             f"Move or merge the places inside it first.")
    # One spelling per parent. Compared in Python: SQLite's lower() folds ASCII
    # only, so 'Ήπειρος' and 'ήπειρος' would both have been accepted.
    for other_key, other_name in conn.execute(
            "SELECT key, name FROM places WHERE coalesce(parent_key,'') = coalesce(?, '') AND key <> ?",
            (parent_key, key)):
        if (other_name or "").casefold() == name.casefold():
            raise ValueError(f"{name!r} already exists here as {other_key!r}")
    aka = json.dumps([str(a).strip() for a in (also_known or []) if str(a).strip()], ensure_ascii=False) or None
    now = _now()
    if get_place(conn, key):
        conn.execute("UPDATE places SET name=?, kind=?, parent_key=?, also_known=?, notes=?, sort_order=?, "
                     "updated_at=? WHERE key=?", (name, kind, parent_key, aka, notes, sort_order, now, key))
    else:
        conn.execute("INSERT INTO places (key, name, kind, parent_key, also_known, notes, sort_order, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (key, name, kind, parent_key, aka, notes, sort_order, now, now))
    conn.commit()
    return get_place(conn, key)


def descendants(conn: db_lib.Connection, key: str) -> list[str]:
    """`key` and every place beneath it."""
    ensure_places_tables(conn)
    rows = conn.execute(
        """
        WITH RECURSIVE under(key) AS (
            SELECT key FROM places WHERE key = ?
            UNION ALL
            SELECT p.key FROM places p JOIN under u ON p.parent_key = u.key)
        SELECT key FROM under
        """, (key,)).fetchall()
    return [r[0] for r in rows]


def ancestors(conn: db_lib.Connection, key: str) -> list[dict]:
    """The place itself, then its parent, up to the country."""
    out, seen = [], set()
    cur = get_place(conn, key)
    while cur and cur["key"] not in seen:
        out.append(cur)
        seen.add(cur["key"])
        cur = get_place(conn, cur["parent_key"]) if cur.get("parent_key") else None
    return out


def path_name(conn: db_lib.Connection, key: str) -> str:
    """'Metsovo, Epirus, Greece'."""
    return ", ".join(p["name"] for p in ancestors(conn, key))


def link_dish(conn: db_lib.Connection, dish_name: str, place_key: str, *, role: str = "origin",
              basis: str = "curator", evidence: Optional[str] = None,
              confirmed: Optional[bool] = None, note: Optional[str] = None) -> dict:
    """Attach a dish to a place, or change an existing link. A curator's link is
    confirmed unless told otherwise; anything else is a proposal until confirmed.
    Raises ValueError for an unknown dish, place, role or basis."""
    ensure_places_tables(conn)
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}")
    row = conn.execute("SELECT name FROM dishes WHERE name = ?", (dish_name,)).fetchone()
    if not row:
        raise ValueError(f"no dish named {dish_name!r}")
    dish_name = row[0]                       # the stored spelling (the key is case-insensitive)
    if get_place(conn, place_key) is None:
        raise ValueError(f"no place with key {place_key!r}")
    conf = 1 if (confirmed if confirmed is not None else basis == "curator") else 0
    now = _now()
    had = conn.execute("SELECT basis, evidence, note FROM dish_places WHERE dish_name = ? AND place_key = ?",
                       (dish_name, place_key)).fetchone()
    if had:
        # A curator linking a dish that is already PROPOSED here is accepting the
        # proposal: what it rested on (basis, evidence, note) is kept unless the
        # call states its own. Wiping "named by 8 of 37 articles" to NULL lost
        # the reason the link existed (audit 2026-11-28).
        if basis == "curator" and had[0] != "curator" and evidence is None:
            basis, evidence = had[0], had[1]
            note = note if note is not None else had[2]
        conn.execute("UPDATE dish_places SET role=?, basis=?, evidence=?, confirmed=?, note=?, updated_at=? "
                     "WHERE dish_name=? AND place_key=?",
                     (role, basis, evidence, conf, note, now, dish_name, place_key))
    else:
        conn.execute("INSERT INTO dish_places (dish_name, place_key, role, basis, evidence, confirmed, note, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (dish_name, place_key, role, basis, evidence, conf, note, now, now))
    conn.commit()
    return next(p for p in places_for_dish(conn, dish_name) if p["place_key"] == place_key)


def unlink_dish(conn: db_lib.Connection, dish_name: str, place_key: str) -> bool:
    """Remove one link. The dish name is matched without regard to case, like the
    dishes table's own key, and the dish row need not exist any more."""
    ensure_places_tables(conn)
    cur = conn.execute("DELETE FROM dish_places WHERE dish_name = ? COLLATE NOCASE AND place_key = ?",
                       (dish_name, place_key))
    conn.commit()
    return cur.rowcount > 0


def unlink_all_for_dish(conn: db_lib.Connection, dish_name: str, *, commit: bool = True) -> int:
    """Called when a dish is deleted, so no link is left pointing at nothing.
    `commit=False` lets the caller keep it inside its own transaction."""
    ensure_places_tables(conn)
    cur = conn.execute("DELETE FROM dish_places WHERE dish_name = ? COLLATE NOCASE", (dish_name,))
    if commit:
        conn.commit()
    return cur.rowcount


def places_for_dish(conn: db_lib.Connection, dish_name: str) -> list[dict]:
    """A dish's links, most specific place first, each with its readable path."""
    ensure_places_tables(conn)
    rows = conn.execute(
        "SELECT dp.place_key, p.name, p.kind, dp.role, dp.basis, dp.evidence, dp.confirmed, dp.note "
        "FROM dish_places dp JOIN places p ON p.key = dp.place_key WHERE dp.dish_name = ? COLLATE NOCASE",
        (dish_name,)).fetchall()
    depth = {"locality": 0, "region": 1, "diaspora": 1, "country": 2}
    out = [{"place_key": k, "name": n, "kind": kind, "path": path_name(conn, k), "role": role, "basis": basis,
            "evidence": ev, "confirmed": bool(conf), "note": note}
           for k, n, kind, role, basis, ev, conf, note in rows]
    out.sort(key=lambda p: (depth.get(p["kind"], 9), p["name"]))
    return out


def dishes_for_place(conn: db_lib.Connection, key: str, *, include_descendants: bool = True,
                     confirmed_only: bool = False) -> list[dict]:
    """Dishes linked to a place and, by default, to any place beneath it. One row
    per link, so a dish claimed by two localities of a region appears for each."""
    ensure_places_tables(conn)
    keys = descendants(conn, key) if include_descendants else [key]
    if not keys:
        return []
    marks = ",".join("?" * len(keys))
    rows = conn.execute(
        f"""
        SELECT dp.dish_name, d.display_name, d.chapter, dp.place_key, p.name, p.kind, dp.role, dp.basis,
               dp.evidence, dp.confirmed, dp.note
        FROM dish_places dp
        JOIN places p ON p.key = dp.place_key
        LEFT JOIN dishes d ON d.name = dp.dish_name
        WHERE dp.place_key IN ({marks}) {'AND dp.confirmed = 1' if confirmed_only else ''}
        ORDER BY coalesce(d.display_name, dp.dish_name) COLLATE NOCASE
        """, keys).fetchall()
    return [{"dish": r[0], "display_name": r[1] or r[0], "chapter": r[2], "place_key": r[3], "place": r[4],
             "place_kind": r[5], "role": r[6], "basis": r[7], "evidence": r[8], "confirmed": bool(r[9]),
             "note": r[10]} for r in rows]


def list_places(conn: db_lib.Connection) -> list[dict]:
    """Every place, parents before children, with two counts each: `dishes_here`
    (linked to exactly this place) and `dishes_total` (this place and everything
    beneath it, each dish counted once)."""
    ensure_places_tables(conn)
    rows = [_place_row(r) for r in conn.execute(f"SELECT {_PLACE_COLS} FROM places")]
    by_parent: dict = {}
    for p in rows:
        by_parent.setdefault(p["parent_key"], []).append(p)
    here = dict(conn.execute("SELECT place_key, COUNT(DISTINCT dish_name) FROM dish_places GROUP BY place_key"))
    out: list[dict] = []

    def walk(parent, depth):
        for p in sorted(by_parent.get(parent, []),
                        key=lambda x: (x["sort_order"] is None, x["sort_order"] or 0, x["name"].lower())):
            keys = descendants(conn, p["key"])
            marks = ",".join("?" * len(keys))
            total = conn.execute(f"SELECT COUNT(DISTINCT dish_name) FROM dish_places WHERE place_key IN ({marks})",
                                 keys).fetchone()[0]
            unconf = conn.execute(f"SELECT COUNT(*) FROM dish_places WHERE confirmed = 0 AND place_key IN ({marks})",
                                  keys).fetchone()[0]
            out.append(dict(p, depth=depth, dishes_here=int(here.get(p["key"], 0)), dishes_total=int(total),
                            unconfirmed_links=int(unconf)))
            walk(p["key"], depth + 1)

    walk(None, 0)
    return out


# ---------------------------------------------------------------------------
# What the places editor needs (forms/places.html): a key for a new place,
# changing one link without re-stating what it rests on, accepting proposals in
# bulk, and removing or merging a place.
# ---------------------------------------------------------------------------

def make_key(conn: db_lib.Connection, name: str, parent_key: Optional[str]) -> str:
    """A stable slug for a NEW place: the parent's key, a dash, the name in plain
    lower-case letters ('gr-epirus' + 'Arta' -> 'gr-epirus-arta'). The curator
    never types a key; a number is added if the slug is taken."""
    import re
    import unicodedata
    plain = unicodedata.normalize("NFKD", name or "")
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch)).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-") or "place"
    base = f"{parent_key}-{slug}" if parent_key else slug
    key, n = base, 2
    while get_place(conn, key) is not None:
        key, n = f"{base}-{n}", n + 1
    return key


def update_link(conn: db_lib.Connection, dish_name: str, place_key: str, *,
                role: Optional[str] = None, confirmed: Optional[bool] = None,
                note: Optional[str] = None) -> Optional[dict]:
    """Change one existing link in place. Accepting a proposal sets `confirmed`
    and nothing else: `basis` and `evidence` keep saying what the link rested on
    when it was proposed. -> the link, or None when there is no such link."""
    ensure_places_tables(conn)
    row = conn.execute("SELECT dish_name FROM dish_places WHERE dish_name = ? COLLATE NOCASE AND place_key = ?",
                       (dish_name, place_key)).fetchone()
    if not row:
        return None
    dish_name = row[0]
    sets, params = [], []
    if role is not None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        sets.append("role = ?")
        params.append(role)
    if confirmed is not None:
        sets.append("confirmed = ?")
        params.append(1 if confirmed else 0)
    if note is not None:
        sets.append("note = ?")
        params.append(note.strip() or None)
    if sets:
        sets.append("updated_at = ?")
        params += [_now(), dish_name, place_key]
        conn.execute(f"UPDATE dish_places SET {', '.join(sets)} WHERE dish_name = ? AND place_key = ?", params)
        conn.commit()
    return next((p for p in places_for_dish(conn, dish_name) if p["place_key"] == place_key), None)


def confirm_links(conn: db_lib.Connection, key: str, *, include_descendants: bool = True,
                  basis: Optional[str] = None) -> int:
    """Accept every unconfirmed link at a place (and beneath it). `basis` narrows
    it to one kind of proposal, e.g. only the country-level 'field' links.
    -> how many links were accepted."""
    ensure_places_tables(conn)
    if get_place(conn, key) is None:
        raise ValueError(f"no place with key {key!r}")
    if basis is not None and basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}")
    keys = descendants(conn, key) if include_descendants else [key]
    marks = ",".join("?" * len(keys))
    extra, params = "", [_now(), *keys]
    if basis is not None:
        extra = " AND basis = ?"
        params.append(basis)
    cur = conn.execute(f"UPDATE dish_places SET confirmed = 1, updated_at = ? "
                       f"WHERE confirmed = 0 AND place_key IN ({marks}){extra}", params)
    conn.commit()
    return cur.rowcount


def blockers(conn: db_lib.Connection, key: str) -> dict:
    """What stands in the way of deleting a place: places beneath it, and dishes
    linked to exactly it."""
    ensure_places_tables(conn)
    children = [r[0] for r in conn.execute("SELECT name FROM places WHERE parent_key = ? ORDER BY name", (key,))]
    links = conn.execute("SELECT COUNT(*) FROM dish_places WHERE place_key = ?", (key,)).fetchone()[0]
    return {"children": children, "links": int(links)}


def delete_place(conn: db_lib.Connection, key: str) -> bool:
    """Remove a place that nothing depends on. Raises ValueError, saying what is
    in the way, when it has places beneath it or dishes linked to it: those are
    moved first (merge_place) or removed first, never dropped silently."""
    ensure_places_tables(conn)
    if get_place(conn, key) is None:
        return False
    b = blockers(conn, key)
    if b["children"] or b["links"]:
        parts = []
        if b["children"]:
            parts.append(f"{len(b['children'])} place(s) inside it ({', '.join(b['children'][:6])})")
        if b["links"]:
            parts.append(f"{b['links']} dish link(s)")
        raise ValueError("cannot delete: it still has " + " and ".join(parts)
                         + ". Merge it into another place, or remove those first.")
    conn.execute("DELETE FROM places WHERE key = ?", (key,))
    conn.commit()
    return True


def merge_place(conn: db_lib.Connection, key: str, into_key: str) -> dict:
    """Fold one place into another: every dish link and every place beneath `key`
    moves to `into_key`, then `key` is removed. When a dish is linked to both, one
    link survives - the confirmed one, else the target's - so nothing is counted
    twice. Its name joins the target's 'also known as'. Raises ValueError when
    the move would break the levels (a region's towns cannot go under a town)."""
    ensure_places_tables(conn)
    src, dst = get_place(conn, key), get_place(conn, into_key)
    if src is None or dst is None:
        raise ValueError("both places must exist")
    if key == into_key:
        raise ValueError("a place cannot be merged into itself")
    if into_key in descendants(conn, key):
        raise ValueError(f"{dst['name']!r} is inside {src['name']!r}; merge the other way round")
    kids = [_place_row(r) for r in conn.execute(f"SELECT {_PLACE_COLS} FROM places WHERE parent_key = ?", (key,))]
    for k in kids:
        if dst["kind"] not in _CHILD_OF.get(k["kind"], ()):
            raise ValueError(f"{k['name']!r} (a {k['kind']}) cannot sit under {dst['name']!r} (a {dst['kind']})")
        clash = any((n or "").casefold() == k["name"].casefold()
                    for (n,) in conn.execute("SELECT name FROM places WHERE parent_key = ?", (into_key,)))
        if clash:
            raise ValueError(f"{dst['name']!r} already has a place named {k['name']!r}; merge those two first")
    now = _now()
    moved = dropped = 0
    for dish, conf in conn.execute("SELECT dish_name, confirmed FROM dish_places WHERE place_key = ?",
                                   (key,)).fetchall():
        there = conn.execute("SELECT confirmed FROM dish_places WHERE dish_name = ? AND place_key = ?",
                             (dish, into_key)).fetchone()
        if there is None:
            conn.execute("UPDATE dish_places SET place_key = ?, updated_at = ? WHERE dish_name = ? AND place_key = ?",
                         (into_key, now, dish, key))
            moved += 1
        elif conf and not there[0]:
            conn.execute("DELETE FROM dish_places WHERE dish_name = ? AND place_key = ?", (dish, into_key))
            conn.execute("UPDATE dish_places SET place_key = ?, updated_at = ? WHERE dish_name = ? AND place_key = ?",
                         (into_key, now, dish, key))
            moved += 1
        else:
            conn.execute("DELETE FROM dish_places WHERE dish_name = ? AND place_key = ?", (dish, key))
            dropped += 1
    conn.execute("UPDATE places SET parent_key = ?, updated_at = ? WHERE parent_key = ?", (into_key, now, key))
    aka = list(dst["also_known"])
    for n in [src["name"], *src["also_known"]]:
        if n and n.lower() != dst["name"].lower() and n.lower() not in {a.lower() for a in aka}:
            aka.append(n)
    conn.execute("UPDATE places SET also_known = ?, updated_at = ? WHERE key = ?",
                 (json.dumps(aka, ensure_ascii=False), now, into_key))
    conn.execute("DELETE FROM places WHERE key = ?", (key,))
    conn.commit()
    return {"merged": src["name"], "into": dst["name"], "links_moved": moved, "duplicate_links_dropped": dropped,
            "places_moved": len(kids)}
