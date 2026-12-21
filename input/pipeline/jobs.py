"""Async job system — durable queue + in-process runner.

The foundational infrastructure for every long-running task: dish
refreshes (today), future cache refreshes, URL re-scoring, master
enrichment backfills, agent-spawned work. See memory/project_job_system.md
for the design rationale and layer phasing.

Architecture summary:
  - `jobs` table in SQLite is the persistent queue.
  - `runner_loop()` is an asyncio background task started on uvicorn
    startup. It polls the table every ~2s for the next ready job
    (status='queued' AND scheduled_at IS NULL OR <= now), runs it,
    repeats. Serial — one job at a time process-wide. The stdout-tee
    used for per-job log capture is global, so concurrency would
    interleave logs.
  - Handlers are pluggable: `register_handler("dish_refresh", fn)`.
  - Each job's stdout/stderr are teed to `forms/logs/job_<type>_<id>_<ts>.log`
    while it runs. The SSE endpoint in save_recipe_api.py tails that
    file + emits status events.

Crash recovery: on startup, any row left as 'running' is reset to
'error:interrupted' (the runner died mid-job in the last process).
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from input.pipeline.db import connect as _connect  # WAL busy_timeout — input/pipeline/db.py
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional


# ============================================================
#  Schema
# ============================================================

def ensure_jobs_table(conn: sqlite3.Connection) -> None:
    """Create the jobs table and indexes if absent. Idempotent."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            type          TEXT NOT NULL,                       -- e.g. 'dish_refresh'
            params        TEXT NOT NULL DEFAULT '{}',          -- JSON, type-specific
            entity_ref    TEXT,                                -- e.g. 'dish:Beef Stew' (for cross-find)
            status        TEXT NOT NULL DEFAULT 'queued',      -- queued|running|success|error|cancelled
            scheduled_at  TEXT,                                -- ISO ts; NULL = ready immediately
            created_at    TEXT NOT NULL,
            started_at    TEXT,
            finished_at   TEXT,
            log_filename  TEXT,                                -- per-job log under forms/logs/
            result        TEXT,                                -- JSON, type-specific summary
            error_detail  TEXT
        )
        """
    )
    # Used by find_next_ready (the runner's hot path).
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_scheduled "
        "ON jobs(status, scheduled_at)"
    )
    # Used to find in-flight jobs for an entity (e.g. 'is this dish
    # currently refreshing?').
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_entity_status "
        "ON jobs(entity_ref, status)"
    )
    # Used by the future /jobs admin page's list view.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_type_created "
        "ON jobs(type, created_at DESC)"
    )
    # Cooperative cancel (migration for pre-existing tables): a long handler polls
    # is_cancel_requested between work units and aborts gracefully → status 'cancelled'.
    have = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "cancel_requested" not in have:
        conn.execute("ALTER TABLE jobs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")
    # OS pid of the process that took this job. Jobs run OUT OF PROCESS, so
    # "is this row's owner still alive?" is the only honest way to tell an
    # interrupted job from a running one — see reset_interrupted_jobs.
    if "pid" not in have:
        conn.execute("ALTER TABLE jobs ADD COLUMN pid INTEGER")
    conn.commit()


class JobCancelled(Exception):
    """Raised inside a handler when a cancel was requested mid-run, so _run_one_job
    records the job as 'cancelled' rather than 'error'."""


def request_cancel(conn: sqlite3.Connection, job_id: int) -> bool:
    """Flag a queued/running job for COOPERATIVE cancellation (jobs run out-of-
    process, so we can't kill them — the handler polls the flag and aborts between
    work units). Returns True if a live job was flagged."""
    ensure_jobs_table(conn)
    cur = conn.execute(
        "UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status IN ('queued','running')",
        (job_id,))
    conn.commit()
    return cur.rowcount > 0


def is_cancel_requested(conn: sqlite3.Connection, job_id: int) -> bool:
    """Has a cancel been requested? Polled by long handlers from their own process
    (WAL makes the cross-process read see the server's flag)."""
    row = conn.execute("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return bool(row and row[0])


def pid_alive(pid: Optional[int]) -> bool:
    """Is this OS process still running? Unknown pid → treated as NOT alive, so
    rows written before the pid column existed still get cleaned up.

    No psutil in this environment, and `os.kill(pid, 0)` is NOT a liveness probe
    on Windows (os.kill there terminates), so the Windows branch asks the kernel
    directly via OpenProcess + GetExitCodeProcess.
    """
    if not pid:
        return False
    try:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                # ERROR_ACCESS_DENIED (5) = the process EXISTS but this caller may
                # not open it — job runners are spawned by the SYSTEM service, so
                # a user-shell caller gets 5 for every live job. Treating that as
                # "dead" marked a healthy dish_refresh (#2000) interrupted on
                # 2026-09-13. ERROR_INVALID_PARAMETER (87) is the real "no such
                # process"; anything else is unknown → assume dead as before.
                return k32.GetLastError() == 5
            try:
                code = ctypes.c_ulong()
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok) and code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, we just may not signal it
    except Exception:
        return True          # can't tell → assume alive; never wipe on ignorance


def reset_interrupted_jobs(conn: sqlite3.Connection) -> int:
    """Called at startup. A job left as 'running' whose OWNING PROCESS IS GONE is
    interrupted — mark it error so it stops blocking new enqueues for its entity.
    Returns the count reset, for logging.

    The liveness check is the whole point. This used to reset EVERY 'running' row
    on the theory that the prior process had died — but jobs run out of process,
    so merely importing this app (a script, a REPL, a one-off `python -c`) ran the
    same startup and wiped the status of a job running healthily elsewhere. It hit
    job 784, and again on 2026-08-13 job 822: a live 177milkstreet harvest was
    marked `error` mid-run by an unrelated import, while the worker carried on and
    finished successfully. The row lied about the work.

    `BCC_SKIP_JOB_RESET` (set by the jobs CLI) remains as a blunt opt-out, but it
    only ever protected callers who knew to set it. This protects the rest.
    """
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT id, pid FROM jobs WHERE status='running'"
    ).fetchall()
    dead = [r[0] for r in rows if not pid_alive(r[1])]
    alive = len(rows) - len(dead)
    if alive:
        print(f"[JOBS] left {alive} running job(s) alone — their process is still up")
    if not dead:
        return 0
    conn.executemany(
        "UPDATE jobs SET status='error', "
        "error_detail='interrupted — owning process is gone', "
        "finished_at=? WHERE id=?",
        [(now, jid) for jid in dead],
    )
    conn.commit()
    return len(dead)


