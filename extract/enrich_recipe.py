"""Enrichment LLM calls — independent blocks fired in parallel.

Each `EnrichmentBlock` describes one focused LLM call: a tool schema, a
job-specific system prompt, and which key it merges into on the recipe
dict. The blocks in `ENRICHMENT_BLOCKS` fan out via a ThreadPoolExecutor
so wall time is roughly the slowest block, not the sum of all blocks.

Adding a new block later (e.g. nutritional commentary, dietary tags,
controlled-vocab ethnicity enum) is a one-place change: define another
EnrichmentBlock and append it to ENRICHMENT_BLOCKS. The orchestrator
discovers it automatically — it picks up the tool, threads the same
user_prompt through, journals usage under the block's `operation`
label, and merges the tool input into `recipe[block.name]`.

Failure isolation: a single block raising leaves OTHER blocks' results
in place. The old monolithic call had all-or-nothing semantics — a
truncated story would void provenance and editorial too.
"""
import llmkit
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional

import llm  # the model gateway: calls go through llmkit and are journalled


# Shared preamble for every enrichment block. Per-block job instructions
# get appended below. Kept compact — each block already gets a focused
# input_schema that hard-constrains the output shape, so the prompt
# doesn't need to re-spell the JSON envelope.
_BASE_SYSTEM = """
You are a culinary historian AND an opinionated food editor. Given a
dish's name, ingredients, and any cuisine hints, you produce a focused
piece of structured output as directed by the YOUR TASK section below.

Make a best-effort inference from ANY signal: dish name, cooking
technique (e.g. "au gratin" → French, "tagine" → North African,
"carbonara" → Roman), key ingredients, naming convention. Leaving a
field empty signals "no signal at all" — reserve that for genuinely
unidentifiable dishes.

Hedge with "likely", "tradition holds", "commonly attributed to" when
inferring rather than quoting a fact. DO NOT invent specific chefs,
restaurants, dates, brand names, shop names, or URLs — omit rather
than guess.
""".strip()


_PROVENANCE_JOB = """
== YOUR TASK ==
Call submit_provenance with the dish's cultural/historical metadata.
Brief inference beats empty fields, but genuinely unknown should stay
empty (or null for firstDocumented). `sources` should stay an empty
list — the field exists for future curated citations, not for
fabricated ones.

FIELD SHAPES (match the schema exactly):
- notableVariations and relatedDishes are ARRAYS of short strings — ONE
  variation / ONE dish name per array item. Never a single sentence and
  never a comma-joined string. Use an empty array [] if there are none.
  e.g. relatedDishes: ["Vichyssoise", "potato-leek soup", "minestrone"]
- ethnicity, originRegion, traditionalContext are plain strings.
""".strip()


_CLASSIFICATION_JOB = """
== YOUR TASK ==
Call submit_classification with classification fields PLUS a
multi-paragraph story about the dish.

confidence: integer 0-100. 70+ for unambiguous technique markers,
50-70 for technique + corroborating ingredients, 30-50 for a single
weak cue, <30 only for genuinely unidentifiable.

reasoning: one or two sentences explaining your classification call.

hierarchyPath: slash-separated taxonomy like 'side/gratin/vegetable',
'main/braise/stew'.

story: 150 to 300 words split into 3 to 5 short paragraphs, separated
by literal "\\n\\n" (two newline characters inside the JSON string).
Cover, in roughly this order:
  1. Origin & history — when/where the dish emerged, its lineage.
  2. Geography & culture — region, local ingredients/foodways that
     shaped it, why it belongs to that place.
  3. Traditional usage — meal type, season, occasion, who cooks it.
  4. Modern usage & spread — diaspora variations if any.
  5. Notable variations or widely-recognized renditions.

A 3-sentence single-paragraph story is WRONG. For genuinely obscure
dishes, write a shorter honest paragraph saying so rather than padding.

== EXAMPLE STORY (for length and tone calibration) ==
For "Asparagus au Gratin", a CORRECT story looks like:

>>>BEGIN EXAMPLE STORY>>>
Gratins are a defining technique of French home cooking, traceable to
the 18th-century kitchens of the Dauphiné region where cooks layered
sliced vegetables with cream and breadcrumbs to make humble produce
keep longer and taste richer. The word itself comes from the French
verb gratter — to scrape — referring to the browned crust that forms
on top.

Asparagus arrived in this tradition somewhat later, prized as a
seasonal luxury in the Loire Valley and around Paris, where white
asparagus in particular became a springtime ritual. The combination of
the vegetable's sweetness with a creamy béchamel and a crisp gruyère
topping is now classical, but it began as a way to stretch a fleeting
crop into something celebratory.

Traditionally the dish is served as a starter or vegetable course at
Sunday lunch in spring, often alongside roast lamb or veal. Outside
France it has become a standard of bistro menus and home dinner
parties, sometimes lightened with crème fraîche, sometimes enriched
with ham or shaved truffle for a holiday version.

Modern variants run the gamut from purist (asparagus, butter,
breadcrumbs) to elaborate (multiple cheeses, leeks, pancetta), and the
dish translates easily to other tender vegetables — fennel, leeks,
endive — using the same gratin grammar.
<<<END EXAMPLE STORY<<<

That story is roughly 230 words across four paragraphs. Match that
density and structure.
""".strip()


