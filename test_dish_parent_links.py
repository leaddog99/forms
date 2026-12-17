"""Dish form family panel: linking and unlinking parents (dish_parents.decide / unlink).

Run: python test_dish_parent_links.py
"""
import re
import sqlite3
from contextlib import contextmanager

from input.pipeline import dish_parents as dp


@contextmanager
def _raises(match):
    try:
        yield
    except ValueError as e:
        assert re.search(match, str(e)), f"{e!r} does not match {match!r}"
    else:
        raise AssertionError(f"no ValueError matching {match!r}")


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE dishes (name TEXT PRIMARY KEY COLLATE NOCASE, chapter TEXT, parent TEXT, updated_at TEXT)")
    c.executemany("INSERT INTO dishes (name, parent) VALUES (?, ?)", [
        ("Pizza", None),
        ("Sicilian Pizza", "Pizza"),
        ("Sfincione", "Sicilian Pizza"),
        ("Souvlaki (Greece)", None),
        ("Pork Souvlaki", None),
        ("Kofta", None),
    ])
    return c


def _parent(c, name):
    return c.execute("SELECT parent FROM dishes WHERE name = ?", (name,)).fetchone()[0]


def test_link_sets_parent_and_records_approval():
    c = _conn()
    dp.decide(c, "pork souvlaki", "Souvlaki (Greece)", True)
    assert _parent(c, "Pork Souvlaki") == "Souvlaki (Greece)"
    assert [p["status"] for p in dp.proposals(c, "Souvlaki (Greece)")] == ["approved"]


def test_guards_self_cycle_depth():
    c = _conn()
    with _raises("own parent"):
        dp.decide(c, "Kofta", "Kofta", True)
    with _raises("cycle"):
        dp.decide(c, "Pizza", "Sfincione", True)          # Sfincione is under Pizza
    with _raises("levels deep"):
        dp.decide(c, "Kofta", "Sfincione", True)          # would make a 4th level
    with _raises("unknown dish"):
        dp.decide(c, "Kofta", "Nope", True)


def test_unlink_clears_and_marks_rejected():
    c = _conn()
    out = dp.unlink(c, "Sfincione")
    assert out == {"child": "Sfincione", "parent": None, "was": "Sicilian Pizza", "status": "unlinked"}
    assert _parent(c, "Sfincione") is None
    assert [(p["child"], p["status"]) for p in dp.proposals(c, "Sicilian Pizza")] == [("Sfincione", "rejected")]


def test_unlink_top_dish_is_a_no_op():
    c = _conn()
    assert dp.unlink(c, "Pizza")["status"] == "unchanged"


def test_relink_after_unlink_approves_again():
    c = _conn()
    dp.unlink(c, "Sfincione")
    dp.decide(c, "Sfincione", "Sicilian Pizza", True)
    assert _parent(c, "Sfincione") == "Sicilian Pizza"
    assert [p["status"] for p in dp.proposals(c, "Sicilian Pizza")] == ["approved"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print(f"{len(tests)} passed")
