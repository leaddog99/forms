"""The sentence reader: what a person TYPED (or said) -> what to search for.

Curator, 2026-12-20: "i'd like a dish with corn tortillas and spicy" returned
street corn and tortilla-making recipes. The word search took every word
literally (a AND dish AND with ...); the meaning search matched what a dish IS
(corn, tortillas), not what it is MADE WITH. "Really useless without it,
particularly in the Jacques scenario" (memory/project_jacques_waiter.md).

So a sentence is read first, by one small model call, into parts:

    include    ingredients the recipe must contain     ["corn tortillas"]
    exclude    ingredients it must not contain          ["pancetta"]
    dish       a dish named outright, if any            "Minestrone Soup"
    words      title words worth matching literally     "enchiladas"
    qualities  how it should be: spicy, light, quick... ["spicy"]
    meaning    a short phrase for the meaning search    "spicy Mexican dish with corn tortillas"

The search then keeps the recipes that satisfy include/exclude/dish/words and
ranks them by closeness to `meaning`. The reader never picks recipes - it only
says what was asked (the book's rows decide what exists).

WHEN IT RUNS: queries of three or more words written as language. Short plain
searches ("chicken", "minestrone"), anything with search syntax (quotes, OR,
field:) and an exact dish name skip it - they already mean what they say.
The model call, the forced tool and the cache are llmkit.PartsReader (the
kit's job); this module is the recipe-search schema and rules. Cached a day,
2,000 queries; a failed call returns None and the search runs as before.
PAID vs FREE (curator 12-20): the read costs a model call, the word search
nothing - the search reports which ran (envelope `paid`), and system_config
`search_reader` = off turns it off.
"""

from __future__ import annotations

import json
import re
from typing import Optional

MODEL = "claude-haiku-4-5"      # priced in cook_costs; the cheapest fast reader
_TTL = 24 * 3600

_TOOL = {
    "name": "search_parts",
    "description": "The parts of a recipe search request.",
    "input_schema": {
        "type": "object",
        "properties": {
            "include": {"type": "array", "items": {"type": "string"},
                        "description": "Ingredients the recipe must contain, as they would appear in an "
                                       "ingredient list (singular or plural as usually written): 'corn tortillas', "
                                       "'chickpeas'. Only ingredients the person asked for outright."},
            "exclude": {"type": "array", "items": {"type": "string"},
                        "description": "Ingredients the person does not want ('no pancetta', 'without nuts')."},
            "dish": {"type": ["string", "null"],
                     "description": "A specific dish named outright ('minestrone', 'pad thai'), else null. "
                                    "Not a category like 'soup' or 'pasta' - those go in words."},
            "words": {"type": "string",
                      "description": "One to three words that would literally appear in a matching recipe's "
                                     "TITLE ('soup', 'tacos', 'salad'), or empty. Never filler like 'dish', "
                                     "'recipe', 'something', 'meal', 'food'."},
            "qualities": {"type": "array", "items": {"type": "string"},
                          "description": "How it should be: 'spicy', 'light', 'quick', 'vegetarian', 'comforting'."},
            "meaning": {"type": "string",
                        "description": "A short plain description of the food wanted, for a meaning search: "
                                       "'spicy Mexican dish made with corn tortillas'."},
        },
        "required": ["include", "exclude", "dish", "words", "qualities", "meaning"],
    },
}

_SYSTEM = (
    "You turn what someone typed or said about food they want into search parts for a recipe "
    "collection. Read intent, not keywords: 'a dish with corn tortillas and spicy' means the recipe "
    "must contain corn tortillas and should be spicy; it does not mean recipes for making tortillas. "
    "Put ingredients in include only when asked for outright; put dislikes and 'no X' in exclude. "
    "Never invent recipes or ingredients the person did not mention. Keep every field short."
)

_SYNTAX = re.compile(r'"|\b(OR|AND|NOT)\b|\b\w+:')


def should_read(q: str) -> bool:
    """Language worth reading: three or more words and no search syntax."""
    q = (q or "").strip()
    if not q or _SYNTAX.search(q):
        return False
    words = [w for w in re.findall(r"[^\W\d_][\w'-]*", q) if not w.startswith("-")]
    return len(words) >= 3


def _clean(parts: dict) -> dict:
    def lst(x):
        return [s.strip() for s in (x or []) if isinstance(s, str) and s.strip()][:6]
    dish = parts.get("dish")
    return {
        "include": lst(parts.get("include")),
        "exclude": lst(parts.get("exclude")),
        "dish": dish.strip() if isinstance(dish, str) and dish.strip() else None,
        "words": (parts.get("words") or "").strip()[:60] if isinstance(parts.get("words"), str) else "",
        "qualities": lst(parts.get("qualities")),
        "meaning": (parts.get("meaning") or "").strip()[:200] if isinstance(parts.get("meaning"), str) else "",
    }


_READER = None


def _reader():
    global _READER
    if _READER is None:
        import llm
        from llmkit import PartsReader
        _READER = PartsReader(tool=_TOOL, system=_SYSTEM, model=MODEL, operation="search_read",
                              create=llm.create, ttl=_TTL, size=2000, clean=_clean)
    return _READER


def read(q: str) -> tuple[Optional[dict], Optional[str]]:
    """(parts, how): how = 'cached' (free), 'called' (one paid model call) or
    None (not read: not language, or the call failed - the search runs as before)."""
    if not should_read(q):
        return None, None
    r = _reader()
    hit = r.cached(q)
    if hit is not None:
        return hit, "cached"
    parts = r.read(q)
    if parts is None:
        print(f"[SEARCH] sentence reader skipped: {r.last_error}")
        return None, None
    print(f"[SEARCH] read {q!r} -> {json.dumps(parts, ensure_ascii=False)}")
    return parts, "called"
