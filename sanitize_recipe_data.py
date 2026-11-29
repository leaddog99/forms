from recipe_model import RecipeModel
import html
import uuid
from datetime import datetime, timezone
from typing import Any, Dict


_ISO_DUR_RE = None  # compiled lazily below


def humanize_iso_duration(value):
    """'PT30M' -> '30 min'; 'PT1H30M' -> '1 hr 30 min'; 'P1DT2H' -> '1 day 2 hr'.
    Anything that isn't an ISO-8601 duration (already-human text, empty,
    non-string) passes through unchanged — this normalizes display shape,
    it never destroys information."""
    global _ISO_DUR_RE
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s or not s.upper().startswith("P"):
        return value
    import re as _re
    if _ISO_DUR_RE is None:
        _ISO_DUR_RE = _re.compile(
            r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$",
            _re.IGNORECASE)
    m = _ISO_DUR_RE.match(s)
    if not m or not any(m.groups()):
        return value
    d, h, mi, sec = m.groups()
    # COMPACT abbreviations (curator, 2026-08-25 v2: "1 hr 30 min" overflowed
    # the form's tight time row) — 30m / 1h 30m / 1d 2h.
    parts = []
    if d and int(d):
        parts.append(f"{int(d)}d")
    if h and int(h):
        parts.append(f"{int(h)}h")
    if mi and int(mi):
        parts.append(f"{int(mi)}m")
    if sec and float(sec):
        parts.append(f"{int(float(sec))}s")
    return " ".join(parts) if parts else value


