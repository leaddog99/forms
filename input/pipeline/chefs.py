"""The `chefs` master table: one row per cook (or per site, where the site is the
author), the Person-level master parallel to `domains`.

Shape follows docs/chef-collections.md section 2, so the planned `chef` collection
type can use the same rows: `name` is the immutable key, `display_name` cosmetic,
`aliases` every spelling the cook is credited under, `queries` the search rows
(unused until chef collections are built). This module adds what that note left
reserved: the biography and its provenance, and the photo.

A recipe is tied to a chef by its author string, through `chef_for_author`: the
name or any alias, compared without case. Nothing is stamped on the recipe, so a
dish refresh (delete and replace) cannot lose the link.

Biography rules (curator, 2026-11-29): a biography is a claim about a real person.
It is written only from pages we can point to (`bio_sources`), checked by a second
reading against those pages, and shown only when `bio_status = 'ok'`.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from input.pipeline import db as db_lib

KINDS = ("person", "team", "site")      # team = two or more named cooks; site = the publication is the author
BIO_STATUSES = ("none", "ok", "needs_review", "no_source")


def credit_key(s) -> str:
    """THE one rule for comparing a credit: surrounding space dropped, case folded
    by Python (SQLite's NOCASE and lower() fold ASCII only, and many credits here
    are Greek). Every count, list and lookup goes through this."""
    return str(s or "").strip().casefold()


def is_public_http_url(url: str) -> bool:
    """True for an http(s) address whose host resolves only to public addresses.
    Checked before we fetch an address a person typed (a photo, a home site), so the
    server cannot be pointed at itself or at a private network."""
    import ipaddress
    import socket
    from urllib.parse import urlparse
    try:
        u = urlparse((url or "").strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        addrs = {ipaddress.ip_address(i[4][0]) for i in infos}
    except Exception:
        return False
    return bool(addrs) and all(a.is_global for a in addrs)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_chefs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chefs (
            name            TEXT PRIMARY KEY COLLATE NOCASE,   -- immutable join key: the cook as first credited
            display_name    TEXT,                              -- how we print it (Latin script for a Greek name)
            kind            TEXT NOT NULL DEFAULT 'person',
            aliases         TEXT NOT NULL DEFAULT '[]',        -- JSON list of other credited spellings
            home_domain     TEXT,                              -- the site most of their recipes are on
            about_url       TEXT,
            queries         TEXT NOT NULL DEFAULT '[]',        -- chef collections (docs/chef-collections.md); unused yet
            top_n_serpapi   INTEGER, top_n_final INTEGER, refresh_ttl_days INTEGER,
            last_refreshed  TEXT, last_run_status TEXT, last_run_count INTEGER, last_run_log_filename TEXT,
            bio_short       TEXT,                              -- one line, for a recipe row
            bio             TEXT,                              -- two or three sentences, for an open review
            bio_status      TEXT NOT NULL DEFAULT 'none',
            bio_sources     TEXT NOT NULL DEFAULT '[]',        -- JSON list of the pages it was written from
            bio_check       TEXT,                              -- JSON: the second reading's findings
            bio_method      TEXT, bio_model TEXT, bio_written_at TEXT,
            photo_url       TEXT,                              -- OUR stored copy (common image store, chef-photos/)
            photo_source    TEXT,                              -- the page it was found on (the credit)
            photo_confirmed INTEGER NOT NULL DEFAULT 0,        -- 0 collected, in use, awaiting a look; 1 confirmed; -1 rejected
            photo_original  TEXT,                              -- the address it was collected from
            sample_url      TEXT,                              -- one of their recipes (its author link is a biography source)
            recipe_count    INTEGER,
            notes           TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """)
    have = {r[1] for r in conn.execute("PRAGMA table_info(chefs)")}
    if "photo_original" not in have:
        conn.execute("ALTER TABLE chefs ADD COLUMN photo_original TEXT")
    if "sample_url" not in have:
        # it used to ride in the free-text notes, where an edit could silently remove it
        conn.execute("ALTER TABLE chefs ADD COLUMN sample_url TEXT")
        conn.execute("UPDATE chefs SET sample_url = substr(notes, 16), notes = NULL WHERE notes LIKE 'sample recipe: http%'")


def _aliases(raw) -> list[str]:
    try:
        return [str(a).strip() for a in json.loads(raw or "[]") if str(a).strip()]
    except Exception:
        return []


