"""Recipe-aware translation of non-English source pages to English.

Two-flavor extraction (per [[multilingual-extraction]]): when a fetched
page is not in English, translate the cleaned markdown to English via
Haiku BEFORE handing it to the existing recipe filter and is_recipe LLM
check. The English version is the canonical recipe body; the original
language is stamped on `_source` for provenance and a future
"view original" affordance.

Why a separate module: this is used in TWO places — the batch pipeline
(`intake/build_query_batch.py`, between `_fetch_for_filter` and
`_is_recipe_filter`) and the single-URL extract path (the live form's
"Extract" button on a non-English source). Sharing one implementation
avoids drift.

Pipeline shape:

    fetched_text + html
        |
        v
    detect_language(html, headers, text)  ->  ISO 639-1 code
        |
       en?  -- yes ---> caller continues unchanged
        |
       no
        v
    translate_markdown(markdown, src_lang)  ->  (english_md, original_title)
        |
        v
    is_translation_plausible(original, translated) -> bool
        |
        v
    caller continues with translated markdown

The EXTRACT step uses `translate_for_extraction` (bottom of this file) instead:
the page's structured recipe data is translated first, the whole page only when
there is none, and a failure raises `TranslationFailed` - a recipe is never
extracted in its source language.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

import llm  # the model gateway: calls go through llmkit and are journalled

# Page and title translation: the translation_model System setting. Recipe-aware
# translation needs context (loanwords, quantity formats, technique verbs) that
# generic machine translation misses, but not the largest model.
_TRANSLATION_SETTING = "translation_model"
# The one-line SEARCH QUERY translation is a different job: it has to know
# whether a dish has its own name in the target language and must not swap in
# a neighbour. Haiku answered 'Veal Parmigiana Recipe' AND 'Zucchini Parmigiana
# Recipe' with 'ricetta melanzane alla parmigiana' (eggplant), and Veal Piccata
# with saltimbocca (2026-11-21) - five reserved seats went to the wrong dish.
# A ~150-token call made a few times a day; the larger model costs nothing here.
_QUERY_TRANSLATION_MODEL = "claude-sonnet-4-6"
# 8000 cut long pages off mid-translation: a 58k-character French page came back
# at 38% of its length, was judged suspect, and the recipe was saved IN FRENCH
# (lacuisinedegeraldine.fr, job 3347, 2026-11-27). 16000 stays inside what the
# client will send as a single non-streamed request. A reply that still hits
# the ceiling is reported as `truncated`, never passed off as a translation.
_TRANSLATION_MAX_TOKENS = 16000

# fasttext-langdetect's model file (lid.176.ftz) is ~917KB, downloaded
# once on first call and cached under ~/.cache/fasttext_langdetect.
# We import lazily so the module loads fine on systems without the
# package installed (until something actually calls detect_language).

_LANG_NAMES = {
    "el": "Greek",
    "it": "Italian",
    "fr": "French",
    "es": "Spanish",
    "de": "German",
    "pt": "Portuguese",
    "ja": "Japanese",
    "zh": "Chinese",
    "ko": "Korean",
    "ru": "Russian",
    "tr": "Turkish",
    "ar": "Arabic",
    "he": "Hebrew",
    "nl": "Dutch",
    "pl": "Polish",
    "sv": "Swedish",
    "th": "Thai",
    "vi": "Vietnamese",
    "hi": "Hindi",
    # 2026-12-20 (curator: Banitsa sas sirene is Bulgarian; the form offered no Bulgarian)
    "bg": "Bulgarian",
    "ro": "Romanian",
    "hu": "Hungarian",
    "cs": "Czech",
    "sk": "Slovak",
    "hr": "Croatian",
    "sr": "Serbian",
    "sl": "Slovenian",
    "mk": "Macedonian",
    "sq": "Albanian",
    "uk": "Ukrainian",
    "ka": "Georgian",
    "hy": "Armenian",
    "fi": "Finnish",
    "da": "Danish",
    "nb": "Norwegian",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "et": "Estonian",
    "fa": "Persian",
    "ur": "Urdu",
    "bn": "Bengali",
    "id": "Indonesian",
    "ms": "Malay",
    "tl": "Filipino",
}


class TranslationFailed(RuntimeError):
    """A non-English page could not be translated. Raised so the extract FAILS
    for this URL (retryable) instead of saving the recipe in its source language
    into an English-canonical corpus."""


@dataclass
class TranslationResult:
    """Output of translate_markdown — the translated body plus enough
    metadata to (a) stamp `_source` for provenance and (b) let callers
    sanity-check the translation before passing it downstream."""
    translated_markdown: str
    original_title: Optional[str]   # for "view original" affordance
    source_language: str            # ISO 639-1
    source_language_name: str       # human-readable ("Greek")
    truncated: bool = False         # the reply hit the output ceiling: NOT a full translation


# === Language detection ===========================================

_HTML_LANG_RE = re.compile(r'<html[^>]*\blang\s*=\s*["\']([a-zA-Z]{2,3})', re.IGNORECASE)

# Writing systems that CANNOT appear in English text. Presence at any real density
# is proof of language in a way a statistical model's verdict is not.
_SCRIPT_RANGES = (
    ("ja", ((0x3040, 0x309F), (0x30A0, 0x30FF))),      # kana — checked BEFORE han,
                                                       # since Japanese mixes both
    ("ko", ((0xAC00, 0xD7AF), (0x1100, 0x11FF))),      # hangul
    ("zh", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF))),      # han
    ("el", ((0x0370, 0x03FF),)),                       # greek
    ("ru", ((0x0400, 0x04FF),)),                       # cyrillic
    ("he", ((0x0590, 0x05FF),)),
    ("ar", ((0x0600, 0x06FF),)),
    ("th", ((0x0E00, 0x0E7F),)),
    ("hi", ((0x0900, 0x097F),)),
)
# 5% of the sample AND at least 20 characters. An English page that merely NAMES a
# foreign dish ("担担面") lands far below this; a page actually written in the script
# lands far above. Measured 2026-08-14 on the failing bookmarklet capture: 14%.
_SCRIPT_MIN_RATIO = 0.05
_SCRIPT_MIN_CHARS = 20


def script_language(text: str) -> Optional[str]:
    """ISO 639-1 for a non-Latin writing system present at real density, else None.

    Exists because statistical detection is unreliable on the BOOKMARKLET's staged
    markdown, which dilutes the page's prose with a fenced JSON-LD block (English
    keys), URLs and markdown punctuation. Measured 2026-08-14: a xiachufang capture
    was 14% Han and fasttext still called it 'en', so `is_non_english` was False and
    the whole translation step was skipped IN SILENCE — the recipe saved with Chinese
    name, ingredients and method. The URL path never hit this because real HTML
    carries <html lang="zh">.

    A character count cannot be fooled by dilution the way a whole-document
    classifier can, so this runs as an override rather than a fallback.
    """
    if not text:
        return None
    sample = text[:4000]
    counts: dict[str, int] = {}
    for ch in sample:
        o = ord(ch)
        for lang, ranges in _SCRIPT_RANGES:
            if any(lo <= o <= hi for lo, hi in ranges):
                counts[lang] = counts.get(lang, 0) + 1
                break
    if not counts:
        return None
    # Japanese writes kana AND han; any kana at all settles it as ja, not zh.
    if counts.get("ja", 0) >= max(5, _SCRIPT_MIN_CHARS // 4):
        lang, n = "ja", counts["ja"] + counts.get("zh", 0)
    else:
        lang, n = max(counts.items(), key=lambda kv: kv[1])
    if n >= _SCRIPT_MIN_CHARS and (n / len(sample)) >= _SCRIPT_MIN_RATIO:
        return lang
    return None


def detect_language(
    html: str,
    headers: Optional[dict] = None,
    visible_text: Optional[str] = None,
) -> str:
    """Return an ISO 639-1 (2-letter) language code for the page.

    Three-tier detection in cost-ascending order:

      1. <html lang="..."> — author-declared, free, accurate when present.
         Strip region suffix ("en-US" -> "en", "zh-Hans" -> "zh").
      2. Content-Language response header — second-best, also free.
      3. fasttext-langdetect on the visible text — covers pages that
         don't declare lang. Trained on Wikipedia + Common Crawl, 176
         languages, ~99% accurate on prose of more than ~50 chars.

    Returns 'en' as a conservative default if detection fails entirely
    (better to skip translation than mistranslate an English page).
    """
    # 0. NON-LATIN SCRIPT PRESENT AT REAL DENSITY — decisive, and checked FIRST.
    #    A page whose body is 14% Han is not English no matter what <html lang> or a
    #    classifier says. Publishers mislabel <html lang> constantly (an English
    #    template serving foreign content), and the classifier is diluted by the
    #    bookmarklet's JSON-LD/URL scaffolding. Counting characters is fooled by
    #    neither. Only fires for scripts English cannot use, so an English page is
    #    never affected.
    _script = script_language(visible_text or html or "")
    if _script:
        return _script

    # 1. <html lang="...">
    m = _HTML_LANG_RE.search(html or "")
    if m:
        code = m.group(1).lower()[:2]
        return code

    # 2. Content-Language header (some CDNs set this; many don't)
    if headers:
        # requests' CaseInsensitiveDict supports .get() like a normal
        # dict, but we also accept raw dicts from other clients.
        cl = headers.get("content-language") or headers.get("Content-Language")
        if cl:
            code = cl.split(",")[0].strip().lower()[:2]
            if code:
                return code

    # 3. fasttext-langdetect on visible text. Lazy import so module
    # load doesn't require the package.
    if visible_text and len(visible_text.strip()) >= 50:
        try:
            from ftlangdetect import detect as _ft_detect
            # ftlangdetect doesn't like newlines in input
            sample = visible_text.replace("\n", " ").strip()[:2000]
            result = _ft_detect(text=sample, low_memory=True)
            lang = (result.get("lang") or "").lower()
            if lang:
                return lang
        except ImportError:
            print("  [translate] fasttext-langdetect not installed; skipping detection")
        except Exception as e:
            print(f"  [translate] langdetect failed: {type(e).__name__}: {e}")

    # Conservative default: skip translation rather than mistranslate.
    return "en"


# === Translation ==================================================

# Languages written in a NON-LATIN script. Rules 1 and 2 below tell the model to
# PRESERVE an unfamiliar dish name in its original spelling, which is correct for
# a Latin-script source — "Spanakorizo" and "avgolemono" are readable English
# words once transliterated. For these languages it is not: preserving the
# original leaves the reader with 糍粑, which carries no information at all to
# someone who cannot read the script.
#
# Measured 2026-08-14 on the first m.xiachufang.com harvest: 3 of 8 rows came back
# with `name` still in Chinese (糍粑 · 蒜末炒茄子🍆好吃又简单的家常菜 · 潮汕清心丸)
# while `_source.originalTitle` had captured the raw title correctly. The slot for
# the original was doing its job; the translated name was the gap.
_NON_LATIN_SCRIPT_LANGS = {"zh", "ja", "ko", "el", "ru", "ar", "he", "th", "hi"}


def _non_latin_title_rule(src_lang: str) -> str:
    """Extra prompt rule for non-Latin-script sources: the TITLE must end up
    readable in English. Returns '' for Latin-script languages, whose existing
    preserve-the-original behaviour already yields readable text.

    Shape matches what this corpus already does — 28 of its 29 non-Latin titles
    are publisher-supplied "English (原文)" (redhousespice, omnivorescookbook,
    maangchi). This makes our translated rows match the house style rather than
    inventing a second convention.
    """
    if (src_lang or "").lower()[:2] not in _NON_LATIN_SCRIPT_LANGS:
        return ""
    return """

