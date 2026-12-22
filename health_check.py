"""health_check.py — does the app still do what it should? Run every morning with the
backup check (section F of backup_check.py, one email and one alert for both).

Why it exists: from 2026-12-05 to 12-19 every token-journal write dropped the journal
table on Postgres (a SQLite-era type check). The write path caught its own error and
printed one line in a log nobody read; nothing failed visibly, and two weeks of cost
records were lost. A backup check proves the data was COPIED; this proves the app is
not quietly destroying or failing to write it. Each check states the answer it
expects; anything else is a failure, by name.

  1. tables     no table that existed yesterday is gone
  2. rows       no table lost half its rows overnight (the journal lost ~100% at
                every write); a smaller drop in a table not expected to shrink is a note
  3. journal    bcc_token_journal was not recreated (its lowest id is unchanged) and
                a write of two rows keeps both (the exact test that would have caught
                12-05); the two test rows are then deleted
  4. db errors  every error the database layer raised in the last 24 hours, swallowed
                or not (pg_compat writes them to logs/db_errors/). A missing table or
                column, unported SQLite, a syntax error, a table "already exists" =
                failure; uniqueness clashes and lock waits = a counted note
  5. logs       the server log and job logs of the last 24 hours hold none of the
                lines that mean a broken database path
  6. features   search returns a known recipe; dish, recipe and product similarity
                return the item itself first at distance ~0
  7. mail       the mail server takes our sign-in for each stream (mailkit.check_login, sends
                nothing); no email in 24h failed for a reason that would fail them all
                (logs/mail/, every send recorded through mailkit's journal)
  8. jobs       no job failed in the last 24 hours on a database error
  9. readers    (notes, never a failure: a limit reached means the defence worked)
                heavy readers - who used most of the daily curated-row budget
                (usage_daily), who hit it ([QUOTA] refused), who was slowed
                ([SLOW], one line per minute slowed) - and sign-in guessing:
                failed sign-ins by account and address (auth_attempts) and how
                often the limits made someone wait ([AUTH] throttled)

G. what should have run, and did:
  tasks         the Windows scheduled tasks ran within their period, result 0
  schedule      the hourly schedule finished within 2h; dish refresh passes on time
  scheduled     every enabled scheduled job ran within 1.5x its interval and succeeded
  service       the BCC service is running
  daily writers a table written on 10+ of the previous 14 days was written yesterday
                or today (catches a process that stopped without any error at all)

    python health_check.py           # print the report; exit 1 on any failure
State between runs: logs/health_state.json (yesterday's tables and row counts).
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
STATE = HERE / "logs" / "health_state.json"
ERRORS_DIR = HERE / "logs" / "db_errors"
SERVER_LOG = HERE / "uvicorn_stdout.log"
JOB_LOGS = HERE / "logs"
SEARCH_URL = "http://127.0.0.1:8009/recipes/search?user_id=0&q=chowder&limit=5&facets=0"

# A drop this large in one day is a failure in any table (the journal: ~100%).
SHRINK_FAIL = 0.5
# Tables that shrink by design, and by how much a day is still normal.
EXPECTED_SHRINK = {
    "page_fetch_cache": 0.9,     # purged by age
    "llm_extract_cache": 0.5,    # rebuilt per URL
    "dish_run_data_points": 0.5, # delete-and-replace per dish refresh
    "system_alerts": 1.0,
}
# Lines that mean a broken database path, wherever they appear.
BAD_LOG_LINES = re.compile(
    r"UnportedSQL|no such table|no such column|syntax error at or near|"
    r"relation \"[^\"]+\" does not exist|journal (?:\w+ )?failed|"
    r"token-journal write failed", re.I)
# Error kinds/messages from logs/db_errors that are always a failure.
DB_ERROR_FAIL = re.compile(r"UnportedSQL|no such table|no such column|syntax error|"
                           r"already exists|does not exist|DataError|ProgrammingError", re.I)
# Recorded errors that are part of normal work: (site prefix, message part, why).
# Add an entry only with the reason it is normal.
EXPECTED_DB_ERRORS: list[tuple[str, str, str]] = []


# The report's sections, by letter: (heading, whether a problem there puts the backup
# itself at risk). A problem in an at-risk section is urgent; any other is a fix to make
# while the backup stays safe.
SECTIONS = {
    "A": ("Backup copy on ADAM", True),
    "B": ("Last night's backup run", True),
    "C": ("The backup's scheduled task", False),
    "D": ("The standby server", False),
    "E": ("Offsite copy on Google Drive", True),
    "F": ("The app", False),
    "G": ("Scheduled work", False),
}


class Report:
    """Checks report into this: ok (passed), note (for information) or fail (a problem).
    backup_check.Report extends it; health_check.run fills sections F and G of either."""
    def __init__(self):
        self.lines, self.fails, self.notes = [], [], []
        self.urgent = set()          # the fails that put the backup itself at risk
        self._letter = ""

    def section(self, letter):
        self._letter = letter
        self.lines.append(f"{letter}. {SECTIONS[letter][0]}")

    def ok(self, msg):
        self.lines.append(f"  ✓  {msg}")

    def note(self, msg):
        self.lines.append(f"  ·  {msg}")
        self.notes.append(msg)

    def fail(self, msg):
        self.lines.append(f"  ✗  {msg}")
        self.fails.append(msg)
        if SECTIONS.get(self._letter, ("", False))[1]:
            self.urgent.add(msg)


def compose(r, *, host: str, when: str, damaged_line: str = "") -> tuple[str, str]:
    """The report as (subject, body): a one-line verdict first, then what is urgent,
    what needs a fix, what is only for information, the fix request for Claude Code,
    and every check at the end."""
    urgent = [f for f in r.fails if f in r.urgent]
    fixes = [f for f in r.fails if f not in r.urgent]
    things = lambda n: f"{n} thing{'s' if n != 1 else ''}"  # noqa: E731
    if damaged_line:
        verdict = f"URGENT: {damaged_line}"
        subject = damaged_line
    elif urgent:
        verdict = (f"URGENT: last night's backup needs attention ({things(len(urgent))})"
                   + (f", and {things(len(fixes))} more to fix, not urgent." if fixes else "."))
        subject = f"Backup needs attention: {urgent[0][:90]}"
    elif fixes:
        verdict = (f"Backup safe: the copies on ADAM and Google Drive are good. "
                   f"{things(len(fixes))} to fix, nothing urgent.")
        subject = f"Backup safe; {things(len(fixes))} to fix: {fixes[0][:80]}"
    else:
        verdict = "No worries. Last night's backup is safe and the app is healthy. Nothing to do."
        subject = "No worries: backup safe, app healthy"
    out = [verdict, f"{host}, {when}", ""]
    n = 0

    def block(title, items, mark):
        nonlocal n
        if items:
            n += 1
            out.append(f"{n}. {title}")
            out.extend(f"   {mark} {x}" for x in items)
            out.append("")

    block("URGENT: the backup itself is at risk", urgent, "✗")
    block("TO FIX: not urgent" + ("" if urgent or damaged_line else ", the backup is safe"), fixes, "✗")
    block("FOR YOUR INFORMATION: nothing to do", r.notes, "·")
    if r.fails:
        n += 1
        out += [f"{n}. TO HAVE IT FIXED: paste everything between the lines into Claude Code",
                "-" * 72, fix_request(r, host=host, when=when), "-" * 72, ""]
    n += 1
    out += [f"{n}. EVERY CHECK  (✓ passed   · for information   ✗ problem)"] + r.lines
    return subject, "\n".join(out)


def _problem(r, msg, *, expected, evidence=(), look_at=()):
    """A failure, with what a fix needs: the answer expected, the evidence found, and
    where to start looking. backup_check's Report has no `details`; it gets one."""
    r.fail(msg)
    if not hasattr(r, "details"):
        r.details = []
    r.details.append({"problem": msg, "expected": expected,
                      "evidence": [str(x) for x in evidence if x],
                      "look_at": [str(x) for x in look_at if x]})