_EDITORIAL_JOB = """
== YOUR TASK ==
Call submit_editorial with three fields:

opinion: 2-3 short paragraphs (separate with \\n\\n), roughly 100-200
words. Editorial take on THIS specific recipe — technique choices,
ingredient ratios, what makes it work or wobble, who would love it.
Concrete and opinionated. Not 'this is a classic dish' filler —
comment on what the cook in front of this recipe is actually being
asked to do. Stay on the COOKING; the recipe's standing vs other
recipes (how it ranked, why we surfaced it) is scoreCommentary's job —
don't go there.

scoreCommentary: a SINGLE tight sentence (two at most) — a STANDING note: where
this recipe landed among everything cooking this dish, and why it earned that
spot. This is NOT a second review — `opinion` already covers the cooking. Do NOT
discuss technique, ingredients, ratios, or what makes the recipe work/wobble
here; comment ONLY on its standing/credibility within the field. The system
exists to surface the best RECIPES, not the best publishers, so frame it as the
RECIPE winning, never as the publisher's page placing — and NEVER write about the
publisher's size/clout or SEO mechanics.

CALIBRATION — judge authority ONLY against the supplied "DA IN CONTEXT"
percentile, NEVER against the raw 0-100 scale. The scale is not linear and it is
not a school grade: our corpus median sits in the mid-60s, so a mid-60s
publisher is TYPICAL of what we keep, not marginal. Calling such a site "small",
"marginal" or "obscure" is factually wrong — that language belongs only to the
bottom tenth. When no percentile is supplied, say nothing about the publisher's
standing at all rather than guessing from the number.

DISCLOSURE — the raw authority SCORES and how they're computed are PROPRIETARY.
You MAY cite RELATIVE standing ("among the very top we found for this dish", "#N
of NN", "rose above bigger names", "best among Greek sites") — a percentile/rank
reveals nothing about derivation. You may NOT print a raw score, name the metrics
or their source ("page/domain authority", "PA", "DA", "OU", "power", "Moz",
"SEO"), or describe the formula/regression/blend.

REASON from the evidence (internal — translate, never print terms): a page that
beats what a publisher of its size is predicted to do for this dish earned its
spot on the RECIPE's own merits. Use the exceptionality × clout 2x2 + field/geo
only to set the standing: high exceptionality + low clout = a genuine FIND (rose
above bigger names on its own strength); high + high = a top pick from a trusted
kitchen; low exceptionality + high clout = a competent, conventional take here
mostly on reach (say so honestly, don't oversell). (A page on a big domain
normally scores below the domain — expected; never frame it as the page "should"
beat its publisher.) Dish popularity weights it: leading a popular, hotly-covered
dish is a bigger deal than leading a quiet niche one — let that color how strong
the standing reads.

VOICE — one credibility line, like a curator's badge.
Good: "One of the strongest gemista recipes we surfaced — it rose above
bigger-name sites on the recipe's own merits." / "A top, trusted-kitchen pick for
this dish." / "A standout among Greek sites for gemista." Bad: any recipe review
("the method is clear", "nice ratios" — that's `opinion`'s job) or any publisher
writeup ("the publisher is modest in clout", "middle of the pack", "not the
loudest voice"). If scores are missing/zero, a brief honest standing note or skip
— don't fabricate.

sourcingNotes: Markdown bullet list. Pick 2-5 ingredients where
quality dominates outcome (raw oils, fresh herbs, aged cheeses,
anchovies, vanilla, etc.). For each: '- **Ingredient name**: why
quality matters here, what to look for, descriptive sourcing guidance
(origin, style, hallmarks of the good stuff).' Put EACH bullet on its
OWN line — separate bullets with a literal newline character (\\n) in
the JSON string; never run them together on one line. DO NOT invent
brand names, shop names, or URLs — those will be layered in later from
a curated affiliate database.
""".strip()


