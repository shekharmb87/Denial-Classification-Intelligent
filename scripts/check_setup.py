"""Check that this machine is ready to run the app, without changing anything.

    python scripts/check_setup.py

Prints OK / WARN / FAIL for each item and exits 1 if anything failed. It never prints a secret and never sends anything
anywhere; it only looks at local files and the local database.
"""
from __future__ import annotations

import importlib.metadata as md
import os
import sqlite3
import sys

from denial_agent import config

CLOUD_FOLDERS = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "box sync", "sync")
results = []


def report(level: str, what: str, hint: str = "") -> None:
    results.append(level)
    print("{:<5} {}{}".format(level, what, ("  ->  " + hint) if hint else ""))


def version(pkg: str):
    try:
        return md.version(pkg)
    except md.PackageNotFoundError:
        return None


def check_python() -> None:
    v = sys.version_info
    if v < (3, 9):
        report("FAIL", "Python {}.{}".format(v.major, v.minor), "3.9 or newer is required")
    else:
        report("OK", "Python {}.{}.{}".format(v.major, v.minor, v.micro))


def check_packages() -> None:
    required = ["pandas", "openpyxl", "sqlalchemy", "pyyaml", "streamlit", "streamlit-authenticator", "altair", "bcrypt",
                "python-dotenv", "anthropic"]
    missing = [p for p in required if version(p) is None]
    if missing:
        report("FAIL", "missing packages: " + ", ".join(missing), "see Setup in the README")
        return
    report("OK", "packages installed ({})".format(", ".join("{} {}".format(p, version(p)) for p in ("streamlit", "pandas", "sqlalchemy"))))
    st_major_minor = tuple(int(x) for x in version("streamlit").split(".")[:2])
    if st_major_minor < (1, 50):
        report("WARN", "streamlit {} is older than the 1.50 the pages were built and tested on".format(version("streamlit")))
    auth = version("streamlit-authenticator") or "0"
    if not auth.startswith("0.4"):
        report("WARN", "streamlit-authenticator {} was not tested; sign-in lockout reads its internals".format(auth),
               "pin to 0.4.x")
    if sys.version_info < (3, 10) and (version("anthropic") or "0").startswith("1."):
        report("FAIL", "anthropic 1.x needs Python 3.10+", "pip install 'anthropic>=0.125,<1'")


def check_storage() -> None:
    db = config.db_path()
    lowered = str(db).lower()
    if any(name in lowered for name in CLOUD_FOLDERS):
        report("WARN", "the database is in a folder that looks cloud-synced: {}".format(db.parent),
               "keep it out of OneDrive/Dropbox etc.: set DENIAL_DB_PATH to a local folder (the data is synced off this machine otherwise)")
    else:
        report("OK", "database location {}".format(db))
    if not os.access(db.parent, os.W_OK):
        report("FAIL", "cannot write to {}".format(db.parent))


def check_database() -> None:
    db = config.db_path()
    if not db.exists():
        report("WARN", "no database yet", "it is created the first time the app or create_user.py runs")
        return
    con = sqlite3.connect("file:{}?mode=ro".format(db.as_posix()), uri=True)
    try:
        def count(sql: str):
            try:
                return con.execute(sql).fetchone()[0]
            except sqlite3.Error:
                return None
        admins = count("select count(*) from app_user where role='admin' and active=1")
        if admins is None:
            report("WARN", "database has no tables yet", "start the app once")
            return
        report("OK" if admins else "FAIL", "{} active admin(s)".format(admins),
               "" if admins else "python scripts/create_user.py --username <name> --name \"<Name>\" --role admin")
        mapping = count("select count(*) from mapping_version where active=1")
        report("OK" if mapping else "WARN", "CARC mapping {}".format("active" if mapping else "not loaded"),
               "" if mapping else "Admin > Denial categories")
        rules = count("select count(*) from payer_rule")
        report("OK" if rules else "WARN", "{} payer rule(s)".format(rules or 0),
               "" if rules else "without them appeal deadlines show as Unknown (Admin > Payer rules)")
        triggers = count("select count(*) from sqlite_master where type='trigger' and name like '%no_update'")
        report("OK" if triggers and triggers >= 2 else "WARN", "audit log and review decisions are append-only"
               if triggers and triggers >= 2 else "append-only triggers missing", "" if triggers and triggers >= 2 else "start the app once")
        enabled = con.execute("select value from app_setting where key=?", (config.AI_SETTING_KEY,)).fetchone()
        report("OK", "AI explanations are {}".format("ON" if enabled and enabled[0] == "1" else "off"))
    finally:
        con.close()


def check_secrets() -> None:
    if os.environ.get("AUTH_COOKIE_KEY"):
        report("OK", "login cookie key comes from AUTH_COOKIE_KEY")
    elif (config.DATA_DIR / ".cookie_key").exists():
        report("OK", "login cookie key stored in data/.cookie_key (git-ignored)")
    else:
        report("OK", "login cookie key will be generated on first run")
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    report("OK", "ANTHROPIC_API_KEY {}".format("is set" if has_key else "is not set (fine unless you use the AI features; `ant auth login` also works)"))
    gitignore = (config.ROOT / ".gitignore")
    if gitignore.exists() and ".env" not in gitignore.read_text(encoding="utf-8").split():
        report("FAIL", ".env is not in .gitignore")


def main() -> int:
    for check in (check_python, check_packages, check_storage, check_database, check_secrets):
        try:
            check()
        except Exception as exc:                    # noqa: BLE001 - a broken check must not hide the others
            report("FAIL", "{} crashed: {}".format(check.__name__, exc))
    fails, warns = results.count("FAIL"), results.count("WARN")
    print("\n{} problem(s), {} warning(s).".format(fails, warns))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
