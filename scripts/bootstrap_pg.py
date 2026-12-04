"""Create BCC's PostgreSQL role, databases and extensions on this machine. Idempotent.

Migration plan §2 (docs/bcc-to-bailey-migration-plan.md). Modelled on DPI's
scripts/bootstrap_db.py, but BCC's own: different role, databases and extension set,
and one repo's deploy must not depend on another repo's file. Standard library only:
it drives the server's own psql.exe, so it runs before psycopg is installed.

It is the ONLY BCC code that uses superuser credentials; BCC connects as role `bcc`.
They come from POSTGRES_UID / POSTGRES_PWD in the environment (or .env), and are
prompted for if absent. They are never written anywhere.

Each step is skipped when already done:
1. Generates the bcc role's password and appends BCC_PG_DSN / BCC_PG_TEST_DSN to
   .env, if absent.
2. CREATE ROLE bcc (or re-syncs its password to .env), search_path = public,
   extensions; CREATE DATABASE bcc and bcc_test owned by it, UTF8, builtin locale
   C.UTF-8 (see WANT_LOCALE). A database found with another locale is reported and
   left alone, unless --recreate-wrong-locale is given: then it is dropped and
   recreated empty (it holds only an ETL copy; reload it with pgmigrate).
3. In each database: CREATE SCHEMA extensions with vector, unaccent and pg_trgm in
   it, USAGE granted to bcc. They live outside `public` because
   `python -m pgmigrate run --drop` executes DROP SCHEMA public CASCADE, and because
   creating them needs the superuser (pgmigrate's own CREATE EXTENSION IF NOT EXISTS
   lines are then no-ops). The search_path lets pgmigrate's unqualified `vector`,
   `unaccent` and trigram operators resolve.

Never touches any other database on the server (dpi, f2n, mbg and their tests).

Usage, ON BAILEY:  python scripts\\bootstrap_pg.py [--recreate-wrong-locale]
"""

from __future__ import annotations

import getpass
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
ROLE = "bcc"
DATABASES = ("bcc", "bcc_test")
EXTENSIONS = ("vector", "unaccent", "pg_trgm")
HOST, PORT = "127.0.0.1", 5432
DEFAULT_PSQL = r"C:\Program Files\PostgreSQL\18\bin\psql.exe"
# Databases use PostgreSQL's builtin provider, C.UTF-8: text sorts by code point, the
# same order SQLite gives, and lower()/upper()/~* still know Unicode. The server's
# default (English_United States.1252, a Windows libc collation) ignores spaces and
# punctuation when sorting and placed 20,088 of 20,174 master recipe names
# differently from SQLite (2026-12-04); libc collations can also shift under an OS
# update, which silently invalidates text indexes. Tested on PG 18 the same day.
WANT_LOCALE = "b C.UTF-8"


def _read_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _ensure_env() -> dict[str, str]:
    env = _read_env()
    if not env.get("BCC_PG_DSN"):
        pwd = secrets.token_urlsafe(24)
        base = f"postgresql://{ROLE}:{pwd}@{HOST}:{PORT}"
        added = [f"BCC_PG_DSN={base}/bcc", f"BCC_PG_TEST_DSN={base}/bcc_test"]
        text = ENV.read_text(encoding="utf-8").rstrip("\n") + "\n" if ENV.exists() else ""
        block = "\n# BCC's PostgreSQL (scripts/bootstrap_pg.py). The role password is in the DSNs.\n"
        ENV.write_text(text + block + "\n".join(added) + "\n", encoding="utf-8")
        print("added to .env:", ", ".join(line.split("=", 1)[0] for line in added))
        env = _read_env()
    return env


def _superuser(env: dict[str, str]) -> tuple[str, str]:
    uid = os.environ.get("POSTGRES_UID") or env.get("POSTGRES_UID")
    pwd = os.environ.get("POSTGRES_PWD") or env.get("POSTGRES_PWD")
    if not uid:
        uid = input("PostgreSQL superuser [postgres]: ").strip() or "postgres"
    if not pwd:
        pwd = getpass.getpass(f"Password for {uid}: ")
    return uid, pwd


