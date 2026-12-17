"""Dish parents step 4: which dishes a refresh may hand a page on to.

Run: python test_dish_handoff_family.py
"""
import sqlite3

from input.pipeline import dish_handoff as h


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE dishes (name TEXT PRIMARY KEY COLLATE NOCASE, parent TEXT)")
    c.executemany("INSERT INTO dishes VALUES (?, ?)", [
        ("Souvlaki (Greece)", None),
        ("Pork Souvlaki", "Souvlaki (Greece)"),
        ("Chicken Souvlaki", "Souvlaki (Greece)"),
        ("Ragù", None),
        ("Bolognese", "Ragù"),
        ("Pizza", None),
        ("Sicilian Pizza", "Pizza"),
        ("Sfincione", "Sicilian Pizza"),     # a grandchild, to test depth
        ("Broccoli", None),
        ("Roasted Broccoli", None),          # not linked: the name-word guess finds it
        ("Cobbler", None),
        ("Peach Cobbler", "Cobbler"),
    ])
    return c


def test_links_name_children_the_words_miss():
    c = _conn()
    assert set(h.more_specific_dishes(c, "Souvlaki (Greece)")) == {"Pork Souvlaki", "Chicken Souvlaki"}
    assert h.more_specific_dishes(c, "Ragù") == ["Bolognese"]


def test_descendants_at_any_depth():
    c = _conn()
    assert set(h.more_specific_dishes(c, "Pizza")) == {"Sicilian Pizza", "Sfincione"}


def test_never_up_to_a_parent():
    c = _conn()
    assert h.more_specific_dishes(c, "Pork Souvlaki") == []
    assert "Pizza" not in h.more_specific_dishes(c, "Sicilian Pizza")
    assert "Cobbler" not in h.more_specific_dishes(c, "Peach Cobbler")


def test_unlinked_dishes_still_found_by_name():
    c = _conn()
    assert h.more_specific_dishes(c, "Broccoli") == ["Roasted Broccoli"]


def test_no_duplicates_when_link_and_words_agree():
    c = _conn()
    out = h.more_specific_dishes(c, "Cobbler")
    assert out == ["Peach Cobbler"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