def _decode_entities_deep(obj: Any) -> Any:
    """Recursively walk a recipe-shaped dict/list and decode HTML entities
    on every string value. `html.unescape` handles named (&amp;, &nbsp;,
    &mdash;), decimal (&#39;), and hex (&#x27;) entities — anything a
    browser would decode. Strings without an '&' short-circuit so the
    walk stays cheap. Dict KEYS are untouched (they're schema field names,
    not user content). Some JSON-LD sources (notably NYT, Kitchn) ship
    titles and bodies pre-encoded as `Banana &amp; Walnut Loaf`; this is
    the upstream-canonicalization fix that keeps `&amp;` from leaking
    into stored data, which would then surface as a literal in any
    consumer that renders via textContent / .text / json."""
    if isinstance(obj, str):
        return html.unescape(obj) if "&" in obj else obj
    if isinstance(obj, dict):
        return {k: _decode_entities_deep(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode_entities_deep(v) for v in obj]
    return obj


def is_nullish(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() in ("", "null", "none"):
        return True
    if isinstance(value, (list, dict)) and len(value) == 0:
        return True
    return False

def sanitize_nullish_fields(obj: dict) -> dict:
    return {k: (None if is_nullish(v) else v) for k, v in obj.items()}

def set_if_nullish(obj, key, default):
    if key not in obj or is_nullish(obj[key]):
        obj[key] = default

def is_valid_video_object(obj: Any) -> bool:
    # A VideoObject is only real when it POINTS somewhere (contentUrl or embedUrl);
    # an all-empty shell is absence, not a video.
    return (
        isinstance(obj, dict)
        and obj.get("@type") == "VideoObject"
        and any(isinstance(obj.get(k), str) and obj.get(k).strip()
                for k in ("contentUrl", "embedUrl"))
    )

def is_valid_aggregate_rating(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("@type") == "AggregateRating"
        and isinstance(obj.get("ratingValue", 0), (int, float))
        and isinstance(obj.get("reviewCount", 0), int)
    )

def _coerce_image_entry(entry: Any) -> str:
    """Schema.org image fields may be strings, ImageObject dicts, or nested lists."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("url", "contentUrl", "@id"):
            v = entry.get(key)
            if isinstance(v, str) and v.strip():
                return v
    return ""


def _join_if_list(value: Any) -> Any:
    """Some JSON-LD emits multi-value strings as lists. Form fields expect strings."""
    if isinstance(value, list):
        return ", ".join(str(v).strip() for v in value if v not in (None, "", []))
    return value


def sanitize_recipe_data(data: dict) -> dict:
    # Decode HTML entities upfront so every downstream defaulting +
    # validation step works on canonical strings. The data.copy() above
    # was shallow; _decode_entities_deep returns a new dict tree so we
    # don't mutate the caller's data.
    sanitized = _decode_entities_deep(data)

    set_if_nullish(sanitized, "@context", "https://schema.org")
    set_if_nullish(sanitized, "@type", "Recipe")
    # @type may arrive as a list when a page also tags the recipe as e.g.
    # ["Recipe", "NewsArticle"] (AllRecipes does this). Keep "Recipe" if
    # present, else fall back to whichever first string we find.
    raw_type = sanitized["@type"]
    if isinstance(raw_type, list):
        if "Recipe" in raw_type:
            sanitized["@type"] = "Recipe"
        else:
            first = next((t for t in raw_type if isinstance(t, str) and t), "Recipe")
            sanitized["@type"] = first
    set_if_nullish(sanitized, "id", str(uuid.uuid4()))
    set_if_nullish(sanitized, "name", "")
    set_if_nullish(sanitized, "description", "")
    set_if_nullish(sanitized, "image", [])

    # Image entries can arrive as ImageObject dicts (NYT, Kitchn JSON-LD).
    # Flatten to a list of URL strings.
    raw_image = sanitized.get("image")
    if isinstance(raw_image, str):
        sanitized["image"] = [raw_image] if raw_image else []
    elif isinstance(raw_image, dict):
        coerced = _coerce_image_entry(raw_image)
        sanitized["image"] = [coerced] if coerced else []
    elif isinstance(raw_image, list):
        sanitized["image"] = [u for u in (_coerce_image_entry(i) for i in raw_image) if u]

    set_if_nullish(sanitized, "author", {"@type": "Person", "name": "", "image": None})
    # JSON-LD recipes with multiple bylines ship author as a list. Our model
    # is a single Author; keep the first sensible one.
    if isinstance(sanitized.get("author"), list):
        first_author = next(
            (a for a in sanitized["author"] if isinstance(a, dict) and a.get("name")),
            None,
        )
        sanitized["author"] = first_author or {"@type": "Person", "name": "", "image": None}
    set_if_nullish(sanitized, "datePublished", datetime.now(timezone.utc).isoformat())
    set_if_nullish(sanitized, "dateModified", datetime.now(timezone.utc).isoformat())
    set_if_nullish(sanitized, "recipeYield", "")
    # recipeYield can be a list like ["48", "4 dozen cookies"] — pick the
    # most useful single value. Prefer the human-readable form (longer string)
    # when there's a number and a phrase; otherwise first non-empty.
    if isinstance(sanitized["recipeYield"], list):
        items = [str(y).strip() for y in sanitized["recipeYield"] if str(y).strip()]
        sanitized["recipeYield"] = max(items, key=len) if items else ""
    set_if_nullish(sanitized, "prepTime", "")
    set_if_nullish(sanitized, "cookTime", "")
    set_if_nullish(sanitized, "totalTime", "")
    # ISO-8601 durations (PT30M, PT1H30M — what JSON-LD publishes) become the
    # human form ("30 min", "1 hr 30 min") AT THE CHOKE POINT, so every
    # surface — form fields, cards, cook view — shows one recognizable shape
    # and never the raw code (curator, 2026-08-25: "the form shows PT30M").
    # Nothing downstream parses these for math; free text passes through
    # untouched. Existing rows were backfilled the same day.
    for _tk in ("prepTime", "cookTime", "totalTime"):
        sanitized[_tk] = humanize_iso_duration(sanitized.get(_tk))
    set_if_nullish(sanitized, "recipeCategory", "")
    set_if_nullish(sanitized, "recipeCuisine", "")
    # Schema.org allows category/cuisine as string OR list. Our model is string;
    # comma-join lists so we don't lose anything but stay validation-clean.
    sanitized["recipeCategory"] = _join_if_list(sanitized["recipeCategory"])
    sanitized["recipeCuisine"] = _join_if_list(sanitized["recipeCuisine"])
    set_if_nullish(sanitized, "keywords", [])
    # Schema.org allows keywords as a comma-separated string OR a list. Our
    # model is List[str]; split string form on commas, drop empties.
    if isinstance(sanitized.get("keywords"), str):
        sanitized["keywords"] = [k.strip() for k in sanitized["keywords"].split(",") if k.strip()]

    # NYT and others ship `ratingCount` instead of `reviewCount`. Map it over
    # before the validity check so we keep the real number instead of zeroing.
    raw_rating = sanitized.get("aggregateRating")
    if isinstance(raw_rating, dict):
        # Most recipe plugins publish the rating as STRINGS ("4.95", "358"). The
        # validity check below wants numbers, so an unconverted string rating was
        # zeroed: RecipeTin Eats 0 of 216, My Greek Dish 1 of 131 (found 2026-11-29).
        def _num(v, kind):
            if isinstance(v, bool):
                return None
            if isinstance(v, (int, float)):
                return kind(v)
            try:
                return kind(float(str(v).strip().replace(",", "")))
            except (TypeError, ValueError):
                return None
        value = _num(raw_rating.get("ratingValue"), float)
        # ratingCount = people who gave stars; reviewCount = written reviews. A page
        # may carry both (358 and 15). The count that belongs beside the star value
        # is how many rated, so keep the larger.
        counts = [c for c in (_num(raw_rating.get("ratingCount"), int), _num(raw_rating.get("reviewCount"), int))
                  if c is not None]
        if value is not None:
            raw_rating["ratingValue"] = value
        if counts:
            raw_rating["reviewCount"] = max(counts)
        if not raw_rating.get("@type"):
            raw_rating["@type"] = "AggregateRating"
    if not is_valid_aggregate_rating(sanitized.get("aggregateRating")):
        sanitized["aggregateRating"] = {"@type": "AggregateRating", "ratingValue": 0, "reviewCount": 0}

    # Nutrition. NutritionInfo fields are Optional[str]; JSON-LD sometimes
    # ships numeric values (NYT sends calories as int). Coerce to string.
    if not isinstance(sanitized.get("nutrition"), dict) or is_nullish(sanitized.get("nutrition")):
        sanitized["nutrition"] = {
            "calories": "",
            "fatContent": "",
            "carbohydrateContent": "",
            "proteinContent": ""
        }
    else:
        for k in ("calories", "fatContent", "carbohydrateContent", "proteinContent"):
            set_if_nullish(sanitized["nutrition"], k, "")
            v = sanitized["nutrition"].get(k)
            if v is not None and not isinstance(v, str):
                sanitized["nutrition"][k] = str(v)

    set_if_nullish(sanitized, "recipeIngredient", [])

    # 🔧 FIX recipeInstructions
    if "recipeInstructions" in sanitized:
        steps = []
        for i, step in enumerate(sanitized["recipeInstructions"]):
            if isinstance(step, str):
                steps.append({
                    "@type": "HowToStep",
                    "position": i + 1,
                    "text": step
                })
            elif isinstance(step, dict):
                step["@type"] = "HowToStep"
                step.pop("type", None)
                step.setdefault("position", i + 1)
                # Per-step image: JSON-LD often ships a list of ImageObject
                # dicts (AllRecipes does); HowToStep.image is a single URL
                # string. Coerce by taking the first URL we can extract.
                if "image" in step:
                    img = step["image"]
                    if isinstance(img, list):
                        urls = [u for u in (_coerce_image_entry(i) for i in img) if u]
                        step["image"] = urls[0] if urls else None
                    elif isinstance(img, dict):
                        step["image"] = _coerce_image_entry(img) or None
                steps.append(step)
        sanitized["recipeInstructions"] = steps
    else:
        set_if_nullish(sanitized, "recipeInstructions", [])

    set_if_nullish(sanitized, "notes", "")
    set_if_nullish(sanitized, "tags", [])

    # No video = None. This used to manufacture an empty VideoObject stamped
    # with uploadDate=now() (8,323 of 12,967 master rows carried that shell on
    # 2026-10-15), which is "absent is not zero" in the wrong direction: a
    # fabricated date, and a Clear in the form could never store "no video".
    # A bare URL string is kept (the model accepts Union[VideoObject, str]).
    v = sanitized.get("video")
    if isinstance(v, str) and v.strip():
        sanitized["video"] = v.strip()
    elif not is_valid_video_object(v):
        sanitized["video"] = None

    set_if_nullish(sanitized, "servingSuggestions", "")
    set_if_nullish(sanitized, "cookingMethod", "")
    set_if_nullish(sanitized, "equipment", [])
    set_if_nullish(sanitized, "suitableForDiet", [])

    if not isinstance(sanitized.get("provenance"), dict) or is_nullish(sanitized.get("provenance")):
        sanitized["provenance"] = {
            "ethnicity": "",
            "originRegion": "",
            "firstDocumented": None,
            "traditionalContext": "",
            "notableVariations": [],
            "relatedDishes": [],
            "sources": []
        }
    else:
        set_if_nullish(sanitized["provenance"], "ethnicity", "")
        set_if_nullish(sanitized["provenance"], "originRegion", "")
        set_if_nullish(sanitized["provenance"], "firstDocumented", None)
        set_if_nullish(sanitized["provenance"], "traditionalContext", "")
        set_if_nullish(sanitized["provenance"], "notableVariations", [])
        set_if_nullish(sanitized["provenance"], "relatedDishes", [])
        set_if_nullish(sanitized["provenance"], "sources", [])

    set_if_nullish(sanitized, "imageSource", "")
    set_if_nullish(sanitized, "_imported_from", "")
    set_if_nullish(sanitized, "_editor_version", "")
    set_if_nullish(sanitized, "_access", {"visibility": "public", "sharedWith": []})
    set_if_nullish(sanitized, "_source", {"type": "image", "origin": "", "originalUrl": "", "affiliateUrl": ""})

    # Pipeline-side metadata. Leave as None when not provided so we don't
    # carry empty defaults on every record; sanitizer ensures shape only.
    if isinstance(sanitized.get("_scoring"), dict):
        # NO 0.0 DEFAULTS FOR THE MEASURED FIELDS. pageAuthority/domainAuthority/
        # ouScore used to be defaulted here too, which made this the SECOND
        # manufacturer of the zeros after ScoringMetadata — so even a recipe
        # whose scoring had been correctly stripped got them re-inserted on the
        # next pass. Absence is the honest state; see ScoringMetadata's docstring
        # for the three distinct situations 0.0 was conflating.
        set_if_nullish(sanitized["_scoring"], "rootDomain", "")
        set_if_nullish(sanitized["_scoring"], "rawTitle", "")
        set_if_nullish(sanitized["_scoring"], "iconUrl", "")
        set_if_nullish(sanitized["_scoring"], "recipeScore", 0)
        set_if_nullish(sanitized["_scoring"], "recipeScoreThreshold", 0)

    if isinstance(sanitized.get("classification"), dict):
        set_if_nullish(sanitized["classification"], "confidence", 0)
        set_if_nullish(sanitized["classification"], "reasoning", "")
        set_if_nullish(sanitized["classification"], "hierarchyPath", "")
        set_if_nullish(sanitized["classification"], "story", "")

    if isinstance(sanitized.get("editorial"), dict):
        set_if_nullish(sanitized["editorial"], "opinion", "")
        set_if_nullish(sanitized["editorial"], "scoreCommentary", "")
        set_if_nullish(sanitized["editorial"], "sourcingNotes", "")

    # Final validation
    validated = RecipeModel(**sanitized)
    return validated.model_dump(by_alias=True, exclude_none=True)
