"""input/pipeline/chefs.py and intake/chef_bios.py: the table, the author link, and the write -> check -> store rule."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from input.pipeline import chefs
from intake import chef_bios as cb


def _conn():
    c = sqlite3.connect(":memory:")
    chefs.ensure_chefs_table(c)
    c.execute("CREATE TABLE dishes (name TEXT PRIMARY KEY, ethnicity TEXT)")
    c.execute("CREATE TABLE master_recipes (id INTEGER PRIMARY KEY, url_normalized TEXT, data TEXT)")
    c.execute("INSERT INTO dishes VALUES ('Fava', 'Greek'), ('Ramen', 'Japanese')")
    rows = [("Argiro", "argiro.gr", "Fava")] * 3 + [("Eli", "mygreekdish.com", "Fava")] * 2 + [
        ("Eli", "youtube.com", "Fava"), ("Ivan", "ramen.jp", "Ramen"), ("https://facebook.com/x", "x.com", "Fava")]
    for i, (author, host, dish) in enumerate(rows):
        c.execute("INSERT INTO master_recipes (data) VALUES (?)", (json.dumps({
            "author": {"name": author}, "_source": {"originalUrl": f"https://www.{host}/r{i}"}, "_master": {"dish": dish}}),))
    return c


def _fake(*answers):
    q = list(answers)
    return lambda **kw: SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=q.pop(0))])


PAGES = [{"url": "https://argiro.gr/about", "text": "Argiro Barbarigou is a chef from Paros." * 20, "image": "https://argiro.gr/a.jpg", "how": "x"}]
BIO = {"about_this_cook": True, "kind": "person", "name_latin": "Argiro Barbarigou", "bio_short": "Chef from Paros",
       "bio": "Argiro Barbarigou is a chef from Paros."}


def test_authors_are_counted_within_an_ethnicity_and_a_web_address_is_not_an_author():
    got = cb.credited_authors(_conn(), "Greek")
    assert [(a["name"], a["count"], a["home_domain"]) for a in got] == [("Argiro", 3, "argiro.gr"), ("Eli", 3, "mygreekdish.com")]


def test_seed_only_adds_and_an_alias_ties_a_recipe_to_its_chef():
    c = _conn()
    assert cb.seed(c, "Greek", 10, log=lambda *_: None) == ["Argiro", "Eli"]
    chefs.upsert_chef(c, "Argiro", display_name="Argiro Barbarigou", aliases=["Αργυρώ Μπαρμπαρίγου"])
    assert cb.seed(c, "Greek", 10, log=lambda *_: None) == []
    assert chefs.get_chef(c, "argiro")["display_name"] == "Argiro Barbarigou"
    assert chefs.chef_for_author(c, "αργυρώ μπαρμπαρίγου")["name"] == "Argiro"
    assert chefs.chef_for_author(c, "Nobody") is None
    with pytest.raises(ValueError):
        chefs.upsert_chef(c, "Argiro", kind="robot")


def test_a_checked_biography_is_stored_with_its_sources_and_the_photo_stays_a_candidate():
    c = _conn()
    cb.seed(c, "Greek", 1, log=lambda *_: None)
    chef = cb.write_bio(c, "Argiro", pages=PAGES, log=lambda *_: None, photo_store=lambda u: "https://ours/chef-photos/a.webp",
                        create=_fake(BIO, {"reasoning": "", "unsupported": [], "wrong_person": False}))
    assert chef["bio_status"] == "ok" and chef["bio_sources"] == ["https://argiro.gr/about"]
    assert chef["display_name"] == "Argiro Barbarigou"
    # the photo is OUR copy, in use at once, and flagged for a look
    assert chef["photo_url"] == "https://ours/chef-photos/a.webp" and chef["photo_original"] == "https://argiro.gr/a.jpg"
    assert chef["photo_confirmed"] == 0 and chefs.list_chefs(c)[0]["photo_to_confirm"] is True
    assert chefs.shown_bio(chef)["photo_url"] == "https://ours/chef-photos/a.webp"
    # rejected: no longer shown, and the same address is not collected again
    chef = chefs.confirm_photo(c, "Argiro", False)
    assert chefs.shown_bio(chef)["photo_url"] == "" and chef["photo_confirmed"] == -1
    assert chefs.set_photo(c, "Argiro", "https://argiro.gr/a.jpg", "x", store=lambda u: "y") is None
    assert chefs.set_photo(c, "Argiro", "https://secure.gravatar.com/avatar/abc", "x", store=lambda u: "y") is None
    assert chefs.set_photo(c, "Argiro", "https://argiro.gr/b.jpg", "x", store=lambda u: "https://ours/b.webp")["photo_confirmed"] == 0


def test_one_unsupported_statement_holds_the_biography_back_and_nothing_is_shown():
    c = _conn()
    cb.seed(c, "Greek", 1, log=lambda *_: None)
    chef = cb.write_bio(c, "Argiro", pages=PAGES, log=lambda *_: None,
                        photo_store=lambda u: None, create=_fake(BIO, {"reasoning": "", "unsupported": ["a chef from Paros"], "wrong_person": False}))
    assert chef["bio_status"] == "needs_review" and chefs.shown_bio(chef)["bio"] == ""


def test_no_page_or_a_page_about_someone_else_writes_nothing():
    c = _conn()
    cb.seed(c, "Greek", 1, log=lambda *_: None)
    assert cb.write_bio(c, "Argiro", pages=[], log=lambda *_: None, create=_fake())["bio_status"] == "no_source"
    other = dict(BIO, about_this_cook=False, bio="", bio_short="")
    chef = cb.write_bio(c, "Argiro", pages=PAGES, log=lambda *_: None, create=_fake(other))
    assert chef["bio_status"] == "no_source" and not chef["bio"]


def test_delete_is_refused_while_recipes_credit_the_cook_and_merge_keeps_every_spelling():
    c = _conn()
    cb.seed(c, "Greek", 10, log=lambda *_: None)
    assert chefs.count_recipes(c, "Eli") == 3 and len(chefs.recipes_for_chef(c, "eli")) == 3
    with pytest.raises(ValueError, match="3 recipes are credited"):
        chefs.delete_chef(c, "Eli")
    chefs.upsert_chef(c, "Eli", aliases=["E. K."], display_name="Eli K.")
    kept = chefs.merge_chef(c, "Eli", "Argiro")
    assert kept["aliases"] == ["Eli", "E. K."] and kept["recipe_count"] == 6
    assert chefs.get_chef(c, "Eli") is None and chefs.chef_for_author(c, "e. k.")["name"] == "Argiro"
    assert chefs.count_recipes(c, "Argiro") == 6
    with pytest.raises(ValueError):
        chefs.merge_chef(c, "Argiro", "argiro")
    chefs.upsert_chef(c, "Nobody")
    chefs.delete_chef(c, "Nobody")
    assert chefs.get_chef(c, "Nobody") is None