TITLE RULE (this source is written in a non-Latin script — overrides rules 1 and 2
for the TITLE ONLY):
The FIRST heading of the document is the dish title. It MUST be readable by someone
who cannot read the source script, so it may NEVER be left as the bare original.
Render it as:

    English name (romanization, 原文)

- English name: what an English cookbook would call this dish. Translate it even if
  rule 1 would normally preserve it.
- romanization: pinyin / romaji / revised-romanization etc., ONLY when the dish is
  known in English by that name (Mantou, Ciba, Zha Jiang Mian). Omit otherwise.
- 原文: the original-script name, in parentheses.

Examples of the required shape:
    糍粑                     -> Ciba (Glutinous Rice Cakes, 糍粑)
    蒸馒头                   -> Steamed Buns (Mantou, 蒸馒头)
    潮汕清心丸               -> Chaoshan Qingxin Wan (Sweet Rice Dumplings, 潮汕清心丸)

Strip site furniture from the title — navigation boilerplate, the publisher's name,
and template words like 【步骤图】 / 的做法 / 的做法步骤 ("step-by-step", "how to make")
are NOT part of the dish name. Keep the dish, drop the scaffolding.

Everywhere OTHER than the title, rules 1 and 2 still apply unchanged."""


_TRANSLATION_SYSTEM = """You are translating a web recipe page from {src_lang_name} to English.
This is for a culinary search index, so accuracy of cooking-specific detail matters more
than literary polish.