@dataclass(frozen=True)
class EnrichmentBlock:
    """One parallel-callable unit of enrichment.

    To add a new block: define another instance and append it to
    ENRICHMENT_BLOCKS. The orchestrator picks it up automatically —
    fires it alongside the others, journals usage under `operation`,
    and merges the tool's `input` dict into `recipe[name]`.
    """
    name: str               # 'provenance' — also the recipe-dict key the result merges into
    tool_name: str          # 'submit_provenance'
    tool_description: str
    input_schema: dict      # JSON Schema for the tool input
    job_prompt: str         # The "== YOUR TASK ==" section, appended to _BASE_SYSTEM
    operation: str          # journal label, e.g. 'enrich_provenance'
    max_tokens: int = 1024  # generation cap; classification (with story) needs more

    def tool(self) -> dict:
        return {
            "name": self.tool_name,
            "description": self.tool_description,
            "input_schema": self.input_schema,
        }

    def system_prompt(self) -> str:
        return f"{_BASE_SYSTEM}\n\n{self.job_prompt}"


PROVENANCE_BLOCK = EnrichmentBlock(
    name="provenance",
    tool_name="submit_provenance",
    tool_description="Submit the dish's cultural/historical provenance metadata.",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "required": [
            "ethnicity", "originRegion", "firstDocumented",
            "traditionalContext", "notableVariations",
            "relatedDishes", "sources",
        ],
        "properties": {
            "ethnicity": {"type": "string", "description": "Cuisine/culture as a single short phrase (e.g. 'French', 'Sichuan'). Plain string, not a list."},
            "originRegion": {"type": "string", "description": "Geographic origin as a single short phrase (e.g. 'Provence'). Plain string."},
            "firstDocumented": {"type": ["string", "null"], "description": "Approx. era first recorded (e.g. '19th century'), or null if unknown."},
            "traditionalContext": {"type": "string", "description": "One-to-three sentence prose on traditional usage (occasion, season, who cooks it)."},
            "notableVariations": {"type": "array", "items": {"type": "string"}, "description": "ARRAY of distinct variations, each a SHORT phrase as its own item (e.g. ['vegan with coconut milk', 'add chorizo']). Never one sentence, never a comma-joined string. Empty array [] if none."},
            "relatedDishes": {"type": "array", "items": {"type": "string"}, "description": "ARRAY of related dish names, ONE dish per item (e.g. ['Vichyssoise', 'minestrone']). Never a comma-joined string. Empty array [] if none."},
            "sources": {"type": "array", "items": {"type": "string"}, "description": "Leave as an empty array []."},
        },
    },
    job_prompt=_PROVENANCE_JOB,
    operation="enrich_provenance",
    max_tokens=800,
)


CLASSIFICATION_BLOCK = EnrichmentBlock(
    name="classification",
    tool_name="submit_classification",
    tool_description="Submit classification fields plus a multi-paragraph dish story.",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["confidence", "reasoning", "hierarchyPath", "story"],
        "properties": {
            "confidence": {"type": "integer"},
            "reasoning": {"type": "string"},
            "hierarchyPath": {"type": "string"},
            "story": {"type": "string"},
        },
    },
    job_prompt=_CLASSIFICATION_JOB,
    operation="enrich_classification",
    max_tokens=1600,  # story alone is ~400 tokens; headroom for reasoning + structural
)


EDITORIAL_BLOCK = EnrichmentBlock(
    name="editorial",
    tool_name="submit_editorial",
    tool_description="Submit editorial opinion, score commentary, and sourcing notes for this recipe.",
    input_schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["opinion", "scoreCommentary", "sourcingNotes"],
        "properties": {
            "opinion": {"type": "string"},
            "scoreCommentary": {"type": "string"},
            "sourcingNotes": {"type": "string"},
        },
    },
    job_prompt=_EDITORIAL_JOB,
    operation="enrich_editorial",
    max_tokens=1200,
)


