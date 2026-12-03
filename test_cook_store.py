"""cook_store: a cook rework kept by address comes back only for the same text."""
import sqlite3

import cook_store

URL = "https://example.com/banana-bread"
RECIPE = {
    "name": "Banana Bread",
    "recipeIngredient": ["3 bananas", "1 cup flour"],
    "recipeInstructions": [{"@type": "HowToStep", "name": None, "text": "Mash the bananas."},
                           {"@type": "HowToStep", "text": "Bake 1 hour."}],
}
COOK = {"steps": [{"id": "s1"}], "rework_prompt_version": "v2", "reworked_at": "2026-12-03"}


def _conn():
    return sqlite3.connect(":memory:")


def test_kept_rework_comes_back_for_the_same_text():
    c = _conn()
    assert cook_store.remember(c, URL, COOK, RECIPE)
    assert cook_store.recall(c, URL, dict(RECIPE)) == COOK


def test_layout_alone_does_not_lose_it():
    c = _conn()
    cook_store.remember(c, URL, COOK, RECIPE)
    relaid = dict(RECIPE, recipeIngredient=["3 bananas ", " 1 cup  flour"],
                  recipeInstructions=[{"@type": "HowToStep", "name": "Mash the bananas.", "text": "Mash the bananas. "},
                                      {"@type": "HowToSection", "itemListElement": [{"text": "Bake 1 hour."}]}])
    assert cook_store.recall(c, URL, relaid) == COOK


def test_changed_text_does_not_get_the_old_rework():
    c = _conn()
    cook_store.remember(c, URL, COOK, RECIPE)
    assert cook_store.recall(c, URL, dict(RECIPE, recipeIngredient=["4 bananas", "1 cup flour"])) is None
    assert cook_store.recall(c, "https://example.com/other", RECIPE) is None


def test_nothing_kept_without_an_address_or_steps():
    c = _conn()
    assert not cook_store.remember(c, "", COOK, RECIPE)
    assert not cook_store.remember(c, URL, {"steps": []}, RECIPE)
    assert cook_store.recall(c, URL, RECIPE) is None
