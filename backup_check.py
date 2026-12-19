"""backup_check.py — did last night's backup and standby sync ACTUALLY work? Email if not.
(The sync is bcc_sync_standby.ps1 -Standby <the standby>; its "standby sync exit code:"
marker is written by bcc_backup_scheduled.bat. Since 2026-12-01 BAILEY is live and feeds
MARLEY_SVR; until the 11-30 flip MARLEY_SVR fed BAILEY.)

Runs as its OWN scheduled task ("BCC Backup Check", 07:00), four hours after the 03:00
backup, NOT as the backup's last line: on 2026-09-19 Windows killed the backup task at
its 30-minute limit (result 0x41306) and nothing said so — a check at the end of a
killed script never runs. For the same reason it trusts OUTCOMES, not the exit codes the
backup wrote about itself:

  A. ADAM      newest recipes .db / .sql.gz / training .db / media are < 26h old, not
               shrunken, and the recipes copy passes SQLite's own structure check
               (PRAGMA quick_check) and holds the recipes. Until 2026-11-29 this only
               opened the file and counted rows, and called two damaged copies "ok".
               When the newest copy is bad it walks back and names the newest GOOD one.
  B. the run   the last block of backup.log is from last night, reached its FINAL stage
               (a killed run stops short), and no stage reported failure. The dump
               verifier's row-count mismatch is a note, not an alarm, when it is tiny:
               jobs writing at 03:00 made it fire on 09-13 and 09-16 (1-19 rows).
  C. the task  Task Scheduler's last result for the backup task is 0.
  D. standby   answers AND serves exactly the recipe count of the snapshot it was
               meant to load. "standby sync exit code: 0" proves the script ended, not
               that the standby has the data.
  E. offsite   Google Drive holds a recipes_*.sql.gz from last night.
  F. app       health_check.py: tables and rows kept, token journal keeps what is
               written, database errors (swallowed ones too), log lines, search and
               similarity answer as expected, jobs. Added 2026-12-19.
  On Postgres (DB_BACKEND=postgres, from the engine cut-over) A reads the bcc_*.dump
  instead: restore-verified, fresh, not shrunken; D compares against its counts.json;
  E looks for bcc_*.dump.

The report is emailed every morning to the admin (setting `alert_email`); when anything
failed it carries a block to paste into Claude Code to have the problem fixed. Any failure
also ->
with a subject that says what is wrong in plain words, AND an open alert (key `backup`)
that every admin page shows across the top until a later check passes.
    python backup_check.py                # check; email the report (every morning, good or bad)
    python backup_check.py --always-email # the same (kept for old task lines)
    python backup_check.py --no-email     # print only
Exit code 0 = all good, 1 = something failed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAM = Path(r"\\Adam\tbotb\Backups\recipes-db")
LOG = HERE / "backup.log"
TASK = "BCC Recipes DB Backup"
BAILEY = "https://recipes.tbotb.com"  # bailey.tbotb.com switched off 2026-12-19 (same machine)
# The standby each live host feeds, and how to ask it for its recipe count: BAILEY through
# its tunnel name; MARLEY_SVR (2026-12-01, warm, no tunnel) over SSH to its own port 8009.
STANDBY_OF = {"BAILEY": "MARLEY_SVR", "MARLEY_SVR": "BAILEY", "MARLEY2": "BAILEY"}
STANDBY_SSH = {"MARLEY_SVR": "johnlandry@192.168.1.196"}
SEARCH = "/recipes/search?user_id=0&sort=updated_desc&limit=1&facets=0"
RCLONE = r"C:\Users\john\bin\rclone.exe"
CLOUD = "gdrive:BCC-Backups/recipes-db"
MAX_AGE_H = 26
STAGES = [  # (marker in backup.log, acceptable exit codes; None = robocopy 0-7)
    ("exit code:", {0, 1}),                      # 1 is judged separately (verify mismatch)
    ("cloud sync exit code:", {0}),
    ("project mirror exit code:", None),
    ("recipe-core mirror exit code:", None),
    ("standby sync exit code:", {0}),
    ("cloud mirror exit code:", {0}),
    ("cloud media/training exit code:", {0}),
]


class Report:
    def __init__(self):
        self.lines, self.fails = [], []
        self.damaged = None          # last night's copy, when it failed the structure check
        self.headline_good = None    # the newest copy known to be sound
        self.sync_skipped = False    # this host feeds no standby (the bat skipped the sync)

    def ok(self, msg):
        self.lines.append(f"  ok    {msg}")

    def note(self, msg):
        self.lines.append(f"  note  {msg}")

    def fail(self, msg):
        self.lines.append(f"  FAIL  {msg}")
        self.fails.append(msg)


_STAMP = re.compile(r"_(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)(\d\d)")


def _age_h(p: Path) -> float:
    """Age of a backup file, from the timestamp IN ITS NAME when it has one.

    The copies are made with shutil.copy2, which preserves the SOURCE file's
    modification time - and a SQLite file's mtime moves only when its pages are
    rewritten, not on every insert. training.db read as "48h old" on 2026-09-23
    while last night's copy held 270 rows the previous one lacked: a fresh copy
    of a file whose mtime was two days old. The name's stamp is when the copy
    was made; the mtime is when the source last changed shape."""
    m = _STAMP.search(p.name)
    if m:
        y, mo, d, hh, mm, ss = map(int, m.groups())
        return (dt.datetime.now() - dt.datetime(y, mo, d, hh, mm, ss)).total_seconds() / 3600
    return (dt.datetime.now().timestamp() - p.stat().st_mtime) / 3600


def check_adam(r: Report) -> int | None:
    """-> the master recipe count inside the newest snapshot (for the BAILEY check)."""
    if not ADAM.exists():
        r.fail(f"ADAM share unreachable: {ADAM}")
        return None
    for pattern, label in (("recipes_*.db", "recipes database"), ("recipes_*.sql.gz", "SQL dump"),
                           ("training_*.db", "training database")):
        files = sorted(ADAM.glob(pattern), key=lambda p: p.name)   # dated names sort by copy time
        if not files:
            r.fail(f"ADAM has no {label} at all ({pattern})")
            continue
        new = files[-1]
        age = _age_h(new)
        if age > MAX_AGE_H:
            r.fail(f"newest {label} is {age:.0f}h old: {new.name}")
            continue
        if len(files) > 1 and new.stat().st_size < 0.9 * files[-2].stat().st_size:
            r.fail(f"{label} SHRANK: {new.name} is {new.stat().st_size / 1e6:.0f} MB, "
                   f"previous {files[-2].name} was {files[-2].stat().st_size / 1e6:.0f} MB")
            continue
        r.ok(f"{label}: {new.name}, {new.stat().st_size / 1e6:.0f} MB, {age:.1f}h old")
    media = ADAM / "media_latest.db"
    if not media.exists() or _age_h(media) > MAX_AGE_H:
        r.fail("media_latest.db missing or stale on ADAM")
    else:
        r.ok(f"media_latest.db, {media.stat().st_size / 1e6:.0f} MB, {_age_h(media):.1f}h old")
    dbs = sorted(ADAM.glob("recipes_*.db"), key=lambda p: p.name)
    if not dbs:
        return None
    state = _sound(dbs[-1])
    if state["ok"]:
        note = " (verified at backup time)" if Path(str(dbs[-1]) + ".verified").exists() else ""
        if state["master"] < 1000:
            r.fail(f"snapshot {dbs[-1].name} is sound but holds only {state['master']} master recipes")
        else:
            r.ok(f"snapshot is sound{note}: structure check passed, {state['master']:,} master recipes, "
                 f"{state['personal']:,} personal")
        r.headline_good = dbs[-1]
        return state["master"]
    # The newest copy is damaged. Say so, and find the newest one that is not.
    good = None
    for older in reversed(dbs[-8:-1]):
        if _sound(older)["ok"]:
            good = older
            break
    r.damaged = dbs[-1]
    r.headline_good = good
    r.fail(f"LAST NIGHT'S DATABASE COPY IS DAMAGED and cannot be restored from: {dbs[-1].name} ({state['why']}). "
           + (f"The newest good copy is {good.name}, {_age_h(good):.0f} hours old."
              if good else "None of the seven copies before it is sound either."))
    return None


def _sound(db: Path) -> dict:
    """Is this backup copy a database that can be restored? SQLite's structure check
    (quick_check: every page and row in order; about a minute over the network)
    plus the row counts. -> {ok, why, master, personal}"""
    try:
        # A plain path: SQLite reads a UNC path as given. query_only so nothing is written.
        c = sqlite3.connect(str(db), timeout=30)
        c.execute("PRAGMA query_only = 1")
        res = [x[0] for x in c.execute("PRAGMA quick_check").fetchmany(3)]
        if res != ["ok"]:
            c.close()
            return {"ok": False, "why": "structure check: " + res[0].replace("\n", "; ")[:120], "master": 0, "personal": 0}
        n = c.execute("SELECT COUNT(*) FROM master_recipes WHERE user_id = 0").fetchone()[0]
        personal = c.execute("SELECT COUNT(*) FROM recipes").fetchone()[0]
        c.close()
        return {"ok": True, "why": "", "master": n, "personal": personal}
    except Exception as e:
        return {"ok": False, "why": f"{type(e).__name__}: {e}"[:140], "master": 0, "personal": 0}


def _when(p: Path) -> str:
    """'28 Nov 15:28' from a backup file's name."""
    m = _STAMP.search(p.name)
    if not m:
        return p.name
    y, mo, d, hh, mm, _ = map(int, m.groups())
    return dt.datetime(y, mo, d, hh, mm).strftime("%d %b %H:%M").lstrip("0")


