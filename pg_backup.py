r"""pg_backup.py — the Postgres half of BCC's backup (migration plan §8), called by
backup_db.py when DB_BACKEND=postgres. One database holds everything the four
SQLite files used to (recipes, page cache, training corpus, media), so one dump
carries it all.

**A dump is trusted only after it has been restored.** In order:

  1. Row counts of every table in schema `public` and the dump are taken from ONE
     snapshot (pg_export_snapshot in a REPEATABLE READ, READ ONLY transaction), so
     a job writing during the backup cannot make them disagree. DPI's pattern.
  2. `pg_dump -Fc --schema public` (custom format: compressed, restorable in
     parallel). Extensions live in schema `extensions` (scripts/bootstrap_pg.py)
     and are not in the dump: every BCC host has them before a restore.
  3. The dump is restored into bcc_test (refused for any database whose name does
     not end in `_test`) and every table's count compared. bcc_test is thrown away
     by design; this is its nightly use.
  4. Only then: copied to ADAM, proved byte-identical (SHA-256), and
     `<dump>.verified` written beside it, with `<dump>.counts.json` (the table
     counts) for the morning check and the standby's own check.

The standby (bcc_sync_standby.ps1) restores the newest VERIFIED dump with
`backup_db.py --restore-standby DUMP --confirm-host <its own name>`: the same
restore routine, into that machine's `bcc`, refusing to run on any other host.

Found by the first trial restore (2026-12-04): a restore runs with an EMPTY
search_path, so any BCC function a generated column or index calls must name its
helpers with their schema (bcc_to_int -> public.bcc_to_num), and `--clean` cannot
drop schema public while an extension lives in it (pg_stat_statements moved to
`extensions`). The restore therefore empties public itself and restores into it.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PG_BIN = Path(os.environ.get("BCC_PG_BIN", r"C:\Program Files\PostgreSQL\18\bin"))
LOCAL = HERE / "pg_snapshots"          # git-ignored; the newest dump stays here for the standby push
RESTORE_JOBS = 4


def load_env() -> dict:
    """KEY=VALUE pairs from .env (the server loads it with python-dotenv; this
    script must not need the server's imports to run)."""
    out = {}
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def dsn(name: str = "BCC_PG_DSN") -> str:
    value = os.environ.get(name) or load_env().get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set (environment or .env)")
    return value


def _parts(conninfo: str) -> dict:
    from psycopg.conninfo import conninfo_to_dict
    d = conninfo_to_dict(conninfo)
    return {"host": str(d.get("host") or "localhost"), "port": str(d.get("port") or 5432),
            "user": str(d.get("user") or ""), "password": str(d.get("password") or ""),
            "db": str(d.get("dbname") or "")}


def _run(exe: str, args: list[str], p: dict, **kw) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if p["password"]:
        env["PGPASSWORD"] = p["password"]      # never on the command line
    return subprocess.run([str(PG_BIN / exe), "-h", p["host"], "-p", p["port"], "-U", p["user"], *args],
                          env=env, capture_output=True, **kw)


def table_counts(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")]
    return {n: conn.execute(f'SELECT count(*) FROM public."{n}"').fetchone()[0] for n in names}


def dump(conninfo: str, out: Path) -> dict[str, int]:
    """Custom-format dump of schema public, and the row counts it holds, from one snapshot."""
    import psycopg
    p = _parts(conninfo)
    out.parent.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(conninfo) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.transaction():
            # This transaction sits IDLE while pg_dump works from its snapshot, and the
            # bcc role kills idle transactions after 5 minutes (scripts/pg_server_settings.sql).
            # Every nightly from 12-06 to 12-08 was cut off at 01:35:03, exactly 5 min in;
            # the daytime runs only survived because they finished in ~3. Lift it here only.
            conn.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
            snap = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            counts = table_counts(conn)
            # the transaction stays open until pg_dump has taken the snapshot
            r = _run("pg_dump.exe", ["-d", p["db"], "-Fc", "-Z", "6", "--schema", "public",
                                     "--no-owner", "--no-privileges", "--snapshot", snap, "-f", str(out)], p)
    if r.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("pg_dump failed: " + r.stderr.decode(errors="replace")[-600:])
    return counts


def restore(archive: Path, conninfo: str) -> None:
    """Empty schema public of the target and restore the dump into it, in parallel.
    The target role must own the database (bootstrap_pg.py makes bcc the owner of
    bcc and bcc_test)."""
    p = _parts(conninfo)
    wipe = _run("psql.exe", ["-d", p["db"], "-v", "ON_ERROR_STOP=1", "-q", "-c",
                             "DROP SCHEMA IF EXISTS public CASCADE"], p)
    if wipe.returncode != 0:
        raise RuntimeError(f"could not empty {p['db']}: " + wipe.stderr.decode(errors="replace")[-400:])
    r = _run("pg_restore.exe", ["-d", p["db"], "--no-owner", "--no-privileges", "--exit-on-error",
                                "-j", str(RESTORE_JOBS), str(archive)], p)
    if r.returncode != 0:
        raise RuntimeError(f"THE DUMP DOES NOT RESTORE into {p['db']}: " + r.stderr.decode(errors="replace")[-800:])
    a = _run("psql.exe", ["-d", p["db"], "-q", "-c", "ANALYZE"], p)
    if a.returncode != 0:
        print("  ANALYZE after restore failed (the data is in): " + a.stderr.decode(errors="replace")[-200:])


def verify(archive: Path, expected: dict[str, int], test_conninfo: str) -> None:
    """Restore into the test database and compare every table's row count."""
    import psycopg
    db = _parts(test_conninfo)["db"]
    if not db.endswith("_test"):
        raise RuntimeError(f"refusing to restore into {db!r}: not a _test database")
    restore(archive, test_conninfo)
    with psycopg.connect(test_conninfo) as conn:
        got = table_counts(conn)
    if set(got) != set(expected):
        raise RuntimeError(f"tables differ: missing {sorted(set(expected) - set(got))}, "
                           f"extra {sorted(set(got) - set(expected))}")
    bad = {t: (n, got[t]) for t, n in expected.items() if got[t] != n}
    if bad:
        raise RuntimeError(f"row counts differ after restore (live, restored): {bad}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(dest: Path, *, no_adam: bool = False, no_verify: bool = False) -> int:
    """The nightly: dump, verify by restore, copy to ADAM with proof. Exit code."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    local = LOCAL / f"bcc_{stamp}.dump"
    t0 = time.perf_counter()
    print(f"dumping bcc (schema public) -> {local}")
    counts = dump(dsn(), local)
    print(f"  {local.stat().st_size / 1e9:.2f} GB, {len(counts)} tables, {sum(counts.values()):,} rows, "
          f"{time.perf_counter() - t0:.0f} s")
    if no_verify:
        print("  --no-verify: NOT restore-checked (do not trust this dump)")
    else:
        t1 = time.perf_counter()
        print("verifying by restoring into bcc_test:")
        verify(local, counts, dsn("BCC_PG_TEST_DSN"))
        print(f"  every table's row count matches ({time.perf_counter() - t1:.0f} s)")
    counts_json = local.with_suffix(".counts.json")
    counts_json.write_text(json.dumps({"stamp": stamp, "verified_by_restore": not no_verify,
                                       "tables": counts}, indent=1), encoding="utf-8")
    # keep only the newest local dump (the standby push reads it; ADAM is the backup)
    for old in LOCAL.glob("bcc_*"):
        if not old.name.startswith(f"bcc_{stamp}"):
            old.unlink(missing_ok=True)
    if no_adam:
        print(f"--no-adam: local only, {local} (the SAME DISK as the database: not a backup)")
        return 0
    if not dest.parent.exists():
        raise RuntimeError(f"{dest.parent} not reachable: is ADAM up?")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / local.name
    shutil.copy2(local, target)
    want, got = _sha256(local), _sha256(target)
    if want != got:
        raise RuntimeError(f"the ADAM copy differs from the dump ({got[:12]} vs {want[:12]})")
    shutil.copy2(counts_json, dest / counts_json.name)
    if not no_verify:
        Path(str(target) + ".verified").write_text(
            f"sha256 {want}\nrestored into bcc_test and every table's row count matched\n"
            f"{len(counts)} tables, {sum(counts.values())} rows, master_recipes {counts.get('master_recipes')}\n",
            encoding="utf-8")
    print(f"copied -> {target}  (sha256 {want[:16]}, identical)")
    env = HERE / ".env"
    if env.exists():
        shutil.copy2(env, dest / "env.backup")
        print("copied -> env.backup  (.env, API keys, plaintext; never sent to the cloud)")
    return 0


def restore_standby(archive: Path, confirm_host: str) -> int:
    """On the standby: restore a verified dump into this machine's bcc. Refuses unless
    --confirm-host names this machine, so it cannot be run on the live host by mistake."""
    import psycopg
    # COMPUTERNAME first: MARLEY_SVR's underscore is not a DNS hostname character
    here = (os.environ.get("COMPUTERNAME") or socket.gethostname()).upper()
    if confirm_host.upper() != here:
        raise RuntimeError(f"refusing: --confirm-host {confirm_host!r} is not this machine ({here})")
    counts_file = archive.with_suffix(".counts.json")
    t0 = time.perf_counter()
    print(f"restoring {archive.name} into this machine's bcc ({here})")
    restore(archive, dsn())
    with psycopg.connect(dsn()) as conn:
        got = table_counts(conn)
    print(f"  {len(got)} tables, master_recipes {got.get('master_recipes')}, {time.perf_counter() - t0:.0f} s")
    if counts_file.exists():
        want = json.loads(counts_file.read_text(encoding="utf-8"))["tables"]
        bad = {t: (n, got.get(t)) for t, n in want.items() if got.get(t) != n}
        if bad:
            raise RuntimeError(f"standby row counts differ from the dump's (dump, standby): {bad}")
        print("  every table's row count matches the dump")
    return 0
