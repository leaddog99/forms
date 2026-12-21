"""cook_rework.py — turn a captured recipe into a validated `_cook` block.

The cook-rework ENGINE (recipe_anchor/phase3-pipeline-design.md). SHARED componentry:
both surfaces use it (TBOTB reworks curated masters; BCC reworks a user's own recipe).
Surface-agnostic — the trigger/permission differs per surface, this engine does not.

Division of labor (the cost architecture made real):
  • CODE does the mechanical/deterministic work — pull amounts + conversions from
    `_measurements`, compute the appearance-order `first_step` indices, run the §5
    gauntlet (cook_validators). $0, reliable.
  • The LLM does ONLY judgment — technique audit, scheduling, bundling/mise, anchoring
    prose, copy. It is GROUNDED by `_measurements` (told to use the provided metric
    conversions, never invent them) so amounts stay unit-consistent.

v1 = a single Opus pass that emits the whole `_cook`, then validate + one repair loop.
The confirmed opus→sonnet tiering (judgment pass → realization pass) is the next
optimization; this proves the loop end-to-end first.
"""
from __future__ import annotations

import llmkit
import json
import re
from typing import Callable, Optional, Tuple

import cook_costs
import llm  # central LLM gateway — auto-journals usage to bcc_token_journal
from cook_model import CookMetadata
from cook_validators import run_all
from cook_augment import augment_cook, dedupe_annotations
from cook_polish import polish_cook

OPUS = "claude-opus-4-8"
# Opus 4.8 supports up to 128K output, but a non-streaming request is capped by the
# SDK's ~10-min timeout guard (~16K). v2 substeps inflate the emit — at 8192 a 14-step
# recipe (José Andrés Gambas) truncated BEFORE the `steps` array and persisted 0 steps.
# 16000 ≈ 2x headroom + stays non-streaming. A still-too-large recipe now fails LOUDLY
# (stop_reason == max_tokens → raise) rather than silently persisting a stepless cook.
_MAX_TOKENS = 16000

# Bump when the prompt/schema changes so stale reworks are detectable + re-runnable.
# v2: rework no longer invents tips/checks — the augment pass (cook_augment) attaches
# them from the PUBLISHED KB with provenance (kb_id).
# v2.2: model-authored voice-pacing `substeps` (split-on-independence, terse-voice/
# screen-numbers) per docs/procedural-instruction-research.md.
# v2.3: TECHNIQUE IS IDENTITY — a stated technique/tool/ingredient-form must survive
# the rework (the John's Pesto incident: "Pecorino in chunks, pounded" silently became
# "finely grated", changing the mouthfeel the recipe exists for). Plus single-deployment
# (an ingredient enters the method once — prep lives in the mise OR a step, never both)
# and an LLM source-fidelity gate after the mechanical gauntlet (cook_fidelity.py).
# v2.4: the RENDER CONTRACT — `{ingN}` expands to AMOUNT + LABEL on the card, and the
# model was never told, so amounts named the ingredient ("2½ cups onion + 3 cloves
# garlic" + "Onion & garlic") and prep words doubled ("¾ lb cooked" + "Cooked penne")
# in 51 of 58 plans. The prompt now states how the seam renders; the auditor
# (cook_audit) reads the RENDERED plan after augment and repairs it with targeted edits.
REWORK_PROMPT_VERSION = "cook-rework-v2.4-2026-10-13"


# --------------------------------------------------------------------------- #
# PRE (code): build the rework input from the recipe + _measurements
# --------------------------------------------------------------------------- #

# An IMPERIAL volume/weight/length approximation that some _measurements rows leave
# stranded inside the METRIC string — the resolver swapped "1 pound" -> "454 g" but
# left a trailing/parenthetical "about 2 cups". Carried into the model's metric face it
# trips v_unit_consistency ("imperial unit in the METRIC face"). The gram/ml weight is
# the authoritative metric; the imperial hint is redundant there, so strip it before
# the model ever sees it. (Source data is wrong too — flagged separately.)
_IMPERIAL_APPROX_RE = re.compile(
    r"\s*[,(]?\s*(?:about|approx\.?|approximately|~|roughly)?\s*[\d./\s¼½¾⅓⅔⅛⅜⅝⅞-]+\s*"
    r"(?:cups?|c\.|tbsps?|tablespoons?|tsps?|teaspoons?|fl\.?\s*oz|ounces?|oz|pounds?|lbs?|"
    r"quarts?|qts?|pints?|pts?|gallons?|gal|inch(?:es)?|in\.)\b\.?\)?",
    re.IGNORECASE)