def check_log(r: Report) -> None:
    if not LOG.exists():
        r.fail("backup.log does not exist")
        return
    text = LOG.read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r"=+ scheduled backup (.+?) =+", text)
    if len(blocks) < 3:
        r.fail("backup.log has no scheduled-backup block")
        return
    stamp, body = blocks[-2].strip(), blocks[-1]
    m = re.search(r"(\d\d)/(\d\d)/(\d{4})\s+(\d+):(\d\d)", stamp)
    if m:
        mo, d, y, hh, mm = map(int, m.groups())
        started = dt.datetime(y, mo, d, hh, mm)
        age = (dt.datetime.now() - started).total_seconds() / 3600
        if age > MAX_AGE_H:
            r.fail(f"the last backup run STARTED {age:.0f}h ago ({stamp}) — it did not run last night")
            return
        r.ok(f"last run started {stamp}")
    for marker, okcodes in STAGES:
        hit = re.search(r"^" + re.escape(marker) + r"\s*(-?\d+)", body, re.M)
        if marker == "standby sync exit code:" and "standby sync skipped" in body:
            r.note("standby sync skipped on this host")
            r.sync_skipped = True
            continue
        if not hit:
            r.fail(f"stage never finished: no '{marker}' line — the run was cut off before or during it")
            continue
        code = int(hit.group(1))
        good = (0 <= code <= 7) if okcodes is None else (code in okcodes)
        if not good:
            r.fail(f"stage failed: '{marker}' {code}")
    first = re.search(r"^exit code:\s*(\d+)", body, re.M)
    if first and int(first.group(1)) == 1:
        mism = re.findall(r"ROW COUNT MISMATCH (\w+): restored (\d+) vs live (\d+)", body)
        # A race, not corruption, when every table moved by a handful of rows
        # (<0.5% OR <= 20 rows: a 3-row change on a 277-row picks table is 1.1%
        # and set off the 2026-09-21 alarm). Corruption reads as a table missing
        # or a count off by hundreds.
        worst = max((abs(int(a) - int(b)) / max(int(b), 1) for _, a, b in mism), default=1.0)
        biggest = max((abs(int(a) - int(b)) for _, a, b in mism), default=10 ** 9)
        if mism and (worst < 0.005 or biggest <= 20) and "integrity_check: ok" in body:
            r.note("dump verifier saw " + ", ".join(f"{t} {a}/{b}" for t, a, b in mism)
                   + " — rows written while the backup ran, not corruption")
        else:
            r.fail("backup step exited 1 and it is NOT a small row-count race: "
                   + (", ".join(f"{t} restored {a} vs live {b}" for t, a, b in mism) or "see backup.log"))
    # The sync's heading names the standby ("== BAILEY: code + assets (incremental) ==",
    # since the 2026-10-17 rename); matching the old "== code + assets" missed it and
    # the whole night's log was searched, so prune's "deleted 27 files, 0 failed"
    # alarmed on 2026-10-29. No heading means no sync section to judge.
    _, found, rest = body.partition("code + assets")
    sync = rest.split("standby sync exit code", 1)[0] if found else ""
    bad = [ln for ln in re.findall(
        r"(?im)^.*(?:permission denied|rename failed|FAILED|not recognized as).*$", sync)
        if not re.search(r"(?i)\b0 failed\b", ln)]          # a zero count is not a failure
    if bad:
        r.fail(f"standby sync log has {len(bad)} error line(s), e.g. {bad[0].strip()[:110]}")
    elif "== sync done ==" in sync:
        r.ok("standby sync section clean, reached 'sync done'")


