"""input/pipeline/places.py: the controlled place list and the dish links."""
import sqlite3

import pytest

from input.pipeline import places


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE dishes (name TEXT PRIMARY KEY COLLATE NOCASE, display_name TEXT, chapter TEXT)")
    for n, d, ch in [("Kontosouvli", "Greek Spit-Roasted Pork (Kontosouvli)", "Meat"),
                     ("Kreatopita", None, "Savory Pastry"), ("Dakos", None, "Salads"),
                     ("Moussaka", None, "Casseroles")]:
        c.execute("INSERT INTO dishes VALUES (?,?,?)", (n, d, ch))
    places.upsert_place(c, key="gr", name="Greece", kind="country")
    places.upsert_place(c, key="gr-epirus", name="Epirus", kind="region", parent_key="gr")
    places.upsert_place(c, key="gr-epirus-metsovo", name="Metsovo", kind="locality", parent_key="gr-epirus")
    places.upsert_place(c, key="gr-ionian", name="Ionian Islands", kind="region", parent_key="gr")
    places.upsert_place(c, key="gr-crete", name="Crete", kind="region", parent_key="gr")
    return c


def test_levels_must_fit(conn):
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="x", name="Nowhere", kind="region", parent_key="missing")
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="x", name="Sub", kind="region", parent_key="gr-epirus")   # region under region
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="x", name="Greece 2", kind="country", parent_key="gr")
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="x", name="Village", kind="village", parent_key="gr")


def test_one_spelling_per_parent(conn):
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="gr-ipiros", name="epirus", kind="region", parent_key="gr")
    # the same key may be updated in place
    p = places.upsert_place(conn, key="gr-epirus", name="Epirus", kind="region", parent_key="gr",
                            also_known=["Ipiros", "Ήπειρος"])
    assert p["also_known"] == ["Ipiros", "Ήπειρος"]


def test_path_and_descendants(conn):
    assert places.path_name(conn, "gr-epirus-metsovo") == "Metsovo, Epirus, Greece"
    assert set(places.descendants(conn, "gr-epirus")) == {"gr-epirus", "gr-epirus-metsovo"}
    assert "gr-crete" in places.descendants(conn, "gr")


def test_a_dish_can_belong_to_two_places(conn):
    places.link_dish(conn, "Kreatopita", "gr-epirus", role="signature", basis="articles",
                     evidence="named by 8 of 37 articles")
    places.link_dish(conn, "Kreatopita", "gr-ionian", role="origin", basis="model")
    got = places.places_for_dish(conn, "Kreatopita")
    assert {p["place_key"] for p in got} == {"gr-epirus", "gr-ionian"}
    assert all(p["confirmed"] is False for p in got)           # neither is the curator's


def test_curator_links_are_confirmed_and_others_are_proposals(conn):
    assert places.link_dish(conn, "Dakos", "gr-crete")["confirmed"] is True
    assert places.link_dish(conn, "Moussaka", "gr", basis="model")["confirmed"] is False
    # the curator linking a dish already proposed here ACCEPTS it: one row, and
    # what the proposal rested on is kept
    places.link_dish(conn, "Kreatopita", "gr-epirus", role="signature", basis="articles", evidence="8 of 37", note="n")
    places.link_dish(conn, "Kreatopita", "gr-epirus", role="origin", basis="curator")
    got = places.places_for_dish(conn, "Kreatopita")
    assert len(got) == 1 and got[0]["confirmed"] is True and got[0]["role"] == "origin"
    assert got[0]["basis"] == "articles" and got[0]["evidence"] == "8 of 37" and got[0]["note"] == "n"
    # ... unless the curator states their own reason
    places.link_dish(conn, "Kreatopita", "gr-epirus", basis="curator", evidence="my grandmother's")
    got = places.places_for_dish(conn, "Kreatopita")[0]
    assert got["basis"] == "curator" and got["evidence"] == "my grandmother's"


def test_dish_names_ignore_case_everywhere(conn):
    places.link_dish(conn, "Dakos", "gr-crete")
    places.link_dish(conn, "Dakos", "gr", role="also")
    assert len(places.places_for_dish(conn, "dakos")) == 2
    assert places.unlink_dish(conn, "DAKOS", "gr") is True
    assert places.unlink_all_for_dish(conn, "dakos") == 1
    assert places.places_for_dish(conn, "Dakos") == []


def test_a_link_can_be_removed_after_its_dish_is_gone(conn):
    places.link_dish(conn, "Dakos", "gr-crete")
    conn.execute("DELETE FROM dishes WHERE name = 'Dakos'")
    assert places.unlink_dish(conn, "dakos", "gr-crete") is True
    assert places.delete_place(conn, "gr-crete") is True