RULES:
1. Preserve culinary loanwords in their original spelling: feta, halloumi, saganaki,
   miso, dashi, baguette, brioche, mole, masala, kefir, tzatziki, ouzo, retsina,
   tahini, harissa, panko, etc. Do NOT translate dish names that are already familiar
   English-language culinary vocabulary.

2. On first mention of a dish name that is NOT familiar in English, render it as
   "Original (English gloss)" — e.g., "Spanakorizo (Greek spinach rice)". After the
   first mention, use the original alone.

3. Preserve all quantities in their original numeric+unit format. "200γρ" -> "200g",
   "1 κ.σ." -> "1 tbsp", "200 ml" -> "200 ml". Do NOT convert metric to imperial or
   vice versa. Do NOT spell out numerals ("2" stays "2", not "two").

4. Translate cooking verbs into standard culinary English. Greek examples:
   σοταρω -> sauté, τσιγαρίζω -> sweat / pan-fry, βράζω -> boil,
   σιγοβράζω -> simmer, ψήνω -> bake/roast (context-dependent),
   μαρινάρω -> marinate. Use the equivalent rule for whatever source language
   you're translating.

5. Translate ingredient names plainly when there is an unambiguous English
   equivalent (κρεμμύδι -> onion, σκόρδο -> garlic). When ambiguous, prefer the
   term a cookbook editor would use: αυγολέμονο -> avgolemono (loanword) NOT
   "egg-lemon sauce".

6. Normalize recipe SECTION HEADINGS and standard recipe labels to the
   canonical English culinary term, NOT a literal word-for-word translation.
   Map to the word an English cookbook uses (Greek shown; apply the equivalent
   for whatever source language you translate):
     - Υλικά / Συστατικά         -> "Ingredients"  (never "Materials"/"Components")
     - Εκτέλεση / Διαδικασία /
       Οδηγίες / Μέθοδος          -> "Instructions" or "Method"
                                     (never "Implementation"/"Execution"/"Procedure")
     - Μερίδες                    -> "Servings"     (never "Portions")
     - Χρόνος προετοιμασίας -> "Prep time"; Χρόνος μαγειρέματος/ψησίματος -> "Cook time"
     - Συμβουλές / Μυστικά        -> "Tips"         (never "Advice"/"Secrets")
     - Παρασκευή / Προετοιμασία   -> "Preparation"
   A recipe detector keys on these exact words, so a literal mistranslation
   makes a real recipe look like none.