def check_task(r: Report) -> None:
    try:
        out = subprocess.run(["schtasks", "/Query", "/TN", TASK, "/FO", "LIST", "/V"],
                             capture_output=True, text=True, timeout=60).stdout
        res = re.search(r"Last Result:\s*(-?\d+)", out)
        when = re.search(r"Last Run Time:\s*(.+)", out)
        code = int(res.group(1)) if res else None
        if code == 0:
            r.ok(f"Task Scheduler: last result 0 ({when.group(1).strip() if when else '?'})")
        elif code == 267014:
            r.fail("Task Scheduler TERMINATED the backup task (0x41306) — it hit its time limit or was stopped")
        elif code == 267009:
            r.note("backup task is running right now")
        else:
            r.fail(f"Task Scheduler last result {code} (0x{(code or 0) & 0xFFFFFFFF:X})")
    except Exception as e:
        r.fail(f"could not query Task Scheduler: {type(e).__name__}: {e}")


def _standby_search(name: str) -> dict:
    """The standby's answer to SEARCH: over SSH to its own port when it has no tunnel."""
    if name in STANDBY_SSH:
        import health_check
        h = health_check.staff_headers()
        hdrs = "@{" + ";".join(f"'{k}'='{v}'" for k, v in h.items()) + "}"
        ps = (f"(Invoke-WebRequest -Uri 'http://127.0.0.1:8009{SEARCH}' -UseBasicParsing "
              f"-Headers {hdrs} -TimeoutSec 45).Content")
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", STANDBY_SSH[name],
                              f'powershell -NoProfile -Command "{ps}"'],
                             capture_output=True, text=True, timeout=90)
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout).strip().splitlines()[-1][:160])
        return json.loads(out.stdout)
    import health_check
    with urllib.request.urlopen(health_check.staff_request(f"{BAILEY}{SEARCH}"), timeout=45) as resp:
        return json.load(resp)


