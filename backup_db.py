r"""backup_db.py — back up recipes.db to the ADAM data disk (and refresh the
local .sql dump that lives in git).

What it does, in order:
  0. VERIFY THE DUMP RESTORES. It has silently failed to twice — generated
     columns (2026-07-22) and the fts5 index (2026-08-20, caught 08-22). A
     backup nobody restores is a hypothesis, so --verify replays the gz into a
     throwaway db and compares row counts before you trust it.
  1. Writes a fresh logical dump to ./recipes.sql — every source-of-truth table
     as CREATE + INSERT text, rows in STABLE-KEY ORDER (not rowid) so the git
     diff stays small: an unchanged row keeps its position even when a table is
     delete-and-replaced (master_recipes, dish_run_data_points). EXCLUDED:
       - vec0 virtual tables (dishes_vec, recipes_master_vec) — a DERIVED index;
         shadow tables don't dump/restore cleanly. Both rebuild for free/offline
         from the source-of-truth BLOB columns (dishes.embedding,
         master_recipes.embedding) via vector_store.rebuild_master_vec_from_blobs.
         Those BLOB columns ARE in the dump, so no vectors are lost.
       - rebuildable CACHE tables (llm_extract_cache, metabase_url) — they rewrite
         on every extract / Moz lookup and dominated the diff; they're not
         source-of-truth and stay in the full ADAM .db copy below.
     The dump is the diffable, binary-independent fallback committed to git.
  2. Copies the SNAPSHOT of recipes.db, and recipes.sql, to ADAM (\\Adam\tbotb,
     mapped Z:) under Backups\recipes-db\ with a timestamp in the filename.
  3. Trusts the copy only when it is byte-identical (SHA-256) to the snapshot that
     passed PRAGMA integrity_check, and writes a `.verified` note beside it.

EVERY DATABASE IS SNAPSHOTTED, NEVER FILE-COPIED (2026-11-29). Until then the
copy to ADAM was shutil.copy2 of the LIVE file. A file copied while another
process is writing comes out torn: on 2026-11-28 and 11-29, with dish refreshes
running in parallel at 02:00, both nightly copies were malformed, and BAILEY was
loaded from them. `snapshot()` uses SQLite's online-backup API, which reads a
consistent image through the database's own locking, into a LOCAL file; that
file is checked, the dump is written FROM it, and the same file is what goes to
ADAM. So the .db, the .sql.gz and the verifier all describe one instant, which
also ends the dump verifier's row-count false alarms.
  4. Copies .env (every API key; git-ignored, so this is its only backup).
  5. Also copies the git-ignored training.db (the is-recipe corpus / gold human
     labels) to ADAM — best-effort, its only off-machine backup.

Run it any time you want an off-machine snapshot — especially BEFORE a risky
batch run. Reads the live DB read-only, so it's safe while the server is up.

    C:\\Users\\john\\PyCharm\\venv\\Scripts\\python.exe backup_db.py

Override the destination with --dest if ADAM is mapped elsewhere, or skip the
copy entirely (just refresh recipes.sql) with --no-adam.
"""
import argparse
import os
import datetime
import hashlib
import shutil
import tempfile
import time
import gzip
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "recipes.db"
# Gzip-compressed logical dump (~5x smaller). Plain text blows past GitHub's
# 100 MB per-file limit once the corpus grows; the .gz stays well under it and
# has no LFS quota. Restore: `gunzip -c recipes.sql.gz | sqlite3 new.db`.
SQL = HERE / "recipes.sql.gz"
# The is-recipe training corpus — git-ignored (never in the .sql dump), so the ADAM
# copy is its ONLY backup. It holds the curator's human_label CORRECTIONS: the gold
# signal that teaches where the heuristic is wrong. Worth off-machine copies.
TRAINING = HERE / "training.db"
MEDIA = HERE / "media.db"
ENV = HERE / ".env"
DEFAULT_ADAM = Path(r"Z:\Backups\recipes-db")


# Rebuildable CACHE tables — excluded from the git dump (they rewrite on every
# extract / Moz lookup, so they dominate the diff and aren't source-of-truth).
# The full ADAM .db copy still has them; the git dump is for diffable SoT data.
_EXCLUDE_TABLES = ("llm_extract_cache", "metabase_url")

