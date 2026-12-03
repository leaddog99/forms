"""host_gate: the customer host serves the book, and still nothing admin."""
from input.pipeline import host_gate as hg

PUB = "bestcooksclub.com"


def test_the_book_is_served_on_the_customer_host():
    for path in ("/book/moussaka", "/book/dishes/Moussaka",
                 "/book/media/og-thumbs/abc.webp", "/forms/book.css", "/forms/book-panes.css"):
        assert hg.blocked_reason(PUB, path, "GET") is None, path


def test_the_book_is_read_only_and_admin_stays_hidden():
    assert hg.blocked_reason(PUB, "/book/moussaka", "POST")
    assert hg.blocked_reason(PUB, "/book/dishes/Moussaka", "DELETE")
    for path in ("/domains", "/jobs", "/dishes/Moussaka/refresh", "/chapters"):
        assert hg.blocked_reason(PUB, path, "GET" if path != "/dishes/Moussaka/refresh" else "POST"), path


def test_the_staff_host_is_not_gated():
    assert hg.blocked_reason("recipes.tbotb.com", "/domains", "GET") is None
