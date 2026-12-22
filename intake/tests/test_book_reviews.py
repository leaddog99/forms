"""intake/book_reviews.py: the leak guard, and the write -> check -> rewrite -> store loop with a fake model."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from intake import book_reviews as br


@pytest.fixture(autouse=True)
def _sqlite_backend(monkeypatch):
    """These tests build an in-memory SQLite database, so the code under test
    must pick its SQLite statements (db.sql), whatever the app's .env says."""
    monkeypatch.setenv("DB_BACKEND", "sqlite")


@pytest.mark.parametrize("text", [
    "Uses 2 eggs in the sauce.",
    "The béchamel is set with two whole eggs.",
    "A full cup of beef stock deepens the sauce.",
    "Mushrooms, a half-pound of them, stretch the meat.",
    "Ready in about seventy minutes.",                      # caught as a model matter, not here; see below
    "Baked for two hours until set.",
    "Three cloves of garlic go into the dip.",
    "Bake at 180 degrees.",
])
def test_leak_guard_catches_amounts(text):
    if "seventy" in text:
        assert br.leak(text) is None          # number words above twelve are left to the checker
    else:
        assert br.leak(text) is not None


@pytest.mark.parametrize("text", [
    "The eggplant is roasted rather than fried, and the sauce is built on olive oil.",
    "A pinch of cinnamon would not be missed; the lamb carries the dish.",
    "Best made a day ahead so the flavours settle.",
    "Built in two layers under a yolk-only béchamel.",
    "A generous hand with garlic and a long, slow simmer.",
    "One of the few versions here that skips the potato.",
    "A second sauce of capers goes over the top.",
])
def test_leak_guard_leaves_ordinary_prose(text):
    assert br.leak(text) is None


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE dishes (name TEXT PRIMARY KEY, display_name TEXT, description TEXT, story TEXT, cook_notes TEXT, identity_card TEXT, origin_region TEXT)")
    # dish_key as the real table has it: generated from the document's _master.dish.
    c.execute("CREATE TABLE master_recipes (id INTEGER PRIMARY KEY, url_normalized TEXT, data TEXT, "
              "dish_key TEXT GENERATED ALWAYS AS (json_extract(data, '$._master.dish')) VIRTUAL)")
    c.execute("INSERT INTO dishes VALUES ('Fava', 'Greek Yellow Split Pea Dip (Fava)', 'Fava: a dip.', NULL, '{\"tips\": [\"Skim the foam.\"]}', '{\"technique\": \"Peas simmered and mashed.\"}', 'Santorini')")
    for i, (title, author) in enumerate([("Fava A", "Cook A"), ("Fava B", ""), ("Fava C", "Cook C")], 1):
        c.execute("INSERT INTO master_recipes (url_normalized, data) VALUES (?, ?)", (f"https://s{i}.com/fava", json.dumps({
            "name": title, "author": {"name": author} if author else None, "totalTime": "55m",
            "recipeIngredient": ["500 g yellow split peas", "1 onion", "olive oil"],
            "recipeInstructions": [{"text": "Rinse the peas."}, {"text": f"Simmer until soft, variant {i}."}],
            "equipment": [{"name": "Food Mill", "product_class": "Food Mills"}, {"name": "Bowl", "product_class": ""}],
            "_source": {"originalUrl": f"https://www.s{i}.com/fava"},
            "_master": {"dish": "Fava", "kind": "top", "rank": i, "exceptionalism": {"grade": "A"}}})))
    # a video row and a recipe with no method are not reviewed
    c.execute("INSERT INTO master_recipes (url_normalized, data) VALUES ('https://youtube.com/x', ?)", (json.dumps({
        "name": "Video", "recipeIngredient": ["x"], "recipeInstructions": [{"text": "y"}],
        "_master": {"dish": "Fava", "kind": "video", "rank": 1}}),))
    return c


