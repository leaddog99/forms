"""The search log: every recipe search a person runs, and which result they opened.

What it is for (docs/recipe-activity-and-engagement.md: every event names the
decision it informs):
  - the search itself: is it finding things? The zero-result rate, the time
    taken, and how people narrow and widen a search (`via`: what started it).
  - the person's taste profile: what they look for (words, dishes, cuisines,
    sites) and what they open, for their own ranking, defaults and suggestions,
    and later for matching products to them (memory/project_search_log_profiling).
  - the catalog's gaps: searches that find nothing name dishes we lack.

First-party only: it never leaves the instance, and it is the person's own
record - shown to them, deletable by them (the design note's section 5).

Two tables. `search_events`: one row per search that returned a first page (a
paging scroll and the Filters dialog's count-only requests are not searches).
`search_opens`: one row per result opened from a search, with its position.
Writing never breaks a search: a failure is printed and dropped.
"""
from __future__ import annotations

import json
from typing import Optional

_ready = False


def _ensure(conn) -> None:
    global _ready
    if _ready:
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS search_events ("
        " id BIGSERIAL PRIMARY KEY,"
        " at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " user_id INTEGER,"            # who searched (the signed-in person); NULL = not signed in
        " collection INTEGER,"         # whose recipes were searched (0 = the library)
        " q TEXT NOT NULL DEFAULT '',"
        " filters JSONB NOT NULL DEFAULT '{}'::jsonb,"   # only the filters in place
        " understood JSONB,"           # what the sentence reader took from q, when it ran
        " sort TEXT,"
        " matched INTEGER NOT NULL,"
        " via TEXT,"                   # box | dialog | chip | clear | undo | recovery | launch | tab | back | open
        " ms INTEGER)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_events_user ON search_events (user_id, at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_events_zero ON search_events (at DESC) WHERE matched = 0")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS search_opens ("
        " id BIGSERIAL PRIMARY KEY,"
        " at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " search_id BIGINT NOT NULL REFERENCES search_events(id) ON DELETE CASCADE,"
        " recipe_id TEXT NOT NULL,"
        " position INTEGER)")          # 1 = the first result
    conn.execute("CREATE INDEX IF NOT EXISTS idx_search_opens_search ON search_opens (search_id)")
    conn.commit()
    _ready = True


def record_search(conn, *, user_id: Optional[int], collection: int, q: str, filters: dict,
                  understood: Optional[dict], sort: str, matched: int, via: str,
                  ms: int) -> Optional[int]:
    """Write one search; return its id (the client sends it back with an open)."""
    try:
        _ensure(conn)
        row = conn.execute(
            "INSERT INTO search_events (user_id, collection, q, filters, understood, sort, matched, via, ms) "
            "VALUES (?, ?, ?, ?::jsonb, ?::jsonb, ?, ?, ?, ?) RETURNING id",
            (user_id, collection, q or "", json.dumps(filters, ensure_ascii=False),
             json.dumps(understood, ensure_ascii=False) if understood else None,
             sort, matched, (via or "")[:20] or None, ms)).fetchone()
        conn.commit()
        return int(row[0]) if row else None
    except Exception as e:
        print(f"[SEARCH-LOG] search not recorded: {type(e).__name__}: {e}")
        return None


def record_open(conn, *, search_id: int, user_id: Optional[int], recipe_id: str,
                position: Optional[int]) -> bool:
    """Write one opened result. Only the person who ran the search can add to
    it, so a forged id cannot write into someone else's record."""
    try:
        _ensure(conn)
        owner = conn.execute("SELECT user_id FROM search_events WHERE id = ?", (search_id,)).fetchone()
        if not owner or owner[0] != user_id:
            return False
        conn.execute("INSERT INTO search_opens (search_id, recipe_id, position) VALUES (?, ?, ?)",
                     (search_id, recipe_id, position))
        conn.commit()
        return True
    except Exception as e:
        print(f"[SEARCH-LOG] open not recorded: {type(e).__name__}: {e}")
        return False
