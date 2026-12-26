"""Cached reads for the pages. Streamlit re-runs a page on every click, and building these frames from the database costs
roughly a second per 5,000 lines, so they are cached under dataversion.batch_token(): the cache can only be reused while
nothing the frame is built from has changed. The database URL is part of every key so two databases never share an entry."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from denial_agent import dataversion
from denial_agent.analytics import service as analytics
from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db.session import init_db, session_scope
from denial_agent.prioritization import service as pz
from denial_agent.review import service as rv
from denial_agent.rootcause import service as rc

_cache = st.cache_data(max_entries=6, show_spinner=False)


def db_key() -> str:
    return str(init_db().url)


def token(session, batch_id: int):
    """Call inside a session the page already has open."""
    return (db_key(), batch_id, dataversion.batch_token(session, batch_id))


@_cache
def classified(key, batch_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return classify.classified_lines_df(session, batch_id)


@_cache
def line_results(key, batch_id: int, run_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return rc.line_results_df(session, run_id)


@_cache
def missing_info(key, batch_id: int, run_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return rc.missing_info_df(session, run_id)


@_cache
def recommendations(key, batch_id: int, run_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return rc.recommendations_df(session, run_id)


@_cache
def worklist(key, batch_id: int, run_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return pz.worklist_df(session, run_id)


@_cache
def review_queue(key, batch_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return rv.queue_df(session, batch_id)[1]


@_cache
def analytics_frame(key, batch_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return analytics.build_frame(session, batch_id)


@_cache
def batch_lines(key, batch_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return repository.batch_lines_df(session, batch_id)


@_cache
def batch_issues(key, batch_id: int) -> pd.DataFrame:
    with session_scope() as session:
        return repository.batch_issues_df(session, batch_id)