# Stable sort key per table so the dump is DETERMINISTIC and delete-and-replace
# stops reshuffling rows. Default is the primary key; the override is for tables
# whose INTEGER pk (`id`) is an autoincrement that's reassigned on reinsert —
# order by the row's durable identity instead so unchanged rows hold their place.
_ORDER_OVERRIDE = {
    "recipes": '"recipe_id"',
    "master_recipes": '"recipe_id"',
    # Append-only run audit; its `id` is an autoincrement reassigned on reinsert,
    # so order by the durable identity (its UNIQUE key) instead. NOT excluded as a
    # cache: the ledger cannot be rebuilt — being the only surviving record of what
    # a run discarded is the entire reason it exists.
    "run_candidates": '"job_id", "url_normalized"',
}


def _sql_literal(v) -> str:
    """Format one value as a SQLite literal (the four storage classes)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):           # before int (bool is an int subclass)
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)                # round-trippable full precision
    if isinstance(v, (bytes, bytearray)):
        return "X'" + v.hex() + "'"
    return "'" + str(v).replace("'", "''") + "'"


def _order_by(mem: sqlite3.Connection, table: str) -> str | None:
    if table in _ORDER_OVERRIDE:
        return _ORDER_OVERRIDE[table]
    pk = [c[1] for c in mem.execute(f'PRAGMA table_info("{table}")') if c[5]]
    pk.sort(key=lambda name: next(c[5] for c in mem.execute(
        f'PRAGMA table_info("{table}")') if c[1] == name))  # by pk seq
    return ", ".join(f'"{c}"' for c in pk) if pk else None


SNAP_DIR = Path(tempfile.gettempdir()) / "bcc_backup_snapshots"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(db_path: Path, name: str, *, tries: int = 3) -> Path:
    """A consistent, CHECKED copy of a live database in a local scratch folder.
    SQLite's online-backup API, then a full integrity_check on the result. Raises
    RuntimeError when no sound snapshot could be made: a backup that might be
    damaged is never handed on. Retried, because a writer can interrupt it."""
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    out = SNAP_DIR / name
    last = "not attempted"
    for attempt in range(1, tries + 1):
        try:
            if out.exists():
                out.unlink()
            src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
            dst = sqlite3.connect(out)
            try:
                src.backup(dst, pages=20000, sleep=0.05)
            finally:
                dst.close()
                src.close()
            # The live file is in WAL mode and the snapshot inherits that, so merely
            # opening it would leave -wal/-shm files beside it. ONE self-contained
            # file is what gets hashed and copied.
            one = sqlite3.connect(out)
            one.execute("PRAGMA journal_mode=DELETE")
            one.close()
            if integrity_ok(out):
                return out
            last = "the snapshot failed integrity_check"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        print(f"  snapshot of {db_path.name}: attempt {attempt} failed ({last})", file=sys.stderr)
        time.sleep(20 * attempt)
    raise RuntimeError(f"no sound snapshot of {db_path.name} after {tries} tries: {last}")


def copy_verified(snap: Path, dst: Path) -> str:
    """Copy a checked snapshot to `dst` and prove the copy is the same bytes.
    Writes `<dst>.verified` (the checksum and what was checked) so the morning
    check, and a person, can tell a verified copy from a file that merely exists.
    -> the SHA-256. Raises RuntimeError on a mismatch."""
    want = sha256_of(snap)
    shutil.copy2(snap, dst)
    got = sha256_of(dst)
    if got != want:
        raise RuntimeError(f"the copy {dst} is NOT identical to its verified snapshot ({got[:12]} vs {want[:12]})")
    Path(str(dst) + ".verified").write_text(
        f"{want}  {dst.name}\nverified {datetime.datetime.now().isoformat(timespec='seconds')}: online-backup snapshot, "
        "integrity_check ok, copy byte-identical\n", encoding="utf-8")
    return want


def write_sql_dump(db_path: Path, out_path: Path) -> list[str]:
    """Deterministic, stable-ordered logical dump of every source-of-truth table.
    EXCLUDED: vec0 virtual tables (derived index, rebuilt from the embedding
    BLOBs) and the rebuildable cache tables (_EXCLUDE_TABLES). Rows are emitted
    in stable-key order (not rowid) so an unchanged row keeps its position across
    delete-and-replace batches — that's what keeps the git diff small. Returns the
    list of excluded vec table names."""
    import sqlite_vec  # only needed to drop the vec0 vtables on the copy

    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    mem = sqlite3.connect(":memory:")
    mem.enable_load_extension(True)
    sqlite_vec.load(mem)
    mem.enable_load_extension(False)
    src.backup(mem)  # page-level copy; no module needed for the copy itself
    # EVERY DERIVED INDEX, matched by what it IS rather than by name. vec0 was
    # handled from the start; fts5 was not, and the search work of 2026-08-20
    # added `master_recipes_fts` — which silently broke the dump, because an
    # FTS5 INSERT carries the hidden `rank` and table-name columns and SQLite
    # answers "SQL logic error" on restore. Nobody noticed for two days, since a
    # backup nobody restores is a hypothesis. (Same lesson as 2026-07-22, when
    # generated columns broke it the first time.)
    #
    # Both are rebuilt for free and offline from the source-of-truth tables that
    # ARE in this dump: vec0 from the embedding BLOBs, fts5 from master_recipes
    # by its own triggers. Pattern-matched so the NEXT virtual table added is
    # excluded without anyone remembering to come back here.
    vts = [
        r[0]
        for r in mem.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND (sql LIKE '%USING vec0%' OR sql LIKE '%USING fts5%')"
        )
    ]
    for vt in vts:  # dropping a vtable also drops its shadow tables
        mem.execute(f'DROP TABLE IF EXISTS "{vt}"')

    # Real tables in creation order; their CREATE comes with each, indexes/
    # triggers/views go at the end so cross-table references resolve.
    tables = [
        (r[0], r[1]) for r in mem.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY rowid")
    ]
    with gzip.open(out_path, "wt", encoding="utf-8") as f:
        f.write("-- recipes.db logical dump (deterministic, stable-ordered)\n")
        f.write(
            f"-- excluded vec index tables ({', '.join(vts) or 'none'}) — "
            "rebuilt from the embedding BLOBs via input/pipeline/vector_store.py\n"
        )
        f.write(
            f"-- excluded rebuildable caches ({', '.join(_EXCLUDE_TABLES)}) — "
            "kept in the full ADAM .db copy, not in this diffable SoT dump\n"
        )
        f.write("PRAGMA foreign_keys=OFF;\nBEGIN TRANSACTION;\n")
        for name, create_sql in tables:
            if name in _EXCLUDE_TABLES or create_sql is None:
                continue
            f.write(create_sql + ";\n")
            # Only NON-generated columns are insertable. SELECT * / bare VALUES(...)
            # would also emit GENERATED ALWAYS (...) VIRTUAL|STORED columns (e.g.
            # master_recipes.dish_key/publisher_key) — which can't be INSERTed, so the
            # row would carry more values than the table accepts and the dump would
            # FAIL to restore. Name the insertable columns explicitly (xinfo.hidden
            # 2=VIRTUAL, 3=STORED generated).
            cols = [r[1] for r in mem.execute(f'PRAGMA table_xinfo("{name}")')
                    if r[6] not in (2, 3)]
            collist = ",".join(f'"{c}"' for c in cols)
            ob = _order_by(mem, name)
            q = f'SELECT {collist} FROM "{name}"' + (f" ORDER BY {ob}" if ob else "")
            for row in mem.execute(q):
                f.write(f'INSERT INTO "{name}" ({collist}) VALUES('
                        + ",".join(_sql_literal(v) for v in row) + ");\n")
        # indexes / triggers / views (skip auto-indexes, which have sql IS NULL)
        for name, sql in mem.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type IN ('index','trigger','view') AND sql IS NOT NULL "
                "ORDER BY type, name"):
            f.write(sql + ";\n")
        f.write("COMMIT;\n")
    src.close()
    mem.close()
    return vts


def integrity_ok(db_path: Path) -> bool:
    c = sqlite3.connect(str(db_path))
    try:
        return c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        c.close()


def run_backup(dest: Path = DEFAULT_ADAM, no_adam: bool = False) -> dict:
    """Snapshot recipes.db, refresh ./recipes.sql FROM the snapshot and (unless
    no_adam) put the snapshot + .sql on `dest`, each proved identical to what was
    checked. Returns a result dict (with `snapshot`, the local checked copy the
    dump verifier compares against); RAISES on a hard failure (missing DB, no
    sound snapshot, ADAM unreachable, a copy that differs) so a scheduled-job
    handler records the error. The recipes.sql refresh happens BEFORE the ADAM
    copy, so the git-side dump is current even if ADAM is down."""
    if not DB.exists():
        raise FileNotFoundError(f"{DB} not found")
    snap = snapshot(DB, "recipes.snapshot.db")
    vts = write_sql_dump(snap, SQL)
    out = {"sql_mb": round(SQL.stat().st_size / 1e6, 1), "excluded": vts, "adam": False, "snapshot": str(snap)}
    if no_adam:
        return out
    if not dest.parent.exists():  # e.g. Z:\ not mounted / UNC unreachable
        raise RuntimeError(f"{dest.parent} not reachable — is ADAM mounted?")
    dest.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    db_dst = dest / f"recipes_{ts}.db"
    sql_dst = dest / f"recipes_{ts}.sql.gz"
    digest = copy_verified(snap, db_dst)
    shutil.copy2(SQL, sql_dst)
    out.update({"adam": True, "db_dst": str(db_dst), "sql_dst": str(sql_dst),
                "integrity": "ok", "sha256": digest})
    # The git-ignored training corpus (gold human labels) — its only off-machine copy.
    # Best-effort: a missing/locked training.db must not fail the recipes.db backup.
    # Snapshotted like recipes.db: the server writes to it too.
    if TRAINING.exists():
        try:
            train_dst = dest / f"training_{ts}.db"
            tsnap = snapshot(TRAINING, "training.snapshot.db", tries=2)
            copy_verified(tsnap, train_dst)
            tsnap.unlink(missing_ok=True)
            out["training_dst"] = str(train_dst)
            out["training_integrity"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["training_error"] = f"{type(e).__name__}: {e}"
    # media.db (page screenshots + TTS audio) — found unprotected in the
    # 2026-08-24 disaster-recovery audit. ROLLING single copy, not timestamped:
    # blobs are mostly static and append-only, so one current copy is the
    # recovery need. Screenshots are only PARTLY regenerable (anti-bot sites and
    # user-browser captures are not). Snapshotted: the server writes it all day.
    if MEDIA.exists():
        try:
            media_dst = dest / "media_latest.db"
            msnap = snapshot(MEDIA, "media.snapshot.db", tries=2)
            copy_verified(msnap, media_dst)
            msnap.unlink(missing_ok=True)
            out["media_dst"] = str(media_dst)
            out["media_integrity"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["media_error"] = f"{type(e).__name__}: {e}"
    # .env — the ONLY copy of every API key we hold, and it is git-ignored by
    # design, so nothing else backs it up. Copied in PLAINTEXT, deliberately:
    # ADAM is our own NAS on our own LAN, and anyone who can read it can already
    # read the C: drive this file normally lives on. Keep a second copy in a
    # password manager for the off-site case; this one is for machine death.
    # NOT timestamped: a trail of dated files would leave revoked keys around.
    if ENV.exists():
        try:
            env_dst = dest / "env.backup"
            shutil.copy2(ENV, env_dst)
            out["env_dst"] = str(env_dst)
        except Exception as e:  # noqa: BLE001
            out["env_error"] = f"{type(e).__name__}: {e}"

    return out


def verify_dump(gz_path: Path, live_db: Path) -> int:
    """Replay the gz into a throwaway db and compare row counts to the live one.

    THIS EXISTS BECAUSE THE DUMP HAS SILENTLY FAILED TO RESTORE TWICE — generated
    columns on 2026-07-22, and the fts5 index on 2026-08-20 (found 08-22, two days
    of unrestorable backups). Both times the dump was written, committed and
    trusted without anyone replaying it. A backup nobody restores is a hypothesis.
    """
    import gzip as _gz
    import tempfile
    print(f"verifying {gz_path.name} restores…")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "restore_check.db"
        # isolation_level=None: the dump carries its own BEGIN/COMMIT.
        conn = sqlite3.connect(tmp, isolation_level=None)
        try:
            # ONE STATEMENT AT A TIME. Reading the whole dump into executescript worked
            # until the text passed SQLite's one-gigabyte limit on a single SQL string
            # (2026-11-29, at 19,600 recipes: "query string is too large"), which made
            # a perfectly good dump read as unrestorable. A row's text can hold line
            # breaks, so lines are gathered until SQLite says the statement is complete.
            buf = []
            with _gz.open(gz_path, "rt", encoding="utf-8", newline="") as fh:
                for line in fh:
                    buf.append(line)
                    if line.rstrip().endswith(";"):
                        stmt = "".join(buf)
                        if sqlite3.complete_statement(stmt):
                            conn.execute(stmt)
                            buf = []
            rest = "".join(buf).strip()
            if rest:
                conn.execute(rest)
            if conn.in_transaction:
                conn.commit()
        except Exception as e:
            print(f"  RESTORE FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            print("  The dump in git is NOT a usable backup. Do not commit it.",
                  file=sys.stderr)
            conn.close()
            return 1
        live = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
        bad = 0
        for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                 "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            try:
                a = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                b = live.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            except Exception:
                continue
            if a != b:
                print(f"  ROW COUNT MISMATCH {t}: restored {a} vs live {b}",
                      file=sys.stderr)
                bad += 1
        if bad:
            conn.close()
            live.close()
            return 1
        n = conn.execute("SELECT COUNT(*) FROM master_recipes "
                         "WHERE embedding IS NOT NULL").fetchone()[0]
        print(f"  RESTORE OK — every table's row count matches, "
              f"{n} embedding BLOBs intact")
        # Windows will not delete a file that still has an open handle, so the
        # TemporaryDirectory teardown raises PermissionError unless both
        # connections are closed first.
        conn.close()
        live.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Back up recipes.db to ADAM.")
    ap.add_argument("--dest", type=Path, default=DEFAULT_ADAM,
                    help=f"backup folder (default {DEFAULT_ADAM})")
    ap.add_argument("--verify", action="store_true",
                    help="replay the gz into a throwaway db and compare row "
                         "counts; the dump has silently failed to restore twice")
    ap.add_argument("--no-adam", action="store_true",
                    help="only refresh local recipes.sql; skip the ADAM copy")
    ap.add_argument("--no-verify", action="store_true",
                    help="Postgres: skip the restore check (do not)")
    ap.add_argument("--restore-standby", type=Path, metavar="DUMP",
                    help="Postgres standby only: restore this verified dump into this machine's bcc")
    ap.add_argument("--confirm-host", default="",
                    help="with --restore-standby: this machine's name, so it cannot run on the live host")
    args = ap.parse_args()

    # DB_BACKEND=postgres (migration plan §8): one pg_dump of `bcc` carries every app
    # database, VERIFIED by restoring it into bcc_test (always, unless --no-verify).
    # The SQLite path below stays for the soak and for rollback.
    import pg_backup
    if args.restore_standby:
        try:
            return pg_backup.restore_standby(args.restore_standby, args.confirm_host)
        except Exception as e:  # noqa: BLE001
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
    backend = (os.environ.get("DB_BACKEND") or pg_backup.load_env().get("DB_BACKEND") or "sqlite").strip().lower()
    if backend == "postgres":
        try:
            return pg_backup.run(args.dest, no_adam=args.no_adam, no_verify=args.no_verify)
        except Exception as e:  # noqa: BLE001
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
    try:
        r = run_backup(dest=args.dest, no_adam=args.no_adam)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        shutil.rmtree(SNAP_DIR, ignore_errors=True)      # never leave a 1.4 GB scratch copy behind
        return 1
    print(f"{SQL.name} refreshed ({r['sql_mb']} MB); "
          f"excluded vec tables: {r['excluded'] or 'none'}")
    if r.get("adam"):
        print(f"copied -> {r['db_dst']}")
        print(f"copied -> {r['sql_dst']}")
        print(f"integrity_check: ok (snapshot checked; copy byte-identical, sha256 {r.get('sha256', '')[:16]})")
        if r.get("media_error"):
            print(f"media.db NOT copied: {r['media_error']}", file=sys.stderr)
        if r.get("training_dst"):
            print(f"copied -> {r['training_dst']}  (training corpus, integrity: {r.get('training_integrity')})")
        elif r.get("training_error"):
            print(f"training.db NOT copied: {r['training_error']}", file=sys.stderr)
        if r.get("env_dst"):
            print(f"copied -> {r['env_dst']}  (.env — API keys, plaintext)")
        elif r.get("env_error"):
            print(f".env NOT copied: {r['env_error']}", file=sys.stderr)
    elif args.no_adam:
        print("--no-adam: skipped ADAM copy.")
    rc = 0
    snap = Path(r["snapshot"]) if r.get("snapshot") else None
    if args.verify:
        # Compare against the SNAPSHOT the dump was written from: the same instant,
        # so nothing can have moved. (Comparing against the live file, or against a
        # copy made minutes later, reported "ROW COUNT MISMATCH" for a handful of
        # rows on most busy nights and trained everyone to ignore the alarm.)
        rc = verify_dump(SQL, snap if snap and snap.exists() else DB)
    if snap:
        snap.unlink(missing_ok=True)
    return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
