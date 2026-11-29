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

KINDS = ("person", "team", "site")      # team = two or more named cooks; site = the publication is the author
BIO_STATUSES = ("none", "ok", "needs_review", "no_source")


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
            photo_url       TEXT,                              -- the cook's own published photo; a CANDIDATE until confirmed
            photo_source    TEXT,                              -- the page it was found on (the credit)
            photo_confirmed INTEGER NOT NULL DEFAULT 0,
            recipe_count    INTEGER,
            notes           TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """)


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
        out[name.casefold()] = name
        for a in _aliases(aliases):
            out.setdefault(a.casefold(), name)
    return out


def chef_for_author(conn: sqlite3.Connection, author: str, index: Optional[dict] = None) -> Optional[dict]:
    """The chef a recipe's author string belongs to, or None."""
    key = (author or "").strip().casefold()
    if not key:
        return None
    name = (index if index is not None else author_index(conn)).get(key)
    return get_chef(conn, name) if name else None


def shown_bio(chef: Optional[dict]) -> dict:
    """What a reader may see of a chef: the biography only when it passed its check,
    the photo only when confirmed. Everything else is blank, never a guess."""
    if not chef:
        return {}
    ok = chef.get("bio_status") == "ok"
    return {"name": chef.get("display_name") or chef["name"], "kind": chef.get("kind"),
            "bio_short": chef.get("bio_short") if ok else "", "bio": chef.get("bio") if ok else "",
            "sources": chef.get("bio_sources") if ok else [],
            "photo_url": chef.get("photo_url") if chef.get("photo_confirmed") else "",
            "photo_source": chef.get("photo_source") if chef.get("photo_confirmed") else ""}
