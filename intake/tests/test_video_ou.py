"""Video PA / DA / OU (input/pipeline/video_ou.py): the pure half."""
from input.pipeline import video_ou as vou


def test_scale_is_20_points_per_tenfold_and_capped():
    assert vou.scale(10) == 20.0 and vou.scale(1000) == 60.0
    assert vou.scale(10 ** 7) == 100.0 and vou.scale(0) == 0.0 and vou.scale(None) is None


def test_ou_is_pa_minus_the_chapter_line():
    pts = [(20.0, 30.0), (40.0, 40.0), (60.0, 50.0), (80.0, 60.0)]        # PA = 20 + 0.5 DA
    fits = vou.fit({"Meat": pts * 10, "Cakes": [(20.0, 70.0), (40.0, 70.0), (60.0, 70.0)]})
    o = vou.compute(10_000, 1_000, "Meat", fits)                           # PA 80, DA 60
    assert (o["pa"], o["da"]) == (80.0, 60.0) and abs(o["ou"] - 30.0) < 2
    assert 0 < fits["Cakes"]["weight"] < fits["Meat"]["weight"] < 1      # small chapters lean on the pool


def test_missing_input_has_no_ou():
    fits = vou.fit({"Meat": [(20.0, 30.0), (40.0, 40.0), (60.0, 50.0)]})
    assert vou.compute(None, 1000, "Meat", fits)["ou"] is None
    assert vou.compute(500, 1000, "Unknown chapter", fits)["fit"]["chapter"] == ""   # falls back to the pool


def test_young_video_and_small_channel_have_no_ou_and_say_why():
    fits = vou.fit({"Meat": [(20.0, 30.0), (40.0, 40.0), (60.0, 50.0)]})
    young = vou.compute(5000, 1000, "Meat", fits, young=True)
    assert young["ou"] is None and young["pa"] is None and "14 days" in young["why"]
    small = vou.compute(500, 2, "Meat", fits)                     # channel typical 2 a day: DA 6
    assert small["ou"] is None and "too small" in small["why"]


def test_too_new_counts_from_the_read():
    assert vou.too_new("2026-12-19", "2026-12-21T10:00:00+00:00")
    assert not vou.too_new("2026-11-01", "2026-12-21T10:00:00+00:00")
    assert not vou.too_new("", "2026-12-21T10:00:00+00:00")       # unknown date: judged


def test_a_short_is_judged_like_any_video():
    # The curator, 2026-12-22: a whole recipe in a minute and a half is still a recipe.
    from input.pipeline.video_score import score
    fits = vou.fit({"Meat": [(20.0, 30.0), (40.0, 40.0), (60.0, 50.0)]})
    sc = score(80_520, {"value": 375.0, "n": 20}, 147)
    assert sc["short"] is True and sc["value"] == round(80_520 / 375, 2)
    o = vou.compute(sc["views_per_day"], sc["channel_typical"], "Meat", fits)
    assert o["ou"] is not None and o["why"] is None


def test_a_new_video_is_not_compared_with_its_channel():
    fits = vou.fit({"Meat": [(20.0, 30.0), (40.0, 40.0), (60.0, 50.0)]})
    r = vou.rate({"views_per_day": 361.0, "published": "2026-12-22", "length_s": 60},
                 {"value": 375.0, "n": 20}, "Meat", fits, read_at="2026-12-22T23:00:00+00:00")
    assert r["score"]["value"] is None and "days after upload" in r["score"]["why"]
    assert r["ou"]["ou"] is None


def test_only_figures_read_too_new_are_read_again():
    # read 1 day after upload: again; read at a month, or no upload date: judged already
    assert vou.read_too_new({"published": "2026-12-22", "read_at": "2026-12-23T01:00:00+00:00"}, "")
    assert not vou.read_too_new({"published": "2026-11-01", "read_at": "2026-12-23T01:00:00+00:00"}, "")
    assert not vou.read_too_new({"read_at": "2026-12-23T01:00:00+00:00"}, "")
    # figures kept before read_at was stamped fall back to the row's own read time
    assert vou.read_too_new({"published": "2026-12-20"}, "2026-12-21T10:00:00+00:00")


def test_a_reread_takes_the_new_numbers_and_keeps_how_the_recipe_was_read():
    old = {"class": "transcript", "method_from": "captions", "views": 361, "views_per_day": 361.0,
           "published": "2026-12-22", "read_at": "x", "score": {"value": None}, "ou": {"ou": None}}
    fresh = {"class": "none", "views": 90_000, "views_per_day": 6_000.0, "published": "2026-12-22",
             "age_days": 15, "likes": 4_000}
    r = vou.reread(old, fresh)
    assert r["class"] == "transcript" and r["method_from"] == "captions"
    assert (r["views"], r["views_per_day"], r["age_days"], r["likes"]) == (90_000, 6_000.0, 15, 4_000)
    assert "score" not in r and "ou" not in r and "read_at" not in r