def _psql_exe() -> str:
    exe = os.environ.get("PSQL") or shutil.which("psql") or DEFAULT_PSQL
    if not Path(exe).exists() and not shutil.which(exe):
        sys.exit(f"psql not found (tried {exe}); set PSQL to its path")
    return exe


class Psql:
    def __init__(self, exe: str, uid: str, pwd: str) -> None:
        self.exe, self.uid = exe, uid
        self.env = {**os.environ, "PGPASSWORD": pwd}

    def run(self, dbname: str, script: str, **variables: str) -> str:
        """Run SQL on stdin; variables are bound with psql -v and quoted via :'name'."""
        args = [self.exe, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
                "-h", HOST, "-p", str(PORT), "-U", self.uid, "-d", dbname]
        for name, value in variables.items():
            args += ["-v", f"{name}={value}"]
        done = subprocess.run(args, input=script, env=self.env, capture_output=True, text=True)
        if done.returncode:
            sys.exit(f"psql failed on {dbname}: {done.stderr.strip()}")
        return done.stdout.strip()


def main() -> None:
    env = _ensure_env()
    role_pwd = urlsplit(env["BCC_PG_DSN"]).password
    psql = Psql(_psql_exe(), *_superuser(env))

    if psql.run("postgres", "SELECT 1 FROM pg_roles WHERE rolname = :'role';", role=ROLE):
        psql.run("postgres", f"ALTER ROLE {ROLE} LOGIN PASSWORD :'pw';", pw=role_pwd)
        print(f"role {ROLE}: exists (password synced to .env)")
    else:
        psql.run("postgres", f"CREATE ROLE {ROLE} LOGIN PASSWORD :'pw';", pw=role_pwd)
        print(f"role {ROLE}: created")
    psql.run("postgres", f"ALTER ROLE {ROLE} SET search_path = public, extensions;")

    recreate = "--recreate-wrong-locale" in sys.argv[1:]
    for db in DATABASES:
        locale = psql.run("postgres", "SELECT datlocprovider::text || ' ' || coalesce(datlocale, datcollate) "
                                      "FROM pg_database WHERE datname = :'db';", db=db)
        if locale and locale != WANT_LOCALE:
            if not recreate:
                print(f"database {db}: exists, WRONG LOCALE ({locale}, want {WANT_LOCALE}); "
                      f"rerun with --recreate-wrong-locale to drop and recreate it (its contents are "
                      f"an ETL copy: reload with python -m pgmigrate run)")
                continue
            psql.run("postgres", f"DROP DATABASE {db} WITH (FORCE);")
            print(f"database {db}: dropped (was {locale})")
            locale = ""
        if locale:
            print(f"database {db}: exists ({locale})")
        else:
            psql.run("postgres", f"CREATE DATABASE {db} OWNER {ROLE} ENCODING 'UTF8' TEMPLATE template0 "
                                 f"LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' LC_COLLATE 'C' LC_CTYPE 'C';")
            print(f"database {db}: created ({WANT_LOCALE})")

    for db in DATABASES:
        creates = "\n".join(f"CREATE EXTENSION IF NOT EXISTS {e} SCHEMA extensions;" for e in EXTENSIONS)
        listing = psql.run(db, f"""
            CREATE SCHEMA IF NOT EXISTS extensions;
            {creates}
            GRANT USAGE ON SCHEMA extensions TO {ROLE};
            SELECT string_agg(e.extname || ' ' || e.extversion || ' in ' || n.nspname, ', ' ORDER BY e.extname)
              FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
             WHERE e.extname IN ({", ".join(f"'{e}'" for e in EXTENSIONS)});
        """)
        print(f"database {db}: {listing}")


if __name__ == "__main__":
    main()