def get_chef(conn: sqlite3.Connection, name: str) -> Optional[dict]:
    cur = conn.execute("SELECT * FROM chefs WHERE name = ?", (name,))
    row = cur.fetchone()
    if not row:
        return None
    d = dict(zip([c[0] for c in cur.description], row))
    d["aliases"] = _aliases(d["aliases"])
    for k in ("bio_sources", "queries"):
        try:
            d[k] = json.loads(d[k] or "[]")
        except Exception:
            d[k] = []
    return d


def upsert_chef(conn: sqlite3.Connection, name: str, *, commit: bool = True, **fields) -> dict:
    """Create the chef, or update the fields given. `name` never changes. Lists
    (aliases, bio_sources, queries) are stored as JSON."""
    name = (name or "").strip()
    if not name:
        raise ValueError("a chef needs a name")
    if "kind" in fields and fields["kind"] not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if "bio_status" in fields and fields["bio_status"] not in BIO_STATUSES:
        raise ValueError(f"bio_status must be one of {BIO_STATUSES}")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(chefs)")}
    bad = [k for k in fields if k not in cols or k in ("name", "created_at")]
    if bad:
        raise ValueError(f"not chef fields: {bad}")
    vals = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v) for k, v in fields.items()}
    now = _now()
    if conn.execute("SELECT 1 FROM chefs WHERE name = ?", (name,)).fetchone():
        if vals:
            conn.execute(f"UPDATE chefs SET {', '.join(f'{k} = ?' for k in vals)}, updated_at = ? WHERE name = ?",
                         (*vals.values(), now, name))
    else:
        keys = ["name", *vals.keys(), "created_at", "updated_at"]
        conn.execute(f"INSERT INTO chefs ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                     (name, *vals.values(), now, now))
    if commit:
        conn.commit()
    return get_chef(conn, name)


def author_index(conn: sqlite3.Connection) -> dict:
    """{credited spelling, casefolded: chef name} over every name and alias."""
    out = {}
    for name, aliases in conn.execute("SELECT name, aliases FROM chefs"):
        out[credit_key(name)] = name
        for a in _aliases(aliases):
            out.setdefault(credit_key(a), name)
    return out


def chef_for_author(conn: sqlite3.Connection, author: str, index: Optional[dict] = None) -> Optional[dict]:
    """The chef a recipe's author string belongs to, or None."""
    key = credit_key(author)
    if not key:
        return None
    name = (index if index is not None else author_index(conn)).get(key)
    return get_chef(conn, name) if name else None


def shown_bio(chef: Optional[dict]) -> dict:
    """What a reader may see of a chef: the biography only when it passed its check.
    A collected photo is USED straight away and flagged for a curator's look
    (curator, 2026-11-29: "use the photo collected but flag it for confirmation");
    only a rejected one is withheld."""
    if not chef:
        return {}
    ok = chef.get("bio_status") == "ok"
    return {"name": chef.get("display_name") or chef["name"], "kind": chef.get("kind"),
            "bio_short": chef.get("bio_short") if ok else "", "bio": chef.get("bio") if ok else "",
            "sources": chef.get("bio_sources") if ok else [],
            "photo_url": chef.get("photo_url") if (chef.get("photo_confirmed") or 0) >= 0 else "",
            "photo_source": chef.get("photo_source") if (chef.get("photo_confirmed") or 0) >= 0 else ""}


# ------------------------------------------------------------------- the photo

_NOT_A_PORTRAIT = ("gravatar.com/avatar", "/avatar/", "placeholder", "default-user", "blank-profile")


def set_photo(conn: sqlite3.Connection, name: str, original_url: str, source_page: str, *,
              store=None, commit: bool = True, replace_confirmed: bool = False) -> Optional[dict]:
    """Take a collected photo into OUR image store and put it to use, unconfirmed.
    Returns the chef, or None when nothing was stored: an address that is plainly a
    generic avatar, one this cook's curator already rejected, a confirmed photo
    already in place, or a fetch that failed. `store(url) -> our url` is the common
    image path (`image_pipeline.coopt_image`, folder chef-photos) unless given."""
    chef = get_chef(conn, name)
    url = (original_url or "").strip()
    if not chef or not url or any(s in url.lower() for s in _NOT_A_PORTRAIT):
        return None
    if chef.get("photo_confirmed") == 1 and chef.get("photo_url") and not replace_confirmed:
        return None                 # an automatic find never displaces a photo the curator confirmed
    if chef.get("photo_confirmed") == -1 and chef.get("photo_original") == url and not replace_confirmed:
        return None
    if store is None:
        from input.pipeline.image_pipeline import coopt_image
        store = lambda u: coopt_image(u, key_prefix="chef-photos")          # noqa: E731
    try:
        ours = store(url)
    except Exception:
        ours = None
    if not ours:
        return None
    return upsert_chef(conn, name, photo_url=ours, photo_original=url, photo_source=source_page,
                       photo_confirmed=0, commit=commit)


def confirm_photo(conn: sqlite3.Connection, name: str, ok: bool) -> dict:
    """The curator's look: keep the photo, or reject it (it stops being shown, and
    the same address is never collected for this cook again)."""
    chef = get_chef(conn, name)
    if not chef:
        raise ValueError(f"no chef named {name!r}")
    if ok:
        if not chef.get("photo_url"):
            raise ValueError("this author has no photo in use to confirm")
        return upsert_chef(conn, name, photo_confirmed=1)
    if not chef.get("photo_original") and not chef.get("photo_url"):
        raise ValueError("this author has no photo to reject")
    return upsert_chef(conn, name, photo_confirmed=-1, photo_url=None)


# ------------------------------------------------------- list, recipes, delete, merge

def _credits(chef: dict) -> list[str]:
    return list(dict.fromkeys([chef["name"], *chef.get("aliases", [])]))


_AUTHOR_SQL = "COALESCE(json_extract(data, '$.author.name'), json_extract(data, '$.author[0].name'))"
# Postgres: the generated, indexed author_name column (pgmigrate PG_EXTRA_GENERATED),
# = COALESCE(data #>> '{author,name}', data #>> '{author,0,name}'), so a credit count
# no longer decompresses all 20k documents (2.2 s -> ms, 2026-12-04).
_AUTHOR_PG = "author_name"


def credit_counts(conn: sqlite3.Connection) -> dict:
    """{credit_key: recipes} over the whole master library, in one pass. Spellings
    that differ only in case or surrounding space are ADDED together."""
    out: dict = {}
    for a, n in conn.execute(db_lib.sql(
            f"SELECT {_AUTHOR_SQL}, COUNT(*) FROM master_recipes WHERE {_AUTHOR_SQL} IS NOT NULL GROUP BY 1",
            f"SELECT {_AUTHOR_PG}, COUNT(*) FROM master_recipes WHERE {_AUTHOR_PG} IS NOT NULL GROUP BY 1")):
        k = credit_key(a)
        if k:
            out[k] = out.get(k, 0) + n
    return out


def recipes_for_chef(conn: sqlite3.Connection, name: str, limit: int = 200) -> list[dict]:
    """The master recipes credited to this cook under any of their spellings."""
    chef = get_chef(conn, name)
    if not chef:
        return []
    keys = {credit_key(s) for s in _credits(chef)}
    if db_lib.is_pg():
        # Postgres: match the cook's spellings against the DISTINCT credits (a few
        # thousand, read off idx_master_recipes_author_name), then fetch only those
        # rows. Fetching every credited row's card to match in Python was 196 ms for
        # a 300-recipe cook; this is a few ms.
        names = [r[0] for r in conn.execute(db_lib.sql(
            "-- Postgres only", "SELECT DISTINCT author_name FROM master_recipes WHERE author_name IS NOT NULL"))
            if credit_key(r[0]) in keys]
        rows = conn.execute(db_lib.sql(
            "-- Postgres only",
            "SELECT author_name, url_normalized, card #>> '{name}', dish_key, master_rank, "
            "card #>> '{_source,originalUrl}' FROM master_recipes WHERE author_name = ANY(%s)"),
            (names,)).fetchall() if names else []
    else:
        rows = None
    rows = rows if rows is not None else conn.execute(db_lib.sql(
        f"SELECT {_AUTHOR_SQL}, url_normalized, json_extract(data, '$.name'), json_extract(data, '$._master.dish'), "
        f"json_extract(data, '$._master.rank'), json_extract(data, '$._source.originalUrl') FROM master_recipes "
        f"WHERE {_AUTHOR_SQL} IS NOT NULL",
        # master_rank: the integer rank (generated), as json_extract returns it typed
        f"SELECT {_AUTHOR_PG}, url_normalized, card #>> '{{name}}', dish_key, "
        f"master_rank, card #>> '{{_source,originalUrl}}' FROM master_recipes "
        f"WHERE {_AUTHOR_PG} IS NOT NULL"))
    out = [{"url": r[1], "title": r[2], "dish": r[3], "rank": r[4], "source_url": r[5] or r[1]}
           for r in rows if credit_key(r[0]) in keys]
    out.sort(key=lambda d: (d["dish"] is None, str(d["dish"] or "").casefold(), d["rank"] if isinstance(d["rank"], int) else 9999))
    return out[:int(limit)]


def count_recipes(conn: sqlite3.Connection, name: str, counts: Optional[dict] = None) -> int:
    chef = get_chef(conn, name)
    if not chef:
        return 0
    counts = counts if counts is not None else credit_counts(conn)
    return sum(counts.get(k, 0) for k in {credit_key(s) for s in _credits(chef)})


def list_chefs(conn: sqlite3.Connection) -> list[dict]:
    """Every cook, most recipes first, with the flags the editor filters on:
    `photo_to_confirm`, `bio_held` (written but failed its check), `bio_missing`."""
    cur = conn.execute(
        "SELECT name, display_name, kind, aliases, home_domain, recipe_count, bio_status, bio_short, photo_url, "
        "photo_confirmed FROM chefs ORDER BY COALESCE(recipe_count, 0) DESC, name COLLATE NOCASE")
    # live counts, one pass over the library: the stored recipe_count is only what
    # was true when the author was added
    try:
        credited = credit_counts(conn)
    except sqlite3.Error:
        credited = None
    out = []
    for r in cur.fetchall():
        d = dict(zip([c[0] for c in cur.description], r))
        d["aliases"] = _aliases(d["aliases"])
        if credited is not None:
            d["recipe_count"] = sum(credited.get(k, 0) for k in {credit_key(s) for s in [d["name"], *d["aliases"]]})
        d["photo_to_confirm"] = bool(d["photo_url"]) and d["photo_confirmed"] == 0
        d["bio_held"] = d["bio_status"] == "needs_review"
        d["bio_missing"] = d["bio_status"] in ("none", "no_source")
        out.append(d)
    out.sort(key=lambda d: (-(d["recipe_count"] or 0), (d["display_name"] or d["name"]).casefold()))
    return out


def delete_chef(conn: sqlite3.Connection, name: str) -> None:
    """Remove a cook. Refused while recipes are credited to them: those recipes would
    lose their biography with no trace of why. Merge the cook into another instead."""
    chef = get_chef(conn, name)
    if not chef:
        raise ValueError(f"no chef named {name!r}")
    n = count_recipes(conn, name)
    if n:
        raise ValueError(f"{n} recipe{'s are' if n != 1 else ' is'} credited to {chef.get('display_name') or chef['name']}. "
                         "Merge this cook into another, or leave them in place.")
    conn.execute("DELETE FROM chefs WHERE name = ?", (chef["name"],))
    conn.commit()


def merge_chef(conn: sqlite3.Connection, name: str, into: str) -> dict:
    """Fold one cook into another: `name` and all its spellings become spellings of
    `into`, which keeps its own biography and photo (taking the other's only where
    it has none). One transaction."""
    a, b = get_chef(conn, name), get_chef(conn, into)
    if not a or not b:
        raise ValueError("both cooks must exist")
    if credit_key(a["name"]) == credit_key(b["name"]):
        raise ValueError("a cook cannot be merged into themselves")
    spellings, seen = [], {credit_key(b["name"])}
    for s in [*b["aliases"], a["name"], *a["aliases"]]:
        if credit_key(s) not in seen:
            seen.add(credit_key(s))
            spellings.append(s)
    fields = {"aliases": spellings, "recipe_count": (a.get("recipe_count") or 0) + (b.get("recipe_count") or 0)}
    if b["bio_status"] != "ok" and a["bio_status"] == "ok":
        fields.update({k: a[k] for k in ("bio_short", "bio", "bio_status", "bio_sources", "bio_check", "bio_method",
                                         "bio_model", "bio_written_at", "about_url")})
    if not b.get("photo_url") and a.get("photo_url"):
        fields.update({k: a[k] for k in ("photo_url", "photo_source", "photo_confirmed", "photo_original")})
    for k in ("home_domain", "display_name", "about_url", "sample_url"):
        if not b.get(k) and a.get(k):
            fields[k] = a[k]
    if a.get("notes"):
        fields["notes"] = "\n".join(x for x in (b.get("notes"), a["notes"]) if x)
    try:
        upsert_chef(conn, b["name"], commit=False, **fields)
        conn.execute("DELETE FROM chefs WHERE name = ?", (a["name"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_chef(conn, b["name"])