def _clean_metric_face(s):
    """Strip stranded IMPERIAL approximations from a metric measurement string so the
    metric face stays purely metric (g / ml / kg). '454 g grated beets, about 2 cups'
    -> '454 g grated beets'. Only touches imperial-unit tails; leaves g/ml intact."""
    if not s or not isinstance(s, str):
        return s
    out = _IMPERIAL_APPROX_RE.sub("", s)
    out = re.sub(r"\(\s*\)", "", out)          # empty parens left behind
    out = re.sub(r"\s*,\s*$", "", out.strip()) # trailing comma
    return re.sub(r"\s{2,}", " ", out).strip()


def build_rework_input(recipe: dict) -> dict:
    """Assemble exactly what the model needs to JUDGE: the source ingredients each
    paired with its measured conversion (so the model copies, never computes), the
    raw steps, yield, and a little dish context. `_measurements` is one entry per
    recipeIngredient (raw / metric / grams / ml / convertible)."""
    ings = recipe.get("recipeIngredient") or []
    meas = recipe.get("_measurements") or []
    rows = []
    for i, raw in enumerate(ings):
        m = meas[i] if i < len(meas) else {}
        rows.append({
            "source_line": raw if isinstance(raw, str) else str(raw),
            # The measured conversion reference — the model must USE these, not invent.
            "metric": _clean_metric_face((m or {}).get("metric")),  # e.g. "454 g phyllo…" (imperial tail stripped)
            "grams": (m or {}).get("grams"),
            "ml": (m or {}).get("ml"),
            "convertible": (m or {}).get("convertible", True),
        })
    steps = recipe.get("recipeInstructions") or []
    step_texts = []
    for s in steps:
        if isinstance(s, dict):
            step_texts.append(s.get("text") or s.get("name") or "")
        else:
            step_texts.append(str(s))
    master = recipe.get("_master") or {}
    return {
        "name": recipe.get("name") or "",
        "yield": recipe.get("recipeYield"),
        "dish": master.get("dish"),
        # Source description + notes often carry technique + TOOLS the steps imply
        # but don't spell out (e.g. "use a microplane for the garlic") — the model
        # needs them to build a complete equipment list, not just the main pans.
        "description": recipe.get("description") or None,
        "notes": recipe.get("notes") or None,
        "ingredients": rows,
        "steps": step_texts,
    }


# --------------------------------------------------------------------------- #
# The forced-tool schema (mirrors the emittable half of CookMetadata)
# --------------------------------------------------------------------------- #
_AMOUNT = {
    "type": "object",
    "properties": {
        "imperial": {"type": "string"},
        "metric": {"type": "string"},
        "convertible": {"type": "boolean"},
    },
    "required": ["imperial", "metric", "convertible"],
}