7. When a fenced ```json``` block appears (typically schema.org Recipe JSON-LD),
   preserve the JSON structure exactly — keys, brackets, commas, types — but
   translate the string VALUES. So `"name": "Σπανακόρυζο"` becomes
   `"name": "Spanakorizo"`, and `"recipeIngredient": ["σπανάκι 500γρ"]` becomes
   `"recipeIngredient": ["spinach 500g"]`. Numeric values, ISO duration strings
   ("PT15M"), URLs, and @type / @context values stay untouched.

8. Preserve markdown STRUCTURE exactly — headings, lists, links, image URLs —
   but translate heading WORDING per rule 6. Do not invent or omit sections.

9. Preserve author names, brand names, and URLs in original form.

10. Translate ONLY what is present. NEVER fabricate. If the input has no recipe body
    (e.g. only a title, a navigation menu, a paywall stub, or near-empty text), do NOT
    invent ingredients, steps, quantities, times, or sections to fill it in — translate
    the few words that ARE there and stop. A short input yields a short output.

Output ONLY the translated markdown. No preamble, no explanation, no code fences."""


_TRANSLATION_USER = "Translate the following {src_lang_name} recipe page to English:\n\n{markdown}"


# Match the first markdown ATX heading (# Title) OR the first setext-style
# heading underline (Title\n===). The dish title from the original page is
# preserved on `_source.originalTitle` for the "view original" link.
_H1_ATX_RE = re.compile(r'^\s*#\s+(.+?)\s*$', re.MULTILINE)
_H1_SETEXT_RE = re.compile(r'^\s*(.+?)\s*\n=+\s*$', re.MULTILINE)


import os as _os
import json as _json

_GLOSSARY_DIR = _os.path.join(_os.path.dirname(__file__), "glossary")


def _glossary_block(src_lang: str) -> str:
    """Build a culinary-glossary instruction block from intake/glossary/<lang>.json
    (a SEED file — promote to a DB table only when it grows / needs curator UI). Returns
    '' when there's no glossary for the language. The notes DISAMBIGUATE near-homographs
    (κολοκύθι/κολοκύθα) and savory-vs-sweet dishes (κολοκυθόπιτα is a savory phyllo pie,
    never sweet 'pumpkin pie'); the model applies them IN CONTEXT, not as a find-replace."""
    try:
        with open(_os.path.join(_GLOSSARY_DIR, f"{src_lang}.json"), encoding="utf-8") as f:
            g = _json.load(f)
    except Exception:
        return ""
    lines = []
    for t in g.get("terms", []):
        s, tgt, note = t.get("source"), t.get("target"), t.get("note")
        if s and tgt:
            lines.append(f"  - {s} -> {tgt}" + (f"  ({note})" if note else ""))
    if not lines:
        return ""
    return ("\n\nCULINARY GLOSSARY — honor these source-language terms, applying them IN "
            "CONTEXT (they disambiguate look-alike words and savory-vs-sweet dishes; NEVER "
            "render a savory phyllo pie as a sweet dessert):\n" + "\n".join(lines))


def _extract_first_h1(markdown: str) -> Optional[str]:
    """Pull the first h1 from markdown as the original-language title.
    We want this BEFORE translation, so the byline-in-original-language
    is preserved for the "view original" affordance even when the
    translator rewrites the heading."""
    if not markdown:
        return None
    m = _H1_ATX_RE.search(markdown)
    if m:
        return m.group(1).strip() or None
    m = _H1_SETEXT_RE.search(markdown)
    if m:
        return m.group(1).strip() or None
    return None


def translate_markdown(markdown: str, src_lang: str) -> TranslationResult:
    """Translate cleaned markdown to English via Haiku with a
    recipe-aware system prompt.

    Caller passes the language code from `detect_language`. Empty markdown
    returns an empty TranslationResult — caller should skip those before
    calling this function rather than paying for a no-op LLM call.

    Raises the provider's error on API failure; caller decides whether to
    retry, fall back to the original markdown, or drop the URL.
    """
    src_name = _LANG_NAMES.get(src_lang, src_lang.upper())
    original_title = _extract_first_h1(markdown)

    msg = llm.create(
        operation="translate_markdown", model=llm.model_for(_TRANSLATION_SETTING),
        max_tokens=_TRANSLATION_MAX_TOKENS,
        system=(_TRANSLATION_SYSTEM.format(src_lang_name=src_name)
                + _non_latin_title_rule(src_lang) + _glossary_block(src_lang)),
        messages=[{
            "role": "user",
            "content": _TRANSLATION_USER.format(
                src_lang_name=src_name, markdown=markdown,
            ),
        }],
    )

    # Anthropic responses are a list of content blocks; for our single
    # text request there's exactly one TextBlock.
    translated = "".join(
        block.text for block in msg.content if getattr(block, "type", None) == "text"
    ).strip()

    return TranslationResult(
        translated_markdown=translated,
        original_title=original_title,
        source_language=src_lang,
        source_language_name=src_name,
        truncated=(getattr(msg, "stop_reason", None) == "max_tokens"),
    )


def translate_title(title: str, src_lang: str) -> str:
    """Literal one-shot translation of a short page TITLE to English.

    Unlike `translate_markdown` (recipe-aware — given only a bare title it will
    HALLUCINATE a full recipe body, or return a chatty refusal), this asks for ONLY
    the translated title string. For the collection/listicle title guard, where we
    need the English form of a non-English SERP title. Raises on API error; caller
    decides how to handle (the filter treats failure as 'skip the check').

    Deliberately does NOT get `_non_latin_title_rule`. That rule produces the DISPLAY
    form ("Ciba (Glutinous Rice Cakes, 糍粑)"), and this function's only consumer is
    the collection/listicle guard, which phrase-matches on words like "recipes"
    plural. Feeding it a parenthesised bilingual string would add tokens the guard
    then has to match around. Bare English is what it wants."""
    if not title or not title.strip():
        return ""
    src_name = _LANG_NAMES.get(src_lang, src_lang.upper())
    msg = llm.create(
        operation="translate_title", model=llm.model_for(_TRANSLATION_SETTING),
        max_tokens=200,
        system=(f"You are a translator. Translate the given web-page title from "
                f"{src_name} to English. Output ONLY the translated title text — no "
                f"surrounding quotes, no explanation, no added or invented words."
                + _glossary_block(src_lang)),
        messages=[{"role": "user", "content": title.strip()}],
    )
    return "".join(
        b.text for b in msg.content if getattr(b, "type", None) == "text"
    ).strip()


def translate_query(query: str, target_lang: str) -> str:
    """Render an English dish SEARCH QUERY the way a native speaker would type it
    into Google in `target_lang` — the idiomatic dish name, not a word-for-word
    gloss. Pizza Sauce #2411 (2026-10-10) is the motivating case: the curator put
    'Pizza Sauce' on an it/it line and Google Italy answered an English query with
    English blogs plus Italian jars of Mutti — in Italy 'pizza sauce' is a product
    name; the recipe pages are titled 'salsa per pizza'. Operators ("…", -word,
    site:) pass through verbatim; a query already in the target language comes
    back unchanged. Returns the query text only; raises on API error."""
    if not query or not query.strip() or not is_non_english(target_lang):
        return (query or "").strip()
    tgt_name = language_name(target_lang)
    msg = llm.create(
        operation="translate_query", model=_QUERY_TRANSLATION_MODEL,
        max_tokens=120,
        system=(f"You translate recipe SEARCH QUERIES from English into {tgt_name}. "
                f"Output the query a native {tgt_name} speaker would type into Google to "
                f"find recipes for that dish: the idiomatic, everyday dish name in the "
                f"script {tgt_name} is written in, plus the natural word for 'recipe' "
                f"where the English query says 'recipe' (e.g. Italian 'Pizza Sauce' -> "
                f"'salsa per pizza', 'Pizza Sauce Recipe' -> 'ricetta salsa per pizza'). "
                f"Never translate word-for-word when THAT dish has its own name in "
                f"{tgt_name}. It must stay the SAME dish: every ingredient and "
                f"preparation word in the English query must be carried into the "
                f"{tgt_name} query (veal stays veal, zucchini stays zucchini). Never "
                f"answer with a different, better-known dish of the same family - "
                f"'Veal Parmigiana' is not 'melanzane alla parmigiana', 'Veal "
                f"Piccata' is not 'saltimbocca'. If {tgt_name} has no established "
                f"name for exactly this dish, translate the words plainly. Keep "
                f"search operators exactly as given: double-quoted "
                f"phrases stay quoted (translate the words inside), -word and site: "
                f"terms are copied verbatim. If the query is already in {tgt_name}, "
                f"return it unchanged. Output ONLY the query text — no quotes around "
                f"it, no explanation."),
        messages=[{"role": "user", "content": query.strip()}],
    )
    out = "".join(
        b.text for b in msg.content if getattr(b, "type", None) == "text"
    ).strip()
    # A chatty or empty reply must not become a search line.
    if not out or "\n" in out or len(out) > 200:
        raise ValueError(f"translate_query: unusable reply {out[:80]!r}")
    return out


# === Sanity check =================================================

# Quantities we expect to survive translation intact. The translation
# prompt explicitly preserves numeric+unit formats, so a translated page
# missing all numeric content is a sign Haiku silently truncated or got
# confused.
_QUANTITY_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:g|kg|mg|ml|l|tbsp|tsp|cup|cups|oz|lb|°[cf]?)\b", re.IGNORECASE)
# Fallback: any standalone integer (cooking times, ingredient counts).
_INTEGER_RE = re.compile(r"\b\d{1,3}\b")


# The length-ratio floor below assumes translated English runs within ~30% of the
# source's CHARACTER count, which holds for Latin-script sources and does not hold
# for a dense script. A CJK page packs the same meaning into far fewer characters,
# and the surrounding markdown (JSON-LD, URLs, syntax) does not shrink with it, so
# a perfectly good zh->en translation lands well under the Latin floor.
#
# Measured on m.xiachufang.com/recipe/107744561 (6,007-char source): two runs of
# the SAME input scored ratio 0.45 and 0.38 — one passed, one was thrown away as
# "suspect" and the recipe saved in Chinese. The floor was sitting inside the
# run-to-run noise band, which is the worst place for a guard to sit.
_NON_LATIN_MIN_LENGTH_RATIO = 0.22


def is_translation_plausible(original: str, translated: str, *, min_length_ratio: float = 0.4,
                             complete: bool = False) -> tuple[bool, str]:
    """Return (ok, reason). Used as a safety net BEFORE handing the
    translated markdown to the is_recipe LLM check — prefer dropping a
    URL with "translation suspect" over poisoning OU/extraction with
    garbage.

    Failure modes worth catching cheaply:

      - Truncation: Haiku occasionally stops mid-response, producing
        an output that's a tiny fraction of the original length.
      - Hallucinated empty: model returned an explanation instead of
        the translation, output is short prose with no recipe shape.
      - Lost numbers: model "explained" instead of preserving
        "200 g flour" -> result has no quantities at all.

    These checks are intentionally loose. A well-formed Greek page that
    DOES translate cleanly will satisfy all three; we only catch the
    obvious-failure cases.
    """
    if not translated or not translated.strip():
        return False, "empty translation"

    # 1. Length ratio. Translated English of a recipe is usually within
    #    ±30% of the source; below 40% suggests truncation. That holds for a
    #    Latin-script source. For a dense script the same meaning occupies far
    #    fewer source characters, so the honest floor is much lower — see
    #    _NON_LATIN_MIN_LENGTH_RATIO. Detected from the SOURCE, so an English
    #    page is never affected.
    orig_len = len(original or "")
    # `complete` = the model FINISHED its reply (it did not hit the output ceiling).
    # The length floor exists to catch a cut-off reply, and that is now known
    # directly. A finished reply much shorter than the page is the translator
    # leaving out the page's bulk (reader comments, navigation, cookie text): a
    # 194,000-character croissant page came back as a clean 4,900-character recipe
    # and was thrown away at ratio 0.02 (2026-11-27; 6 of 9 whole-page translations
    # in that day's repair run failed this way). So a finished reply of real size
    # skips the floor and is judged on the checks below.
    finished_and_substantial = complete and len(translated) >= 800
    if orig_len > 200 and not finished_and_substantial:
        floor = min_length_ratio
        if script_language(original):
            floor = min(min_length_ratio, _NON_LATIN_MIN_LENGTH_RATIO)
        ratio = len(translated) / orig_len
        if ratio < floor:
            return False, f"length ratio {ratio:.2f} < {floor}"
    elif orig_len <= 200:
        # Tiny source — a near-empty fetch (paywall / JS-only / anti-bot stub) or a
        # bare title. The recipe-aware translator INVENTS a full recipe body when
        # handed almost nothing, and the resulting fabrication has quantities +
        # structure, so checks 2 & 3 below would wave it through. A large translation
        # from a tiny source is therefore the hallucination signal — drop it. (A
        # genuinely short page translates to a short output.)
        if len(translated) > max(300, orig_len * 4):
            return False, (f"inflated {len(translated)}ch translation from {orig_len}ch "
                           f"source — likely hallucinated")

    # 2. Numeric content. Real recipes contain quantities; a translation
    #    with zero quantity-like numeric content lost the recipe shape.
    if not _QUANTITY_RE.search(translated) and len(_INTEGER_RE.findall(translated)) < 3:
        return False, "no quantities or numeric content"

    # 3. Some structural shape. A real recipe page produces at least
    #    one bullet list or heading after translation.
    if "\n- " not in translated and "\n* " not in translated and "\n#" not in translated:
        # Heuristic — accept the translation anyway if it's long enough
        # that the absence of list markers is just an artifact of how
        # the page was structured (some recipe sites do paragraphs).
        if len(translated) < 800:
            return False, "no list/heading structure"

    return True, "ok"


# === Public helpers ===============================================


def is_non_english(lang_code: str) -> bool:
    """True if the code is something we should translate. Empty / 'en'
    are no-ops."""
    if not lang_code:
        return False
    return lang_code.lower()[:2] != "en"


def language_name(lang_code: str) -> str:
    """English name for a language code. Falls back to the uppercased
    code when unknown."""
    if not lang_code:
        return ""
    return _LANG_NAMES.get(lang_code.lower()[:2], lang_code.upper())


# === Extraction-stage translation wrapper ==========================
#
# The extraction pipeline produces canonical markdown shaped like:
#
#     # <title>
#
#     URL: <final_url>
#
#     ## STRUCTURED RECIPE DATA (JSON-LD)
#
#     ```json
#     {...}
#     ```
#
#     ## PAGE CONTENT
#
#     <body markdown>
#
# For non-English pages we strip the JSON-LD section before translation
# so the downstream LLM (markdown_to_recipe) doesn't fall back to its
# "trust JSON-LD as authoritative" rule and end up pulling Greek strings
# into the recipe fields anyway. With the section gone, the LLM derives
# every field from the translated English prose.
#
# JSON-LD content is still available via the html_to_markdown result
# dict (`jsonld` list) — we just keep it out of the LLM's input on
# non-English pages.

_JSONLD_SECTION_RE = re.compile(
    r"##\s+STRUCTURED RECIPE DATA.*?(?=^##\s+|\Z)",
    re.DOTALL | re.MULTILINE,
)


def strip_jsonld_section(markdown: str) -> str:
    """Remove the `## STRUCTURED RECIPE DATA (JSON-LD)` section and its
    fenced ```json``` block. Returns markdown with title + URL preamble
    + `## PAGE CONTENT` body intact.

    Idempotent — calling on already-stripped markdown returns it as is.
    """
    return _JSONLD_SECTION_RE.sub("", markdown or "").strip()


@dataclass
class ExtractionTranslationResult:
    """Output of `translate_extraction_markdown` — carries everything an
    extraction pipeline needs to (a) hand the LLM English markdown,
    (b) stamp _source provenance fields, and (c) signal whether the
    JSON-LD fast lane should be skipped."""
    translated_markdown: str        # JSON-LD stripped + body translated
    original_title: Optional[str]   # for _source.originalTitle
    source_language: str            # ISO 639-1 -> _source.originalLanguage
    source_language_name: str       # for "Translated from Greek" pill
    skip_jsonld_fast_lane: bool = True  # always true for non-English
    plausibility_ok: bool = True
    plausibility_reason: str = "ok"


def translate_extraction_markdown(
    markdown_with_jsonld: str, src_lang: str,
) -> ExtractionTranslationResult:
    """Prep markdown for the extraction LLM when the source page is
    non-English. Translates the ENTIRE markdown including JSON-LD
    string values (per the prompt's JSON-aware rule #6) so the
    extraction LLM sees English regardless of whether it pulls from
    structured data or prose.

    Why not strip JSON-LD: on JSON-LD-heavy publishers like Akis
    Petretzikis, ALL recipe content lives in the structured data block
    and the body prose is just narrative. Stripping JSON-LD before
    translation left the plausibility check with no quantities to find
    (rejected with "no quantities or numeric content"). Translating
    JSON-LD in place — values translated, structure preserved —
    makes the plausibility signal honest and avoids losing the
    page's recipe content entirely.

    The downstream JSON-LD fast lane (`jsonld_to_recipe`) is still
    skipped via `skip_jsonld_fast_lane=True` because the JSON-LD blob
    on `md_result["jsonld"]` is the ORIGINAL parsed object (Greek
    values), not the translated one — only the markdown copy got
    translated. `markdown_to_recipe` reads from the markdown string
    and gets English; `jsonld_to_recipe` would read from the parsed
    dict and get Greek, so we skip it.

    One attempt, no judgement: `plausibility_ok` says whether the reply
    is usable. Callers go through `translate_markdown_checked`, which
    retries and raises `TranslationFailed`; nothing falls back to the
    original-language markdown any more.
    """
    tr = translate_markdown(markdown_with_jsonld, src_lang)
    ok, why = is_translation_plausible(
        markdown_with_jsonld, tr.translated_markdown, complete=not tr.truncated,
    )
    if tr.truncated:
        # Hit the output ceiling. What is lost is the END of the page (comments,
        # related posts), so a reply that still passes the length and quantity
        # checks is used; one that fails them says why in plain terms.
        if ok:
            print(f"[XLATE] reply hit the output limit; using the "
                  f"{len(tr.translated_markdown)} characters translated "
                  f"(of {len(markdown_with_jsonld)})")
        else:
            why = f"cut off at the output limit ({why})"
    return ExtractionTranslationResult(
        translated_markdown=tr.translated_markdown,
        original_title=tr.original_title,
        source_language=tr.source_language,
        source_language_name=tr.source_language_name,
        skip_jsonld_fast_lane=True,
        plausibility_ok=ok,
        plausibility_reason=why,
    )


# === Extraction-stage translation: one entry point ===================
#
# A page that publishes schema.org/Recipe data carries the whole recipe in a
# few kilobytes. Translating THAT instead of the page (tens of kilobytes of
# story, navigation and reader comments) takes seconds instead of a minute and
# cannot be cut off by the output ceiling. So `translate_for_extraction` tries
# the STRUCTURED lane first and the PAGE lane only when there is no usable
# structured data. Both extract paths (URL and staged capture) and the
# enrichment module call it; none of them falls back to the source language.

_JSONLD_TEXT_KEYS = (
    "name", "headline", "description", "recipeIngredient", "recipeInstructions",
    "recipeCategory", "recipeCuisine", "keywords", "recipeYield", "cookingMethod",
    "tool", "supply",
)


def translation_meta(src_lang: str, original_title: Optional[str]) -> dict:
    """The `_source` provenance for a translated recipe (stamped by
    save_recipe_api._stamp_translation_provenance)."""
    return {
        "originalLanguage": src_lang,
        "originalLanguageName": language_name(src_lang),
        "translated": True,
        "translatedAt": datetime.now(timezone.utc).isoformat(),
        "originalTitle": (original_title or "").strip(),
    }


def json_object_from_reply(text: str) -> Optional[dict]:
    """The JSON object in a model reply that may be fenced or prefaced."""
    t = (text or "").strip()
    if not t:
        return None
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", t, re.DOTALL)
    if m:
        t = m.group(1)
    elif not t.startswith("{"):
        i, j = t.find("{"), t.rfind("}")
        if i == -1 or j <= i:
            return None
        t = t[i:j + 1]
    try:
        obj = json.loads(t)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _count_items(v) -> int:
    """How many entries a recipeIngredient / recipeInstructions value holds
    (sections of steps count their steps)."""
    if isinstance(v, list):
        return sum(len(x["itemListElement"])
                   if isinstance(x, dict) and isinstance(x.get("itemListElement"), list) else 1
                   for x in v)
    return 1 if v else 0


def translate_recipe_jsonld(jsonld: dict, src_lang: str, *, log=print):
    """STRUCTURED LANE. Translate a non-English schema.org Recipe object's
    readable fields to English, structure preserved. Only those fields are sent
    (reader reviews never are); everything else (images, urls, dates, ratings,
    author) is carried over from the original, so the model cannot mangle it.

    Returns (translated_jsonld, translation_meta), or (None, None) when the
    result cannot be trusted. Trust checks: the reply parses, was not cut off,
    still has a name, has the SAME number of ingredients and steps as the
    original (a dropped or merged line is a wrong recipe, not a translation),
    and the ingredient list actually changed (an echo is not a translation)."""
    if not isinstance(jsonld, dict) or not is_non_english(src_lang):
        return None, None
    part = {k: jsonld[k] for k in _JSONLD_TEXT_KEYS if jsonld.get(k)}
    if not part.get("recipeIngredient") or not (part.get("name") or part.get("headline")):
        return None, None
    try:
        block = "```json\n" + json.dumps(part, ensure_ascii=False, indent=2) + "\n```"
        tr = translate_markdown(block, src_lang)
    except Exception as e:
        log(f"[XLATE] structured-data translation failed ({type(e).__name__}: {e})")
        return None, None
    if tr.truncated:
        log("[XLATE] structured-data translation cut off at the output limit")
        return None, None
    out = json_object_from_reply(tr.translated_markdown)
    if not out or not str(out.get("name") or out.get("headline") or "").strip():
        log("[XLATE] structured-data translation did not come back as a recipe")
        return None, None
    for k in ("recipeIngredient", "recipeInstructions"):
        if _count_items(out.get(k)) != _count_items(part.get(k)):
            log(f"[XLATE] structured-data translation changed the number of "
                f"{k} entries ({_count_items(part.get(k))} -> {_count_items(out.get(k))})")
            return None, None
    if out.get("recipeIngredient") == part["recipeIngredient"]:
        log("[XLATE] structured-data translation came back unchanged")
        return None, None
    merged = dict(jsonld)
    merged.update({k: out[k] for k in part if k in out})
    return merged, translation_meta(src_lang, str(jsonld.get("name") or jsonld.get("headline") or ""))


def translate_markdown_checked(markdown: str, src_lang: str, *, attempts: int = 2,
                               log=print) -> ExtractionTranslationResult:
    """PAGE LANE. Translate page markdown for the extraction model, trying
    again once when the reply is unusable. Raises TranslationFailed when no
    attempt is usable."""
    why = "not attempted"
    for n in range(1, max(1, attempts) + 1):
        try:
            xr = translate_extraction_markdown(markdown, src_lang)
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
            log(f"[XLATE] attempt {n} failed: {why}")
            continue
        if xr.plausibility_ok:
            return xr
        why = xr.plausibility_reason
        log(f"[XLATE] attempt {n} suspect ({why})")
    raise TranslationFailed(
        f"could not translate this {language_name(src_lang)} page to English ({why})")


@dataclass
class ExtractionTranslation:
    """What `translate_for_extraction` hands the extract step."""
    lane: str                 # "structured" | "page"
    meta: dict                # translation_meta(...)
    recipe: Optional[dict] = None    # structured lane: built from the translated data
    markdown: Optional[str] = None   # page lane: the page in English


def translate_for_extraction(markdown: str, jsonld: Optional[dict], src_lang: str, *,
                             build_recipe: Optional[Callable[[dict], Optional[dict]]] = None,
                             fallback_title: str = "", log=print) -> ExtractionTranslation:
    """Bring a non-English page into English for extraction.

    `jsonld` is the page's Recipe object when the caller has a usable one, else
    None. `build_recipe(translated_jsonld)` is the caller's fast lane; the
    structured lane counts only if it returns a recipe, so "translated but did
    not build" falls through to the page lane instead of leaving the caller
    with a recipe-less result. Raises TranslationFailed when neither lane works.
    """
    if isinstance(jsonld, dict) and build_recipe is not None:
        translated, meta = translate_recipe_jsonld(jsonld, src_lang, log=log)
        if translated is not None:
            try:
                recipe = build_recipe(translated)
            except Exception as e:
                log(f"[XLATE] translated structured data did not build a recipe: {e}")
                recipe = None
            if recipe is not None:
                return ExtractionTranslation("structured", meta, recipe=recipe)
    xr = translate_markdown_checked(markdown, src_lang, log=log)
    return ExtractionTranslation(
        "page", translation_meta(src_lang, xr.original_title or fallback_title),
        markdown=xr.translated_markdown)
