"""Is a paid service out of plan quota? One answer for every process.

2026-12-21: the unblocker's plan ran out at about 20:26 the evening before. Nothing
noticed: every hard page in 342 dish refreshes still tried it, each try was
refused, and 323 pages that would have made their dish's list were dropped as
fetch failures (62 the day before). A refusal that says the ACCOUNT is out
(not the target site) now marks the service out here; while it is marked,
callers skip it without trying, the job log says so once, and the health check
reports it. Once `paid_outage_recheck_minutes` have passed since the last
refusal, the next caller tries again: a success clears the mark, a refusal
renews it.

Table paid_service_outages: service, since, last_seen, refused, reason.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

UNBLOCKER = "unblocker"
_CACHE_S = 60.0
_cache: dict[str, tuple[float, Optional[dict]]] = {}
_told: set[str] = set()

# Words a provider uses when the ACCOUNT, not the target, is refused.
_ACCOUNT_WORDS = ("quota", "upgrade your plan", "insufficient credit", "out of credit",
                  "payment required", "subscription", "billing")


def account_refusal(text: str) -> bool:
    """Does a provider's error text say the account is out (quota, billing)?"""
    t = (text or "").lower()
    return any(w in t for w in _ACCOUNT_WORDS)


def _conn():
    from input.pipeline.db import connect
    return connect()


def ensure_table(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS paid_service_outages (
        service TEXT PRIMARY KEY, since TEXT NOT NULL, last_seen TEXT NOT NULL,
        refused INTEGER NOT NULL DEFAULT 1, reason TEXT NOT NULL DEFAULT '')""")


def _recheck_s() -> float:
    try:
        from input.pipeline.system_config import get_setting
        return 60.0 * float(get_setting("paid_outage_recheck_minutes", 30) or 30)
    except Exception:
        return 1800.0


def outage(service: str = UNBLOCKER) -> Optional[dict]:
    """The recorded outage, or None. Cached a minute per process."""
    hit = _cache.get(service)
    if hit and time.monotonic() - hit[0] < _CACHE_S:
        return hit[1]
    row = None
    try:
        with _conn() as c:
            ensure_table(c)
            r = c.execute("SELECT since, last_seen, refused, reason FROM paid_service_outages "
                          "WHERE service = ?", (service,)).fetchone()
        if r:
            row = {"since": r[0], "last_seen": r[1], "refused": r[2], "reason": r[3]}
    except Exception:
        row = None                                   # cannot tell: let callers try
    _cache[service] = (time.monotonic(), row)
    return row


def is_out(service: str = UNBLOCKER, log=print) -> bool:
    """Skip this service now? True while the last refusal is recent; after the
    recheck window the next caller tries (and success clears it)."""
    row = outage(service)
    if not row:
        return False
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["last_seen"])).total_seconds()
    except ValueError:
        age = 0.0
    if age >= _recheck_s():
        return False
    if service not in _told:
        _told.add(service)
        log(f"[PAID] the {service} is OUT OF PLAN QUOTA since {row['since'][:16]} UTC "
            f"({row['refused']} refusals: {row['reason'][:80]}). Paid fetches are paused, so pages "
            f"that need one fail this run. Renew the plan; it is retried every "
            f"{_recheck_s() / 60:.0f} minutes.")
    return True


def mark_out(service: str, reason: str, log=print) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with _conn() as c:
            ensure_table(c)
            c.execute("""INSERT INTO paid_service_outages (service, since, last_seen, refused, reason)
                         VALUES (?, ?, ?, 1, ?)
                         ON CONFLICT (service) DO UPDATE SET last_seen = excluded.last_seen,
                             refused = paid_service_outages.refused + 1, reason = excluded.reason""",
                      (service, now, now, (reason or "")[:300]))
            c.commit()
    except Exception as e:
        log(f"[PAID] could not record the {service} outage: {type(e).__name__}: {e}")
    _cache.pop(service, None)
    if service not in _told:
        _told.add(service)
        log(f"[PAID] the {service} refused the ACCOUNT ({(reason or '')[:120]}): paid fetches paused "
            f"for {_recheck_s() / 60:.0f} minutes at a time until it answers again.")


def mark_ok(service: str = UNBLOCKER, log=print) -> None:
    """A paid request succeeded: clear an outage if one is recorded."""
    hit = _cache.get(service)
    if hit and hit[1] is None:
        return                                       # nothing recorded (as of the last minute)
    try:
        with _conn() as c:
            ensure_table(c)
            gone = c.execute("DELETE FROM paid_service_outages WHERE service = ? RETURNING since",
                             (service,)).fetchone()
            c.commit()
        if gone:
            log(f"[PAID] the {service} answers again (out since {gone[0][:16]} UTC)")
    except Exception:
        pass
    _cache[service] = (time.monotonic(), None)
    _told.discard(service)