_EMIT_COOK_TOOL = {
    "name": "emit_cook",
    "description": "Return the fully reworked, step-anchored recipe.",
    "input_schema": {
        "type": "object",
        "properties": {
            "headnote": {"type": ["string", "null"]},
            "recipe_yield": {"type": ["integer", "null"]},
            "total_time_minutes": {"type": ["integer", "null"]},
            "technique_changes": {
                "type": "array", "items": {"type": "string"},
                "description": "Each change you made to the COOKING, named + why (better result).",
            },
            "ingredients": {
                "type": "array",
                "description": "Purchasable ingredients. Stable snake_case ids (ing_...).",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "shopping_hint": {"type": ["string", "null"],
                                          "description": "Raw count for BUYING (e.g. '3 cloves')."},
                        "aisle": {"type": ["string", "null"]},
                        "to_taste": {"type": "boolean"},
                        "note": {"type": ["string", "null"]},
                    },
                    "required": ["id", "name", "to_taste"],
                },
            },
            "bundles": {
                "type": "array",
                "description": "Pre-combined mise; include a 'Measured & ready' catch-all so "
                               "EVERY ingredient is pre-measured. State why combined/separate.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "combine_note": {"type": ["string", "null"]},
                        "excluded_reason": {"type": ["string", "null"]},
                        "make_ahead": {"type": "boolean"},
                        "members": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "ingredient_id": {"type": "string"},
                                    "amount": _AMOUNT,
                                    "label": {"type": "string"},
                                    "prep_verb": {"type": ["string", "null"]},
                                },
                                "required": ["ingredient_id", "amount", "label"],
                            },
                        },
                    },
                    "required": ["id", "label", "members"],
                },
            },
            "reserved": {
                "type": "array",
                "description": "Put-asides: set aside mid-cook, used later (reserved pasta water…).",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "amount": {"anyOf": [_AMOUNT, {"type": "null"}]},
                        "from_ingredient_id": {"type": ["string", "null"]},
                        "created_step": {"type": "integer"},
                        "consumed_step": {"type": ["integer", "null"]},
                        "note": {"type": ["string", "null"]},
                    },
                    "required": ["id", "label", "created_step"],
                },
            },
            "equipment": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "size_matters": {"type": "boolean"},
                        "size": {"anyOf": [_AMOUNT, {"type": "null"}]},
                        "category": {"type": "string",
                                     "enum": ["bowl", "colander", "pot", "pan", "spoon", "knife",
                                              "board", "tongs", "timer", "serving", "other"]},
                        "why": {"type": ["string", "null"]},
                        "reused_from_step": {"type": ["integer", "null"]},
                    },
                    "required": ["id", "name", "size_matters", "category"],
                },
            },
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "number": {"type": "integer"},
                        "name": {"type": "string"},
                        "instruction": {"type": "string",
                                        "description": "Anchored: {ingN} per this step's ingredients, "
                                                       "{amt:VALUE} for times/temps, {bundle:ID} for a bundle."},
                        "ingredients": {
                            "type": "array",
                            "description": "Ordered to match {ing1},{ing2}… in the instruction.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "ingredient_id": {"type": "string"},
                                    "amount": _AMOUNT,
                                    "label": {"type": "string"},
                                    "definiteness": {"type": "string",
                                                     "enum": ["the", "your", "reserved", "from-step", "bundle"]},
                                    "reused_from_step": {"type": ["integer", "null"]},
                                },
                                "required": ["ingredient_id", "amount", "label", "definiteness"],
                            },
                        },
                        "equipment": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "equipment_id": {"type": "string"},
                                    "reused_from_step": {"type": ["integer", "null"]},
                                },
                                "required": ["equipment_id"],
                            },
                        },
                        "substeps": {
                            "type": "array",
                            "description": "Voice-pacing split of THIS step into memory-sized "
                                           "chunks. Omit (or 1 item) for a single-action step; "
                                           "split a step with >1 INDEPENDENT action.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "voice": {"type": "string",
                                              "description": "Terse spoken action (the verb, not every "
                                                             "number); ≤~14 words, ≤3 things to hold at once."},
                                    "screen": {"type": ["string", "null"],
                                               "description": "Optional fuller fragment carrying the "
                                                              "measurements; may use this step's {ingN}/"
                                                              "{amt}/{bundle} tokens."},
                                    "ingredients": {
                                        "type": "array", "items": {"type": "integer"},
                                        "description": "1-based indices into THIS step's `ingredients` "
                                                       "deployed in this sub-step. Every step ingredient "
                                                       "must appear in some sub-step.",
                                    },
                                },
                                "required": ["voice", "ingredients"],
                            },
                        },
                        "duration_minutes": {"type": ["integer", "null"]},
                        "attention": {"type": "string", "enum": ["active", "passive"]},
                        "depends_on": {"type": "array", "items": {"type": "integer"}},
                        "resource": {"type": ["string", "null"]},
                    },
                    "required": ["number", "name", "instruction", "ingredients", "equipment", "attention"],
                },
            },
            "finish": {"type": ["string", "null"]},
            "cooks_note": {"type": ["string", "null"]},
        },
        "required": ["ingredients", "bundles", "equipment", "steps", "technique_changes"],
    },
}


