"""Mint a book-gateway key for a staff account and connect Claude Code to it.

    python scripts/gateway_key.py --user 5                  # localhost, Claude Code 'local' scope
    python scripts/gateway_key.py --user 5 --url https://recipes.tbotb.com/book-gateway
    python scripts/gateway_key.py --user 5 --print          # show the key once instead

The key is one of the account's own API keys (auth.user_api_keys, label
"Book gateway ..."): hashed in the DB, listed and revocable like the others.
It goes straight into `claude mcp add` and is NOT printed unless --print. Note
that Claude Code then holds it in plain text in its own config (~/.claude.json)
on this machine. Revoke with auth.revoke_api_key or the Users page.

Design: docs/book-gateway-design.md.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from input.pipeline import auth as auth_lib  # noqa: E402
from input.pipeline.db import connect  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", type=int, required=True, help="staff account user_id")
    ap.add_argument("--url", default="http://localhost:8009/book-gateway")
    ap.add_argument("--name", default="bcc-book", help="server name in Claude Code")
    ap.add_argument("--scope", default="local", choices=["local", "user", "project"])
    ap.add_argument("--print", action="store_true", help="print the key instead of registering it")
    a = ap.parse_args()

    conn = connect("recipes.db")
    row = conn.execute("SELECT user_id, name, role FROM users WHERE user_id = ?", (a.user,)).fetchone()
    if not row:
        print(f"No user {a.user}.")
        return 1
    user = {"user_id": row[0], "name": row[1], "role": row[2]}
    if not auth_lib.is_staff(user):
        print(f"{user['name']} is not staff; the gateway is staff-only during the prototype.")
        return 1
    key = auth_lib.create_api_key(conn, a.user, f"Book gateway ({a.name})")
    conn.commit()

    if a.print:
        print(key)
        return 0
    exe = shutil.which("claude")
    if not exe:
        print("Claude Code CLI not found on PATH; rerun with --print.")
        return 1
    subprocess.run([exe, "mcp", "remove", a.name, "-s", a.scope],
                   capture_output=True, text=True)        # replace an older registration
    r = subprocess.run([exe, "mcp", "add", "--transport", "http", "-s", a.scope, a.name, a.url,
                        "--header", f"Authorization: Bearer {key}"],
                       capture_output=True, text=True)
    out = (r.stdout + r.stderr).replace(key, "<key>")
    print(out.strip() or f"exit {r.returncode}")
    print(f"Key minted for {user['name']} (label 'Book gateway ({a.name})'); not shown.")
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())