def _fake(write_rounds, check_rounds, calls):
    """A stand-in for llm.create: hands out the queued tool inputs in order."""
    def create(*, operation, **kw):
        body = kw["messages"][0]["content"]
        if isinstance(body, list):
            body = "\n\n".join(b["text"] for b in body)
        calls.append((operation, body))
        q = write_rounds if operation in ("book_review_write", "book_review_repair") else check_rounds
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=q.pop(0))])
    return create


def _entry(n, summary="Peas simmered soft and beaten smooth with olive oil."):
    return {"number": n, "summary": summary, "tradition": "Traditional throughout.", "why_changed": "",
            "our_notes": "Follows our note on skimming.", "wobbles": "", "analytics": "Rated 4.6 from 805.", "sets_apart": "Finished with raw onion.",
            "key_tools": [{"class_name": "food mills", "from_recipe": "Food Mill", "why": "Gives the milled texture."},
                          {"class_name": "Dried Oregano", "from_recipe": "saffron", "why": "Not in this recipe."},
                          {"class_name": "Laser Cutters", "from_recipe": "olive oil", "why": "Not in our catalog."},
                          {"class_name": "Olive Oil", "from_recipe": "olive oil", "why": "A good one matters raw."}],
            "best_for": "A make-ahead meze.", "hint": "Skim the foam as the peas come up."}


def _ok(n):
    return {"number": n, "reasoning": "", "wrong_statement": False, "reads_as_method": False, "apart_claim_false": False, "best_for_wrong": False, "hint_not_from_recipe": False, "note": ""}


def test_only_web_recipes_with_a_method_are_reviewed():
    c = _conn()
    got = br.recipes_for_dish(c, "Fava")
    assert [r["title"] for r in got] == ["Fava A", "Fava B", "Fava C"]
    assert got[1]["author"] == "" and got[1]["site"] == "s2.com" and got[0]["source_url"] == "https://www.s1.com/fava"


def test_a_number_is_mended_alone_and_a_factual_failure_is_rewritten_once_then_held():
    c = _conn()
    calls = []
    bad = dict(_ok(2), wrong_statement=True, note="'finished with raw onion' is not in recipe 2")
    create = _fake(
        write_rounds=[{"entries": [_entry(1), _entry(2), _entry(3, summary="Uses 3 onions.")]},      # 3 leaks a number
                      {"repairs": [{"number": 3, "text": "Uses plenty of onion."}]},                # mended alone
                      {"entries": [_entry(2, summary="Rewritten two.")]}],
        check_rounds=[{"checks": [_ok(1), bad, _ok(3)]},
                      {"checks": [dict(bad, number=2)]}],
        calls=calls)
    out = br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert out == {"dish": "Fava", "recipes": 3, "written": 3, "ok": 2, "needs_review": 1, "skipped": 0}
    assert [op for op, _ in calls][:5] == ["book_review_write", "book_review_repair", "book_review_check",
                                       "book_review_write", "book_review_check"]
    assert "RECIPE" not in calls[1][1] and "Uses 3 onions." in calls[1][1]       # the repair sees one field, no recipes
    assert "RECIPE 2: 'finished with raw onion'" in calls[3][1] and "EARLIER ENTRY FOR RECIPE 2" in calls[3][1]
    shown = br.reviews_for_dish(c, "Fava")
    assert set(shown) == {"https://s1.com/fava", "https://s3.com/fava"}
    assert shown["https://s3.com/fava"]["summary"] == "Uses plenty of onion."
    held = br.reviews_for_dish(c, "Fava", shown_only=False)["https://s2.com/fava"]
    assert held["status"] == "needs_review" and json.loads(held["check_json"])["rewritten"] == 1


def test_a_one_field_fault_takes_only_that_field_from_the_rewrite():
    old = {f: f"old {f}" for f in br.STORED}
    new = {f: f"new {f}" for f in br.STORED}
    got = br._merge_rewrite(old, new, ["notes_wrong"])
    assert got["our_notes"] == "new our_notes" and got["summary"] == "old summary"
    assert br._merge_rewrite(old, new, ["notes_wrong", "wrong_statement"]) == new


