"""Persist mapping versions. Exactly one version is active; older versions are kept for audit."""
from __future__ import annotations

import json
from typing import List, Optional

import pandas as pd
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from denial_agent.db import repository
from denial_agent.db.models import CarcMapping, MappingVersion
from denial_agent.reference.mapping_import import COLUMNS, PreparedMapping


def active_version(session: Session) -> Optional[MappingVersion]:
    return session.scalar(select(MappingVersion).where(MappingVersion.active.is_(True)))


def list_versions(session: Session) -> List[MappingVersion]:
    return list(session.scalars(select(MappingVersion).order_by(MappingVersion.id.desc())))


def mapping_df(session: Session, version_id: int) -> pd.DataFrame:
    rows = session.scalars(select(CarcMapping).where(CarcMapping.version_id == version_id)
                           .order_by(CarcMapping.id)).all()
    return pd.DataFrame([{c: ("" if getattr(r, c) is None else str(getattr(r, c))) for c in COLUMNS} for r in rows],
                        columns=COLUMNS)


def active_mapping_df(session: Session) -> pd.DataFrame:
    version = active_version(session)
    return mapping_df(session, version.id) if version else pd.DataFrame(columns=COLUMNS)


def activate_mapping(session: Session, prepared: PreparedMapping, username: str) -> MappingVersion:
    if not prepared.can_activate:
        raise ValueError("The mapping has errors; fix them before activating.")
    current = active_version(session)
    if current is not None and current.sha256 == prepared.sha256:
        raise ValueError("This exact file is already the active mapping (version {}).".format(current.id))

    session.execute(update(MappingVersion).values(active=False))
    version = MappingVersion(
        file_name=prepared.file_name, sha256=prepared.sha256, uploaded_by=username,
        row_count=len(prepared.df), category_count=prepared.category_count, active=True,
        notes_json=json.dumps(prepared.notes) if prepared.notes else None)
    session.add(version)
    session.flush()
    def _value(col: str, rec: dict):
        if col in ("group_code", "rarc"):          # '' (not NULL) so the unique constraint works
            return rec[col]
        if col == "priority":
            return int(rec[col]) if rec[col] else None
        return rec[col] or None

    session.add_all(CarcMapping(version_id=version.id, **{c: _value(c, rec) for c in COLUMNS})
                    for rec in prepared.df.to_dict("records"))
    repository.audit(session, username, "mapping_activated",
                     "version {} file={} rows={} categories={}".format(
                         version.id, prepared.file_name, version.row_count, version.category_count))
    session.flush()
    return version