def fix_request(r, *, host: str, when: str) -> str:
    """The failures as one request to paste into Claude Code, ready to act on."""
    details = {d["problem"]: d for d in getattr(r, "details", [])}
    out = [f"The BCC daily health check on {host} ({when}) found {len(r.fails)} problem(s).",
           "Working directory: C:\\Users\\john\\PycharmProjects\\forms (BCC, live on this machine).",
           "For each problem: find the cause from the evidence (verify with runtime data, not a "
           "code read alone), fix it, and say what you changed. Then run "
           "`python health_check.py` and `python backup_check.py --no-email` and show that the "
           "problem is gone. Ask before anything destructive or before restarting the server "
           "(I restart it with bcc_restart.bat).", ""]
    for i, msg in enumerate(r.fails, 1):
        d = details.get(msg) or {}
        out.append(f"Problem {i}: {msg}")
        out.append(f"  Expected: {d.get('expected') or 'see the check that reported it in backup_check.py (sections A-E)'}")
        for e in d.get("evidence") or ["backup.log, backup_check.log"]:
            out.append(f"  Evidence: {e}")
        for w in d.get("look_at") or ["backup_check.py"]:
            out.append(f"  Look at:  {w}")
        out.append("")
    return "\n".join(out)


def _conn():
    from dotenv import load_dotenv
    load_dotenv(HERE / ".env")
    from input.pipeline.db import connect
    return connect("recipes.db")


