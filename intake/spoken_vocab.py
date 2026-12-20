"""The book's own words, used to check what a listener was unsure it heard.

Whisper gives every word a probability. Tucci's minestrone reel came back with
"borlotti" at 0.58 and "tamarind" at 0.44: both under the "(?)" line, but only
one of them is a guess. The difference is that 60 minestrone-family recipes in
the book list borlotti and none lists tamarind. So an unsure word that the
dish's own recipes use is CONFIRMED (no mark), and one they don't use keeps its
"(?)" (curator, 2026-12-20: "a library of difficult sounding words").

Measured on that reel, and the reasons for what this module does NOT do:
  * suggesting by sound ("tamarind" -> nearest dish word) found "rind" and
    "marinara"; "kangaroo" found "nero". When the right word is unknown, a
    sound-alike is an invention, so no "did you mean" is offered;
  * biasing the recogniser toward the dish's words (hotwords) made it pick
    "cannellini" at 0.49 - and confirming against the same list would then
    erase exactly the mark that matters. The library checks, it never steers.

The dish comes from the caption first, else from the opening of what was said
("I'm making a minestrone soup"): the longest catalog name or alias found.
Its whole family (the root dish and everything under it) supplies the words.
"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

from input.pipeline import dish_match

# The opening of the transcript is where a cook says what they are making.
_OPENING_CHARS = 400
_WORD = re.compile(r"[^\W\d_]{3,}")
_CACHE: dict[str, tuple[frozenset, float]] = {}
_TTL_S = 3600


def _words_of(text: str) -> set[str]:
    return set(_WORD.findall(dish_match._fold_name(text)))


def dish_named_in(conn, *texts: str) -> Optional[str]:
    """The catalog dish named in the first text that names one: the LONGEST
    folded name or alias found on word boundaries ("sardinian minestrone" over
    "minestrone"). None when no text names a dish."""
    idx = dish_match.name_index(conn)
    for text in texts:
        hay = f" {dish_match._fold_name(text or '')} "
        best = ""
        for key in idx:
            if len(key) > len(best) and f" {key} " in hay:
                best = key
        if best:
            return idx[best]
    return None


def family_of(conn, dish: str) -> list[str]:
    """The dish's whole family: up to its root, then every dish under the root."""
    root, seen = dish, {dish}
    for _ in range(10):
        row = conn.execute("SELECT parent FROM dishes WHERE name = ?", (root,)).fetchone()
        parent = (row[0] if row else "") or ""
        if not parent or parent in seen:
            break
        hit = conn.execute("SELECT name FROM dishes WHERE lower(name) = lower(?)", (parent,)).fetchone()
        if not hit:
            break
        root = hit[0]
        seen.add(root)
    out, todo = [root], [root]
    while todo and len(out) < 500:
        for (k,) in conn.execute("SELECT name FROM dishes WHERE lower(parent) = lower(?)", (todo.pop(),)):
            if k not in out:
                out.append(k)
                todo.append(k)
    return out


def dish_words(conn, dish: str) -> frozenset:
    """Every word (3+ letters, accent-folded) in the ingredient lines of the
    book's recipes filed under the dish's family. Cached an hour."""
    hit = _CACHE.get(dish)
    if hit and time.time() - hit[1] < _TTL_S:
        return hit[0]
    fam = family_of(conn, dish)
    words: set[str] = set()
    # WRITTEN RECIPES ONLY (2026-12-20). Tucci's reel, saved with "tamarind (?)
    # beans", became a minestrone recipe in the book and then confirmed its own
    # guess: the word list went from 506 to 507 words and "tamarind" lost its
    # mark. A recipe built from what was heard is not evidence of what was
    # said, so spoken recipes are left out, and so is any line still carrying
    # a "(?)" (a heard word nobody has checked).
    rows = conn.execute(
        "SELECT data #>> '{recipeIngredient}' FROM master_recipes "
        "WHERE dish_effective_source IN ('assigned','matched') AND dish_effective IN ("
        + ", ".join("?" * len(fam)) + ") "
        "AND (data #>> '{_source,capture,spoken}') IS DISTINCT FROM 'true'", fam).fetchall()
    for (raw,) in rows:
        try:
            lines = json.loads(raw or "[]")
        except (ValueError, TypeError):
            continue
        for line in lines if isinstance(lines, list) else []:
            if "(?)" not in str(line):
                words |= _words_of(str(line))
    out = frozenset(words)
    _CACHE[dish] = (out, time.time())
    return out


def known_words_for(caption: str, transcript: str, *, log=print) -> tuple[Optional[str], frozenset]:
    """(dish, its family's words) for a caption + transcript, or (None, empty).
    Never raises: a failed lookup only means nothing gets confirmed."""
    try:
        from input.pipeline import db as pdb
        conn = pdb.connect()
        try:
            dish = dish_named_in(conn, caption, (transcript or "")[:_OPENING_CHARS])
            if not dish:
                return None, frozenset()
            return dish, dish_words(conn, dish)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - confirmation is a courtesy
        log(f"[LISTEN] word library skipped: {type(e).__name__}: {e}")
        return None, frozenset()


def fold(word: str) -> str:
    return dish_match._fold_name(word)