# Ordered registry. Order drives:
#   1) the deterministic walk-and-merge after futures complete (so
#      usage_log entries land in a consistent order regardless of which
#      block finishes first), and
#   2) the worker pool size (one worker per block).
# Append new blocks to extend enrichment.
ENRICHMENT_BLOCKS: list[EnrichmentBlock] = [
    PROVENANCE_BLOCK,
    CLASSIFICATION_BLOCK,
    EDITORIAL_BLOCK,
]


# Concatenated system prompt for cache-key versioning. `save_recipe_api.py`
# hashes this string into `EXTRACT_PROMPT_VERSION`; any change to any
# block's prompt naturally invalidates the cache without needing the
# caller to know about the block split. Order matches ENRICHMENT_BLOCKS.
SYSTEM_PROMPT = "\n\n---\n\n".join(
    f"[{block.name}]\n{block.system_prompt()}" for block in ENRICHMENT_BLOCKS
)


def _build_user_prompt(recipe: dict) -> str:
    """Compact context for the model. Avoids dumping anything we don't need."""
    name = (recipe.get("name") or "").strip()
    description = (recipe.get("description") or "").strip()
    cuisine = (recipe.get("recipeCuisine") or "").strip()
    category = (recipe.get("recipeCategory") or "").strip()
    ingredients = recipe.get("recipeIngredient") or []
    # Cap at 12 to keep the prompt small; ingredients are all the signal the
    # model needs for cultural attribution.
    ing_sample = ingredients[:12]

    lines = [f"Dish name: {name}"]
    if description:
        lines.append(f"Description: {description}")
    if cuisine:
        lines.append(f"Cuisine label from source: {cuisine}")
    if category:
        lines.append(f"Category label from source: {category}")
    if ing_sample:
        lines.append("Ingredients:")
        for ing in ing_sample:
            lines.append(f"  - {ing}")
        if len(ingredients) > len(ing_sample):
            lines.append(f"  (+ {len(ingredients) - len(ing_sample)} more)")

    # Moz / page-authority scores for the editorial.scoreCommentary field.
    # Only include scores with a real (non-zero) value so the model doesn't
    # fabricate commentary on a missing measurement. Always included even
    # though only the editorial block uses them — keeps user_prompt
    # identical across blocks (one less thing to vary).
    scoring = recipe.get("_scoring") or recipe.get("scoring") or {}
    master = recipe.get("_master") or recipe.get("master") or {}
    pa = scoring.get("pageAuthority")
    da = scoring.get("domainAuthority")
    ou = scoring.get("ouScore")
    root_domain = scoring.get("rootDomain") or ""
    exc = master.get("exceptionalism") or {}
    basis = exc.get("basis") or {}
    rank = master.get("rank")
    n = basis.get("n")
    grade = exc.get("grade")
    exc_score = exc.get("score")
    fit_model = basis.get("model")
    has_pa = pa is not None and float(pa) > 0
    has_da = da is not None and float(da) > 0
    score_lines = []
    if has_pa:
        score_lines.append(f"  PA (this page's authority, 0-100): {float(pa):.1f}")
        # A GATED publisher's pages collect few links, so OU reads them as
        # under-performing — but the fault is the BAR, not the page: DA is
        # measured domain-wide while the recipes sit behind the wall. Both
        # selectors already rank against the adjusted bar; without this line the
        # commentary would keep writing its verdict from the raw OU and call a
        # well-selected page weak. PA itself is NOT adjusted and is not restated.
        _ada = scoring.get("adjustedDomainAuthority")
        _aou = scoring.get("adjustedOuScore")
        if isinstance(_ada, (int, float)) and isinstance(_aou, (int, float)):
            score_lines.append(
                f"  >> PAYWALL-ADJUSTED BAR: this publisher is GATED, so it is judged "
                f"against DA {float(_ada):.1f} (the authority its walled section actually "
                f"behaves like) rather than its domain-wide DA. Its OU on that basis is "
                f"{float(_aou):+.1f}, and the SELECTOR ranked it on THAT, not the raw "
                f"figure. Judge standing on the adjusted OU. Its PA is a real "
                f"measurement and is unchanged.")
    if has_da:
        score_lines.append(f"  DA (publisher domain's authority, 0-100): {float(da):.1f}")
        # CALIBRATION. Without this the model judges DA against its own prior --
        # "the scale runs to 100, so 65 is middling" -- and calls a DA-65
        # publisher a "marginal site". Measured 2026-08-09: DA 65 is the exact
        # MEDIAN of the corpus and the 74th percentile of curated publishers.
        # A caller that already knows the percentile (the stateless enrichment
        # API, which has no DB) may pass it in; otherwise we look it up.
        _ctx = scoring.get("daCorpusPct")
        if _ctx is not None:
            try:
                from input.pipeline.url_scoring import _AUTH_BANDS
                _band = next(l for e, l in _AUTH_BANDS if float(da) < e)
                score_lines.append(
                    f"  >> DA IN CONTEXT: {float(_ctx):.0f}th percentile of our corpus "
                    f"-> {_band}")
            except Exception:
                pass
        else:
            try:
                from input.pipeline.url_scoring import authority_corpus_context
                _c = authority_corpus_context(da)
                if _c:
                    score_lines.append(
                        f"  >> DA IN CONTEXT: {_c['pct']:.0f}th percentile of our corpus "
                        f"(n={_c['n']}) -> {_c['band']}")
            except Exception:
                pass  # calibration is a nicety; never fail an enrichment for it
    power_val = scoring.get("power")
    if power_val:
        score_lines.append(f"  power (raw clout = DA+PA): {float(power_val):.1f}")
    elif has_pa and has_da:
        score_lines.append(f"  power (raw clout = DA+PA): {float(da) + float(pa):.1f}")
    ou_pctile = scoring.get("ouPercentile")
    pwr_pctile = scoring.get("powerPercentile")
    # A video's two scores are of its VIEWS (video_ou.stamp_score), not links:
    # this block speaks of page authority, so they stay out of it.
    _is_video = (master.get("kind") == "video"
                 or ((recipe.get("_source") or {}).get("capture") or {}).get("kind") == "youtube")
    if (ou_pctile or pwr_pctile) and not _is_video:
        score_lines.append(
            f"  >> THE 2x2 (in-cohort percentiles, 0-100, higher=better): "
            f"OU/exceptionality = {float(ou_pctile or 0):.0f}  |  "
            f"power/clout = {float(pwr_pctile or 0):.0f}"
        )
    if ou is not None and has_pa:
        # OU is the residual: actual PA - predicted PA. So predicted = PA - OU.
        score_lines.append(
            f"  OU (residual vs THIS dish's cohort fit): {float(ou):+.1f}  "
            f"-> predicted PA for this DA was ~{float(pa) - float(ou):.1f}, actual PA {float(pa):.1f}"
        )
    elif ou is not None:
        score_lines.append(f"  OU (residual vs cohort fit, +/-): {float(ou):+.1f}")
    f_avg = scoring.get("fieldAvgPower")
    if f_avg:
        f_max = scoring.get("fieldMaxPower") or f_avg
        f_min = scoring.get("fieldMinPower") or f_avg
        score_lines.append(
            f"  FIELD clout (DA+PA on a 0-200 scale): avg {float(f_avg):.0f}, "
            f"range {float(f_min):.0f}-{float(f_max):.0f} across the field "
            f"(high avg = established publishers; low = smaller/specialist sites; "
            f"a wide range = a few giants over a long tail)"
        )
    f_scope = scoring.get("fieldScope")
    if f_scope:
        score_lines.append(
            f"  FIELD restricted to sites: {f_scope}  (e.g. 'gr' = Greek sites — "
            f"so standing is 'among Greek sites', not the whole web)"
        )
    d_comp = scoring.get("dishCompetitivenessPct")
    if d_comp:
        score_lines.append(
            f"  DISH popularity within its chapter: {float(d_comp):.0f}/100 "
            f"(high = a hotly-covered, contested dish; low = a quieter, niche dish)"
        )
    if rank is not None and n:
        score_lines.append(f"  Rank: #{rank} of {n} candidates for this dish "
                           f"(blend: OU ~70% / power ~30%, in-cohort percentile)")
    if exc_score is not None:
        g = f", grade {grade}" if grade else ""
        score_lines.append(f"  Exceptionalism: {float(exc_score):.0f}{g}")
    if fit_model:
        score_lines.append(f"  Cohort fit model: {fit_model}")
    if root_domain:
        score_lines.append(f"  Root domain: {root_domain}")
    if score_lines:
        lines.append("Page authority scores (for editorial.scoreCommentary):")
        lines.extend(score_lines)
    else:
        lines.append(
            "Page authority scores: NOT AVAILABLE — keep editorial.scoreCommentary brief and "
            "do not fabricate authority claims."
        )

    return "\n".join(lines)