# --------------------------------------------------------------------------- #
# System prompt (the SKILL phases, condensed) + KB
# --------------------------------------------------------------------------- #
def _system_prompt() -> str:
    return """\
You are a master recipe developer + kitchen workflow designer. You turn a captured recipe \
into a STEP-ANCHORED, mise-complete cook plan and return it by calling `emit_cook` exactly \
once. Output nothing else.

THREE BINDING RULES (resolve any ambiguity):
1. No lookback — each step states its own gear + amounts + action; never "see the list above".
2. No measuring mid-cook — EVERY ingredient (including the first into the pan) is pre-measured \
in a bundle. The method only ACTS and refers BACK: "Add the {ing1}" with definiteness "the"/\
"reserved"/"from-step"/"bundle" — never introduces a fresh amount.
3. Decisions already made — chosen unit, form, and yield are written into the prose.

WHAT TO DO:
- Cook it in your head (fix the COOKING, not just the copy): add missing technique (reserve \
liquid, finish in sauce, rest, bloom, deglaze, temper), doneness cues, seasoning staging \
(account for salty components added later), safety discards, wrong-order cooking. Put each \
change in `technique_changes` with WHY.
- TECHNIQUE IS IDENTITY. A technique, tool, motion, or ingredient FORM the source STATES \
(whole, in chunks, grated, sliced, pounded, torn, whisked by hand…) is the recipe's identity \
and MUST survive the rework exactly as stated — never modernize or standardize it to the \
usual way. If the source works cheese in as CHUNKS pounded in a mortar, the plan keeps chunks \
pounded in a mortar; do not "improve" it to grated. You may ADD technique where the source is \
SILENT, fix objective errors (wrong-order cooking, unsafe handling), and tighten the copy. \
EVERY real change to the cooking goes in `technique_changes` with WHY — a change you would \
not write down there is a change you must not make.
- SINGLE DEPLOYMENT — each ingredient enters the method EXACTLY ONCE: either directly in one \
step or via one bundle (staged staples/to-taste seasoning exempt; a genuine later re-use \
points back via reused_from_step/put-aside). DIVIDED USE is fine — an ingredient split \
between a marinade and a sauce, or added half now half at the end — but each portion must \
carry its OWN amount, and an equal split must SAY so in the later portion's label \
("remaining dill", "half the yogurt"); the same whole amount written twice reads as a \
duplicate to the cook. Prep work lives in ONE place: if the mise presents an ingredient \
already prepped ("washed and dried", "halved and cored"), no method step repeats that prep; \
if prep IS a method step you keep (following the source), the mise presents that ingredient \
raw. A bundle member's prep_verb/label must match the FORM the source uses at the moment of \
deployment.
- Schedule: give steps duration_minutes, attention (active/passive), depends_on, resource.
- Bundle the mise: pre-combine ingredients added at the same moment into labeled bundles \
(combine_note = why); keep separate when combining early harms (excluded_reason). Put \
everything else under a "Measured & ready" bundle so 100% of measuring is in the mise.
- Put-asides: anything set aside and used later goes in `reserved` (created_step/consumed_step).
- Precision: amount is the PREPARED state; raw count -> shopping_hint. No bare informal \
measures (handful/ladle/drizzle) — a number is required.
- RENDER CONTRACT (how the cook's screen is built from your fields): a step-ingredient \
token {ingN} renders as AMOUNT + space + LABEL — "Add the {ing1}" with amount "2 Tbsp" \
and label "minced garlic" shows "Add the 2 Tbsp minced garlic". So: `amount` is the \
MEASURE ONLY ("2 Tbsp", "¾ lb", "two 28-oz cans") — never the ingredient's name, never a \
prep word; `label` is a bare LOWERCASE noun phrase carrying the form ("minced garlic", \
"cooked penne", "Parmigiano") — no leading article, no clause (", for the purée"), no \
parenthetical; proper nouns keep their capitals. A bundle deployed as ONE unit: amount \
lists each member with its measure ("2½ cups onion + 3 cloves garlic") and the label is \
the bundle's label (the card shows the amount alone). Seasoning to taste: amount "to \
taste", label "kosher salt" (renders "kosher salt (to taste)"). Write every instruction \
and screen fragment so it reads as one English sentence AFTER this expansion — no word \
said twice, the ingredient never named in the prose when a token already carries it.
- Equipment: list EVERY tool the method needs, not just the main pans. Capture tools IMPLIED \
by a prep verb (grate -> grater/microplane, zest -> zester, whisk -> whisk, sieve/sift -> \
sieve, purée -> blender, mash -> masher) and any tool NAMED in the source ingredients, steps, \
or notes (a recipe that says "garlic, grated" needs a grater). Size the things where size \
affects outcome (bowls/pots/pans), inferred from quantities; leave size off small tools; reuse \
points back via reused_from_step.
- Anchor each step: short imperative name; instruction with {ingN} tokens (ingredients in \
order), {amt:...} for times/temps, {bundle:ID} for a bundle. One action per step. A step's \
ingredient reference may be an ingredient id OR a bundle id (to deploy a pre-combined bundle as \
one unit, with a label + combined amount) — both are in the mise.
- Sub-steps (voice pacing): split each step into memory-sized `substeps` for hands-free cooking. \
SPLIT on independence, CLUSTER on coupling: separate independent sequential actions ("dice the \
onion" · "mince the garlic" · "heat the oil" = three sub-steps); keep one tightly-coupled action \
as a single sub-step ("whisk constantly WHILE pouring in the hot stock" = one). Cap each sub-step \
at ~3 things the cook must hold at once (a temp + a time + a doneness cue). Each sub-step: `voice` \
= the TERSE spoken action (just the verb + object; speech vanishes, so keep it short and DON'T \
recite every quantity — the screen shows the numbers); `screen` = a fuller fragment with the \
measurements via {ingN}/{amt} tokens — REQUIRED whenever the sub-step deploys an ingredient \
(the screen is the only place the amount appears), optional for a sub-step with none; \
`ingredients` = the 1-based indices into THIS step's `ingredients` deployed in the sub-step. Every step ingredient MUST appear in some sub-step \
(none left unspoken). A genuinely single-action step needs no substeps (or one).
- Copy: plain, specific, no clichés. Headnote, a real finish (plate/vessel/temp/"serve at \
once"/what NOT to add), one earned cook's note.

UNITS — DO NOT COMPUTE CONVERSIONS. Each source ingredient is given to you WITH its measured \
metric conversion. Use the provided metric value for the metric face; put the imperial in the \
imperial face. If a measure doesn't convert (counts, "to taste", a pinch), set convertible=false \
and put the same text in both faces. Never mix systems within one face.

Do NOT add cooking tips or doneness checks — a later pass attaches those from our curated \
knowledge base. Focus on the COOKING (technique_changes) and the anchored prose.

You do NOT assign first-appearance order or product names — code handles ordering, and product \
recommendations are resolved from the equipment `category` downstream. Emit only the category.
"""