def _counts(conn) -> dict[str, int]:
    tables = [r[0] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1").fetchall()]
    return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


def check_tables_and_rows(r, conn, prev: dict) -> dict:
    counts = _counts(conn)
    before = prev.get("counts") or {}
    if not before:
        r.note(f"first run: {len(counts)} tables recorded; row changes are judged from tomorrow")
        return counts
    gone = sorted(set(before) - set(counts))
    for t in gone:
        _problem(r, f"table {t} is GONE (it had {before[t]:,} rows yesterday)",
                 expected="every table that existed yesterday still exists",
                 evidence=[f"logs/health_state.json holds yesterday's count ({before[t]:,})",
                           f"logs/db_errors/ entries mentioning {t}"],
                 look_at=[f'grep -rn "DROP TABLE.*{t}\\|{t}" --include=*.py .  (who drops or recreates it)',
                          "pgmigrate/ (the schema's owner)"])
    if not gone:
        r.ok(f"all {len(before)} tables from yesterday still exist ({len(counts)} now)")
    shrank = 0
    for t, n in sorted(counts.items()):
        b = before.get(t)
        if not b or n >= b:
            continue
        lost = (b - n) / b
        allowed = EXPECTED_SHRINK.get(t)
        if allowed is not None and lost <= allowed:
            continue
        shrank += 1
        if lost >= SHRINK_FAIL and b >= 20:
            _problem(r, f"table {t} lost {lost:.0%} of its rows overnight ({b:,} -> {n:,})",
                     expected=f"{t} keeps its rows (a drop over {SHRINK_FAIL:.0%} in a day is never normal)",
                     evidence=[f"yesterday {b:,} rows, now {n:,}", "logs/db_errors/ (errors near the table)"],
                     look_at=[f'grep -rn "DELETE FROM {t}\\|DROP TABLE.*{t}\\|TRUNCATE" --include=*.py .',
                              "jobs that ran overnight (jobs table, logs/)"])
        else:
            r.note(f"table {t} shrank {b:,} -> {n:,} ({lost:.1%})")
    if not shrank:
        r.ok("no table lost rows it should keep")
    return counts


def check_journal(r, conn, prev: dict) -> int | None:
    from input.pipeline.token_journal import write_usage_entries
    lo = conn.execute("SELECT min(id) FROM bcc_token_journal").fetchone()[0]
    was = prev.get("journal_min_id")
    if was is not None and lo is not None and lo != was:
        _problem(r, f"bcc_token_journal was recreated: its lowest id moved {was} -> {lo}",
                 expected="the journal table is never dropped or recreated (its lowest id never moves)",
                 evidence=[f"lowest id yesterday {was}, today {lo}"],
                 look_at=["input/pipeline/token_journal.py ensure_bcc_token_journal_table",
                          'grep -rn "bcc_token_journal" --include=*.py .'])
    entry = {"operation": "health_check", "model": "none", "input_tokens": 0,
             "output_tokens": 0, "meta": {"ok": True, "provider": "health_check"}}
    write_usage_entries(conn, user_id=0, recipe_id=None, entries=[entry])
    write_usage_entries(_conn(), user_id=0, recipe_id=None, entries=[entry])
    n = conn.execute("SELECT count(*) FROM bcc_token_journal WHERE operation = 'health_check'").fetchone()[0]
    conn.execute("DELETE FROM bcc_token_journal WHERE operation = 'health_check'")
    conn.commit()
    if n == 2:
        r.ok("token journal keeps what is written (2 test rows written from 2 connections, both read back, deleted)")
    else:
        _problem(r, f"token journal: wrote 2 test rows, {n} read back",
                 expected="2 rows written through write_usage_entries (two connections) are both kept",
                 evidence=[f"{n} of 2 read back", "logs/db_errors/ (today's file)"],
                 look_at=["input/pipeline/token_journal.py"])
    day = conn.execute("SELECT count(*) FROM bcc_token_journal "
                       "WHERE created_at::timestamptz > now() - interval '24 hours'").fetchone()[0]
    r.note(f"token journal: {day:,} model calls recorded in the last 24 hours")
    return lo if lo is not None else was


def _one_off(site: str) -> bool:
    """A database error raised by a hand-typed query, not by the app: code read
    from stdin or -c ("<stdin>", "<string>"), or a script outside the project
    (an absolute path - app files are recorded relative to the project)."""
    path = (site or "").split(" ")[0]
    return path.startswith("<") or bool(re.match(r"^[A-Za-z]:[/\\]", path))


def check_db_errors(r) -> None:
    since = dt.datetime.now() - dt.timedelta(hours=24)
    entries = []
    for f in sorted(glob.glob(str(ERRORS_DIR / "*.jsonl")))[-2:]:
        for line in open(f, encoding="utf-8", errors="replace"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if dt.datetime.fromisoformat(e["at"]) >= since:
                entries.append(e)
    if not ERRORS_DIR.exists():
        _problem(r, "logs/db_errors/ does not exist: the database layer is not recording its errors",
                 expected="pg_compat writes every error it raises to logs/db_errors/<date>.jsonl",
                 look_at=["input/pipeline/pg_compat.py _record_error"])
        return
    groups = Counter((e["site"], e["kind"], re.sub(r"\d+", "N", e["error"])[:120]) for e in entries)
    sample = {}
    for e in entries:
        sample.setdefault((e["site"], e["kind"], re.sub(r"\d+", "N", e["error"])[:120]), e)
    bad = normal = adhoc = 0
    for (site, kind, msg), n in groups.most_common():
        why = next((w for s, m, w in EXPECTED_DB_ERRORS if site.startswith(s) and m in msg), None)
        if _one_off(site):
            # A query typed by hand (python -c, a heredoc, a scratch script in a
            # temp folder) is not an app path: 9 of 12 "problems" on 2026-12-21
            # were these. Counted on one line, never a failure.
            adhoc += n
        elif why:
            normal += n
        elif DB_ERROR_FAIL.search(kind) or DB_ERROR_FAIL.search(msg):
            bad += n
            ex = sample[(site, kind, msg)]
            _problem(r, f"database error x{n} at {site}: {kind}: {msg}",
                     expected="no missing table/column, unported SQLite, syntax error or re-create at any call site",
                     evidence=[f"first at {ex['at']} in process {ex['process']} (pid {ex['pid']})",
                               f"SQL: {ex['sql']}",
                               f"full record: logs/db_errors/{ex['at'][:10]}.jsonl"],
                     look_at=[site.split(" ")[0], "input/pipeline/pg_compat.py (translation rules)"])
        else:
            r.note(f"database error x{n} at {site}: {kind}: {msg}")
    if adhoc:
        r.note(f"{adhoc} database error(s) from one-off queries typed outside the app (not app paths)")
    if not bad:
        r.ok(f"no database errors that mean a broken path ({len(entries)} recorded in 24h"
             + (f", {normal} of them normal" if normal else "")
             + (f", {adhoc} from one-off queries" if adhoc else "") + ")")


def _recent_lines(path: Path, since: dt.datetime, tail_bytes: int = 40_000_000):
    """Lines of a big log from the last 24 hours (stamped '[YYYY-MM-DD HH:MM:SS...')."""
    if not path.exists():
        return []
    with open(path, "rb") as fh:
        fh.seek(max(0, path.stat().st_size - tail_bytes))
        text = fh.read().decode("utf-8", errors="replace")
    keep, on = [], False
    stamp = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
    for line in text.splitlines():
        m = stamp.match(line)
        if m:
            on = dt.datetime.fromisoformat(m.group(1)) >= since
        if on:
            keep.append(line)
    return keep


def check_logs(r) -> None:
    since = dt.datetime.now() - dt.timedelta(hours=24)
    hits, first = Counter(), {}
    for line in _recent_lines(SERVER_LOG, since):
        m = BAD_LOG_LINES.search(line)
        if m:
            k = ("uvicorn_stdout.log", m.group(0).lower())
            hits[k] += 1
            first.setdefault(k, line.strip())
    for f in glob.glob(str(JOB_LOGS / "*.log")):
        if dt.datetime.fromtimestamp(os.path.getmtime(f)) < since:
            continue
        for line in open(f, encoding="utf-8", errors="replace"):
            m = BAD_LOG_LINES.search(line)
            if m:
                k = ("logs/" + os.path.basename(f), m.group(0).lower())
                hits[k] += 1
                first.setdefault(k, line.strip())
    for (where, what), n in hits.most_common(15):
        _problem(r, f"log line x{n} in {where}: '{what}'",
                 expected="no line meaning a broken database path in the last 24h of logs",
                 evidence=[f"file: {where}", f"first line: {first[(where, what)][:300]}"],
                 look_at=["the code that printed that line (grep its text)",
                          "logs/db_errors/ for the same time"])
    if not hits:
        r.ok("server and job logs of the last 24h hold no broken-database lines")


def _vec(x):
    import numpy as np
    if isinstance(x, (bytes, bytearray, memoryview)):
        return np.frombuffer(bytes(x), dtype=np.float32)
    return np.asarray(x, dtype=np.float32)


def staff_headers() -> dict:
    """The server is members-only (controlled beta, 2026-12-19), so a check signs
    in as the curator with a 10-minute token minted from this machine's secret."""
    from input.pipeline import auth as auth_lib
    tok = auth_lib.mint_master_token(ttl=600)
    return {"X-Self-User-Id": "0", "X-Master-Token": tok} if tok else {}


def staff_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers=staff_headers())


def check_features(r, conn) -> None:
    try:
        with urllib.request.urlopen(staff_request(SEARCH_URL), timeout=30) as resp:
            rows = json.loads(resp.read()).get("rows") or []
        names = [((x.get("data") or {}).get("name") or "") for x in rows]
        if any("chowder" in n.lower() for n in names):
            r.ok(f"search 'chowder' finds chowders ({len(rows)} rows, first: {names[0][:50]})")
        else:
            _problem(r, f"search 'chowder' found no chowder (rows: {names[:3]})",
                     expected="GET /recipes/search?q=chowder returns chowder recipes",
                     evidence=[SEARCH_URL, f"rows returned: {names[:5]}"],
                     look_at=['save_recipe_api.py the /recipes/search endpoint', "the fts tsvector columns (pgmigrate)"])
    except Exception as e:  # noqa: BLE001
        _problem(r, f"search did not answer: {type(e).__name__}: {e}",
                 expected="the server answers search on 127.0.0.1:8009",
                 evidence=[SEARCH_URL, "uvicorn_stdout.log / uvicorn_stderr.log tail"],
                 look_at=["sc query BCC (is the service up?)", "save_recipe_api.py /recipes/search"])
    from input.pipeline import vector_store as vs
    probes = (
        ("dish similarity", "SELECT name, embedding FROM dishes WHERE embedding IS NOT NULL ORDER BY name LIMIT 1",
         lambda v: vs.find_similar_dishes(conn, v, k=5), "name"),
        ("recipe similarity", "SELECT id, embedding FROM master_recipes WHERE embedding IS NOT NULL ORDER BY id LIMIT 1",
         lambda v: vs.find_similar_master_recipes(conn, v, k=5), "id"),
        ("product similarity", "SELECT product_id, embedding FROM products WHERE embedding IS NOT NULL ORDER BY product_id LIMIT 1",
         lambda v: vs.find_similar_products(conn, v, k=5), "product_id"),
    )
    for label, sql, run, key in probes:
        try:
            row = conn.execute(sql).fetchone()
            if not row:
                r.note(f"{label}: nothing has an embedding to test with")
                continue
            hits = run(_vec(row[1]))
            top = hits[0] if hits else {}
            if hits and str(top.get(key)) == str(row[0]) and float(top.get("distance", 1)) < 0.01:
                r.ok(f"{label}: finds the item itself first, then {len(hits) - 1} neighbours")
            else:
                _problem(r, f"{label}: asked with {row[0]!r}'s own vector, got {[h.get(key) for h in hits[:3]]}",
                         expected="the item's own vector finds the item first at distance ~0",
                         evidence=[f"query: {sql}", f"results: {hits[:3]}"],
                         look_at=["input/pipeline/vector_store.py (the Postgres branch)"])
        except Exception as e:  # noqa: BLE001
            _problem(r, f"{label} raised {type(e).__name__}: {e}",
                     expected="similarity search answers",
                     evidence=[f"query: {sql}", f"error: {type(e).__name__}: {e}"],
                     look_at=["input/pipeline/vector_store.py"])


MAIL_LOGS = HERE / "logs" / "mail"
# mailkit's kinds that mean OUR side is broken (every message would fail alike);
# "address" and "refused" are usually one person's typo or mailbox.
MAIL_BROKEN = {"config", "connect", "tls", "timeout", "auth", "message", "other"}


def check_mail(r) -> None:
    """Can mail go, and did it? A sign-in email that fails must not stay silent."""
    import mailkit
    from input.pipeline import mailer
    for stream in (mailer.TRANSACTIONAL, mailer.BULK):
        settings = mailer.settings_for(stream)
        if stream == mailer.BULK and not (settings.user and settings.password):
            r.note("bulk mail has no credentials yet; nothing to test")
            continue
        p = mailkit.check_login(settings)
        if p["ok"]:
            r.ok(f"the mail server accepts our {stream} sign-in ({p['elapsed_ms']} ms; nothing sent)")
        else:
            _problem(r, f"the mail server refused the {stream} stream: {p['kind']}: {p['error']}",
                     expected=f"mailkit.check_login signs in for the {stream} stream",
                     evidence=[f"kind {p['kind']}: {p['error']}", f"host {settings.host}:{settings.port}"],
                     look_at=[".env SMTP_HOST / SMTP_PORT / SMTP_TX_* / SMTP_BULK_*",
                              "system_config mail_from_* (Mail settings)", "the mail provider's dashboard"])
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    sent, failed = 0, []
    for f in sorted(glob.glob(str(MAIL_LOGS / "*.jsonl")))[-2:]:
        for line in open(f, encoding="utf-8", errors="replace"):
            try:
                e = json.loads(line)
                at = dt.datetime.fromisoformat(e["at"])
            except (ValueError, KeyError):
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=dt.timezone.utc)
            if at < since:
                continue
            if e.get("ok"):
                sent += 1
            else:
                failed.append(e)
    by_kind = Counter(e.get("kind") or "other" for e in failed)
    for kind, n in by_kind.most_common():
        ex = next(e for e in failed if (e.get("kind") or "other") == kind)
        if kind in MAIL_BROKEN or n >= 5:
            _problem(r, f"{n} email(s) failed in 24h: {kind}: {ex.get('error')}",
                     expected="every email goes (a broken kind fails every message alike)",
                     evidence=[f"first: {ex.get('at')} {ex.get('stream')} to {ex.get('to')} "
                               f"subject {ex.get('subject')!r}", f"full records: logs/mail/{ex['at'][:10]}.jsonl"],
                     look_at=["input/pipeline/mailer.py", "../mailkit (send)", ".env SMTP_*"])
        else:
            r.note(f"{n} email(s) not delivered in 24h ({kind}): e.g. to {ex.get('to')}: {ex.get('error')}")
    if not any(k in MAIL_BROKEN for k in by_kind) and all(n < 5 for n in by_kind.values()):
        r.ok(f"mail in the last 24h: {sent} sent, {len(failed)} not delivered")


