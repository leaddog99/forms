"""The paid-service outage guard (input/pipeline/paid_service.py), without a database."""
from datetime import datetime, timedelta, timezone

from input.pipeline import paid_service as p


def test_is_out_pauses_then_lets_one_try_after_the_recheck_window(monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(p, "_recheck_s", lambda: 1800.0)
    for ago, out in ((60, True), (3600, False)):
        seen = (now - timedelta(seconds=ago)).isoformat()
        monkeypatch.setattr(p, "outage", lambda s=p.UNBLOCKER, seen=seen: {
            "since": seen, "last_seen": seen, "refused": 3, "reason": "quota"})
        assert p.is_out(log=lambda m: None) is out