# ============================================================
#  CRUD + queries
# ============================================================

_SELECT_COLS = (
    "id, type, params, entity_ref, status, scheduled_at, "
    "created_at, started_at, finished_at, log_filename, result, error_detail, pid"
)


def _row_to_dict(row: tuple) -> dict:
    (id_, type_, params_json, entity_ref, status, scheduled_at,
     created_at, started_at, finished_at, log_filename, result_json,
     error_detail, pid) = row
    try:
        params = json.loads(params_json) if params_json else {}
    except Exception:
        params = {}
    try:
        result = json.loads(result_json) if result_json else None
    except Exception:
        result = None
    return {
        "id": id_,
        "type": type_,
        "params": params,
        "entity_ref": entity_ref,
        "status": status,
        "scheduled_at": scheduled_at,
        "created_at": created_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "log_filename": log_filename,
        "log_url": f"/logs/{log_filename}" if log_filename else None,
        "result": result,
        "error_detail": error_detail,
        "pid": pid,
    }


def enqueue_job(conn: sqlite3.Connection, *,
                type: str,
                params: Optional[dict] = None,
                entity_ref: Optional[str] = None,
                scheduled_at: Optional[str] = None) -> int:
    """Insert a new job. Returns the new job_id. The runner picks it up
    on its next poll (typically <2s)."""
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO jobs (type, params, entity_ref, scheduled_at, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (type, json.dumps(params or {}), entity_ref, scheduled_at, now),
    )
    conn.commit()
    return cur.lastrowid