def check_jobs(r, conn) -> None:
    rows = conn.execute(
        "SELECT id, type, error_detail, log_filename FROM jobs WHERE status = 'error' "
        "AND finished_at::timestamptz > now() - interval '24 hours' ORDER BY id").fetchall()
    db_bad = [x for x in rows if DB_ERROR_FAIL.search(x[2] or "") or BAD_LOG_LINES.search(x[2] or "")]
    for jid, typ, err, logf in db_bad:
        _problem(r, f"job #{jid} {typ} failed on a database error: {(err or '')[:140]}",
                 expected="no job fails on a database error",
                 evidence=[f"job #{jid}, log: logs/{logf}" if logf else f"job #{jid}",
                           f"error: {(err or '')[:400]}"],
                 look_at=[f"the {typ} job code (python -m jobs)", "logs/db_errors/ for the same time"])
    others = len(rows) - len(db_bad)
    if not db_bad:
        r.ok("no job failed on a database error in the last 24h"
             + (f" ({others} failed for other reasons)" if others else ""))
    elif others:
        r.note(f"{others} more job(s) failed for other reasons")

# --------------------------------------------------------------- G. what should have run

# Windows scheduled tasks this app depends on, and the most hours that may pass
# between runs. (The backup check is this program; it cannot judge itself.)
EXPECTED_TASKS = {
    "BCC Recipes DB Backup": 26,   # nightly 01:30: backup, standby sync, offsite
    "BCC Dish Schedule": 2,        # hourly: bcc_schedule.bat -> due dish refreshes + scheduled jobs
}
SCHEDULE_LOG = HERE / "jobs_schedule.log"
# A table written on at least this many of the 14 days before yesterday is written
# by something that runs daily; if nothing reached it yesterday or today, that
# something stopped.
DAILY_DAYS = 10
_TS_COLUMNS = ("created_at", "updated_at", "ts", "captured_at", "fetched_at", "at")


