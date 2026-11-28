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
import sqlite3
from datetime import datetime, timezone
from typing import Optional

KINDS = ("country", "region", "locality", "diaspora")
# origin     the dish comes from this place
# signature  made more widely, but this place's version is the one it is known by
# also       also a recognised local dish here; neither of the above
ROLES = ("origin", "signature", "also")
# Who or what stands behind a link.
BASES = ("curator", "articles", "model", "field")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_places_tables(conn: sqlite3.Connection) -> None:
    """Idempotent. Creates only its own two tables (never ALTERs `dishes`)."""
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


def get_place(conn: sqlite3.Connection, key: str) -> Optional[dict]:
    ensure_places_tables(conn)
    r = conn.execute(f"SELECT {_PLACE_COLS} FROM places WHERE key = ?", (key,)).fetchone()
    return _place_row(r) if r else None


def upsert_place(conn: sqlite3.Connection, *, key: str, name: str, kind: str,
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
    clash = conn.execute(
        "SELECT key FROM places WHERE lower(name) = lower(?) AND coalesce(parent_key,'') = coalesce(?, '') "
        "AND key <> ?", (name, parent_key, key)).fetchone()
    if clash:
        raise ValueError(f"{name!r} already exists here as {clash[0]!r}")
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


def descendants(conn: sqlite3.Connection, key: str) -> list[str]:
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


def ancestors(conn: sqlite3.Connection, key: str) -> list[dict]:
    """The place itself, then its parent, up to the country."""
    out, seen = [], set()
    cur = get_place(conn, key)
    while cur and cur["key"] not in seen:
        out.append(cur)
        seen.add(cur["key"])
        cur = get_place(conn, cur["parent_key"]) if cur.get("parent_key") else None
    return out


def path_name(conn: sqlite3.Connection, key: str) -> str:
    """'Metsovo, Epirus, Greece'."""
    return ", ".join(p["name"] for p in ancestors(conn, key))


def link_dish(conn: sqlite3.Connection, dish_name: str, place_key: str, *, role: str = "origin",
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
    had = conn.execute("SELECT 1 FROM dish_places WHERE dish_name = ? AND place_key = ?",
                       (dish_name, place_key)).fetchone()
    if had:
        conn.execute("UPDATE dish_places SET role=?, basis=?, evidence=?, confirmed=?, note=?, updated_at=? "
                     "WHERE dish_name=? AND place_key=?",
                     (role, basis, evidence, conf, note, now, dish_name, place_key))
    else:
        conn.execute("INSERT INTO dish_places (dish_name, place_key, role, basis, evidence, confirmed, note, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (dish_name, place_key, role, basis, evidence, conf, note, now, now))
    conn.commit()
    return next(p for p in places_for_dish(conn, dish_name) if p["place_key"] == place_key)


def unlink_dish(conn: sqlite3.Connection, dish_name: str, place_key: str) -> bool:
    ensure_places_tables(conn)
    cur = conn.execute("DELETE FROM dish_places WHERE dish_name = ? AND place_key = ?", (dish_name, place_key))
    conn.commit()
    return cur.rowcount > 0


def unlink_all_for_dish(conn: sqlite3.Connection, dish_name: str) -> int:
    """Called when a dish is deleted, so no link is left pointing at nothing."""
    ensure_places_tables(conn)
    cur = conn.execute("DELETE FROM dish_places WHERE dish_name = ?", (dish_name,))
    conn.commit()
    return cur.rowcount


def places_for_dish(conn: sqlite3.Connection, dish_name: str) -> list[dict]:
    """A dish's links, most specific place first, each with its readable path."""
    ensure_places_tables(conn)
    rows = conn.execute(
        "SELECT dp.place_key, p.name, p.kind, dp.role, dp.basis, dp.evidence, dp.confirmed, dp.note "
        "FROM dish_places dp JOIN places p ON p.key = dp.place_key WHERE dp.dish_name = ?",
        (dish_name,)).fetchall()
    depth = {"locality": 0, "region": 1, "diaspora": 1, "country": 2}
    out = [{"place_key": k, "name": n, "kind": kind, "path": path_name(conn, k), "role": role, "basis": basis,
            "evidence": ev, "confirmed": bool(conf), "note": note}
           for k, n, kind, role, basis, ev, conf, note in rows]
    out.sort(key=lambda p: (depth.get(p["kind"], 9), p["name"]))
    return out


def dishes_for_place(conn: sqlite3.Connection, key: str, *, include_descendants: bool = True,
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


def list_places(conn: sqlite3.Connection) -> list[dict]:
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