def test_a_timed_out_call_is_tried_once_more():
    class APITimeoutError(Exception):
        pass
    tries = []
    def create(**kw):
        tries.append(kw["timeout"])
        if len(tries) == 1:
            raise APITimeoutError("slow")
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"x": 1})])
    assert br._call(create, operation="t") == {"x": 1} and tries == [br._TIMEOUT, br._TIMEOUT]


def test_a_second_run_leaves_passed_reviews_alone_and_retries_the_held_one():
    c = _conn()
    calls = []
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}, {"entries": []}],
                   [{"checks": [_ok(1), dict(_ok(2), apart_claim_false=True, note="two others do it"), _ok(3)]}], calls)
    out = br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert out["ok"] == 2 and out["needs_review"] == 1
    calls2 = []
    create2 = _fake([{"entries": [_entry(2, summary="Second try.")]}], [{"checks": [_ok(2)]}], calls2)
    out2 = br.review_dish(c, "Fava", create=create2, log=lambda *_: None)
    assert out2["skipped"] == 2 and out2["written"] == 1 and out2["ok"] == 1
    assert "WRITE ENTRIES ONLY FOR THESE RECIPES" in calls2[0][1] and "RECIPE 1: Fava A" in calls2[0][1]   # all shown, one asked
    assert len(br.reviews_for_dish(c, "Fava")) == 3


def test_an_unanswered_check_holds_the_entry_back():
    c = _conn()
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}, {"entries": []}],
                   [{"checks": [_ok(1), _ok(3)]}], [])
    out = br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert out["ok"] == 2 and out["needs_review"] == 1


def test_export_shows_passed_reviews_with_a_link_and_counts_the_rest():
    c = _conn()
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}, {"entries": []}],
                   [{"checks": [_ok(1), dict(_ok(2), wrong_statement=True, note="x"), _ok(3)]}], [])
    br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    md = br.export_markdown(c, ["Fava"], "Greek appetizers")
    assert "## Greek Yellow Split Pea Dip (Fava)" in md and "### [Fava A](https://www.s1.com/fava)" in md
    assert "*Cook A, s1.com*" in md and "grade" not in md and "Fava B" not in md
    assert "2 reviews shown. 1 written but held back" in md


def test_a_number_inside_the_cooks_or_sites_name_is_not_a_leak():
    assert br.leak("Sylia's version from 30 days of Greek food adds carrot.", ("Sylia", "30 Days of Greek Food")) is None
    assert br.leak("From 30 days of Greek food, with 2 carrots.", ("30 Days of Greek Food",)) is not None


def test_style_guard_only_refuses_gross_length():
    e = _entry(1)
    assert br.style_fault(e) is None
    assert br.style_fault(dict(e, summary=" ".join(["word"] * 60))) is None
    assert "summary" in br.style_fault(dict(e, summary=" ".join(["word"] * 120)))
    assert br.style_fault(dict(e, sets_apart="The only version here with capers.")) is None   # the checker's call


def test_the_writer_and_checker_are_given_the_dish_reference():
    c = _conn()
    ref = br.dish_reference(c, "Fava")
    assert "TRADITIONAL TECHNIQUE: Peas simmered and mashed." in ref and "OUR NOTES, tips: Skim the foam." in ref
    calls = []
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}], [{"checks": [_ok(1), _ok(2), _ok(3)]}], calls)
    br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert all("OUR NOTES, tips: Skim the foam." in body for _, body in calls)
    row = br.reviews_for_dish(c, "Fava")["https://s1.com/fava"]
    assert row["tradition"] == "Traditional throughout." and row["our_notes"] == "Follows our note on skimming."
    md = br.export_markdown(c, ["Fava"], "x")
    assert "**Against tradition.** Traditional throughout." in md and "**Against our notes.**" in md


def test_a_web_address_is_not_an_author():
    assert br._author({"author": {"name": "https://www.facebook.com/LarderLove"}}) == ""
    assert br._author({"author": [{"name": "Eli K."}]}) == "Eli K."