def is_admin() -> bool:
    """True when this process runs with admin rights. The backup task is registered
    elevated, so a session without them cannot see it (the 06:00 check runs elevated)."""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return True


def check_tasks(r) -> None:
    import subprocess
    for name, max_h in EXPECTED_TASKS.items():
        out = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "LIST", "/V"],
                             capture_output=True, text=True, timeout=60).stdout
        res = re.search(r"Last Result:\s*(-?\d+)", out)
        when = re.search(r"Last Run Time:\s*(.+)", out)
        if (not res or not when) and not is_admin():
            r.note(f"scheduled task '{name}' not checked: it is visible only with admin rights "
                   f"(the 06:00 check has them)")
            continue
        if not res or not when:
            _problem(r, f"scheduled task '{name}' was not found (it should exist and run every {max_h}h "
                        f"or less)",
                     expected=f"Windows task '{name}' exists",
                     evidence=[f'schtasks /Query /TN "{name}" found nothing'],
                     look_at=["Task Scheduler (elevated)", "the .bat it runs (bcc_*.bat)"])
            continue
        code = int(res.group(1))
        try:
            last = dt.datetime.strptime(when.group(1).strip(), "%m/%d/%Y %I:%M:%S %p")
        except ValueError:
            _problem(r, f"scheduled task '{name}': cannot read its last run time {when.group(1).strip()!r}",
                     expected="schtasks reports a last run time", look_at=["health_check.py check_tasks"])
            continue
        age = (dt.datetime.now() - last).total_seconds() / 3600
        if age > max_h:
            _problem(r, f"scheduled task '{name}' has not run for {age:.0f}h (expected every {max_h}h or less)",
                     expected=f"'{name}' runs at least every {max_h}h",
                     evidence=[f"last run {last:%Y-%m-%d %H:%M}, result {code}"],
                     look_at=["Task Scheduler: is it disabled, or its trigger expired?",
                              "backup.log / jobs_schedule.log"])
        elif code not in (0, 267009):          # 267009 = running now
            _problem(r, f"scheduled task '{name}' last run ended with result {code} (0x{code & 0xFFFFFFFF:X})",
                     expected=f"'{name}' ends with result 0",
                     evidence=[f"last run {last:%Y-%m-%d %H:%M}"],
                     look_at=["backup.log (the backup)" if "Backup" in name else "jobs_schedule.log (the hourly schedule)"])
        else:
            r.ok(f"scheduled task '{name}' ran {age:.1f}h ago, result 0")