def _run_block(
    block: EnrichmentBlock,
    user_prompt: str,
    model: str,
    usage: Optional[list] = None,
) -> tuple[Any, Optional[dict], int]:
    """Execute a single enrichment block as a streamed model call.

    Returns (response, parsed_input_dict_or_None, elapsed_ms). Raises on
    network/SDK errors — caller catches and isolates per-block failure.

    `usage`: this block's own list for its usage record. Blocks run in worker
    threads, which do not carry the gateway's context, so the caller collects
    each block's list and journals them in registry order with its own
    attribution. None -> the gateway journals it.
    """
    t_start = time.perf_counter()
    with llm.stream(
        operation=block.operation, model=model, usage_log=usage,
        max_tokens=block.max_tokens,
        temperature=0.4,
        system=block.system_prompt(),
        messages=[{"role": "user", "content": user_prompt}],
        tools=[block.tool()],
        tool_choice={"type": "tool", "name": block.tool_name},
    ) as stream:
        response = stream.get_final_message()
    elapsed_ms = int((time.perf_counter() - t_start) * 1000)
    parsed = next(
        (b.input for b in response.content
         if b.type == "tool_use" and b.name == block.tool_name),
        None,
    )
    return response, (parsed if isinstance(parsed, dict) else None), elapsed_ms


