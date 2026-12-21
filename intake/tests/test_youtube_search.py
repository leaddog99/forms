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
