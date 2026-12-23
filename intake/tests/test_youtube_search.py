"""YouTube's own search (intake/youtube_search.py): parsing and the default lines."""
from intake import youtube_search as yts


def _vr(vid, title, channel, views, age, length):
    v = {"videoId": vid, "title": {"runs": [{"text": title}]},
         "ownerText": {"runs": [{"text": channel, "navigationEndpoint": {"browseEndpoint": {"browseId": "UC" + channel}}}]},
         "viewCountText": {"simpleText": views}, "publishedTimeText": {"simpleText": age}}
    if length:
        v["lengthText"] = {"simpleText": length}
    return {"videoRenderer": v}


def test_parse_results_reads_the_figures_in_page_order():
    data = {"contents": [_vr("a1", "Vasilopita", "Akis", "2,032,738 views", "11y ago", "11:22"),
                         {"shelf": [_vr("b2", "Short one", "X", "1.2K views", "2w ago", None)]}]}
    a, b = yts.parse_results(data)
    assert (a.video_id, a.channel_id, a.views, a.length_s, a.rank) == ("a1", "UCAkis", 2032738, 682, 1)
    assert a.views_per_day and a.views_per_day > 400
    assert b.length_s is None and b.views == 1200 and b.rank == 2


def test_default_lines_one_per_language_without_operators():
    rows = [{"q": "Vasilopita"}, {"q": '"Vasilopita" Recipe -site:pinterest.com'},
            {"q": "Βασιλόπιτα", "hl": "el", "gl": "gr"}]
    assert yts.default_lines(rows) == [{"q": "Vasilopita Recipe", "hl": "en", "gl": ""},
                                       {"q": "Βασιλόπιτα", "hl": "el", "gl": "gr"}]


def test_a_continuation_page_counts_on_and_gives_the_next_token():
    page1 = {"contents": [_vr("a1", "One", "A", "10 views", "1y ago", "1:00"),
                          {"continuationItemRenderer": {"continuationEndpoint": {
                              "continuationCommand": {"token": "T1"}}}}]}
    assert yts.continuation_token(page1) == "T1"
    more = {"onResponseReceivedCommands": [{"appendContinuationItemsAction": {"continuationItems": [
        {"itemSectionRenderer": {"contents": [_vr("b2", "Two", "B", "20 views", "2y ago", "2:00")]}},
        {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": "T2"}}}}]}}]}
    (b,) = yts.parse_results(more, start=20)
    assert (b.video_id, b.rank) == ("b2", 21)
    assert yts.continuation_token(more) == "T2"
    assert yts.continuation_token({"contents": []}) == ""


def test_a_dish_searches_its_own_youtube_lines_else_its_web_lines():
    from input.pipeline import dishes
    web = {"query_rows": [{"q": '"Trahanas" recipe'}, {"q": "τραχανάς", "hl": "el"}], "source_language": ""}
    derived = dishes.video_lines(dict(web, video_query_rows=None))
    assert [(r["q"], r["hl"], r["n"]) for r in derived] == [("Trahanas recipe", "en", None), ("τραχανάς", "el", None)]
    own = dishes.video_lines(dict(web, video_query_rows=[{"q": "trahanas soup", "n": 40, "hl": None}]))
    assert [(r["q"], r["n"]) for r in own] == [("trahanas soup", 40)]


def test_only_a_line_in_another_language_is_foreign():
    from intake.build_query_batch import is_foreign_line
    assert is_foreign_line("el") and not is_foreign_line("en") and not is_foreign_line("")