def get_job(conn: sqlite3.Connection, job_id: int) -> Optional[dict]:
    row = conn.execute(
        f"SELECT {_SELECT_COLS} FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return _row_to_dict(row) if row else None


def list_jobs(conn: sqlite3.Connection, *,
              type: Optional[str] = None,
              entity_ref: Optional[str] = None,
              status: Optional[str] = None,
              limit: int = 100) -> list[dict]:
    sql = f"SELECT {_SELECT_COLS} FROM jobs WHERE 1=1"
    args: list = []
    if type is not None:
        sql += " AND type = ?"
        args.append(type)
    if entity_ref is not None:
        sql += " AND entity_ref = ?"
        args.append(entity_ref)
    if status is not None:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    return [_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]


def find_next_ready(conn: sqlite3.Connection) -> Optional[dict]:
    """Pick the oldest queued job whose scheduled_at has elapsed (or is
    null). Used by the runner each tick."""
    now = datetime.now(timezone.utc).isoformat()
    row = conn.execute(
        f"SELECT {_SELECT_COLS} FROM jobs "
        f"WHERE status = 'queued' "
        f"AND (scheduled_at IS NULL OR scheduled_at <= ?) "
        f"ORDER BY created_at ASC LIMIT 1",
        (now,),
    ).fetchone()
    return _row_to_dict(row) if row else None


class JobAlreadyClaimed(RuntimeError):
    """A second executor tried to run a job another live process owns."""


def mark_running(conn: sqlite3.Connection, job_id: int, log_filename: str) -> None:
    """ATOMICALLY claim the job, or raise JobAlreadyClaimed.

    2026-09-03, the Guacamole incident: job #1350 executed TWICE, concurrently
    (a spawn plus the dishes page's drain fallback after a slow tunnel response
    — two log files, one job id). Both refreshes interleaved delete-and-replace
    on the same dish → 15 master rows with colliding ranks, a ledger with 8
    selected under one model_version, and three surfaces telling three stories.
    This blind UPDATE was the hole: any `jobs exec --job-id N` re-ran a job
    regardless of state. Now the UPDATE is the claim — a competitor loses the
    WHERE race and aborts before doing any work.

    A 'running' row may be re-claimed ONLY when its recorded owner process is
    dead (a crashed executor that reset_interrupted_jobs hasn't seen yet); the
    stale pid in the WHERE makes even that race single-winner.
    """
    now = datetime.now(timezone.utc).isoformat()
    row = conn.execute("SELECT status, pid FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise JobAlreadyClaimed(f"job #{job_id} not found")
    status, owner_pid = row
    if status == "running":
        if pid_alive(owner_pid):
            raise JobAlreadyClaimed(
                f"job #{job_id} is already running (pid {owner_pid} is alive) — "
                f"refusing duplicate execution")
        # Owner is dead — take over, but only if nobody beat us to it: the WHERE
        # requires the SAME stale pid we just observed.
        cur = conn.execute(
            "UPDATE jobs SET status='running', started_at=?, log_filename=?, pid=? "
            "WHERE id=? AND status='running' AND pid IS ?",
            (now, log_filename, os.getpid(), job_id, owner_pid),
        )
    elif status == "queued":
        # Stamp the OWNER. Without it, reset_interrupted_jobs can only assume a
        # 'running' row belongs to a dead process, and that assumption is wrong
        # every time a second process merely IMPORTS the app mid-flight.
        cur = conn.execute(
            "UPDATE jobs SET status='running', started_at=?, log_filename=?, pid=? "
            "WHERE id=? AND status='queued'",
            (now, log_filename, os.getpid(), job_id),
        )
    else:
        raise JobAlreadyClaimed(f"job #{job_id} is {status!r}, not runnable")
    conn.commit()
    if cur.rowcount != 1:
        raise JobAlreadyClaimed(
            f"job #{job_id}: another executor claimed it first")


def mark_finished(conn: sqlite3.Connection, job_id: int, *,
                  status: str,
                  result: Optional[dict] = None,
                  error_detail: Optional[str] = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE jobs SET status=?, finished_at=?, result=?, error_detail=? WHERE id=?",
        (status, now,
         json.dumps(result) if result is not None else None,
         error_detail,
         job_id),
    )
    conn.commit()


def find_in_flight_for_entity(conn: sqlite3.Connection,
                              entity_ref: str) -> Optional[dict]:
    """Is there a queued-or-running job for this entity? Used by Run
    handlers to refuse double-enqueue."""
    row = conn.execute(
        f"SELECT {_SELECT_COLS} FROM jobs "
        f"WHERE entity_ref = ? AND status IN ('queued', 'running') "
        f"ORDER BY created_at DESC LIMIT 1",
        (entity_ref,),
    ).fetchone()
    return _row_to_dict(row) if row else None


# ============================================================
#  Handler registry
# ============================================================

# type -> async fn(job: dict) -> dict|None (the result to record)
JobHandler = Callable[[dict], Awaitable[Optional[dict]]]
JOB_HANDLERS: dict[str, JobHandler] = {}


def register_handler(type: str, fn: JobHandler) -> None:
    JOB_HANDLERS[type] = fn


def list_handler_types() -> list[str]:
    """Registered job-type keys — for the scheduled-jobs editor's type picker
    and to validate that a schedule references a real handler."""
    return list(JOB_HANDLERS.keys())


# ============================================================
#  Stdout tee for per-job log capture
# ============================================================

class _TeeStream:
    """Forward writes to multiple streams. Flushes after each write so
    the live SSE tail can see output in real time (and so the bcc_start
    terminal updates as the job runs, not in bursts when buffers spill).
    NOT thread-safe — protected by the runner's serial execution."""
    def __init__(self, *streams):
        self._streams = streams
    def write(self, data):
        for s in self._streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass
    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass
    def isatty(self):
        return False


# Lines a dish refresh writes about HOW a page was fetched, read and saved - the
# internals of shared code (extraction, saving, images, vectors), a dozen lines
# per page and interleaved when several pages are read at once. They are kept,
# in a sibling "<log>.detail.log", so the run log can be read as the walk through
# the steps it is meant to be. Matched on the tag a line starts with, after any
# timestamp. A tag not listed here stays in the run log.
_DETAIL_TAGS = (
    "[EXTRACT]", "[SAVE]", "[SAVE-ENRICH]", "[OK]", "[DATA]", "[ATTRIBUTE]", "[VEC]",
    "[OG-IMAGE]", "[IDENTITY]", "[XLATE]", "[SCREENSHOT]", "[image_pipeline]",
    "[image_store]", "[SCORING]", "[unblocker]", "[wayback]", "[render-escalate]",
    "[EMBED]", "[CACHE]", "[DISH-MATCH]", "JSONLD-DIRECT", "JSONLD ", "VALIDATE",
)
_DETAIL_JOB_TYPES = ("dish_refresh",)
_TS_PREFIX = None


def _is_detail_line(line: str) -> Optional[bool]:
    """True = internals, False = the run log, None = blank (follows the line before it)."""
    global _TS_PREFIX
    if _TS_PREFIX is None:
        import re as _re
        _TS_PREFIX = _re.compile(r"^(\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[^\]]*\]\s*)+")
    body = _TS_PREFIX.sub("", line).strip()
    if not body:
        return None
    return body.startswith(_DETAIL_TAGS)


class _LineRouter:
    """stdout for a job whose log is split in two. Text is collected PER THREAD
    until a line is complete, then the whole line is written at once: the
    console gets everything, the run log gets the walk-through lines, the detail
    file gets the internals. Writing whole lines also ends the garbling that
    several pages read side by side produced (two half-lines on one row).
    Any failure to classify sends the line to the run log."""
    def __init__(self, console, main, detail):
        import threading
        self._console, self._main, self._detail = console, main, detail
        self._lock = threading.Lock()
        self._bufs: dict = {}
        self._last: dict = {}
        self._ident = threading.get_ident
        self.detail_lines = 0

    def _put(self, stream, text):
        try:
            stream.write(text)
            stream.flush()
        except Exception:
            pass

    def _emit(self, tid, line):
        self._put(self._console, line)
        try:
            kind = _is_detail_line(line)
            if kind is None:
                kind = self._last.get(tid, False)
            self._last[tid] = kind
        except Exception:
            kind = False
        if kind:
            self.detail_lines += 1
            self._put(self._detail, line)
        else:
            self._put(self._main, line)

    def write(self, data):
        if not data:
            return 0
        tid = self._ident()
        with self._lock:
            parts = (self._bufs.get(tid, "") + data).split("\n")
            self._bufs[tid] = parts.pop()
            for ln in parts:
                self._emit(tid, ln + "\n")
        return len(data)

    def flush(self):
        for s in (self._console, self._main, self._detail):
            try:
                s.flush()
            except Exception:
                pass

    def finish(self):
        """Write out any unfinished line (a print without a newline at exit)."""
        with self._lock:
            for tid, rest in list(self._bufs.items()):
                if rest:
                    self._emit(tid, rest + "\n")
            self._bufs.clear()

    def isatty(self):
        return False


def _slug_for_log(s: str) -> str:
    import re as _re
    s = _re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-").lower()
    return s or "job"


def _build_log_filename(job: dict) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    type_slug = _slug_for_log(job.get("type") or "job")
    # Prefer an explicit human label (e.g. the recipe name) so the filename reads
    # cleanly; fall back to the entity_ref tail (e.g. a dish slug). cook_rework keys
    # its entity_ref on an opaque recipe UUID for locking, so without this the log
    # name would carry the UUID instead of the recipe — you couldn't tell which
    # recipe a log belongs to.
    params = job.get("params") or {}
    label = params.get("log_label") if isinstance(params, dict) else None
    slug_src = label or (job.get("entity_ref") or "").split(":", 1)[-1]
    entity_slug = _slug_for_log(slug_src)[:60].strip("-")
    suffix = f"_{entity_slug}" if entity_slug else ""
    # Timestamp FIRST (ISO, lexically == chronologically) so `logs/` lists in run order
    # by default. Kept flat (no per-source subfolder) — still one filename, so the DB
    # `log_filename` refs and the /logs/<filename> URLs are unaffected.
    return f"{ts}_job_{type_slug}_{job['id']}{suffix}.log"


# ============================================================
#  Runner
# ============================================================

async def _run_one_job(job: dict, db_path: str, log_dir: Path) -> None:
    """Execute one job: open log file, tee stdout/stderr to it, mark
    running, call handler, record result, restore stdout/stderr.
    Failures are caught and recorded as error status; the runner loop
    continues."""
    log_filename = _build_log_filename(job)
    log_path = log_dir / log_filename
    log_file = open(log_path, "w", encoding="utf-8", buffering=1)
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    # A dish refresh's log is split (setting `dish_refresh_log_detail_file`, on by
    # default): the walk through the steps stays in the run log, the internals of
    # fetching, reading and saving each page go to "<log>.detail.log" beside it.
    # Anything going wrong here falls back to the single log every other job has.
    detail_file = None
    detail_name = log_filename[:-4] + ".detail.log" if log_filename.endswith(".log") else log_filename + ".detail"
    router = None
    try:
        if job.get("type") in _DETAIL_JOB_TYPES:
            from input.pipeline.system_config import get_setting as _gs
            if bool(_gs("dish_refresh_log_detail_file", True)):
                detail_file = open(log_dir / detail_name, "w", encoding="utf-8", buffering=1)
                router = _LineRouter(orig_stdout, log_file, detail_file)
    except Exception:
        router = None
    sys.stdout = router if router is not None else _TeeStream(orig_stdout, log_file)
    sys.stderr = _TeeStream(orig_stderr, log_file)

    print(f"=== Job #{job['id']} ({job['type']}) starting ===")
    print(f"entity_ref: {job.get('entity_ref')}")
    print(f"params: {job.get('params')}")
    if router is not None:
        print(f"This log walks through the steps. The technical detail of fetching, reading and saving "
              f"each page is in a separate file: /logs/{detail_name}")

    try:
        with _connect(db_path) as conn:
            mark_running(conn, job["id"], log_filename)

        handler = JOB_HANDLERS.get(job["type"])
        if handler is None:
            raise RuntimeError(f"No handler registered for job type {job['type']!r}")

        # Pass the freshly-stamped job dict (with log_filename) to the
        # handler so it can write log_filename onto entity rows
        # (dishes.last_run_log_filename etc).
        job_with_log = dict(job)
        job_with_log["log_filename"] = log_filename
        # Acquisition ledger context: every fetch this job makes carries the
        # job id and kind (and the publisher, when the job is about one).
        try:
            from input.pipeline import acquisition as _acq
            _p = job.get("params") or {}
            if isinstance(_p, str):
                _p = json.loads(_p) if _p.strip().startswith("{") else {}
            _acq.set_context(job_id=job["id"], run_kind=job["type"],
                             domain=str(_p.get("host") or _p.get("domain") or ""))
        except Exception as _e:
            print(f"[ACQ] context not set: {type(_e).__name__}: {_e}")
        result = await handler(job_with_log)

        with _connect(db_path) as conn:
            mark_finished(conn, job["id"], status="success", result=result)
        print(f"=== Job #{job['id']} success ===")
    except JobAlreadyClaimed as e:
        # Another live executor owns this job — abort WITHOUT touching the row
        # (a mark_finished here would stomp the real run's status, which is the
        # exact torn-state this claim exists to prevent). Nothing was executed.
        print(f"=== Job #{job['id']} NOT RUN — {e} ===")
    except JobCancelled as e:
        with _connect(db_path) as conn:
            mark_finished(conn, job["id"], status="cancelled",
                          error_detail=str(e) or "cancelled by user")
        print(f"=== Job #{job['id']} CANCELLED ===")
    except Exception as e:
        traceback.print_exc()
        # The AI service itself down (credit, key, busy): the job's error is the
        # one plain sentence a page shows, not the provider's raw text (2026-12-21).
        import llmkit
        problem = llmkit.service_problem(e)
        with _connect(db_path) as conn:
            mark_finished(
                conn, job["id"],
                status="error",
                error_detail=(problem.message if problem else f"{type(e).__name__}: {e}"),
            )
        print(f"=== Job #{job['id']} ERROR: {type(e).__name__}: {e} ===")
    finally:
        if router is not None:
            try:
                router.finish()
            except Exception:
                pass
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        try:
            log_file.close()
        except Exception:
            pass
        if detail_file is not None:
            try:
                detail_file.close()
                if router is not None and router.detail_lines == 0:
                    os.remove(log_dir / detail_name)     # nothing was routed: no empty file left behind
            except Exception:
                pass


async def runner_loop(db_path: str, log_dir: Path, *,
                      poll_interval: float = 2.0,
                      stop_event: Optional[asyncio.Event] = None) -> None:
    """Background asyncio task. Polls the jobs table every poll_interval
    seconds for the next ready job, runs it, repeats. Self-restarts on
    its own exceptions so one bad job doesn't kill the loop."""
    print(f"[JOB-RUNNER] started (poll_interval={poll_interval}s, log_dir={log_dir})")
    while True:
        if stop_event is not None and stop_event.is_set():
            print("[JOB-RUNNER] stop_event set; exiting loop")
            return
        try:
            with _connect(db_path) as conn:
                job = find_next_ready(conn)
            if job is None:
                await asyncio.sleep(poll_interval)
                continue
            await _run_one_job(job, db_path, log_dir)
        except Exception as e:
            # Catch-all so a bug in find_next_ready / connect / etc.
            # doesn't take the runner down. Log and back off briefly.
            print(f"[JOB-RUNNER] loop exception ({type(e).__name__}): {e}")
            traceback.print_exc()
            await asyncio.sleep(poll_interval * 2)