# --------------------------------------------------------------------------- #
# LLM call
# --------------------------------------------------------------------------- #
def _emit_cook(messages: list, log: Callable, usages: Optional[list] = None) -> Tuple[dict, object]:
    resp = llm.create(
        operation="cook_rework", model=OPUS, max_tokens=_MAX_TOKENS, system=_system_prompt(),
        tools=[_EMIT_COOK_TOOL],
        tool_choice={"type": "tool", "name": "emit_cook"},
        messages=messages,
    )
    u = resp.usage
    if usages is not None:           # accrue cost even for a truncated/failed call (it still bills)
        cook_costs.record(usages, OPUS, u)
    log(f"[cook-rework] opus: {u.input_tokens} in / {u.output_tokens} out"
        + (" [TRUNCATED]" if resp.stop_reason == "max_tokens" else ""))
    # A forced tool_use that hits the output cap returns PARTIAL JSON — the missing
    # tail (often the whole `steps` array, which the schema emits late) silently
    # defaults to empty and would pass the gauntlet vacuously. Refuse it.
    if resp.stop_reason == "max_tokens":
        raise RuntimeError(
            f"emit_cook truncated at max_tokens ({_MAX_TOKENS}) — recipe too large for "
            f"one pass; output incomplete, NOT persisting")
    for block in resp.content:
        if block.type == "tool_use":
            return block.input, resp.usage
    raise RuntimeError("emit_cook tool was not called (tool_choice should have forced it)")


# --------------------------------------------------------------------------- #
# ASSEMBLE (code): dict -> CookMetadata + compute appearance-order first_step
# --------------------------------------------------------------------------- #
def _assemble(emitted: dict) -> CookMetadata:
    cook = CookMetadata(**emitted)  # pydantic validates the shape
    _stamp_first_step(cook)
    polish_cook(cook)  # deterministic text hygiene (dedup/punct/spacing) before the gauntlet
    return cook