def test_the_checker_is_shown_every_claim_for_the_dish():
    c = _conn()
    calls = []
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}], [{"checks": [_ok(1), _ok(2), _ok(3)]}], calls)
    br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert "ALL SETS-APART CLAIMS" in calls[1][1] and "- recipe 3: Finished with raw onion." in calls[1][1]


def test_a_recipe_with_no_tip_of_its_own_gets_no_hint_and_the_dish_carries_our_notes():
    c = _conn()
    e2 = dict(_entry(2), hint="")
    create = _fake([{"entries": [_entry(1), e2, _entry(3)]}], [{"checks": [_ok(1), _ok(2), _ok(3)]}], [])
    out = br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    assert out["ok"] == 3
    md = br.export_markdown(c, ["Fava"], "x")
    assert "**Our cooking notes for this dish**" in md and "- **Tips.** Skim the foam." in md
    assert md.count("**The cook's tip.**") == 2


def test_only_tools_the_recipe_lists_are_kept_and_our_catalog_names_the_pick():
    c = _conn()
    c.execute("CREATE TABLE products (product_class TEXT, brand TEXT, name TEXT, rank_score REAL, realrank_score REAL)")
    c.execute("CREATE TABLE product_classes (name TEXT, family TEXT)")
    c.executemany("INSERT INTO product_classes VALUES (?,?)", [("Food Mills", "equipment"), ("Dried Oregano", "gourmet"),
                                                               ("Olive Oil", "gourmet"), ("Greek Cookbooks", "books")])
    c.executemany("INSERT INTO products VALUES (?,?,?,?,?)", [("Food Mills", "Acme", "Mill 2", None, 40), ("Food Mills", "Oxo", "Good Mill", None, 90)])
    create = _fake([{"entries": [_entry(1), _entry(2), _entry(3)]}], [{"checks": [_ok(1), _ok(2), _ok(3)]}], [])
    br.review_dish(c, "Fava", create=create, log=lambda *_: None)
    row = br.reviews_for_dish(c, "Fava")["https://s1.com/fava"]
    # kept: in our catalog AND called for by the recipe (equipment or ingredient); the rest dropped
    assert [(k["name"], k["family"], k["from_recipe"]) for k in json.loads(row["key_tools"])] == [
        ("Food Mills", "equipment", "Food Mill"), ("Olive Oil", "gourmet", "olive oil")]
    md = br.export_markdown(c, ["Fava"], "x")
    assert "**What you may need.** *Food Mills:* Gives the milled texture. Our pick: Oxo Good Mill. *Olive Oil:* A good one matters raw." in md


def test_the_numbers_are_given_in_plain_words_and_missing_is_not_zero():
    got = br._numbers({"aggregateRating": {"ratingValue": 4.6, "reviewCount": 805},
                       "review": [{"reviewRating": {"ratingValue": "5"}}, {"reviewRating": {"ratingValue": "1"}}, {}],
                       "_master": {"rank": 2, "exceptionalism": {"grade": "A-", "score": 91.2}},
                       "_scoring": {"pageAuthority": 57, "domainAuthority": 95, "ouScore": -3.25, "ouPercentile": 40}}, 15)
    text = " | ".join(got)
    assert "4.6 out of 5 from 805 ratings" in text and "SAMPLE of 2" in text and "5-star: 1, 1-star: 1" in text
    assert "grade" not in text.lower() and "2 of the 15 versions" in text
    assert "this page 57, its whole site 95" in text and "3.2 points below" in text
    assert "none captured" in br._numbers({"aggregateRating": {"ratingValue": 0, "reviewCount": 0}}, 3)[0]


def test_a_trial_reviews_only_the_ranks_asked_for_and_figures_do_not_trip_the_amount_guard():
    c = _conn()
    calls = []
    create = _fake([{"entries": [_entry(2)]}], [{"checks": [_ok(2)]}], calls)
    out = br.review_dish(c, "Fava", only={2}, create=create, log=lambda *_: None)
    assert out["written"] == 1 and out["ok"] == 1 and out["skipped"] == 2
    assert "THE NUMBERS WE HOLD" in calls[0][1]