def _backend() -> str:
    """DB_BACKEND from the environment or .env, as backup_db.py decides it."""
    import os
    sys.path.insert(0, str(HERE))
    from pg_backup import load_env
    return (os.environ.get("DB_BACKEND") or load_env().get("DB_BACKEND") or "sqlite").strip().lower()


def check_adam_pg(r: Report) -> int | None:
    """Postgres (engine cut-over on): the newest bcc_*.dump is < 26h old, was RESTORE-
    verified (its .verified note exists only after pg_backup restored it into bcc_test
    and every table's count matched, and the ADAM copy proved byte-identical), and did
    not shrink. -> its master recipe count (from .counts.json) for the standby check."""
    if not ADAM.exists():
        r.fail(f"ADAM share unreachable: {ADAM}")
        return None
    dumps = sorted(ADAM.glob("bcc_*.dump"), key=lambda p: p.name)
    if not dumps:
        r.fail("ADAM has no Postgres dump at all (bcc_*.dump)")
        return None
    new = dumps[-1]
    age = _age_h(new)
    verified = Path(str(new) + ".verified").exists()
    if age > MAX_AGE_H:
        r.fail(f"newest Postgres dump is {age:.0f}h old: {new.name}")
    elif not verified:
        r.fail(f"last night's dump {new.name} was NOT restore-verified (no .verified note): do not trust it")
    elif len(dumps) > 1 and new.stat().st_size < 0.9 * dumps[-2].stat().st_size:
        r.fail(f"Postgres dump SHRANK: {new.name} is {new.stat().st_size / 1e6:.0f} MB, "
               f"previous {dumps[-2].name} was {dumps[-2].stat().st_size / 1e6:.0f} MB")
    else:
        r.ok(f"Postgres dump: {new.name}, {new.stat().st_size / 1e9:.2f} GB, {age:.1f}h old, "
             f"restore-verified into bcc_test")
    good = next((d for d in reversed(dumps) if Path(str(d) + ".verified").exists()), None)
    r.headline_good = good
    if good is None:
        return None
    try:
        counts = json.loads(good.with_suffix(".counts.json").read_text(encoding="utf-8"))["tables"]
    except Exception as e:  # noqa: BLE001
        r.note(f"no table counts beside {good.name}: {type(e).__name__}")
        return None
    master = int(counts.get("master_recipes") or 0)
    if master < 1000:
        r.fail(f"dump {good.name} holds only {master} master recipes")
    else:
        r.ok(f"dump holds {master:,} master recipes, {len(counts)} tables, {sum(counts.values()):,} rows")
    return master


def check_bailey(r: Report, snapshot_count: int | None) -> None:
    host = __import__("socket").gethostname().upper()
    name = STANDBY_OF.get(host, "BAILEY")
    try:
        d = _standby_search(name)
        total = int(d.get("total") or 0)
        newest = ((d.get("rows") or [{}])[0].get("updated_at") or "")[:19]
    except Exception as e:
        r.fail(f"{name} (the standby) is not answering: {type(e).__name__}: {e}")
        return
    if snapshot_count is None:
        r.note(f"{name} answers ({total:,} recipes) but there is no snapshot count to compare with")
    elif total == snapshot_count:
        r.ok(f"{name} serves last night's snapshot exactly: {total:,} recipes (newest change {newest})")
    else:
        r.fail(f"{name} is NOT on last night's snapshot: it serves {total:,} recipes, "
               f"the snapshot holds {snapshot_count:,} ({name}'s newest change: {newest})")


