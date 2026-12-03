"""recipe_carry: what a refresh deletes or overwrites comes back on the re-save."""
import json
import sqlite3

from input.pipeline import recipe_carry as rc

URL = "https://example.com/pasty"
SOURCE = {"name": "Pasty", "recipeIngredient": ["1 lb beef"],
          "recipeInstructions": [{"@type": "HowToStep", "text": "Bake."}]}


def _conn(cache_at="2026-07-01T00:00:00+00:00"):
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE llm_extract_cache (url_normalized TEXT, recipe_json TEXT, created_at TEXT)")
    c.execute("INSERT INTO llm_extract_cache VALUES (?, ?, ?)", (URL, json.dumps(SOURCE), cache_at))
    return c


def _row(**extra):
    return dict(SOURCE, **extra)


EDITED = _row(notes="Q: what to serve? A: on its own.",
              classification={"story": "A miner's lunch."}, editorial={"opinion": "Sturdy."})


def test_story_editorial_and_edits_come_back_when_the_source_is_unchanged():
    c = _conn()
    assert rc.park(c, URL, EDITED, "2026-09-01T00:00:00+00:00")
    fresh = json.loads(json.dumps(SOURCE))            # what the refresh re-saves from the cache
    notes = rc.merge(c, URL, fresh)
    assert fresh["classification"]["story"] == "A miner's lunch."
    assert fresh["editorial"] == {"opinion": "Sturdy."}
    assert fresh["notes"] == EDITED["notes"]
    assert any("wording" in n for n in notes)


def test_edits_are_not_laid_over_a_changed_publisher_recipe():
    c = _conn()
    rc.park(c, URL, EDITED, "2026-09-01T00:00:00+00:00")
    changed = _row(recipeIngredient=["2 lb beef"])
    notes = rc.merge(c, URL, changed)
    assert changed["recipeIngredient"] == ["2 lb beef"] and "notes" not in changed
    assert changed["classification"]["story"] == "A miner's lunch."   # the story still returns
    assert any("NOT" in n for n in notes)


def test_a_cache_newer_than_the_row_means_the_difference_is_the_publishers():
    c = _conn(cache_at="2026-10-01T00:00:00+00:00")
    rc.park(c, URL, _row(notes="old extract text"), "2026-09-01T00:00:00+00:00")
    fresh = json.loads(json.dumps(SOURCE))
    rc.merge(c, URL, fresh)
    assert "notes" not in fresh                       # nothing was parked to lay back


def test_a_story_already_on_the_new_save_is_kept():
    c = _conn()
    rc.park(c, URL, EDITED, "2026-09-01T00:00:00+00:00")
    fresh = dict(SOURCE, classification={"story": "New story."})
    rc.merge(c, URL, fresh)
    assert fresh["classification"]["story"] == "New story."


def test_nothing_parked_for_a_plain_row_and_an_entry_is_used_once():
    c = _conn()
    assert not rc.park(c, URL, dict(SOURCE), "2026-09-01T00:00:00+00:00")
    rc.park(c, URL, EDITED, "2026-09-01T00:00:00+00:00")
    rc.forget(c, URL)
    fresh = json.loads(json.dumps(SOURCE))
    assert rc.merge(c, URL, fresh) == [] and "editorial" not in fresh