def check_dish_schedule(r) -> None:
    """bcc_schedule.bat appends a '---- exit N (date) ----' line every hour, and either
    runs a pass of due dish refreshes or says how long ago the last pass was."""
    if not SCHEDULE_LOG.exists():
        _problem(r, "jobs_schedule.log is missing: the hourly schedule has never written",
                 expected="bcc_schedule.bat appends to jobs_schedule.log every hour",
                 look_at=["bcc_schedule.bat", "Task Scheduler 'BCC Dish Schedule'"])
        return
    with open(SCHEDULE_LOG, "rb") as fh:
        fh.seek(max(0, SCHEDULE_LOG.stat().st_size - 400_000))
        tail = fh.read().decode("utf-8", errors="replace")
    # Windows pads a one-digit hour with a SPACE ("12/21/2026  0:00:05.47"): with
    # a single space here every run from midnight to 9 a.m. went unseen and the
    # 06:00 check reported "last finished 7h ago" (2026-12-21) while every tick ran.
    exits = [(c, f"{d} {t}") for c, d, t in re.findall(
        r"---- exit (-?\d+) \(\w+ (\d\d/\d\d/\d{4})\s+([\d:]+)\.\d+\) ----", tail)]
    if not exits:
        _problem(r, "jobs_schedule.log has no finished hourly run in its last 400 KB",
                 expected="a '---- exit N (...) ----' line every hour",
                 evidence=["tail of jobs_schedule.log"], look_at=["bcc_schedule.bat"])
        return
    code, when = exits[-1]
    age = (dt.datetime.now() - dt.datetime.strptime(when, "%m/%d/%Y %H:%M:%S")).total_seconds() / 3600
    if age > 2:
        _problem(r, f"the hourly schedule last finished {age:.0f}h ago",
                 expected="the hourly schedule finishes at least every 2h",
                 evidence=[f"last finish {when}", "tail of jobs_schedule.log"],
                 look_at=["Task Scheduler 'BCC Dish Schedule'", "bcc_schedule.bat (a run that hangs?)"])
    elif code != "0":
        _problem(r, f"the hourly schedule's last run exited {code}",
                 expected="exit 0", evidence=[f"run finished {when}", "the lines before it in jobs_schedule.log"],
                 look_at=["bcc_schedule.bat", "python -m jobs (the scheduled job that failed)"])
    else:
        r.ok(f"the hourly schedule finished {age * 60:.0f} min ago, exit 0")
    lp = re.findall(r"Last pass ([\d.]+)h ago; interval is (\d+)h", tail.split("---- exit")[-2] if tail.count("---- exit") > 1 else tail)
    if lp:
        ago, every = float(lp[-1][0]), float(lp[-1][1])
        if ago > every * 1.5:
            _problem(r, f"dish refresh passes: the last was {ago:.0f}h ago, they are due every {every:.0f}h",
                     expected=f"a dish refresh pass at least every {every * 1.5:.0f}h",
                     evidence=["jobs_schedule.log 'Last pass' lines"],
                     look_at=["the dish schedule code bcc_schedule.bat runs"])
        else:
            r.ok(f"dish refresh passes on time (last {ago:.0f}h ago, due every {every:.0f}h)")


