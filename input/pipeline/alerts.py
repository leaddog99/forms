"""Curator alerting — the loud channel for things a log line can't carry.

Born 2026-08-26: a SERP page exhausted its retries and quietly cost a run 5
candidates; the only witness was a mid-log line nobody reads in real time
("i don't see any message that says we lost 5 entries" — curator). This is
the one place that turns an operational loss into (a) an UNMISSABLE log
banner and (b) an email to the curator, best-effort, via the existing
transactional mailer.

Recipient comes from system_config `alert_email` (curator-editable; empty =
banner only, no mail). Always prints; never raises — an alert failure must
not break the run it is reporting on.
"""
from __future__ import annotations


from html import escape as _esc

# ---- HTML for the digests (curator 2026-11-24: "almost impossible to read...
# make the output html and columnar"). Inline styles and plain tables only: a
# mail client drops <style> blocks and most layout CSS. The text body stays as
# the log banner and as the fallback part of the message.
_TD = "padding:7px 12px 7px 0;border-bottom:1px solid #e5e7eb;vertical-align:top"
_TH = ("padding:7px 12px 7px 0;border-bottom:2px solid #9ca3af;text-align:left;"
       "font-size:12px;color:#4b5563;text-transform:uppercase;letter-spacing:.03em")


class Raw(str):
    """A table cell that is already HTML (a link, a pill). Everything else is escaped."""


def pill(text: str, color: str = "#b45309") -> Raw:
    return Raw(f'<span style="display:inline-block;padding:1px 7px;border-radius:9px;'
               f'background:{color};color:#fff;font-size:11px;white-space:nowrap">{_esc(text)}</span>')


def html_table(headers: list, rows: list, *, right: tuple = ()) -> str:
    """One table. `right` = indexes of columns to right-align (numbers)."""
    def cell(v, i, tag, style):
        al = ";text-align:right" if i in right else ""
        body = v if isinstance(v, Raw) else _esc("" if v is None else str(v))
        return f'<{tag} style="{style}{al}">{body}</{tag}>'
    head = "".join(cell(h, i, "th", _TH) for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(cell(v, i, "td", _TD) for i, v in enumerate(r)) + "</tr>"
                   for r in rows)
    return (f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;'
            f'width:100%;font-size:14px;line-height:1.4"><tr>{head}</tr>{body}</table>')


def html_page(title: str, intro: str, sections: list, footer: str = "") -> str:
    """`sections` = [(heading, note, table_html)]. intro/note/footer are plain text."""
    out = [f'<div style="font-family:Arial,Helvetica,sans-serif;color:#111827;max-width:960px">',
           f'<h2 style="margin:0 0 6px;font-size:19px">{_esc(title)}</h2>',
           f'<p style="margin:0 0 14px;font-size:14px;line-height:1.5;color:#374151">{_esc(intro)}</p>']
    for heading, note, table in sections:
        out.append(f'<h3 style="margin:22px 0 4px;font-size:15px">{_esc(heading)}</h3>')
        if note:
            out.append(f'<p style="margin:0 0 8px;font-size:13px;line-height:1.5;color:#4b5563">{_esc(note)}</p>')
        out.append(table)
    if footer:
        out.append(f'<p style="margin:20px 0 0;font-size:13px;line-height:1.5;color:#4b5563">{_esc(footer)}</p>')
    out.append("</div>")
    return "".join(out)


# ---- open problems, shown in the app -----------------------------------------
# Curator, 2026-11-29: "why aren't you notifying me as soon as i log in to bcc".
# Mail alone was not enough: the nightly backup produced damaged copies two nights
# running, the check mailed "exited 1: see backup.log", and nothing on any page
# said so. A CONDITION that stays true (the backup is not good) is kept here under
# a key until it is cleared, and every admin page shows it in a bar across the top.
# One-off events (a search page lost, a digest) stay mail-only.