def test_ensure_does_not_commit_the_callers_work(conn):
    conn.commit()
    conn.execute("INSERT INTO dishes VALUES ('Temp', NULL, NULL)")
    places.ensure_places_tables(conn)                       # tables exist: must not commit
    places.unlink_all_for_dish(conn, "Temp", commit=False)
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM dishes WHERE name = 'Temp'").fetchone()[0] == 0


def test_a_place_holding_others_cannot_change_to_a_level_they_do_not_fit(conn):
    with pytest.raises(ValueError, match="Metsovo"):
        places.upsert_place(conn, key="gr-epirus", name="Epirus", kind="locality", parent_key="gr")
    assert places.get_place(conn, "gr-epirus")["kind"] == "region"
    # with nothing inside it, the change is allowed
    places.upsert_place(conn, key="gr-crete", name="Crete", kind="locality", parent_key="gr")
    assert places.get_place(conn, "gr-crete")["kind"] == "locality"


def test_one_spelling_holds_for_greek_letters_too(conn):
    places.upsert_place(conn, key="gr-x1", name="Ήπειρος", kind="region", parent_key="gr")
    with pytest.raises(ValueError):
        places.upsert_place(conn, key="gr-x2", name="ήπειρος", kind="region", parent_key="gr")


def test_merge_when_both_links_are_accepted_keeps_the_targets(conn):
    places.upsert_place(conn, key="gr-ipiros", name="Ipiros", kind="region", parent_key="gr")
    places.link_dish(conn, "Dakos", "gr-ipiros", role="also", evidence="source")
    places.link_dish(conn, "Dakos", "gr-epirus", role="origin", evidence="target")
    out = places.merge_place(conn, "gr-ipiros", "gr-epirus")
    assert out["duplicate_links_dropped"] == 1
    got = places.places_for_dish(conn, "Dakos")
    assert len(got) == 1 and got[0]["evidence"] == "target" and got[0]["role"] == "origin"


def test_confirmed_only(conn):
    places.link_dish(conn, "Dakos", "gr-crete")
    places.link_dish(conn, "Moussaka", "gr-crete", basis="model")
    assert [d["dish"] for d in places.dishes_for_place(conn, "gr-crete", confirmed_only=True)] == ["Dakos"]
    assert len(places.dishes_for_place(conn, "gr-crete")) == 2


def test_locality_rolls_up_to_region_and_country(conn):
    places.link_dish(conn, "kontosouvli", "gr-epirus-metsovo", role="signature")     # case-insensitive dish key
    assert [d["dish"] for d in places.dishes_for_place(conn, "gr-epirus")] == ["Kontosouvli"]
    assert [d["dish"] for d in places.dishes_for_place(conn, "gr")] == ["Kontosouvli"]
    assert places.dishes_for_place(conn, "gr-epirus", include_descendants=False) == []
    assert places.dishes_for_place(conn, "gr-crete") == []
    row = places.dishes_for_place(conn, "gr-epirus")[0]
    assert row["display_name"] == "Greek Spit-Roasted Pork (Kontosouvli)" and row["place"] == "Metsovo"


def test_counts_count_each_dish_once(conn):
    places.link_dish(conn, "Kontosouvli", "gr-epirus-metsovo")
    places.link_dish(conn, "Kontosouvli", "gr-epirus", role="also")
    places.link_dish(conn, "Dakos", "gr-crete", basis="model")
    by = {p["key"]: p for p in places.list_places(conn)}
    assert by["gr-epirus"]["dishes_here"] == 1 and by["gr-epirus"]["dishes_total"] == 1
    assert by["gr"]["dishes_here"] == 0 and by["gr"]["dishes_total"] == 2
    assert by["gr"]["unconfirmed_links"] == 1
    assert [p["key"] for p in places.list_places(conn)][0] == "gr"          # parents first
    assert by["gr-epirus-metsovo"]["depth"] == 2


def test_unknown_dish_place_role_are_refused(conn):
    with pytest.raises(ValueError):
        places.link_dish(conn, "No Such Dish", "gr")
    with pytest.raises(ValueError):
        places.link_dish(conn, "Dakos", "gr-nowhere")
    with pytest.raises(ValueError):
        places.link_dish(conn, "Dakos", "gr-crete", role="famous")
    with pytest.raises(ValueError):
        places.link_dish(conn, "Dakos", "gr-crete", basis="hearsay")


def test_unlink(conn):
    places.link_dish(conn, "Dakos", "gr-crete")
    places.link_dish(conn, "Dakos", "gr", role="also")
    assert places.unlink_dish(conn, "Dakos", "gr") is True
    assert places.unlink_dish(conn, "Dakos", "gr") is False
    assert places.unlink_all_for_dish(conn, "Dakos") == 1
    assert places.places_for_dish(conn, "Dakos") == []