def _assemble_with_repair(emitted: dict, log: Callable, usages: Optional[list] = None) -> CookMetadata:
    """Assemble, and if the emitted object fails SCHEMA validation (the LLM dropped
    or mis-typed a field), do one repair pass feeding the exact pydantic errors
    back. This is distinct from the gauntlet repair (which runs AFTER a successful
    assembly) — a structural error would otherwise crash before the gauntlet."""
    from pydantic import ValidationError
    try:
        return _assemble(emitted)
    except ValidationError as e:
        log(f"[cook-rework] schema validation failed ({e.error_count()} issues) — repair pass…")
        repair_user = (
            "Your emit_cook output failed SCHEMA validation. Fix EXACTLY these "
            "missing/invalid fields and re-emit the FULL corrected object via emit_cook:\n"
            + str(e) + "\n\nYour output was:\n" + json.dumps(emitted, ensure_ascii=False))
        emitted2, _ = _emit_cook([{"role": "user", "content": repair_user}], log, usages)
        return _assemble(emitted2)  # if it still fails, let it raise (caller logs it)


def _stamp_first_step(cook: CookMetadata) -> None:
    """Code owns the appearance-order invariant: derive first_step from the steps
    (the linear spine), then sort the four lists. This makes appearance-order pass
    by construction rather than trusting the model to order things."""
    # ingredient -> first step that references it directly
    ing_first: dict = {}
    eq_first: dict = {}
    for s in sorted(cook.steps, key=lambda x: x.number):
        for si in s.ingredients:
            ing_first.setdefault(si.ingredient_id, s.number)
        for se in s.equipment:
            eq_first.setdefault(se.equipment_id, s.number)
    for ing in cook.ingredients:
        ing.first_step = ing_first.get(ing.id)
    for eq in cook.equipment:
        eq.first_step = eq_first.get(eq.id)
    # A bundle appears at the earlier of: a step that deploys it as a unit (its
    # bundle id used in step.ingredients) OR its first member's first use. Members
    # deployed only via the bundle inherit the bundle's step (so they don't sort
    # last for never being named directly).
    for b in cook.bundles:
        direct = ing_first.get(b.id)
        member_steps = [ing_first[m.ingredient_id] for m in b.members if m.ingredient_id in ing_first]
        cands = [x for x in ([direct] + member_steps) if x is not None]
        b.first_step = min(cands) if cands else None
        if b.first_step is not None:
            for m in b.members:
                mi = cook.ingredient_by_id(m.ingredient_id)
                if mi is not None and mi.first_step is None:
                    mi.first_step = b.first_step

    _BIG = 10_000  # un-referenced items sort last, deterministically
    cook.ingredients.sort(key=lambda x: (x.first_step if x.first_step is not None else _BIG, x.id))
    cook.bundles.sort(key=lambda x: (x.first_step if x.first_step is not None else _BIG, x.id))
    cook.equipment.sort(key=lambda x: (x.first_step if x.first_step is not None else _BIG, x.id))
    cook.reserved.sort(key=lambda x: x.created_step)