def check_cloud(r: Report) -> None:
    try:
        pattern = "bcc_*.dump" if _backend() == "postgres" else "recipes_*.sql.gz"
        out = subprocess.run([RCLONE, "lsf", CLOUD, "--include", pattern],
                             capture_output=True, text=True, timeout=180)
        names = sorted(n.strip() for n in out.stdout.splitlines() if n.strip())
        if out.returncode != 0 or not names:
            r.fail(f"offsite listing failed or empty: {(out.stderr or '').strip()[:160]}")
            return
        m = re.search(r"(?:recipes|bcc)_(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)", names[-1])
        age = (dt.datetime.now() - dt.datetime(*map(int, m.groups()))).total_seconds() / 3600 if m else 999
        if age > MAX_AGE_H:
            r.fail(f"newest OFFSITE dump is {age:.0f}h old: {names[-1]}")
        else:
            r.ok(f"offsite: {names[-1]} ({len(names)} dumps on Google Drive)")
    except Exception as e:
        r.fail(f"offsite check failed: {type(e).__name__}: {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--always-email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    r = Report()
    adam_check = check_adam_pg if _backend() == "postgres" else check_adam
    for title, fn in (("A. ADAM backup files", lambda: adam_check(r)), ("B. last night's run", None),
                      ("C. scheduled task", None), ("D. standby", None), ("E. offsite", None)):
        r.lines.append(title)
        if fn:
            snap = fn()
        elif title.startswith("B"):
            check_log(r)
        elif title.startswith("C"):
            check_task(r)
        elif title.startswith("D"):
            # 2026-11-30 flip: BAILEY is the live machine. It loads no snapshot, so its
            # count moves past last night's within the hour and the comparison would
            # alarm every morning. No sync from this host = no standby to judge.
            if r.sync_skipped:
                r.note("no standby is fed from this host; nothing to compare")
            else:
                check_bailey(r, snap)
        else:
            check_cloud(r)
    # F. Is the app itself still writing and finding what it should? (health_check.py:
    # the token journal was emptied at every write for two weeks while every backup
    # passed, because a backup only proves the data was copied.)
    r.lines.append("F. app health")
    try:
        import health_check
        health_check.run(r)
    except Exception as e:  # noqa: BLE001
        r.fail(f"the app health check could not run: {type(e).__name__}: {e}")
    head = (f"BACKUP CHECK {dt.datetime.now():%Y-%m-%d %H:%M} on {__import__('socket').gethostname()}: "
            + (f"{len(r.fails)} PROBLEM(S)" if r.fails else "all good"))
    body = head + "\n\n" + "\n".join(r.lines)
    if r.fails:
        # The fix request is the email's point: paste it into Claude Code as it stands.
        import health_check
        host = __import__('socket').gethostname()
        fix = health_check.fix_request(r, host=host, when=f"{dt.datetime.now():%Y-%m-%d %H:%M}")
        body = (head + "\n\nWHAT FAILED\n" + "\n".join(f"  - {f}" for f in r.fails)
                + "\n\nTO FIX: paste everything between the lines into Claude Code\n" + "-" * 72 + "\n"
                + fix + "\n" + "-" * 72 + "\n\nFULL REPORT\n" + "\n".join(r.lines))
    print(body)
    # One plain sentence: what is wrong, and what you still have.
    if r.damaged is not None:
        g = r.headline_good
        subject = ("BACKUP FAILED: last night's copy of the database is damaged. "
                   + (f"Newest good backup: {_when(g)}." if g else "NO good backup in the last week."))
    elif r.fails:
        subject = f"Backup check found {len(r.fails)} problem{'s' if len(r.fails) != 1 else ''}: {r.fails[0][:90]}"
    else:
        subject = "daily health: backups and app all good"
    sys.path.insert(0, str(HERE))
    try:
        from input.pipeline import alerts
        if a.no_email:
            pass                                     # a hand run with --no-email changes nothing
        elif r.fails:
            alerts.raise_alert("backup", subject, body)
        else:
            alerts.clear_alert("backup")
    except Exception as e:  # noqa: BLE001
        print(f"!! could not update the in-app alert: {type(e).__name__}: {e}")
    # Every morning, good or bad (curator 2026-12-19): a missing email is itself a signal.
    if not a.no_email:
        from input.pipeline.alerts import alert_curator
        alert_curator(subject, body)
    return 1 if r.fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