def test_make_key_is_plain_and_unique(conn):
    assert places.make_key(conn, "Árta", "gr-epirus") == "gr-epirus-arta"
    assert places.make_key(conn, "Metsovo", "gr-epirus") == "gr-epirus-metsovo-2"
    assert places.make_key(conn, "Ήπειρος", "gr") == "gr-place"


def test_accepting_keeps_what_the_link_rested_on(conn):
    places.link_dish(conn, "Kreatopita", "gr-epirus", role="signature", basis="articles", evidence="8 of 37")
    got = places.update_link(conn, "kreatopita", "gr-epirus", confirmed=True)
    assert got["confirmed"] is True and got["basis"] == "articles" and got["evidence"] == "8 of 37"
    assert places.update_link(conn, "Kreatopita", "gr-epirus", role="also")["role"] == "also"
    assert places.update_link(conn, "Kreatopita", "gr-crete", confirmed=True) is None
    with pytest.raises(ValueError):
        places.update_link(conn, "Kreatopita", "gr-epirus", role="famous")


def test_confirm_in_bulk(conn):
    places.link_dish(conn, "Kontosouvli", "gr-epirus-metsovo", basis="articles")
    places.link_dish(conn, "Kreatopita", "gr-epirus", basis="model")
    places.link_dish(conn, "Dakos", "gr-crete", basis="model")
    places.link_dish(conn, "Moussaka", "gr", basis="field")
    assert places.confirm_links(conn, "gr", basis="field") == 1
    assert places.confirm_links(conn, "gr-epirus") == 2                # the region and its town
    assert places.confirm_links(conn, "gr-epirus") == 0
    assert [p["confirmed"] for p in places.places_for_dish(conn, "Dakos")] == [False]
    assert places.confirm_links(conn, "gr", include_descendants=False) == 0


def test_delete_says_what_is_in_the_way(conn):
    places.link_dish(conn, "Dakos", "gr-crete")
    with pytest.raises(ValueError, match="dish link"):
        places.delete_place(conn, "gr-crete")
    with pytest.raises(ValueError, match="Metsovo"):
        places.delete_place(conn, "gr-epirus")
    places.unlink_dish(conn, "Dakos", "gr-crete")
    assert places.delete_place(conn, "gr-crete") is True
    assert places.get_place(conn, "gr-crete") is None
    assert places.delete_place(conn, "gr-crete") is False


def test_merge_moves_links_and_keeps_the_confirmed_one(conn):
    places.upsert_place(conn, key="gr-ipiros", name="Ipiros", kind="region", parent_key="gr")
    places.upsert_place(conn, key="gr-ipiros-arta", name="Arta", kind="locality", parent_key="gr-ipiros")
    places.link_dish(conn, "Dakos", "gr-ipiros", basis="model")                     # only on the source
    places.link_dish(conn, "Kreatopita", "gr-ipiros")                               # confirmed on the source
    places.link_dish(conn, "Kreatopita", "gr-epirus", basis="model")                # proposal on the target
    places.link_dish(conn, "Moussaka", "gr-ipiros", basis="model")                  # proposal on both
    places.link_dish(conn, "Moussaka", "gr-epirus", basis="articles", evidence="kept")
    out = places.merge_place(conn, "gr-ipiros", "gr-epirus")
    assert out["links_moved"] == 2 and out["duplicate_links_dropped"] == 1 and out["places_moved"] == 1
    assert places.get_place(conn, "gr-ipiros") is None
    assert places.get_place(conn, "gr-ipiros-arta")["parent_key"] == "gr-epirus"
    assert "Ipiros" in places.get_place(conn, "gr-epirus")["also_known"]
    by = {d["dish"]: d for d in places.dishes_for_place(conn, "gr-epirus", include_descendants=False)}
    assert set(by) == {"Dakos", "Kreatopita", "Moussaka"}
    assert by["Kreatopita"]["confirmed"] is True and by["Moussaka"]["evidence"] == "kept"


def test_merge_refuses_what_would_break_the_levels(conn):
    with pytest.raises(ValueError):
        places.merge_place(conn, "gr-epirus", "gr-epirus-metsovo")       # into its own town
    with pytest.raises(ValueError):
        places.merge_place(conn, "gr-epirus", "gr-epirus")
    places.upsert_place(conn, key="gr-crete-chania", name="Chania", kind="locality", parent_key="gr-crete")
    with pytest.raises(ValueError):
        places.merge_place(conn, "gr-crete", "gr-epirus-metsovo")        # a town cannot hold a town
    places.upsert_place(conn, key="gr-crete-metsovo", name="Metsovo", kind="locality", parent_key="gr-crete")
    with pytest.raises(ValueError, match="already has"):
        places.merge_place(conn, "gr-crete", "gr-epirus")                # two towns named Metsovo
