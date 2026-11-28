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
    # confirming a proposal later keeps the one row
    places.link_dish(conn, "Moussaka", "gr", basis="curator")
    got = places.places_for_dish(conn, "Moussaka")
    assert len(got) == 1 and got[0]["confirmed"] is True and got[0]["basis"] == "curator"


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