def _alerts_conn():
    from input.pipeline import acquisition
    from input.pipeline.db import connect
    conn = connect(acquisition.DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS system_alerts (
            key          TEXT PRIMARY KEY,
            level        TEXT NOT NULL DEFAULT 'problem',   -- problem | warning
            title        TEXT NOT NULL,                     -- one plain sentence
            body         TEXT,                              -- the detail, plain text
            raised_at    TEXT NOT NULL,                     -- when it first became true
            updated_at   TEXT NOT NULL,                     -- the last time it was found still true
            seen_count   INTEGER NOT NULL DEFAULT 1,
            cleared_at   TEXT,                              -- when it stopped being true
            dismissed_at TEXT, dismissed_by TEXT            -- hidden by a person; a CHANGED title shows it again
        )
        """)
    return conn


def _now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def raise_alert(key: str, title: str, body: str = "", level: str = "problem") -> None:
    """Record that a problem is true now. Raising it again keeps its first date and
    counts the sighting; a different title un-hides a dismissed one. Never raises."""
    try:
        conn = _alerts_conn()
        now = _now()
        row = conn.execute("SELECT title, cleared_at FROM system_alerts WHERE key = ?", (key,)).fetchone()
        if row and row[1] is None:
            changed = row[0] != title
            conn.execute("UPDATE system_alerts SET level = ?, title = ?, body = ?, updated_at = ?, seen_count = seen_count + 1"
                         + (", dismissed_at = NULL, dismissed_by = NULL" if changed else "") + " WHERE key = ?",
                         (level, title, body, now, key))
        else:
            # a fresh row, or a cleared one raised again: starts over (as REPLACE did)
            conn.execute("INSERT INTO system_alerts (key, level, title, body, raised_at, updated_at, seen_count) "
                         "VALUES (?,?,?,?,?,?,1) ON CONFLICT (key) DO UPDATE SET level = excluded.level, "
                         "title = excluded.title, body = excluded.body, raised_at = excluded.raised_at, "
                         "updated_at = excluded.updated_at, seen_count = 1, cleared_at = NULL, "
                         "dismissed_at = NULL, dismissed_by = NULL", (key, level, title, body, now, now))
        conn.commit()
        conn.close()
    except Exception as e:  # noqa: BLE001 — alerting must never break the run
        print(f"!! could not record the alert {key!r} ({type(e).__name__}: {e})")


def clear_alert(key: str) -> None:
    """The problem is no longer true. Never raises."""
    try:
        conn = _alerts_conn()
        conn.execute("UPDATE system_alerts SET cleared_at = ? WHERE key = ? AND cleared_at IS NULL", (_now(), key))
        conn.commit()
        conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"!! could not clear the alert {key!r} ({type(e).__name__}: {e})")


def open_alerts(include_dismissed: bool = False) -> list[dict]:
    try:
        conn = _alerts_conn()
        cur = conn.execute("SELECT key, level, title, body, raised_at, updated_at, seen_count, dismissed_at FROM system_alerts "
                           "WHERE cleared_at IS NULL" + ("" if include_dismissed else " AND dismissed_at IS NULL")
                           + " ORDER BY level = 'problem' DESC, raised_at")
        out = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
        conn.close()
        return out
    except Exception:  # noqa: BLE001
        return []


def dismiss_alert(key: str, who: str = "") -> bool:
    conn = _alerts_conn()
    n = conn.execute("UPDATE system_alerts SET dismissed_at = ?, dismissed_by = ? WHERE key = ? AND cleared_at IS NULL",
                     (_now(), who, key)).rowcount
    conn.commit()
    conn.close()
    return bool(n)


def alert_curator(subject: str, body: str, html: str | None = None, *, tag: str = "[BCC alert]") -> None:
    banner = "!" * 74
    print(f"\n{banner}\n!! ALERT: {subject}\n" +
          "\n".join("!! " + ln for ln in body.splitlines()) +
          f"\n{banner}\n")
    try:
        from input.pipeline.system_config import get_setting
        to = str(get_setting("alert_email", "") or "").strip()
        if not to:
            print("!! (no alert_email configured in System — banner only)")
            return
        from input.pipeline import mailer
        if not mailer.is_configured():
            print("!! (mailer not configured — banner only)")
            return
        sent = mailer.send_mail(to, f"{tag} {subject}", body, html=html)
        if sent.get("ok"):
            print(f"!! alert emailed to {to}")
        else:
            # The email was the alert; when it cannot go, the admin pages carry it.
            print(f"!! alert email FAILED ({sent.get('kind')}: {sent.get('error')}) — banner stands")
            raise_alert("mail", f"An alert email could not be sent ({sent.get('kind')}): "
                                f"{sent.get('error')}", f"Subject: {subject}\n\n{body}")
    except Exception as e:  # noqa: BLE001 — alerting must never break the run
        print(f"!! alert email failed ({type(e).__name__}: {e}) — banner stands")