def enrich_recipe(
    recipe: dict,
    *,
    model: str = "claude-haiku-4-5",
    timings: Optional[dict] = None,
    prompts: Optional[dict] = None,
    usage_log: Optional[list] = None,
) -> dict:
    """Mutate `recipe` in place with provenance + classification + editorial.

    Fires each block in ENRICHMENT_BLOCKS in parallel. Per-block failures
    (LLM error, missing tool_use block, schema mismatch) leave that block's
    existing recipe values untouched but DO NOT block other blocks from
    landing. Wall time is bounded by the slowest block, not the sum.

    Timings populated:
      enrich_prep_ms              — user prompt build time
      enrich_llm_ms               — total wall time across all blocks (max of per-block)
      enrich_<block>_ms           — per-block wall time, one row per block

    Prompts populated (preserves the original top-level shape so the
    existing trace panel still renders; adds `blocks` for per-block detail):
      model                       — same string for every block today
      system_prompt, user_prompt  — copied from the classification block
                                    (the block carrying the user-visible story)
      blocks[<name>]              — { model, system_prompt, user_prompt, operation }

    Usage log: one entry per block, appended in ENRICHMENT_BLOCKS order
    regardless of completion order (a failed block's call is recorded too).
    """

    t0 = time.perf_counter()
    user_prompt = _build_user_prompt(recipe)

    if prompts is not None:
        # Per-block detail; top-level keys filled below from the
        # classification block so the existing trace panel keeps working.
        blocks_trace: dict = {}
        for block in ENRICHMENT_BLOCKS:
            blocks_trace[block.name] = {
                "model": model,
                "system_prompt": block.system_prompt(),
                "user_prompt": user_prompt,
                "operation": block.operation,
            }
        prompts["model"] = model
        prompts["blocks"] = blocks_trace
        # Pick the classification block for the top-level fields — it's
        # the one that produces the user-visible story. Falls back to
        # the first block if classification is somehow missing.
        primary = next(
            (b for b in ENRICHMENT_BLOCKS if b.name == "classification"),
            ENRICHMENT_BLOCKS[0] if ENRICHMENT_BLOCKS else None,
        )
        if primary is not None:
            prompts["system_prompt"] = primary.system_prompt()
            prompts["user_prompt"] = user_prompt

    t_prep = time.perf_counter()
    if timings is not None:
        timings["enrich_prep_ms"] = int((t_prep - t0) * 1000)

    # Fan out. Each block runs in its own thread; the synchronous
    # Anthropic SDK is thread-safe (httpx underneath). Worker count
    # scales with the registry, so adding a 4th block doesn't require
    # touching this code.
    results: dict = {}  # block.name -> (response_or_None, parsed_or_None, elapsed_ms, error_or_None)
    block_usage = ({b.name: [] for b in ENRICHMENT_BLOCKS}
                   if usage_log is not None else {})
    if ENRICHMENT_BLOCKS:
        with ThreadPoolExecutor(
            max_workers=len(ENRICHMENT_BLOCKS),
            thread_name_prefix="enrich",
        ) as pool:
            future_to_block = {
                pool.submit(_run_block, block, user_prompt, model,
                            block_usage.get(block.name)): block
                for block in ENRICHMENT_BLOCKS
            }
            for future, block in future_to_block.items():
                try:
                    response, parsed, elapsed_ms = future.result()
                    results[block.name] = (response, parsed, elapsed_ms, None)
                except Exception as e:
                    elapsed_ms = int((time.perf_counter() - t_prep) * 1000)
                    results[block.name] = (None, None, elapsed_ms, e)

    if timings is not None:
        timings["enrich_llm_ms"] = int((time.perf_counter() - t_prep) * 1000)

    # A block that failed because the AI SERVICE is out (no credit, bad key, busy,
    # unreachable) is not "leave the defaults": the caller must say so, or Enrich
    # reports success with nothing changed (2026-12-21, credit ran out). Raise it;
    # the API's handler turns it into a 503 with one plain sentence.
    for _resp, _parsed, _ms, _err in results.values():
        if _err is not None and llmkit.service_problem(_err):
            if usage_log is not None:
                for b in ENRICHMENT_BLOCKS:
                    usage_log.extend(block_usage.get(b.name) or [])
            raise _err

    # Walk blocks in registry order — deterministic usage_log + merge order.
    for block in ENRICHMENT_BLOCKS:
        response, parsed, elapsed_ms, err = results.get(
            block.name, (None, None, 0, None)
        )

        if timings is not None:
            timings[f"enrich_{block.name}_ms"] = elapsed_ms

        if usage_log is not None:
            usage_log.extend(block_usage.get(block.name) or [])

        if err is not None:
            print(f"     ENRICH[{block.name}]: failed ({err}); leaving defaults")
            continue

        if not isinstance(parsed, dict):
            # tool_choice forced the tool, so missing it means an API
            # anomaly (e.g. max_tokens hit before the tool_use block
            # completed). Leave existing defaults intact.
            print(f"     ENRICH[{block.name}]: no {block.tool_name} tool_use in response; "
                  f"leaving defaults (stop_reason={getattr(response, 'stop_reason', None)})")
            continue

        # Merge, don't replace. The LLM doesn't populate every sub-field
        # of `classification` — `chapter` is set separately by
        # `_attach_chapter` (the keyword/LLM chapter classifier). A
        # wholesale `recipe[block.name] = parsed` wipes that. Same merge
        # discipline applies to provenance/editorial so any other code
        # path that stamps fields there survives.
        existing = recipe.get(block.name) or {}
        merged = dict(existing)
        merged.update(parsed)
        # ORIGIN IS SETTLED AT THE FIRST SAVE (curator 2026-11-28): the page, then
        # the dish, then the identity card give ethnicity and origin region
        # (save_recipe_api._fill_origin_from_card / _inherit_dish_origin). This
        # block still writes them when they are blank, never over a set value.
        if block.name == "provenance":
            for _k in ("ethnicity", "originRegion"):
                if str(existing.get(_k) or "").strip():
                    merged[_k] = existing[_k]
        # Canonicalize ethnicity AT THE RECIPE (curator 2026-09-04): fold
        # free-text fusions to the first cuisine, normalize variants — so the
        # SAVED value is the canonical one, not a per-consumer patch.
        if block.name == "provenance" and isinstance(merged.get("ethnicity"), str):
            try:
                from intake.cuisine_canon import canonicalize
                merged["ethnicity"] = canonicalize(merged["ethnicity"])
            except ImportError:
                pass
        recipe[block.name] = merged

    return recipe


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 2:
        print("Usage: python -m extract.enrich_recipe <recipe.json>")
        sys.exit(1)
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        recipe = json.load(f)
    timings: dict = {}
    enriched = enrich_recipe(recipe, timings=timings)
    print("timings:", timings)
    print(json.dumps({"provenance": enriched.get("provenance"),
                      "classification": enriched.get("classification"),
                      "editorial": enriched.get("editorial")}, indent=2))
