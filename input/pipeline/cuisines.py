"""Cuisines: ONE controlled list of cooking traditions, shared by every kind of content.

Why this exists (curator, 2026-12-03: "build the cuisines table first ... these should
be shared among all the content (dishes/domains/recipes/ even authors)"). Cuisine lived
as free text: 130 distinct `dishes.ethnicity` values ("Italian-American" and "Italian
American", "Greek/Turkish", "Sicilian" beside "Sicilian Italian"), 258 distinct
`domains.cuisine_focus` values, and several copies inside every recipe. A cookbook
is cut from cuisines x chapters (memory project_greek_cookbook_product), so a book
built on an exact string missed every dish spelled another way.

A CUISINE IS A COOKING TRADITION, NOT A COUNTRY (curator: "remember these are cuisines
not countries necessarily"): Jewish, Soul food, Levantine, Basque, Pontic Greek. There
is no country column; a cuisine MAY be linked to places (`cuisine_places`), many to
many, as a separate fact.

Four tables, no new column on any existing table:

  cuisines          the list. `key` is a stable slug, never shown; `name` is what people
                    see. `kind` is 'cuisine' or 'group' (Balkan, Levantine, Nordic,
                    Mediterranean - a family of cuisines, never a level in the tree).
                    The details columns hold OUR OWN WORDS about the cuisine, drafted
                    from its Wikipedia article and meant for cookbook descriptions.

  cuisine_parents   where it sits. MORE THAN ONE PARENT on purpose: Wikipedia files
                    Cajun under Louisiana Creole AND under American fusion, Italian-
                    American under Italian AND American. One parent is `primary` (the
                    tree and the breadcrumb follow it). Depth through cuisines: two
                    levels as a rule (Italian > Sicilian), three at most (American >
                    Southern American > Louisiana Creole). A group is never a primary
                    parent, so groups add no depth.

  cuisine_links     what content belongs to it. ONE table for every kind of content
                    (`entity_type` dish | domain | recipe | chef), same shape as
                    dish_places: role, basis, evidence, confirmed. A link a model or an
                    old free-text field proposed is unconfirmed until a person accepts it.

  cuisine_places    the optional link to the places list (Cretan -> Crete).

The old free-text fields (dishes.ethnicity, domains.cuisine_focus, the recipe JSON)
are untouched; they move over one reader at a time.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from typing import Optional

KINDS = ("cuisine", "group", "none")
# kind 'none': ONE reserved entry, NO_TRADITION. A dish linked to it has been judged to
# belong to no single cooking tradition (cauliflower, green salad, roast chicken): a
# deliberate answer, distinct from "not decided" (no confirmed link). It is a STATE,
# not a cuisine: never matched by name (find), never in the tree (list_all), never a
# parent or child, never a cookbook section. docs/place-model-plan.md, three states.
NO_TRADITION = "no-single-tradition"
NO_TRADITION_NAME = "No single tradition"
ENTITY_TYPES = ("dish", "domain", "recipe", "chef")
# main  the content is of this cuisine
# also  it also belongs here (a Greek/Turkish dish: main Greek, also Turkish)
ROLES = ("main", "also")
# curator    a person linked it
# field      proposed from an old free-text field (dishes.ethnicity, ...)
# model      proposed by a model reading the content
# wikipedia  from the Wikipedia list (parents only)
BASES = ("curator", "field", "model", "wikipedia")
MAX_DEPTH = 3

# The details: our own words about a cuisine, for cookbook descriptions. Prose fields
# are text; list fields are JSON lists of short strings.
DETAIL_PROSE = ("summary", "overview", "sets_apart", "history", "how_people_eat")
DETAIL_LISTS = ("key_ingredients", "techniques", "signature_dishes", "influences")
DETAIL_FIELDS = DETAIL_PROSE + DETAIL_LISTS
SOURCE_ENRICH = "enrich"
SOURCE_CURATOR = "curator"

_TABLES = ("cuisines", "cuisine_parents", "cuisine_links", "cuisine_places")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_COLUMNS_OK: set = set()


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Columns added after the first release of these (new, vec-free) tables.
    `in_use` (curator 2026-12-03, "far more cuisines than I would have hoped"): the full
    Wikipedia list stays stored; only cuisines in use show in pickers, lists and books."""
    if getattr(conn, "is_postgres", False):
        return                       # Postgres: pgmigrate's schema already has them
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    if db in _COLUMNS_OK:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(cuisines)")}
    if "in_use" not in cols:
        conn.execute("ALTER TABLE cuisines ADD COLUMN in_use INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    _COLUMNS_OK.add(db)


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Idempotent; creates only its own tables (never ALTERs dishes or master_recipes,
    which carry vec triggers). Never commits when the tables already exist, so it can
    be called inside a caller's transaction (the places.py rule)."""
    have = {r[0] for r in conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({','.join('?' * len(_TABLES))})",
        _TABLES)}
    if have == set(_TABLES):
        _ensure_columns(conn)
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cuisines (
            key              TEXT PRIMARY KEY,      -- stable slug: 'greek', 'cretan', 'italian-american'
            name             TEXT NOT NULL,         -- the one spelling people see: 'Cretan'
            kind             TEXT NOT NULL DEFAULT 'cuisine',   -- cuisine | group
            continent        TEXT,                  -- filter only: 'Europe', 'Asia', ... 'Religious', 'Historical'
            world_region     TEXT,                  -- filter only: 'Southern European', 'West Asian'
            wikipedia_title  TEXT,                  -- the article it was seeded from ('Cretan cuisine')
            also_known       TEXT,                  -- JSON list of other names
            notes            TEXT,                  -- staff notes, never published
            sort_order       INTEGER,
            in_use           INTEGER NOT NULL DEFAULT 1,   -- 0 = kept but hidden from pickers and books
            -- details: our own words, drafted from Wikipedia, for cookbook descriptions
            summary          TEXT,                  -- two sentences
            overview         TEXT,                  -- the cookbook introduction, 2-3 paragraphs
            sets_apart       TEXT,                  -- what distinguishes it (from its parent, or its neighbours)
            history          TEXT,
            how_people_eat   TEXT,                  -- meals, courses, occasions, customs
            key_ingredients  TEXT,                  -- JSON list
            techniques       TEXT,                  -- JSON list
            signature_dishes TEXT,                  -- JSON list of dish names
            influences       TEXT,                  -- JSON list of cuisine names
            details_source   TEXT,                  -- 'enrich' (drafted here) | 'curator' (saved by a person)
            details_model    TEXT,
            details_revid    INTEGER,               -- the Wikipedia revision the draft read
            details_at       TEXT,
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cuisine_parents (
            cuisine_key  TEXT NOT NULL REFERENCES cuisines(key),
            parent_key   TEXT NOT NULL REFERENCES cuisines(key),
            is_primary   INTEGER NOT NULL DEFAULT 0,
            basis        TEXT NOT NULL DEFAULT 'curator',
            created_at   TEXT NOT NULL,
            PRIMARY KEY (cuisine_key, parent_key)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cuisine_links (
            entity_type  TEXT NOT NULL,             -- dish | domain | recipe | chef
            entity_key   TEXT NOT NULL,             -- dishes.name | domains.domain | url_normalized | chefs.name
            cuisine_key  TEXT NOT NULL REFERENCES cuisines(key),
            role         TEXT NOT NULL DEFAULT 'main',
            basis        TEXT NOT NULL,
            evidence     TEXT,
            confirmed    INTEGER NOT NULL DEFAULT 0,
            note         TEXT,
            created_at   TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (entity_type, entity_key, cuisine_key)
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cuisine_places (
            cuisine_key  TEXT NOT NULL REFERENCES cuisines(key),
            place_key    TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (cuisine_key, place_key)
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cuisine_parents_parent ON cuisine_parents(parent_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cuisine_links_cuisine ON cuisine_links(cuisine_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cuisine_places_place ON cuisine_places(place_key)")
    conn.commit()


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------
_COLS = ("key, name, kind, continent, world_region, wikipedia_title, also_known, notes, sort_order, in_use, "
         + ", ".join(DETAIL_FIELDS) + ", details_source, details_model, details_revid, details_at")


def _jlist(v) -> list:
    if not v:
        return []
    try:
        x = json.loads(v) if isinstance(v, str) else v
    except Exception:
        return []
    return [str(i) for i in x if str(i).strip()] if isinstance(x, list) else []


def _row(r) -> dict:
    names = [c.strip() for c in _COLS.split(",")]
    d = dict(zip(names, r))
    d["also_known"] = _jlist(d.get("also_known"))
    d["in_use"] = bool(d.get("in_use"))
    for f in DETAIL_LISTS:
        d[f] = _jlist(d.get(f))
    return d


def get(conn: sqlite3.Connection, key: str) -> Optional[dict]:
    ensure_tables(conn)
    r = conn.execute(f"SELECT {_COLS} FROM cuisines WHERE key = ?", ((key or "").strip().lower(),)).fetchone()
    return _row(r) if r else None


def make_key(conn: sqlite3.Connection, name: str) -> str:
    """A stable slug for a NEW cuisine from its name ('Pontic Greek' -> 'pontic-greek').
    The curator never types one; a number is added if it is taken."""
    plain = unicodedata.normalize("NFKD", name or "")
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch)).lower()
    base = re.sub(r"[^a-z0-9]+", "-", plain).strip("-") or "cuisine"
    key, n = base, 2
    while conn.execute("SELECT 1 FROM cuisines WHERE key = ?", (key,)).fetchone():
        key, n = f"{base}-{n}", n + 1
    return key


def _norm_name(s: str) -> str:
    """For comparing names: case, accents, hyphens and spaces folded."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]+", "", s)


def upsert(conn: sqlite3.Connection, *, key: str, name: str, kind: str = "cuisine",
           continent: Optional[str] = None, world_region: Optional[str] = None,
           wikipedia_title: Optional[str] = None, also_known: Optional[list] = None,
           notes: Optional[str] = None, sort_order: Optional[int] = None,
           details: Optional[dict] = None, details_source: Optional[str] = None,
           in_use: Optional[bool] = None, commit: bool = True) -> dict:
    """Create a cuisine or update its record. `details` (any of DETAIL_FIELDS) is written
    only when given; `details_source` says who wrote them. Raises ValueError on a bad
    kind or a name another cuisine already uses (one spelling, entered once)."""
    ensure_tables(conn)
    key, name = (key or "").strip().lower(), (name or "").strip()
    if not key or not name:
        raise ValueError("a cuisine needs a key and a name")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    for other_key, other_name in conn.execute("SELECT key, name FROM cuisines WHERE key <> ?", (key,)):
        if _norm_name(other_name) == _norm_name(name):
            raise ValueError(f"{name!r} already exists as {other_name!r} ({other_key})")
    if kind == "group":
        kids_primary = conn.execute("SELECT COUNT(*) FROM cuisine_parents WHERE parent_key = ? AND is_primary = 1",
                                    (key,)).fetchone()[0]
        if kids_primary:
            raise ValueError(f"{name!r} cannot become a group: it is the main parent of {kids_primary} cuisine(s)")
    aka = json.dumps([str(a).strip() for a in (also_known or []) if str(a).strip()], ensure_ascii=False)
    now = _now()
    exists = conn.execute("SELECT 1 FROM cuisines WHERE key = ?", (key,)).fetchone()
    if exists:
        conn.execute("UPDATE cuisines SET name=?, kind=?, continent=?, world_region=?, wikipedia_title=?, "
                     "also_known=?, notes=?, sort_order=?, updated_at=? WHERE key=?",
                     (name, kind, continent, world_region, wikipedia_title, aka, notes, sort_order, now, key))
    else:
        conn.execute("INSERT INTO cuisines (key, name, kind, continent, world_region, wikipedia_title, "
                     "also_known, notes, sort_order, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (key, name, kind, continent, world_region, wikipedia_title, aka, notes, sort_order, now, now))
    if in_use is not None:
        conn.execute("UPDATE cuisines SET in_use = ? WHERE key = ?", (1 if in_use else 0, key))
    if details is not None:
        write_details(conn, key, details, source=details_source or SOURCE_CURATOR, commit=False)
    if commit:
        conn.commit()
    return get(conn, key)


def write_details(conn: sqlite3.Connection, key: str, details: dict, *, source: str,
                  model: Optional[str] = None, revid: Optional[int] = None, commit: bool = True) -> None:
    """Store the details block. Only keys present in `details` change."""
    sets, params = [], []
    for f in DETAIL_FIELDS:
        if f not in details:
            continue
        v = details[f]
        if f in DETAIL_LISTS:
            items = v if isinstance(v, list) else [s for s in re.split(r"[\n,;]", str(v or ""))]
            v = json.dumps([str(i).strip() for i in items if str(i).strip()], ensure_ascii=False)
        else:
            v = (str(v).strip() or None) if v is not None else None
        sets.append(f"{f} = ?")
        params.append(v)
    if not sets:
        return
    sets += ["details_source = ?", "details_at = ?", "updated_at = ?"]
    params += [source, _now(), _now()]
    if model is not None:
        sets.append("details_model = ?")
        params.append(model)
    if revid is not None:
        sets.append("details_revid = ?")
        params.append(revid)
    conn.execute(f"UPDATE cuisines SET {', '.join(sets)} WHERE key = ?", (*params, key))
    if commit:
        conn.commit()


def ensure_no_tradition(conn: sqlite3.Connection, *, commit: bool = True) -> dict:
    """The reserved kind-'none' entry (NO_TRADITION), created on first use."""
    row = get(conn, NO_TRADITION)
    if row is None:
        row = upsert(conn, key=NO_TRADITION, name=NO_TRADITION_NAME, kind="none",
                     notes="Reserved: a dish judged to belong to no single cooking tradition. "
                           "Not a cuisine; never listed, matched or used as a cookbook section.",
                     commit=commit)
    return row


def find(conn: sqlite3.Connection, text: str) -> Optional[dict]:
    """The cuisine a name or other name stands for, compared with case, accents,
    spaces and hyphens folded ('Italian American' finds 'Italian-American'). None
    when nothing matches. Groups match too."""
    ensure_tables(conn)
    want = _norm_name(text)
    if not want:
        return None
    for key, name, aka in conn.execute("SELECT key, name, also_known FROM cuisines WHERE kind <> 'none'"):
        if _norm_name(name) == want or any(_norm_name(a) == want for a in _jlist(aka)):
            return get(conn, key)
    return None


# ---------------------------------------------------------------------------
# Parents (many; one primary)
# ---------------------------------------------------------------------------
def parents(conn: sqlite3.Connection, key: str) -> list[dict]:
    ensure_tables(conn)
    rows = conn.execute(
        "SELECT p.parent_key, c.name, c.kind, p.is_primary, p.basis FROM cuisine_parents p "
        "JOIN cuisines c ON c.key = p.parent_key WHERE p.cuisine_key = ? ORDER BY p.is_primary DESC, c.name",
        (key,)).fetchall()
    return [{"key": k, "name": n, "kind": kind, "primary": bool(pr), "basis": b} for k, n, kind, pr, b in rows]


def children(conn: sqlite3.Connection, key: str) -> list[dict]:
    ensure_tables(conn)
    rows = conn.execute(
        "SELECT p.cuisine_key, c.name, c.kind, p.is_primary FROM cuisine_parents p "
        "JOIN cuisines c ON c.key = p.cuisine_key WHERE p.parent_key = ? ORDER BY c.name COLLATE NOCASE",
        (key,)).fetchall()
    return [{"key": k, "name": n, "kind": kind, "primary": bool(pr)} for k, n, kind, pr in rows]


def descendants(conn: sqlite3.Connection, key: str) -> list[str]:
    """`key` and every cuisine beneath it through ANY parent link (a Greek book takes
    Greek-American even though its main parent is shown elsewhere)."""
    ensure_tables(conn)
    rows = conn.execute("""
        WITH RECURSIVE under(key) AS (
            SELECT ?
            UNION
            SELECT p.cuisine_key FROM cuisine_parents p JOIN under u ON p.parent_key = u.key)
        SELECT key FROM under""", (key,)).fetchall()
    return [r[0] for r in rows]


def primary_path(conn: sqlite3.Connection, key: str) -> list[dict]:
    """The cuisine, then its primary parent, up to the top: for breadcrumbs."""
    out, seen = [], set()
    cur = get(conn, key)
    while cur and cur["key"] not in seen:
        out.append({"key": cur["key"], "name": cur["name"]})
        seen.add(cur["key"])
        r = conn.execute("SELECT parent_key FROM cuisine_parents WHERE cuisine_key = ? AND is_primary = 1",
                         (cur["key"],)).fetchone()
        cur = get(conn, r[0]) if r else None
    return out


def _depth_above(conn, key) -> int:
    """How many cuisines sit above `key` along primary parents (0 = top)."""
    return len(primary_path(conn, key)) - 1


def _height_below(conn, key, seen=None) -> int:
    """How many levels of primary children hang below `key` (0 = none)."""
    seen = seen or set()
    if key in seen:
        return 0
    seen.add(key)
    kids = [r[0] for r in conn.execute(
        "SELECT cuisine_key FROM cuisine_parents WHERE parent_key = ? AND is_primary = 1", (key,))]
    return 1 + max((_height_below(conn, k, seen) for k in kids), default=-1) if kids else 0


def add_parent(conn: sqlite3.Connection, key: str, parent_key: str, *, primary: Optional[bool] = None,
               basis: str = "curator", commit: bool = True) -> list[dict]:
    """Put a cuisine under another (or a group). A cuisine with no primary parent
    takes this one as primary unless told otherwise; a group is never primary.
    Raises ValueError on a loop, an unknown cuisine, or a tree deeper than three."""
    ensure_tables(conn)
    me, par = get(conn, key), get(conn, parent_key)
    if me is None or par is None:
        raise ValueError("both cuisines must exist")
    if key == parent_key:
        raise ValueError("a cuisine cannot sit under itself")
    if me["kind"] == "group":
        raise ValueError(f"{me['name']!r} is a group; a group sits under nothing")
    if "none" in (me["kind"], par["kind"]):
        raise ValueError(f"{NO_TRADITION_NAME!r} is a state, not a cuisine: it has no place in the tree")
    if parent_key in descendants(conn, key):
        raise ValueError(f"{par['name']!r} is already beneath {me['name']!r}")
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}")
    has_primary = conn.execute("SELECT 1 FROM cuisine_parents WHERE cuisine_key = ? AND is_primary = 1",
                               (key,)).fetchone()
    if par["kind"] == "group":
        primary = False
    elif primary is None:
        primary = not has_primary
    if primary:
        depth = _depth_above(conn, parent_key) + 1 + _height_below(conn, key)
        if depth + 1 > MAX_DEPTH:
            raise ValueError(f"that would make the tree {depth + 1} levels deep; three is the most "
                             f"(e.g. American > Southern American > Louisiana Creole)")
        conn.execute("UPDATE cuisine_parents SET is_primary = 0 WHERE cuisine_key = ?", (key,))
    conn.execute("INSERT INTO cuisine_parents (cuisine_key, parent_key, is_primary, basis, created_at) "
                 "VALUES (?,?,?,?,?) ON CONFLICT(cuisine_key, parent_key) DO UPDATE SET is_primary = excluded.is_primary",
                 (key, parent_key, 1 if primary else 0, basis, _now()))
    if commit:
        conn.commit()
    return parents(conn, key)


def remove_parent(conn: sqlite3.Connection, key: str, parent_key: str) -> list[dict]:
    """Take a cuisine out from under one parent. If that was its primary parent,
    another (non-group) parent becomes primary, if it has one."""
    ensure_tables(conn)
    was = conn.execute("SELECT is_primary FROM cuisine_parents WHERE cuisine_key = ? AND parent_key = ?",
                       (key, parent_key)).fetchone()
    conn.execute("DELETE FROM cuisine_parents WHERE cuisine_key = ? AND parent_key = ?", (key, parent_key))
    if was and was[0]:
        nxt = conn.execute("SELECT p.parent_key FROM cuisine_parents p JOIN cuisines c ON c.key = p.parent_key "
                           "WHERE p.cuisine_key = ? AND c.kind = 'cuisine' ORDER BY p.created_at LIMIT 1",
                           (key,)).fetchone()
        if nxt:
            conn.execute("UPDATE cuisine_parents SET is_primary = 1 WHERE cuisine_key = ? AND parent_key = ?",
                         (key, nxt[0]))
    conn.commit()
    return parents(conn, key)


# ---------------------------------------------------------------------------
# Links from content (dish, domain, recipe, chef)
# ---------------------------------------------------------------------------
def _entity_exists(conn, etype: str, ekey: str) -> Optional[str]:
    """The stored spelling of the content's key, or None when there is no such row."""
    q = {"dish": "SELECT name FROM dishes WHERE name = ? COLLATE NOCASE",
         "domain": "SELECT domain FROM domains WHERE domain = ? COLLATE NOCASE",
         "chef": "SELECT name FROM chefs WHERE name = ? COLLATE NOCASE",
         "recipe": "SELECT url_normalized FROM master_recipes WHERE url_normalized = ?"}[etype]
    r = conn.execute(q, (ekey,)).fetchone()
    return r[0] if r else None


def link(conn: sqlite3.Connection, etype: str, ekey: str, cuisine_key: str, *, role: str = "main",
         basis: str = "curator", evidence: Optional[str] = None, confirmed: Optional[bool] = None,
         note: Optional[str] = None, check_entity: bool = True, commit: bool = True) -> dict:
    """Attach content to a cuisine, or change the existing link. A curator's link is
    confirmed unless told otherwise; anything else is a proposal. A curator linking
    what was proposed keeps what the proposal rested on (the places.py rule)."""
    ensure_tables(conn)
    if etype not in ENTITY_TYPES:
        raise ValueError(f"entity_type must be one of {ENTITY_TYPES}")
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}")
    if check_entity:
        stored = _entity_exists(conn, etype, ekey)
        if stored is None:
            raise ValueError(f"no {etype} {ekey!r}")
        ekey = stored
    if get(conn, cuisine_key) is None:
        raise ValueError(f"no cuisine with key {cuisine_key!r}")
    conf = 1 if (confirmed if confirmed is not None else basis == "curator") else 0
    now = _now()
    had = conn.execute("SELECT basis, evidence, note FROM cuisine_links WHERE entity_type=? AND entity_key=? "
                       "AND cuisine_key=?", (etype, ekey, cuisine_key)).fetchone()
    if had:
        if basis == "curator" and had[0] != "curator" and evidence is None:
            basis, evidence = had[0], had[1]
            note = note if note is not None else had[2]
        conn.execute("UPDATE cuisine_links SET role=?, basis=?, evidence=?, confirmed=?, note=?, updated_at=? "
                     "WHERE entity_type=? AND entity_key=? AND cuisine_key=?",
                     (role, basis, evidence, conf, note, now, etype, ekey, cuisine_key))
    else:
        conn.execute("INSERT INTO cuisine_links (entity_type, entity_key, cuisine_key, role, basis, evidence, "
                     "confirmed, note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (etype, ekey, cuisine_key, role, basis, evidence, conf, note, now, now))
    if conf:      # accepted content puts a hidden cuisine back in use (Sichuan's first dish)
        set_in_use(conn, [cuisine_key], True, commit=False)
    if commit:
        conn.commit()
    return {"entity_type": etype, "entity_key": ekey, "cuisine_key": cuisine_key, "role": role,
            "basis": basis, "evidence": evidence, "confirmed": bool(conf), "note": note}


def update_link(conn: sqlite3.Connection, etype: str, ekey: str, cuisine_key: str, *,
                role: Optional[str] = None, confirmed: Optional[bool] = None,
                note: Optional[str] = None) -> bool:
    ensure_tables(conn)
    sets, params = [], []
    if role is not None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        sets.append("role = ?"); params.append(role)
    if confirmed is not None:
        sets.append("confirmed = ?"); params.append(1 if confirmed else 0)
    if note is not None:
        sets.append("note = ?"); params.append(note.strip() or None)
    if not sets:
        return True
    sets.append("updated_at = ?"); params.append(_now())
    cur = conn.execute(f"UPDATE cuisine_links SET {', '.join(sets)} WHERE entity_type = ? "
                       f"AND entity_key = ? COLLATE NOCASE AND cuisine_key = ?", (*params, etype, ekey, cuisine_key))
    if confirmed and cur.rowcount:
        set_in_use(conn, [cuisine_key], True, commit=False)
    conn.commit()
    return cur.rowcount > 0


def unlink(conn: sqlite3.Connection, etype: str, ekey: str, cuisine_key: str) -> bool:
    ensure_tables(conn)
    cur = conn.execute("DELETE FROM cuisine_links WHERE entity_type = ? AND entity_key = ? COLLATE NOCASE "
                       "AND cuisine_key = ?", (etype, ekey, cuisine_key))
    conn.commit()
    return cur.rowcount > 0


def unlink_all_for(conn: sqlite3.Connection, etype: str, ekey: str, *, commit: bool = True) -> int:
    """When content is deleted, so no link is left pointing at nothing."""
    ensure_tables(conn)
    cur = conn.execute("DELETE FROM cuisine_links WHERE entity_type = ? AND entity_key = ? COLLATE NOCASE",
                       (etype, ekey))
    if commit:
        conn.commit()
    return cur.rowcount


def cuisines_for(conn: sqlite3.Connection, etype: str, ekey: str) -> list[dict]:
    """The cuisines one piece of content is linked to, main first."""
    ensure_tables(conn)
    rows = conn.execute(
        "SELECT l.cuisine_key, c.name, l.role, l.basis, l.evidence, l.confirmed, l.note FROM cuisine_links l "
        "JOIN cuisines c ON c.key = l.cuisine_key WHERE l.entity_type = ? AND l.entity_key = ? COLLATE NOCASE "
        "ORDER BY l.role = 'also', c.name", (etype, ekey)).fetchall()
    return [{"cuisine_key": k, "name": n, "role": r, "basis": b, "evidence": e, "confirmed": bool(cf), "note": nt}
            for k, n, r, b, e, cf, nt in rows]


def links_for(conn: sqlite3.Connection, key: str, *, etype: Optional[str] = None,
              include_descendants: bool = False, confirmed_only: bool = False) -> list[dict]:
    """Content linked to a cuisine (and, optionally, to every cuisine beneath it).
    Dishes carry their display name and chapter."""
    ensure_tables(conn)
    keys = descendants(conn, key) if include_descendants else [key]
    marks = ",".join("?" * len(keys))
    where = [f"l.cuisine_key IN ({marks})"]
    params: list = list(keys)
    if etype:
        where.append("l.entity_type = ?"); params.append(etype)
    if confirmed_only:
        where.append("l.confirmed = 1")
    rows = conn.execute(f"""
        SELECT l.entity_type, l.entity_key, l.cuisine_key, c.name, l.role, l.basis, l.evidence, l.confirmed,
               l.note, d.display_name, d.chapter
        FROM cuisine_links l JOIN cuisines c ON c.key = l.cuisine_key
        LEFT JOIN dishes d ON l.entity_type = 'dish' AND d.name = l.entity_key
        WHERE {' AND '.join(where)}
        ORDER BY l.entity_type, coalesce(d.display_name, l.entity_key) COLLATE NOCASE""", params).fetchall()
    return [{"entity_type": t, "entity_key": k, "cuisine_key": ck, "cuisine": cn, "role": r, "basis": b,
             "evidence": e, "confirmed": bool(cf), "note": nt, "display_name": dn or k, "chapter": ch}
            for t, k, ck, cn, r, b, e, cf, nt, dn, ch in rows]


def confirm_links(conn: sqlite3.Connection, key: str, *, etype: Optional[str] = None) -> int:
    """Accept every proposed link at this cuisine (optionally of one content type)."""
    ensure_tables(conn)
    extra, params = "", [_now(), key]
    if etype:
        extra = " AND entity_type = ?"; params.append(etype)
    cur = conn.execute(f"UPDATE cuisine_links SET confirmed = 1, updated_at = ? "
                       f"WHERE confirmed = 0 AND cuisine_key = ?{extra}", params)
    n = cur.rowcount
    if n:
        set_in_use(conn, [key], True, commit=False)
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# Places (optional)
# ---------------------------------------------------------------------------
def places_for(conn: sqlite3.Connection, key: str) -> list[dict]:
    ensure_tables(conn)
    try:
        rows = conn.execute("SELECT cp.place_key, p.name, p.kind FROM cuisine_places cp "
                            "LEFT JOIN places p ON p.key = cp.place_key WHERE cp.cuisine_key = ? ORDER BY p.name",
                            (key,)).fetchall()
    except sqlite3.OperationalError:       # no places table on a bare test database
        rows = [(r[0], r[0], None) for r in conn.execute(
            "SELECT place_key FROM cuisine_places WHERE cuisine_key = ?", (key,))]
    return [{"place_key": k, "name": n or k, "kind": kd} for k, n, kd in rows]


def link_place(conn: sqlite3.Connection, key: str, place_key: str) -> list[dict]:
    ensure_tables(conn)
    if get(conn, key) is None:
        raise ValueError(f"no cuisine with key {key!r}")
    if not conn.execute("SELECT 1 FROM places WHERE key = ?", (place_key,)).fetchone():
        raise ValueError(f"no place with key {place_key!r}")
    conn.execute("INSERT OR IGNORE INTO cuisine_places (cuisine_key, place_key, created_at) VALUES (?,?,?)",
                 (key, place_key, _now()))
    conn.commit()
    return places_for(conn, key)


def unlink_place(conn: sqlite3.Connection, key: str, place_key: str) -> list[dict]:
    ensure_tables(conn)
    conn.execute("DELETE FROM cuisine_places WHERE cuisine_key = ? AND place_key = ?", (key, place_key))
    conn.commit()
    return places_for(conn, key)


# ---------------------------------------------------------------------------
# The list, deletion, merging
# ---------------------------------------------------------------------------
def set_in_use(conn: sqlite3.Connection, keys, on: bool, *, commit: bool = True) -> int:
    """Switch cuisines in or out of use. Switching one ON also switches on its main-parent
    chain (Sichuan brings Chinese), so the tree a picker shows never has a gap."""
    ensure_tables(conn)
    keys = [str(k).strip().lower() for k in (keys or []) if str(k).strip()]
    todo = set(keys)
    if on:
        for k in keys:
            todo |= {p["key"] for p in primary_path(conn, k)}
    n = 0
    for k in todo:
        n += conn.execute("UPDATE cuisines SET in_use = ?, updated_at = ? WHERE key = ? AND in_use <> ?",
                          (1 if on else 0, _now(), k, 1 if on else 0)).rowcount
    if commit:
        conn.commit()
    return n


def list_all(conn: sqlite3.Connection) -> list[dict]:
    """Every cuisine as a tree along primary parents (groups first, then top-level
    cuisines A-Z, each followed by its children), with link counts per content type:
    `n_here` (linked to exactly this cuisine) and `dishes_total` (this cuisine and
    everything beneath it through any parent, each dish once)."""
    ensure_tables(conn)
    rows = {r[0]: _row(r) for r in conn.execute(f"SELECT {_COLS} FROM cuisines WHERE kind <> 'none'")}
    prim: dict = {}
    all_parents: dict = {}
    for ck, pk, pr in conn.execute("SELECT cuisine_key, parent_key, is_primary FROM cuisine_parents"):
        all_parents.setdefault(ck, []).append(pk)
        if pr:
            prim[ck] = pk
    kids: dict = {}
    for k in rows:
        kids.setdefault(prim.get(k), []).append(k)
    counts: dict = {}
    unconf: dict = {}
    for ck, et, n, u in conn.execute("SELECT cuisine_key, entity_type, COUNT(*), SUM(CASE WHEN confirmed = 0 THEN 1 ELSE 0 END) "
                                     "FROM cuisine_links GROUP BY cuisine_key, entity_type"):
        counts.setdefault(ck, {})[et] = n
        unconf[ck] = unconf.get(ck, 0) + int(u or 0)
    dish_sets: dict = {}
    for ck, ek in conn.execute("SELECT cuisine_key, entity_key FROM cuisine_links WHERE entity_type = 'dish'"):
        dish_sets.setdefault(ck, set()).add(ek.lower())
    # every-parent children, for the rolled-up dish total
    any_kids: dict = {}
    for ck, pks in all_parents.items():
        for pk in pks:
            any_kids.setdefault(pk, set()).add(ck)

    def total(k, seen):
        if k in seen:
            return set()
        seen.add(k)
        s = set(dish_sets.get(k, ()))
        for c in any_kids.get(k, ()):
            s |= total(c, seen)
        return s

    out: list[dict] = []

    def order(k):
        r = rows[k]
        return (r["kind"] != "group", r["sort_order"] is None, r["sort_order"] or 0, r["name"].lower())

    def walk(parent, depth):
        for k in sorted(kids.get(parent, []), key=order):
            r = rows[k]
            out.append({"key": k, "name": r["name"], "kind": r["kind"], "continent": r["continent"],
                        "world_region": r["world_region"], "also_known": r["also_known"], "depth": depth,
                        "in_use": r["in_use"],
                        "primary_parent": prim.get(k), "parents": all_parents.get(k, []),
                        "has_details": bool(r.get("overview") or r.get("summary")),
                        "details_source": r.get("details_source"),
                        "counts": counts.get(k, {}), "unconfirmed_links": unconf.get(k, 0),
                        "dishes_total": len(total(k, set()))})
            walk(k, depth + 1)

    walk(None, 0)
    return out


def blockers(conn: sqlite3.Connection, key: str) -> dict:
    ensure_tables(conn)
    kids = [r[0] for r in conn.execute("SELECT c.name FROM cuisine_parents p JOIN cuisines c "
                                       "ON c.key = p.cuisine_key WHERE p.parent_key = ? ORDER BY c.name", (key,))]
    links = conn.execute("SELECT COUNT(*) FROM cuisine_links WHERE cuisine_key = ?", (key,)).fetchone()[0]
    return {"children": kids, "links": int(links)}


def delete(conn: sqlite3.Connection, key: str) -> bool:
    """Remove a cuisine nothing depends on; says what is in the way otherwise."""
    ensure_tables(conn)
    if get(conn, key) is None:
        return False
    b = blockers(conn, key)
    if b["children"] or b["links"]:
        parts = []
        if b["children"]:
            parts.append(f"{len(b['children'])} cuisine(s) under it ({', '.join(b['children'][:6])})")
        if b["links"]:
            parts.append(f"{b['links']} link(s) from dishes, domains, recipes or authors")
        raise ValueError("cannot delete: it still has " + " and ".join(parts) + ". Merge it, or move those first.")
    conn.execute("DELETE FROM cuisine_parents WHERE cuisine_key = ?", (key,))
    conn.execute("DELETE FROM cuisine_places WHERE cuisine_key = ?", (key,))
    conn.execute("DELETE FROM cuisines WHERE key = ?", (key,))
    conn.commit()
    return True


def merge(conn: sqlite3.Connection, key: str, into_key: str) -> dict:
    """Fold one cuisine into another: its links, children, parents and places move to
    `into_key`, its name joins the other's 'also known as', then it is removed. Content
    linked to both keeps one link (the confirmed one, else the target's)."""
    ensure_tables(conn)
    src, dst = get(conn, key), get(conn, into_key)
    if src is None or dst is None:
        raise ValueError("both cuisines must exist")
    if key == into_key:
        raise ValueError("a cuisine cannot be merged into itself")
    if into_key in descendants(conn, key):
        raise ValueError(f"{dst['name']!r} is beneath {src['name']!r}; merge the other way round")
    now = _now()
    moved = dropped = 0
    for et, ek, conf in conn.execute("SELECT entity_type, entity_key, confirmed FROM cuisine_links "
                                     "WHERE cuisine_key = ?", (key,)).fetchall():
        there = conn.execute("SELECT confirmed FROM cuisine_links WHERE entity_type=? AND entity_key=? "
                             "AND cuisine_key=?", (et, ek, into_key)).fetchone()
        if there is None or (conf and not there[0]):
            if there is not None:
                conn.execute("DELETE FROM cuisine_links WHERE entity_type=? AND entity_key=? AND cuisine_key=?",
                             (et, ek, into_key))
            conn.execute("UPDATE cuisine_links SET cuisine_key=?, updated_at=? WHERE entity_type=? "
                         "AND entity_key=? AND cuisine_key=?", (into_key, now, et, ek, key))
            moved += 1
        else:
            conn.execute("DELETE FROM cuisine_links WHERE entity_type=? AND entity_key=? AND cuisine_key=?",
                         (et, ek, key))
            dropped += 1
    # children of src become children of dst (keeping primary-ness unless dst is a group)
    for ck, pr in conn.execute("SELECT cuisine_key, is_primary FROM cuisine_parents WHERE parent_key = ?",
                               (key,)).fetchall():
        conn.execute("DELETE FROM cuisine_parents WHERE cuisine_key = ? AND parent_key = ?", (ck, key))
        if ck != into_key:
            conn.execute("INSERT OR IGNORE INTO cuisine_parents (cuisine_key, parent_key, is_primary, basis, "
                         "created_at) VALUES (?,?,?,?,?)",
                         (ck, into_key, 1 if (pr and dst["kind"] == "cuisine") else 0, "curator", now))
    # src's own parents are offered to dst as non-primary parents
    for pk in [r[0] for r in conn.execute("SELECT parent_key FROM cuisine_parents WHERE cuisine_key = ?", (key,))]:
        if pk != into_key and pk not in descendants(conn, into_key) and dst["kind"] == "cuisine":
            conn.execute("INSERT OR IGNORE INTO cuisine_parents (cuisine_key, parent_key, is_primary, basis, "
                         "created_at) VALUES (?,?,0,'curator',?)", (into_key, pk, now))
    conn.execute("DELETE FROM cuisine_parents WHERE cuisine_key = ?", (key,))
    conn.execute("INSERT OR IGNORE INTO cuisine_places (cuisine_key, place_key, created_at) "
                 "SELECT ?, place_key, ? FROM cuisine_places WHERE cuisine_key = ?", (into_key, now, key))
    conn.execute("DELETE FROM cuisine_places WHERE cuisine_key = ?", (key,))
    aka = list(dst["also_known"])
    for n in [src["name"], *src["also_known"]]:
        if n and _norm_name(n) != _norm_name(dst["name"]) and _norm_name(n) not in {_norm_name(a) for a in aka}:
            aka.append(n)
    conn.execute("UPDATE cuisines SET also_known = ?, updated_at = ? WHERE key = ?",
                 (json.dumps(aka, ensure_ascii=False), now, into_key))
    conn.execute("DELETE FROM cuisines WHERE key = ?", (key,))
    conn.commit()
    return {"merged": src["name"], "into": dst["name"], "links_moved": moved, "duplicate_links_dropped": dropped}
