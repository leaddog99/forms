"""Turn off two-factor for one account, from a shell on the server.

For a lost phone with no recovery codes left. Run on the machine that serves
BCC (it reads .env and the database there):

    python reset_two_factor.py <user_id>

The person then sets two-factor up again from the menu. Nothing on the web can
do this for staff accounts: a stolen session must not be able to drop the
second factor.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
from input.pipeline import auth  # noqa: E402
from input.pipeline.db import connect  # noqa: E402

if len(sys.argv) != 2 or not sys.argv[1].isdigit():
    sys.exit("usage: python reset_two_factor.py <user_id>")
uid = int(sys.argv[1])
conn = connect("recipes.db")
if auth.totp_disable(conn, uid):
    print(f"two-factor turned off for user {uid}; set it up again from the menu")
else:
    sys.exit(f"no user {uid}")