def check_scheduled_jobs(r, conn) -> None:
    rows = conn.execute(
        "SELECT name, interval_hours, last_run_at::text, last_status, last_job_id "
        "FROM scheduled_jobs WHERE enabled = 1 ORDER BY name").fetchall()
    now = dt.datetime.now(dt.timezone.utc)
    late = 0
    for name, every, last, status, job_id in rows:
        if not last:
            _problem(r, f"scheduled job '{name}' has never run (due every {every:g}h)",
                     expected=f"'{name}' runs every {every:g}h", evidence=["scheduled_jobs.last_run_at is empty"],
                     look_at=["scheduled_jobs table", "jobs_schedule.log"])
            late += 1
            continue
        t = dt.datetime.fromisoformat(last.replace(" ", "T").replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        age = (now - t).total_seconds() / 3600
        if age > every * 1.5 + 2:
            _problem(r, f"scheduled job '{name}' last ran {age:.0f}h ago; it is due every {every:g}h",
                     expected=f"'{name}' runs within {every * 1.5 + 2:g}h of its last run",
                     evidence=[f"last run {last} (job #{job_id})", "jobs_schedule.log 'Running scheduled job' lines"],
                     look_at=["jobs_schedule.log", "the scheduler in python -m jobs"])
            late += 1
        elif status != "success":
            _problem(r, f"scheduled job '{name}' last run (job #{job_id}) ended '{status}'",
                     expected=f"'{name}' succeeds",
                     evidence=[f"job #{job_id}: jobs.error_detail and its log in logs/"],
                     look_at=[f"the {name} job code"])
            late += 1
    if not late:
        r.ok(f"all {len(rows)} scheduled jobs ran on time and succeeded")


_SLOW_LINE = re.compile(r"\[SLOW\] (u\d+|ip\S+) at (\d+) data requests/min")
_QUOTA_REFUSED = re.compile(r"\[QUOTA\] user (-?\d+) refused")
_THROTTLED = re.compile(r"\[AUTH\] throttled (\S+) from (\S+)")
OFFICE_ADDRESSES = {"108.20.73.154", "108.20.73.155", "127.0.0.1", "::1"}


def _who(conn, uid) -> str:
    try:
        row = conn.execute("SELECT name, email, role FROM users WHERE user_id = ?", (int(uid),)).fetchone()
    except (TypeError, ValueError):
        row = None
    if not row:
        return f"user {uid} (account since deleted - a test account?)"
    return f"user {uid} {row[0] or ''} <{row[1] or '?'}>{'' if (row[2] or 'member') == 'member' else ' (' + row[2] + ')'}"


def check_heavy_readers(r, conn) -> None:
    """Who leaned on the reading limits and the sign-in limits in the last 24h.
    Notes only. The limits themselves (save_recipe_api: _curated_allowance,
    _slowdown, _attempt_gate) do the refusing; this makes it visible."""
    from input.pipeline.system_config import get_setting
    try:
        budget = max(1, int(get_setting("member_daily_curated_rows", 3000)))
    except Exception:  # noqa: BLE001
        budget = 3000
    since = dt.datetime.now() - dt.timedelta(hours=24)
    slowed, peak, refused, throttled = Counter(), {}, Counter(), Counter()
    for line in _recent_lines(SERVER_LOG, since):
        if m := _SLOW_LINE.search(line):
            slowed[m.group(1)] += 1
            peak[m.group(1)] = max(peak.get(m.group(1), 0), int(m.group(2)))
        elif m := _QUOTA_REFUSED.search(line):
            refused[m.group(1)] += 1
        elif m := _THROTTLED.search(line):
            throttled[(m.group(1), m.group(2))] += 1

    # --- reading -------------------------------------------------------------
    days = (dt.date.today() - dt.timedelta(days=1)).isoformat(), dt.date.today().isoformat()
    try:
        heavy = conn.execute("SELECT user_id, day, curated_rows FROM usage_daily "
                             "WHERE day IN (?, ?) AND curated_rows >= ? ORDER BY curated_rows DESC",
                             (*days, budget // 2)).fetchall()
    except Exception:  # noqa: BLE001  (table appears on first curated read)
        heavy = []
    for uid, day, rows in heavy[:10]:
        r.note(f"heavy reader: {_who(conn, uid)} read {rows} curated rows on {day} "
               f"({round(100 * rows / budget)}% of the {budget}-row daily budget)"
               + (f"; refused {refused[str(uid)]}x" if refused.get(str(uid)) else ""))
    for uid, n in refused.items():
        if not any(str(h[0]) == uid for h in heavy):
            r.note(f"heavy reader: {_who(conn, uid)} hit the daily budget and was refused {n}x")
    for key, n in slowed.most_common(10):
        who = _who(conn, key[1:]) if key.startswith("u") else f"address {key[2:]}"
        r.note(f"slowed: {who} for ~{n} minute(s), peak {peak[key]} data requests/min")
    if not heavy and not refused and not slowed:
        r.ok(f"no heavy readers in 24h (nobody past half the {budget}-row daily budget, nobody slowed)")

    # --- sign-in guessing -------------------------------------------------------
    try:
        rows = conn.execute(
            "SELECT account, address, count(*) FROM auth_attempts "
            "WHERE ok = 0 AND at >= ? GROUP BY account, address ORDER BY count(*) DESC",
            (since.timestamp(),)).fetchall()
    except Exception:  # noqa: BLE001  (table appears on the first sign-in)
        rows = []
    total = sum(n for _, _, n in rows)
    by_addr = Counter()
    for acct, addr, n in rows:
        by_addr[addr] += n
    for acct, addr, n in rows[:8]:
        if n < 3:
            continue
        name = _who(conn, acct.split(":")[1]) if re.match(r"^(uid|unlock|2fa):\d+$", acct or "") else (acct or "(no account)")
        kind = {"unlock": "admin unlock", "2fa": "two-factor"}.get((acct or "").split(":")[0], "sign-in")
        r.note(f"failed {kind}: {name} x{n} from {addr}"
               + ("" if addr in OFFICE_ADDRESSES else "  <- outside the office"))
    for addr, n in by_addr.most_common(3):
        accts = sum(1 for _, a, _ in rows if a == addr)
        if accts >= 5:
            r.note(f"one address tried {accts} accounts ({n} failures): {addr} - looks like password spraying")
    for (acct, addr), n in throttled.most_common(5):
        r.note(f"sign-in limit made {acct} from {addr} wait {n}x")
    if total == 0:
        r.ok("no failed sign-ins in 24h")
    elif not any(n >= 3 for _, _, n in rows) and not throttled:
        r.ok(f"{total} failed sign-in(s) in 24h, none repeated 3+ times")


def check_gateway(r, conn) -> None:
    """The book gateway (MCP, input/pipeline/book_gateway.py): calls in the last
    24h by tool, and any that FAILED (an exception inside a tool, not a polite
    'no such dish'). Quiet when nobody called it."""
    try:
        rows = conn.execute(
            "SELECT tool, count(*), count(*) FILTER (WHERE error <> '' AND error NOT LIKE 'The book%' "
            "AND error NOT LIKE 'That is not%' AND error NOT LIKE 'No such%'), max(ms) "
            "FROM gateway_calls WHERE at > now() - interval '24 hours' GROUP BY tool ORDER BY 2 DESC").fetchall()
    except Exception:  # noqa: BLE001  (table appears on the first gateway call)
        conn.rollback()
        return
    if not rows:
        return
    r.note("book gateway: " + ", ".join(f"{t} {n} (slowest {mx} ms)" for t, n, _f, mx in rows))
    failed = [(t, f) for t, _n, f, _mx in rows if f]
    if failed:
        _problem(r, "book gateway tools failed: " + ", ".join(f"{t} x{f}" for t, f in failed),
                 expected="every gateway call answers (errors are only polite 'not found' replies)",
                 evidence=["SELECT * FROM gateway_calls WHERE error <> '' ORDER BY at DESC LIMIT 20"],
                 look_at=["input/pipeline/book_gateway.py", "server log lines starting [GATEWAY]"])


def check_paid_services(r, conn) -> None:
    """A paid service out of plan quota (input/pipeline/paid_service.py), and the
    pages lost to it: fetch failures that would have made their dish's list."""
    try:
        rows = conn.execute("SELECT service, since, last_seen, refused, reason FROM paid_service_outages").fetchall()
    except Exception:  # noqa: BLE001  (table appears on the first outage)
        conn.rollback()
        return
    for service, since, last_seen, refused, reason in rows:
        lost = conn.execute(
            "SELECT count(*) FROM dish_rejects r JOIN dishes d ON d.name = r.dish_name "
            "WHERE r.reason LIKE 'fetch-failed%' AND r.created_at >= ? AND r.ou >= d.last_run_bottom_ou",
            (since,)).fetchone()[0]
        _problem(r, f"the paid {service} is OUT OF PLAN QUOTA since {since[:16]} UTC "
                    f"({refused} refusals; {lost} fetch-failed pages since then would have made their dish's list)",
                 expected="the paid fetch service answers (plan renewed, card current)",
                 evidence=[reason, f"last refusal {last_seen}"],
                 look_at=["the provider's dashboard: plan and billing", "input/pipeline/paid_service.py"])


def check_service(r) -> None:
    import subprocess
    out = subprocess.run(["sc", "query", "BCC"], capture_output=True, text=True, timeout=30).stdout
    if "RUNNING" in out:
        r.ok("the BCC service is running")
    else:
        _problem(r, "the BCC service is NOT running: " + " ".join(out.split())[:120],
                 expected="NSSM service BCC is RUNNING",
                 evidence=["uvicorn_stderr.log tail (why it stopped)"],
                 look_at=["bcc_restart.bat (I run it)", "uvicorn_stderr.log"])


def check_daily_writers(r, conn) -> None:
    """Tables something writes every day: did anything write them yesterday or today?
    Tables written only when the curator runs something (the setting
    health_on_demand_tables) are noted when quiet, never reported as stopped."""
    from input.pipeline.system_config import get_setting
    try:
        on_demand = set(get_setting("health_on_demand_tables", []) or [])
    except Exception:  # noqa: BLE001
        on_demand = set()
    cols = {}
    for t, c in conn.execute("SELECT table_name, column_name FROM information_schema.columns "
                             "WHERE table_schema = 'public'").fetchall():
        cols.setdefault(t, set()).add(c)
    today = dt.date.today()
    lo, hi = (today - dt.timedelta(days=16)).isoformat(), (today - dt.timedelta(days=1)).isoformat()
    stopped, quiet, watched = [], [], 0
    for t in sorted(cols):
        c = next((x for x in _TS_COLUMNS if x in cols[t]), None)
        if not c:
            continue
        day = f'left("{c}"::text, 10)'
        before, recent = conn.execute(
            f'SELECT count(DISTINCT {day}) FILTER (WHERE {day} < ?), '
            f'count(*) FILTER (WHERE {day} >= ?) FROM "{t}" WHERE {day} >= ?',
            (hi, hi, lo)).fetchone()
        if (before or 0) >= DAILY_DAYS:
            watched += 1
            if not recent:
                (quiet if t in on_demand else stopped).append((t, c, before))
    if quiet:
        r.note(f"not written yesterday or today, as expected on a day with no new dishes or "
               f"harvests: {', '.join(t for t, _, _ in quiet)}")
    for t, c, n in stopped:
        _problem(r, f"table {t} was written on {n} of the 14 days before yesterday, and nothing since "
                    f"(by {c}): whatever writes it has stopped",
                 expected=f"{t} is written daily, as it was on {n} of the previous 14 days",
                 evidence=[f'SELECT max({c}) FROM {t}', "logs/db_errors/ and job logs since the last write"],
                 look_at=[f'grep -rn "INSERT INTO {t}\\|UPDATE {t}" --include=*.py .  (its writers)',
                          "scheduled_jobs / jobs_schedule.log (did the writer run?)"])
    if not stopped:
        r.ok(f"every table written daily ({watched - len(quiet)} of them) was written yesterday or today")


def run_expected(r, conn) -> None:
    for name, fn in (("tasks", lambda: check_tasks(r)),
                     ("hourly schedule", lambda: check_dish_schedule(r)),
                     ("scheduled jobs", lambda: check_scheduled_jobs(r, conn)),
                     ("service", lambda: check_service(r)),
                     ("daily writers", lambda: check_daily_writers(r, conn))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            _problem(r, f"the {name} check itself failed: {type(e).__name__}: {e}",
                     expected="every check runs to its verdict", look_at=["health_check.py"])


def run(r) -> None:
    """Add sections F and G's lines to a report (backup_check's, or our own)."""
    prev = {}
    if STATE.exists():
        try:
            prev = json.loads(STATE.read_text(encoding="utf-8"))
        except ValueError:
            prev = {}
    try:
        conn = _conn()
    except Exception as e:  # noqa: BLE001
        _problem(r, f"could not open the database: {type(e).__name__}: {e}",
                 expected="Postgres answers (BCC_PG_DSN in .env)",
                 look_at=["the PostgreSQL service on this machine", "input/pipeline/db.py"])
        return
    state = {"at": dt.datetime.now().isoformat(timespec="seconds")}
    for name, fn in (("tables", lambda: state.__setitem__("counts", check_tables_and_rows(r, conn, prev))),
                     ("journal", lambda: state.__setitem__("journal_min_id", check_journal(r, conn, prev))),
                     ("db errors", lambda: check_db_errors(r)),
                     ("logs", lambda: check_logs(r)),
                     ("features", lambda: check_features(r, conn)),
                     ("mail", lambda: check_mail(r)),
                     ("jobs", lambda: check_jobs(r, conn)),
                     ("readers", lambda: check_heavy_readers(r, conn)),
                     ("gateway", lambda: check_gateway(r, conn)),
                     ("paid services", lambda: check_paid_services(r, conn))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            _problem(r, f"the {name} check itself failed: {type(e).__name__}: {e}",
                     expected="every check runs to its verdict", look_at=["health_check.py"])
    r.section("G")
    run_expected(r, conn)
    if "counts" in state:            # keep yesterday's numbers if today's count failed
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps({**prev, **state}, indent=1), encoding="utf-8")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    r = Report()
    r.section("F")
    run(r)
    import socket
    print(compose(r, host=socket.gethostname(), when=f"{dt.datetime.now():%Y-%m-%d %H:%M}")[1])
    return 1 if r.fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
