"""Load a CARC -> denial-category mapping file and make it the active version (no UI).

    python scripts/import_mapping.py X12_CARC_Denial_Category_Mapping.xlsx --user alice [--sheet "CARC Mapping"]

Prints validation problems and refuses to activate a mapping that has errors.
The same import is available in the app under Admin > Denial categories (with a preview).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from denial_agent.db.session import init_db, session_scope
from denial_agent.ingestion.loader import LoadError
from denial_agent.reference import mapping_import, service


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path")
    parser.add_argument("--user", required=True, help="Recorded as the uploader in the audit log")
    parser.add_argument("--sheet")
    args = parser.parse_args()

    path = Path(args.path)
    init_db()
    try:
        with session_scope() as session:
            active = service.active_mapping_df(session)
            prepared = mapping_import.prepare_mapping(path.name, path.read_bytes(), args.sheet,
                                                      active if len(active) else None)
            for issue in prepared.issues:
                if issue.code != "SUMMARY":
                    print("{:7} row {}: {} {}".format(issue.severity, issue.row, issue.code, issue.message))
            if not prepared.can_activate:
                print("Not activated: {} error(s).".format(prepared.error_count))
                return 1
            version = service.activate_mapping(session, prepared, args.user)
            print("Activated mapping version {}: {} rows, {} categories.".format(
                version.id, version.row_count, version.category_count))
            if len(prepared.diff):
                print("Changes vs previous: " + str(prepared.diff["change"].value_counts().to_dict()))
    except (LoadError, ValueError, OSError) as exc:
        print("Error: {}".format(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
