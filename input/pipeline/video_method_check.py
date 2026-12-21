"""The METHOD CHECK for a recipe taken from a video: the method (and, for a
spoken-only video, the ingredients too) composed from the captions.

Before that recipe takes a video seat, a SEPARATE model call reads the captions, the written description
and the extracted recipe side by side and answers five specific questions -
not "is this good", which passes almost everything:

  recipe_lesson      the video is a cook seriously teaching THIS recipe - not
                     comedy, a food-travel piece, a challenge, a review or a
                     meme with a recipe attached. Views say nothing about this:
                     such videos are often the most watched and are useless as
                     a recipe source (curator, 2026-11-24).
  ingredients_used   every main ingredient has an amount from a source and is used
                     in a step at that amount
  cues_present       the heat and waiting steps carry a time, temperature or
                     doneness cue from a source
  complete           the method runs from preparation to the finished dish, in the
                     cook's order, with nothing missing that changes the result
  nothing_invented   no amount, time, temperature or cue that neither source states,
                     however plausible

A SOURCE is the captions or the creator's written description: both count. The
verdict, the five answers and the reason are stamped on the saved row
(`_master.video.method_check`) with this method id.

ONE RULE SET for every video (v3, 2026-12-21). v2 had a second, spoken-only
prompt for lane class `transcript` (every amount must be SAID) and told the
judge the ingredient list was the creator's own. Both premises were often
false - lane classes are sometimes wrong both ways, and the extracted list
mixes the creator's lines with lines from the captions - so judges disagreed:
on 12 videos Opus 4.8 passed amounts nobody said, while others failed fair
recipes whose method was written in the description. v3 checks everything
against both sources and spells out that an unsaid number is invented.

SMALL DIFFERENCES (v4, 2026-12-21, curator). A figure close to the one a
source states - "4-6 minutes" where the cook said 3-5, 180°C for 175°C - is
not invented, and failing the whole video for it threw away good lessons
(Kalamari Psito lost all three). The judge lists each such figure under
`differences` instead of failing nothing_invented; `apply_differences` then
sets the recipe's figure to the source's, and every change is recorded on the
verdict (`corrected`), so the row says exactly what was altered. A figure no
source states, or one far from it, is still a fail.

v5 (2026-12-21, curator): the same for a CUE. A common doneness or texture cue
the cook did not say - "until tender" where the cook said to taste the trahana
for readiness (Trahanas lost its best video for it) - is listed under
`differences` with the cook's own cue, and replaced by it. A cue that changes
what the cook does, or an added step, ingredient or amount, is still a fail.

LIMIT (known, curator decision 2026-11-24): the judge reads the CAPTIONS, not
the video. A number the captions misheard passes the extraction and this check
alike. The verdicts have not yet been compared with a person watching the
videos - see the note in docs/video-recipes-lane.md.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

METHOD_ID = "video_method_check_v5"
MODEL_SETTING = "video_check_model"   # System setting: which model judges the video
CHECKS = ("recipe_lesson", "ingredients_used", "cues_present", "complete", "nothing_invented")
_MAX_TRANSCRIPT_CHARS = 60_000

_TOOL = {
    "name": "report_method_check",
    "description": "Report the result of checking an extracted recipe method against the video's captions.",
    "input_schema": {
        "type": "object",
        "properties": {
            **{k: {"type": "object",
                   "properties": {"ok": {"type": "boolean"},
                                  "note": {"type": "string",
                                           "description": "One short sentence. When ok is false, name the "
                                                          "specific ingredient, step or addition."}},
                   "required": ["ok", "note"]} for k in CHECKS},
            "differences": {
                "type": "array",
                "description": "Each figure in the recipe that is close to, but not the same as, one a "
                               "source states, and each cue the recipe words differently from the cook's own.",
                "items": {"type": "object",
                          "properties": {"ours": {"type": "string",
                                                  "description": "The figure or cue exactly as the recipe writes it, e.g. '4-6 minutes' or 'until tender'."},
                                         "source": {"type": "string",
                                                    "description": "The source's figure written the same way, e.g. '3-5 minutes', or the cook's own cue in "
                                                                   "English, e.g. 'until it tastes soft when you try a spoonful'."}},
                          "required": ["ours", "source"]}},
            "reason": {"type": "string",
                       "description": "One plain sentence a curator can read: why this method passes or fails."},
        },
        "required": [*CHECKS, "reason"],
    },
}

_SYSTEM = (
    "You are checking a recipe that was written from a cooking video. Another model composed the "
    "ingredient list and the method from two sources: the video's CAPTIONS (what was said, often "
    "auto-generated, sometimes in another language; the recipe is in English) and the creator's WRITTEN "
    "DESCRIPTION under the video, which may hold a full recipe, a partial list, or nothing at all. Do not "
    "assume which parts came from which source: check each one. A cook will follow this recipe without "
    "watching the video, so it must stand on its own.\n\n"
    "THE STANDARD. This library holds only the highest-quality recipes, and you are its gatekeeper for "
    "video. Popularity is not evidence of quality: many of the most-watched food videos are "
    "entertainment - jokes and banter, a travelogue through street-food stalls, a challenge, a stunt, a "
    "reaction, a restaurant visit, a meme - and are worthless as a recipe source however many people "
    "watch them. Admitting one damages the integrity of the whole collection.\n\n"
    "THE SOURCES. Both count equally: an ingredient, amount, step, time, temperature or doneness cue is "
    "supported when it is in the captions OR the written description.\n\n"
    "Answer five questions, strictly from the material given:\n"
    "0. recipe_lesson - Is this video a cook deliberately TEACHING this recipe, start to finish, as its "
    "main purpose? Pass when the instruction is the substance of the video: the cook (or the written "
    "description) says what to do, how much, and how to tell it is right. A light, friendly or humorous "
    "manner, a little banter or a tasting at the end is fine when the teaching is sound. Fail when the "
    "cooking is incidental or played for entertainment: a food-travel or street-food piece, eating and "
    "reacting, a challenge or stunt, a review, a short that shows a dish being made without explaining "
    "it, or a method that had to be pieced together from passing remarks.\n"
    "1. ingredients_used - Does every main ingredient in the extracted list have an amount found in a "
    "source, and is each used in some step at that amount? Optional garnishes, and seasonings 'to "
    "taste', may have no amount. Fail if a main ingredient has no amount in either source, never "
    "appears in a step, or a step's amount contradicts the list.\n"
    "2. cues_present - Do the steps that involve heat or waiting (baking, simmering, frying, resting, "
    "chilling) tell the cook how long, how hot, or what to look for, with the cue found in a source? "
    "Steps that need no cue (stir, combine, season) do not count against it. Fail if the main cooking "
    "step has no cue at all.\n"
    "3. complete - Does the method run from preparation to the finished dish, in the order the cook did "
    "it, with no missing stage? Fail if a stage is missing (an ingredient appears already cooked with no "
    "step cooking it; the method stops before the dish is done), or a step is moved so that the result "
    "would change (for example a topping added before the cook said the dish was ready for it).\n"
    "4. nothing_invented - Is every ingredient, amount, time, temperature, heat level and doneness cue "
    "in the recipe found in a source? Ordinary rewording, unit spelling and rounding a stated amount are "
    "fine. Anything neither source states counts as invented EVEN WHEN IT IS PLAUSIBLE or what a cook "
    "would usually do: '1 tsp' of a spice the cook added without measuring, 'until tender', 'medium "
    "heat', '5-10 minutes'. Fail if the recipe states any such thing.\n\n"
    "SMALL DIFFERENCES. A figure that is close to one a source states, close enough that a cook would "
    "get the same result (an overlapping time range, a minute or two either way, a nearby temperature, "
    "a slightly different amount of a seasoning), is not invented: list it under differences, with our "
    "figure exactly as the recipe writes it and the source's figure written the same way, and do not "
    "fail any question for it. A figure no source states, or one far enough from the source to change "
    "the dish, is not a small difference: fail. The same holds for a CUE: when the recipe gives a "
    "common doneness or texture cue the cook did not say (\"until tender\", \"until golden\") where the "
    "cook gave a different sign of the same moment (taste it, look at the colour, a time), list it under "
    "differences with the recipe's words exactly and the cook's own cue in English, and do not fail any "
    "question for it. A cue that would make the cook do something different, or any added step, "
    "ingredient or amount, is not a small difference: fail.\n\n"
    "WHAT IS A DEFECT. Judge invented content strictly (question 4): a stated number nobody said is "
    "always a defect. Judge omissions and order by their effect: fail one that would leave a cook "
    "unable to make the dish or would change the result; do not fail a sound method for brevity, for a "
    "detail the creator's own written steps also leave out, or for a small reordering that changes "
    "nothing. In the reason, say plainly what decided it."
)


def check(recipe: dict, transcript: str, description: str, *,
          create: Optional[Callable[..., Any]] = None, log: Callable[[str], None] = print) -> dict:
    """-> {verdict: 'pass'|'fail'|'error', reason, checks: {name: {ok, note}}, method, model}.
    'error' = the check could not be run (no captions, the call failed, an
    unreadable reply); the caller decides what that means for the seat.
    `create` is llm.create by default (injected in tests)."""
    import llm
    model = llm.model_for(MODEL_SETTING)
    base = {"method": METHOD_ID, "model": model}
    transcript = (transcript or "").strip()
    if not transcript:
        return {**base, "verdict": "error", "reason": "no captions to check the method against", "checks": {}}
    ings, steps = _ingredients(recipe), _steps(recipe)
    if not steps:
        return {**base, "verdict": "fail", "reason": "the extracted recipe has no method steps", "checks": {}}
    user = (
        f"RECIPE NAME: {recipe.get('name') or ''}\n\n"
        "WRITTEN DESCRIPTION UNDER THE VIDEO (the creator's own text):\n"
        f"{(description or '').strip()[:8000] or '(none)'}\n\n"
        "EXTRACTED INGREDIENTS:\n" + "\n".join(f"- {i}" for i in ings) + "\n\n"
        "EXTRACTED METHOD:\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1)) + "\n\n"
        "CAPTIONS (what was said in the video):\n" + transcript[:_MAX_TRANSCRIPT_CHARS]
    )
    try:
        resp = (create or llm.create)(operation="video_method_check", model=model, max_tokens=2500,
                      system=_SYSTEM,
                      tools=[_TOOL], tool_choice={"type": "tool", "name": _TOOL["name"]},
                      messages=[{"role": "user", "content": user}])
        data = next((b.input for b in resp.content if getattr(b, "type", None) == "tool_use"), None)
    except Exception as e:  # noqa: BLE001 - any failure of the call is 'could not be run'
        log(f"[VIDEO-CHECK] call failed: {type(e).__name__}: {str(e)[:160]}")
        return {**base, "verdict": "error", "reason": f"the method check could not be run ({type(e).__name__})",
                "checks": {}}
    if not isinstance(data, dict) or any(not isinstance(data.get(k), dict) for k in CHECKS):
        log(f"[VIDEO-CHECK] unreadable reply (stop={getattr(resp, 'stop_reason', '?')}): "
            f"{json.dumps(data, ensure_ascii=False)[:300] if data is not None else 'no tool call'}")
        return {**base, "verdict": "error", "reason": "the method check gave no readable answer", "checks": {}}
    checks = {k: {"ok": bool(data[k].get("ok")), "note": str(data[k].get("note") or "")[:300]} for k in CHECKS}
    failed = [k for k in CHECKS if not checks[k]["ok"]]
    reason = str(data.get("reason") or "").strip()[:400]
    if failed and not reason:
        reason = checks[failed[0]]["note"]
    diffs = [{"ours": str(d.get("ours") or "").strip()[:80], "source": str(d.get("source") or "").strip()[:80]}
             for d in (data.get("differences") or []) if isinstance(d, dict)]
    diffs = [d for d in diffs if d["ours"] and d["source"] and d["ours"] != d["source"]]
    return {**base, "verdict": "fail" if failed else "pass", "reason": reason, "checks": checks,
            "failed": failed, "differences": diffs}


def apply_differences(recipe: dict, verdict: dict) -> list[dict]:
    """On a pass, set each small difference in `recipe` to the source's figure,
    in place, and record what changed on `verdict["corrected"]`. A figure that
    cannot be found exactly once in the recipe is left alone and stays listed
    only under differences. -> the corrections made."""
    if verdict.get("verdict") != "pass":
        return []
    holders = _text_holders(recipe)
    done = []
    for d in verdict.get("differences") or []:
        hits = [(h, k) for h, k in holders if d["ours"] in str(h[k])]
        if len(hits) == 1 and str(hits[0][0][hits[0][1]]).count(d["ours"]) == 1:
            h, k = hits[0]
            h[k] = str(h[k]).replace(d["ours"], d["source"])
            done.append(d)
    if done:
        verdict["corrected"] = done
    return done


def _text_holders(recipe: dict) -> list[tuple]:
    """(container, key) for every ingredient and step text, so a figure can be
    replaced where it is written."""
    out = []
    ings = recipe.get("recipeIngredient") or []
    for n, i in enumerate(ings):
        if isinstance(i, dict):
            out += [(i, k) for k in ("text",) if isinstance(i.get(k), str)]
        elif isinstance(i, str):
            out.append((ings, n))
    steps = recipe.get("recipeInstructions") or []
    for n, s in enumerate(steps):
        if isinstance(s, dict) and s.get("itemListElement"):
            items = s["itemListElement"]
            for m, x in enumerate(items):
                out.append((x, "text") if isinstance(x, dict) and isinstance(x.get("text"), str) else (items, m))
        elif isinstance(s, dict) and isinstance(s.get("text"), str):
            out.append((s, "text"))
        elif isinstance(s, str):
            out.append((steps, n))
    return out


def _ingredients(recipe: dict) -> list[str]:
    out = []
    for i in recipe.get("recipeIngredient") or []:
        if isinstance(i, dict):
            out.append(str(i.get("text") or i.get("name") or json.dumps(i, ensure_ascii=False)))
        elif i:
            out.append(str(i))
    return out


def _steps(recipe: dict) -> list[str]:
    out = []
    for s in recipe.get("recipeInstructions") or []:
        if isinstance(s, dict) and s.get("itemListElement"):
            out += [(x.get("text") if isinstance(x, dict) else str(x)) for x in s["itemListElement"]]
        else:
            out.append(s.get("text") if isinstance(s, dict) else str(s))
    return [s for s in out if s]
