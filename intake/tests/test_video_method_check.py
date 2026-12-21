"""The video method check's own logic (the model call is faked)."""
from types import SimpleNamespace

from input.pipeline import video_method_check as vmc

RECIPE = {"name": "Sweet Potato Casserole",
          "recipeIngredient": ["3 lb sweet potatoes", "1/2 cup butter"],
          "recipeInstructions": [{"@type": "HowToStep", "text": "Boil the potatoes 20 minutes."},
                                 {"@type": "HowToStep", "text": "Mash with the butter and bake at 350°F for 30 minutes."}]}


def _reply(**over):
    data = {k: {"ok": True, "note": "fine"} for k in vmc.CHECKS}
    data["reason"] = "sound"
    data.update(over)
    return lambda **_kw: SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=data)],
                                         stop_reason="tool_use")


def test_all_five_yes_is_a_pass():
    r = vmc.check(RECIPE, "boil the potatoes about twenty minutes", "3 lb sweet potatoes", create=_reply())
    assert r["verdict"] == "pass" and r["failed"] == [] and r["method"] == vmc.METHOD_ID
    assert set(r["checks"]) == set(vmc.CHECKS) and "recipe_lesson" in vmc.CHECKS


def test_one_no_is_a_fail_and_names_it():
    r = vmc.check(RECIPE, "so we went to this street stall", "",
                  create=_reply(recipe_lesson={"ok": False, "note": "a street-food travelogue"}, reason=""))
    assert r["verdict"] == "fail" and r["failed"] == ["recipe_lesson"]
    assert r["reason"] == "a street-food travelogue"          # falls back to the failed check's note


def test_no_captions_and_bad_replies_are_errors_not_passes():
    assert vmc.check(RECIPE, "", "", create=_reply())["verdict"] == "error"
    boom = lambda **_kw: (_ for _ in ()).throw(RuntimeError("down"))        # noqa: E731
    assert vmc.check(RECIPE, "words", "", create=boom, log=lambda *_: None)["verdict"] == "error"
    half = lambda **_kw: SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"reason": "x"})],  # noqa: E731
                                         stop_reason="max_tokens")
    assert vmc.check(RECIPE, "words", "", create=half, log=lambda *_: None)["verdict"] == "error"


def test_a_recipe_with_no_steps_fails_without_a_call():
    called = []
    r = vmc.check({"name": "x", "recipeIngredient": ["a"]}, "words", "", create=lambda **k: called.append(1))
    assert r["verdict"] == "fail" and not called


def test_a_small_difference_passes_and_is_set_to_the_source():
    recipe = {"name": "Kalamari", "recipeIngredient": ["1 kg squid"],
              "recipeInstructions": [{"@type": "HowToStep", "text": "Grill 4-6 minutes a side."}]}
    r = vmc.check(recipe, "grill it three to five minutes", "",
                  create=_reply(differences=[{"ours": "4-6 minutes", "source": "3-5 minutes"}]))
    assert r["verdict"] == "pass"
    assert vmc.apply_differences(recipe, r) == [{"ours": "4-6 minutes", "source": "3-5 minutes"}]
    assert recipe["recipeInstructions"][0]["text"] == "Grill 3-5 minutes a side."
    assert r["corrected"] == r["differences"]


def test_a_figure_not_found_once_is_left_alone():
    recipe = {"name": "x", "recipeIngredient": ["2 minutes"],
              "recipeInstructions": ["Rest 2 minutes."]}
    r = vmc.check(recipe, "words", "", create=_reply(differences=[{"ours": "2 minutes", "source": "3 minutes"}]))
    assert vmc.apply_differences(recipe, r) == [] and "corrected" not in r
    assert recipe["recipeInstructions"] == ["Rest 2 minutes."]


def test_a_fail_is_never_corrected():
    recipe = dict(RECIPE, recipeInstructions=["Boil 20 minutes."])
    r = vmc.check(recipe, "words", "", create=_reply(complete={"ok": False, "note": "stops early"},
                                                       differences=[{"ours": "20 minutes", "source": "25 minutes"}]))
    assert r["verdict"] == "fail" and vmc.apply_differences(recipe, r) == []


def test_a_cue_difference_is_replaced_by_the_cooks_own_cue():
    recipe = {"recipeIngredient": ["1 cup trahana"],
              "recipeInstructions": [{"text": "Simmer until tender, about 10 minutes."}]}
    r = vmc.check(recipe, "words", "", create=_reply(
        differences=[{"ours": "until tender", "source": "until it tastes soft"}]))
    assert vmc.apply_differences(recipe, r) and r["method"] == "video_method_check_v5"
    assert recipe["recipeInstructions"][0]["text"] == "Simmer until it tastes soft, about 10 minutes."
