"""Create a login. Run this once to create the first admin.

    python scripts/create_user.py --username alice --name "Alice Admin" --role admin

The password is prompted for (hidden). Set DENIAL_NEW_PASSWORD to run non-interactively.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from denial_agent import config
from denial_agent.auth import users
from denial_agent.db.session import init_db, session_scope


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--username", required=True)
    parser.add_argument("--name", required=True, help="Display name")
    parser.add_argument("--role", required=True, choices=config.ROLES)
    args = parser.parse_args()

    password = os.environ.get("DENIAL_NEW_PASSWORD")
    if not password:
        password = getpass.getpass("Password (min {} chars): ".format(users.MIN_PASSWORD_LEN))
        if password != getpass.getpass("Repeat password: "):
            print("Passwords do not match.")
            return 1
    init_db()
    try:
        with session_scope() as session:
            users.create_user(session, args.username, args.name, password, args.role, actor="cli")
    except ValueError as exc:
        print("Error: {}".format(exc))
        return 1
    print("Created {} user '{}'.".format(args.role, args.username.lower()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