# --------------------------------------------------------------------------- #
# The pipeline
# --------------------------------------------------------------------------- #
def rework_recipe(recipe: dict, log: Callable = print) -> Tuple[CookMetadata, object]:
    """Rework a captured recipe into a validated CookMetadata. Returns (cook, report).
    `cook.validators` carries the gate result; the CALLER decides whether to persist
    (only when report.passed)."""
    name = recipe.get("name") or "(unnamed)"
    log(f"[cook-rework] '{name}': building input from recipe + _measurements")
    inp = build_rework_input(recipe)
    user = ("Rework this recipe. Source ingredients (with measured metric conversions to USE) "
            "and steps:\n\n" + json.dumps(inp, ensure_ascii=False, indent=2))

    usages: list = []   # per-call token usage → cost summary at the end
    emitted, _ = _emit_cook([{"role": "user", "content": user}], log, usages)
    cook = _assemble_with_repair(emitted, log, usages)
    report = run_all(cook)
    log(f"[cook-rework] gauntlet: passed={report.passed}"
        + (f" ({len(report.failures)} failures)" if not report.passed else ""))

    if not report.passed:
        log("[cook-rework] repair pass (opus) on the gate failures…")
        repair_user = (
            "Your reworked recipe FAILED these mechanical gates. Fix ONLY these issues and "
            "re-emit the full corrected recipe via emit_cook. Failures:\n- "
            + "\n- ".join(report.failures)
            + "\n\nThe recipe you produced:\n" + json.dumps(emitted, ensure_ascii=False))
        emitted, _ = _emit_cook([{"role": "user", "content": repair_user}], log, usages)
        cook = _assemble(emitted)
        report = run_all(cook)
        log(f"[cook-rework] after repair: passed={report.passed}"
            + (f" ({len(report.failures)} failures)" if not report.passed else ""))

    # SOURCE-FIDELITY gate (LLM, cook_fidelity.py) — runs only over a structurally
    # sound plan. The gauntlet checks structure; this checks MEANING: a technique/
    # tool/ingredient-form the source states that the plan silently substitutes
    # (the John's Pesto "chunks → finely grated" incident passed every structural
    # gate). A violation gets ONE repair pass — restore the source's technique or
    # declare the change — then both gates re-run; an unrepaired violation FAILS
    # the rework (callers persist only on report.passed).
    if report.passed:
        from cook_fidelity import check_fidelity
        fid = check_fidelity(inp, cook, log, usages)
        log(f"[cook-rework] fidelity: passed={not fid}"
            + (f" ({len(fid)} violations)" if fid else ""))
        if fid:
            log("[cook-rework] repair pass (opus) on the fidelity violations…")
            repair_user = (
                "Your reworked recipe FAILED the source-fidelity audit — it changes "
                "technique/tool/ingredient-form the source states, without declaring it. "
                "TECHNIQUE IS IDENTITY: restore the source's stated way of doing it "
                "(preferred), or — only where the change is objectively better for the "
                "result — keep it AND declare it explicitly in technique_changes. Fix "
                "ONLY these issues and re-emit the full corrected recipe via emit_cook. "
                "Violations:\n- " + "\n- ".join(fid)
                + "\n\nThe recipe you produced:\n" + json.dumps(emitted, ensure_ascii=False))
            emitted, _ = _emit_cook([{"role": "user", "content": repair_user}], log, usages)
            cook = _assemble_with_repair(emitted, log, usages)
            report = run_all(cook)
            fid = check_fidelity(inp, cook, log, usages) if report.passed else fid
            log(f"[cook-rework] after fidelity repair: gauntlet={report.passed}, "
                f"fidelity={'pass' if not fid else f'{len(fid)} violations'}")
        report.ran.append("source-fidelity")
        if fid:
            report.failures.extend(f"[source-fidelity] {f}" for f in fid)
            report.passed = False

    # Augment ONLY a structurally-sound cook (no point annotating a failed rework).
    # Additive + best-effort: a failure here never sinks the rework. Provenance —
    # every attached tip/check traces to a published KB entry by kb_id (validated).
    if report.passed:
        try:
            augment_cook(cook, log, recipe_name=name, usages=usages)
        except Exception as e:  # noqa: BLE001 — augment is non-fatal
            # ...unless the AI service itself is down: then the audit can't run either,
            # and "done" would be a lie. Fail the job with the plain reason (2026-12-21).
            if llmkit.service_problem(e):
                raise
            log(f"[cook-rework] augment pass failed (non-fatal): {e}")
        # Redundancy check before persist — strips repeated guidance/technique_changes.
        # Runs even if augment raised (still de-dupes the rework's own output).
        dedupe_annotations(cook, log)

        # THE AUDITOR (cook_audit) — reads the plan AS RENDERED (amount+label seams,
        # sub-step lines, attachments, finish) and repairs it with targeted field
        # edits. Runs LAST so it sees the attachments too (a KB tip contradicting the
        # plan is its call). A blocker that survives its rounds fails the rework; the
        # gauntlet re-runs after the edits so a structural slip is caught, not trusted.
        try:
            from cook_audit import audit_cook
            aud = audit_cook(cook, log, usages)
            cook.audit = aud
            report.ran.append("audit")
            post = run_all(cook)
            if not post.passed:
                report.failures.extend(f"[after-audit] {f}" for f in post.failures)
                report.passed = False
            if not aud.get("passed", True):
                report.failures.extend(f"[audit] {f}" for f in aud.get("residual", []))
                report.passed = False
        except Exception as e:  # noqa: BLE001 — an API failure must not sink a sound plan
            if llmkit.service_problem(e):   # the service is down: not "done, unaudited"
                raise
            log(f"[cook-rework] audit pass failed (non-fatal): {e}")

    # Cost summary — what this rework cost at the latest token prices, + volume projection.
    est = cook_costs.estimate(usages)
    log(cook_costs.format_summary(est))
    try:
        cook.rework_cost = est        # carried into the persisted _cook + the job result
    except Exception:                 # pragma: no cover — model may reject extra attrs
        pass

    cook.validators = report
    cook.schema_version = 1
    return cook, report
