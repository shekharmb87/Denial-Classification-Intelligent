"""Create a separate DEMO database so you can try the whole flow with synthetic data.

    python scripts/seed_demo.py            # creates data/demo.db (refuses to overwrite)
    python scripts/seed_demo.py --force    # recreate it

What it loads: two logins (random passwords, printed once), the sample payer rules, the sample provider-enrollment
list and your CARC mapping workbook (activated). It does NOT upload, classify or analyse anything, so you do those
steps yourself in the app. Run the app against it with:

    $env:DENIAL_DB_PATH = "data\\demo.db"
    streamlit run app\\main.py

Synthetic data only. Nothing here is real payer policy or real enrollment data.
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO_DB = ROOT / "data" / "demo.db"
MAPPING = ROOT / "X12_CARC_Denial_Category_Mapping_v2.xlsx"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="replace an existing demo database")
    args = parser.parse_args()

    if DEMO_DB.exists():
        if not args.force:
            print("{} already exists. Use --force to recreate it.".format(DEMO_DB))
            return 1
        DEMO_DB.unlink()
    DEMO_DB.parent.mkdir(parents=True, exist_ok=True)
    os.environ["DENIAL_DB_PATH"] = str(DEMO_DB)          # must be set before the app modules read the config

    from denial_agent import synthetic
    from denial_agent.auth import users
    from denial_agent.db import repository
    from denial_agent.db.session import init_db, session_scope
    from denial_agent.reference import mapping_import, service as reference

    init_db()
    claims, _truth = synthetic.generate(300, 7)
    logins = {"demo_admin": ("Demo Admin", "admin"), "demo_analyst": ("Demo Analyst", "analyst")}
    passwords = {name: secrets.token_urlsafe(12) for name in logins}
    with session_scope() as s:
        for username, (display, role) in logins.items():
            users.create_user(s, username, display, passwords[username], role)
        repository.replace_payer_rules(s, synthetic.payer_rules_sample(), "demo_admin")
        repository.replace_provider_enrollment(s, synthetic.enrollment_sample(claims), "demo_admin")
        if MAPPING.exists():
            reference.activate_mapping(s, mapping_import.prepare_mapping(MAPPING.name, MAPPING.read_bytes()), "demo_admin")
        else:
            print("NOTE: {} not found; upload a mapping under Admin > Denial categories.".format(MAPPING.name))

    print("Demo database: {}".format(DEMO_DB))
    for name, pw in passwords.items():
        print("  {:<13} {:<8} password: {}".format(name, logins[name][1], pw))
    print("Passwords are shown once. Use --force to recreate with new ones.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
