"""mailer.py — the ONE place this app sends email from, through mailkit.

mailkit (sibling repo, `pip install -e ../mailkit`, shared with f2n) builds and
sends the message: the headers (Date in UTC, a Message-ID on our domain),
implicit TLS vs STARTTLS, a result dict instead of an exception. This module is
BCC's policy on top of it: which stream, which credentials, the from-address and
display name from system_config, the kill switch, and the log line.

Every message leaves through `send_mail()`. That is deliberate, and it is the
same shape as `serp_search()`: when the SERP vendor changed (SerpApi → Scale
SERP) it was a config edit at one chokepoint rather than a hunt through call
sites, and mail vendors get swapped for exactly the same reasons — price,
deliverability, an account problem on a Sunday.

TWO STREAMS, TWO CREDENTIALS
----------------------------
`stream='transactional'` — verification, password reset, anything a person is
sitting there waiting for. Sent immediately.

`stream='bulk'` — digests, newsletters, follow alerts. Sent from the jobs
runner so it is logged, cancellable and rate-limited.

They authenticate as DIFFERENT SMTP users on purpose. Bulk mail attracts spam
complaints; transactional mail must still arrive when it does. Separate
credentials are what let the provider (and eventually a separate sending
subdomain) keep those reputations apart. A password-reset that lands in spam
because a recipe digest annoyed people is an outage nobody thinks to look for.

BLOCKING
--------
Everything here is synchronous and talks to a remote server over TLS. An SMTP
handshake is far slower than the ~420ms Whisper transcribe that used to freeze
all 173 endpoints from `/cook/listen`. **Callers in the request path MUST use
`run_in_threadpool`.** Bulk callers are already in a job subprocess and can call
straight through.

CONFIG SPLIT
------------
`.env`  — host, port, and the two username/password pairs. Credentials.
`system_config` (category "Mail") — from-addresses, display name, the kill
switch, the daily cap. Not secrets, per-instance business config, and the
curator's to edit in the admin UI (memory/project_portable_package).
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

import mailkit


try:                                          # optional: the DB may not be up yet
    from input.pipeline.system_config import get_setting
except Exception:                             # pragma: no cover - bootstrap path
    def get_setting(key, default=None, **kw):  # type: ignore
        return default

TRANSACTIONAL = "transactional"
BULK = "bulk"

class MailNotConfigured(RuntimeError):
    """Raised only for programmer error (an unknown stream). Ordinary send
    failures come back as a result dict — a caller mid-signup needs to tell the
    user something, not catch an exception."""


def _creds(stream: str) -> tuple[str, str]:
    if stream == TRANSACTIONAL:
        return (os.environ.get("SMTP_TX_USER", "").strip(),
                os.environ.get("SMTP_TX_PASS", "").strip())
    if stream == BULK:
        return (os.environ.get("SMTP_BULK_USER", "").strip(),
                os.environ.get("SMTP_BULK_PASS", "").strip())
    raise MailNotConfigured(f"unknown mail stream {stream!r}")


def _from_address(stream: str) -> str:
    key = "mail_from_bulk" if stream == BULK else "mail_from_transactional"
    return str(get_setting(key, "") or "").strip()


# One line per send, sent or not (mailkit's journal record + the stream), read by
# health_check.py every morning: a sign-in email that fails must not stay silent.
MAIL_LOG_DIR = Path(__file__).resolve().parents[2] / "logs" / "mail"


def _journal(stream: str):
    def write(record: dict) -> None:
        MAIL_LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(MAIL_LOG_DIR / f"{datetime.now():%Y-%m-%d}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({**record, "stream": stream}) + "\n")
    return write


def settings_for(stream: str = TRANSACTIONAL) -> "mailkit.SmtpSettings":
    """This stream's mailkit settings (for a send, or a sign-in probe)."""
    user, password = _creds(stream)
    raw = os.environ.get("SMTP_PORT", "465").strip() or "465"
    return mailkit.SmtpSettings(
        host=os.environ.get("SMTP_HOST", "").strip(), port=int(raw) if raw.isdigit() else 0,
        user=user, password=password, sender=_from_address(stream),
        sender_name=str(get_setting("mail_from_name", "") or "").strip())


def is_configured(stream: str = TRANSACTIONAL) -> bool:
    """True when this stream could actually send. Cheap enough to gate a UI on."""
    user, password = _creds(stream)
    return bool(os.environ.get("SMTP_HOST") and user and password
                and _from_address(stream))


def valid_address(addr: Optional[str]) -> bool:
    """A syntax gate, not a deliverability oracle (mailkit's)."""
    return mailkit.is_valid_address(addr)


def send_mail(
    to: str,
    subject: str,
    body: str,
    *,
    html: Optional[str] = None,
    stream: str = TRANSACTIONAL,
    reply_to: Optional[str] = None,
    unsubscribe_url: Optional[str] = None,
    timeout: int = 30,
) -> dict:
    """Send one message. Returns {ok, error, kind, message_id, stream} — never
    raises (kind: mailkit's, or "disabled" when mail is switched off).

    `unsubscribe_url` is REQUIRED for bulk in practice: Gmail and Yahoo demand
    one-click unsubscribe from bulk senders, and mail without it gets filtered
    however clean the DNS is. Transactional mail must NOT carry it — an
    unsubscribe link on a password reset is how someone opts out of being able
    to log in.
    """
    result = {"ok": False, "error": None, "kind": None, "message_id": None, "stream": stream}

    if not get_setting("mail_enabled", True):
        result.update(kind="disabled", error="Mail is disabled in system settings (mail_enabled).")
        _journal(stream)({"to": to, "subject": str(subject)[:200], **result})
        return result

    sent = mailkit.send(settings_for(stream), to, subject, body, html=html, reply_to=reply_to,
                        # Bulk only: an unsubscribe link on a password reset is how
                        # someone opts out of being able to sign in.
                        unsubscribe_url=unsubscribe_url if stream == BULK else None,
                        timeout=timeout, journal=_journal(stream))
    if not sent["ok"]:
        result.update(kind=sent["kind"], error=f"{sent['error']} ({stream} stream)")
        print(f"[MAIL] FAILED {stream} -> {to} ({subject!r}): {sent['kind']}: {sent['error']}")
        return result

    result["ok"] = True
    result["message_id"] = sent["message_id"]
    print(f"[MAIL] sent {stream} -> {to} ({subject!r}) id={sent['message_id']}")
    return result


if __name__ == "__main__":                                    # test send
    import argparse
    from dotenv import load_dotenv
    from pathlib import Path

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    ap = argparse.ArgumentParser(description="Send one test message.")
    ap.add_argument("--to", required=True)
    ap.add_argument("--stream", default=TRANSACTIONAL, choices=[TRANSACTIONAL, BULK])
    ap.add_argument("--subject", default="BCC mail test")
    a = ap.parse_args()
    print(f"configured({a.stream}):", is_configured(a.stream))
    r = send_mail(a.to, a.subject,
                  "If you are reading this, BCC can send mail.\n\n"
                  "Sent through mailkit from the BCC host.\n",
                  stream=a.stream)
    print(r)
