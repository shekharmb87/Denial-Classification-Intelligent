"""Analytics: pure aggregations, the assembled frame, and the chart specs."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

import charts
from denial_agent.analytics import metrics
from denial_agent.analytics import service as an
from denial_agent.classification import service as classify
from denial_agent.db import repository
from denial_agent.db.session import session_scope
from denial_agent.ingestion import service as ingest
from denial_agent.prioritization import service as pz
from denial_agent.reference import mapping_import
from denial_agent.reference import service as reference
from denial_agent.rootcause import service as rc

from conftest import prepare
from test_prioritization import AS_OF, MAPPING, _batch, _line
from test_mapping_and_classification import mapping_csv


def _frame(rows):
    base = dict(line_id=0, invoice_number="I", payer_name="Alpha", payer_type="Commercial",
                date_of_service=dt.date(2026, 1, 5), denial_date=dt.date(2026, 2, 10), line_number=1, cpt_hcpcs="99213",
                group_code="CO", adjustment_group="Contractual", carc="50", rarc="", denied_amount=100.0,
                outstanding_balance=100.0, class_status="mapped", is_denial="Y", category="Medical necessity",
                category_group="Medical Necessity")
    out = []
    for i, r in enumerate(rows, start=1):
        d = dict(base, line_id=i, invoice_number="I{}".format(i))
        d.update(r)
        out.append(d)
    return pd.DataFrame(out)


# ---- scope: what counts as a denial line --------------------------------------------------------------------
def test_non_denials_are_excluded_but_unmapped_lines_are_kept():
    df = _frame([dict(), dict(is_denial="N", category_group="Contractual Adjustment"),
                 dict(is_denial=None, class_status="unmapped", category_group=metrics.UNMAPPED_LABEL, category=None)])
    assert len(metrics.denial_lines(df)) == 2 and len(metrics.non_denial_lines(df)) == 1
    ov = metrics.overview(df)
    assert (ov["lines"], ov["adjustment_lines"], ov["unmapped_lines"]) == (2, 1, 1)
    assert ov["outstanding"] == 200.0 and ov["adjustment_dollars"] == 100.0 and ov["unmapped_dollars"] == 100.0


def test_overview_handles_missing_denied_amounts_and_empty_frames():
    df = _frame([dict(denied_amount=None), dict(denied_amount=None)])
    ov = metrics.overview(df)
    assert ov["denied"] is None and ov["denied_lines_with_amount"] == 0
    ov = metrics.overview(_frame([dict(denied_amount=None), dict(denied_amount=30.0)]))
    assert ov["denied"] == 30.0 and ov["denied_lines_with_amount"] == 1
    assert metrics.overview(df.iloc[0:0])["lines"] == 0


# ---- by dimension ---------------------------------------------------------------------------------------------
def test_by_dimension_sums_ranks_and_shares():
    df = _frame([dict(category_group="A", outstanding_balance=300.0), dict(category_group="A", outstanding_balance=100.0),
                 dict(category_group="B", outstanding_balance=500.0), dict(category_group="C", outstanding_balance=100.0)])
    t = metrics.by_dimension(df, "category_group")
    assert list(t["category_group"]) == ["B", "A", "C"]                       # A and B: 500 vs 400 -> B first
    assert list(t["outstanding $"]) == [500.0, 400.0, 100.0] and list(t["lines"]) == [1, 2, 1]
    assert t["share %"].sum() == pytest.approx(100.0) and t["cumulative %"].iloc[-1] == pytest.approx(100.0)
    assert t["outstanding $"].sum() == metrics.overview(df)["outstanding"]    # nothing is lost between views


def test_by_dimension_labels_blanks_and_survives_nulls_and_ties():
    df = _frame([dict(payer_name=None), dict(payer_name=""), dict(payer_name="Zed"), dict(payer_name="Abe"),
                 dict(outstanding_balance=None)])
    t = metrics.by_dimension(df, "payer_name")
    assert metrics.NO_VALUE_LABEL in set(t["payer_name"]) and t["lines"].sum() == 5
    tied = t[t["outstanding $"] == 100.0]["payer_name"].tolist()
    assert tied == sorted(tied)                                               # ties break by name, deterministically


def test_by_dimension_on_empty_and_zero_dollar_input():
    assert metrics.by_dimension(_frame([]).reindex(columns=_frame([dict()]).columns), "payer_name").empty
    t = metrics.by_dimension(_frame([dict(outstanding_balance=0.0)]), "payer_name")
    assert t["share %"].iloc[0] == 0.0                                        # no division by zero


def test_concentration_only_speaks_when_there_is_something_to_concentrate():
    t = metrics.by_dimension(_frame([dict(category_group=g, outstanding_balance=v) for g, v in
                                      (("A", 600.0), ("B", 300.0), ("C", 50.0), ("D", 50.0))]), "category_group")
    c = metrics.concentration(t, 2)
    assert c == {"top_n": 2, "of": 4, "share": pytest.approx(90.0)}
    assert metrics.concentration(t, 4) is None and metrics.concentration(t.head(2), 3) is None


# ---- codes, months, grid ----------------------------------------------------------------------------------------
def test_top_codes_keep_the_rarc_separate_and_cap_the_list():
    df = _frame([dict(carc="16", rarc="N290", outstanding_balance=500.0), dict(carc="16", rarc="", outstanding_balance=200.0),
                 dict(carc="197", outstanding_balance=300.0)] + [dict(carc=str(1000 + i)) for i in range(20)])
    t = metrics.top_codes(df, 3)
    assert list(t["code"]) == ["CARC 16 / N290", "CARC 197", "CARC 16"]
    assert len(t) == 3 and t["share %"].sum() < 100


def test_monthly_includes_empty_months_and_ignores_bad_dates():
    df = _frame([dict(denial_date=dt.date(2026, 1, 20)), dict(denial_date=dt.date(2026, 4, 2), outstanding_balance=50.0),
                 dict(denial_date=None)])
    t = metrics.monthly(df)
    assert [d.strftime("%Y-%m") for d in t["month"]] == ["2026-01", "2026-02", "2026-03", "2026-04"]
    assert list(t["lines"]) == [1, 0, 0, 1] and list(t["outstanding $"]) == [100.0, 0, 0, 50.0]
    assert metrics.monthly(df.iloc[0:0]).empty and metrics.monthly(_frame([dict(denial_date=None)])).empty


def test_heatmap_folds_the_tail_but_never_loses_dollars():
    rows = [dict(payer_name="P{}".format(i), category_group="G{}".format(j), outstanding_balance=float(1 + i + j))
            for i in range(14) for j in range(11)]
    df = _frame(rows)
    grid = metrics.heatmap(df, top_rows=5, top_cols=4)
    assert grid["outstanding $"].sum() == pytest.approx(df["outstanding_balance"].sum())
    assert grid["lines"].sum() == len(df)
    assert grid["payer_name"].nunique() == 6 and grid["category_group"].nunique() == 5      # 5 + "All other"
    assert "All other" in set(grid["payer_name"]) and "All other" in set(grid["category_group"])
    small = metrics.heatmap(_frame([dict(), dict(payer_name="B")]), top_rows=5, top_cols=4)
    assert "All other" not in set(small["payer_name"])


# ---- cause evidence and deadlines ---------------------------------------------------------------------------------
def test_cause_status_is_ordered_and_marks_unanalysed_lines():
    df = _frame([dict(primary_status="possible"), dict(primary_status="supported"), dict(primary_status=None),
                 dict(primary_status="supported")])
    t = metrics.cause_status(df)
    assert list(t["evidence"]) == ["supported", "possible", "not analysed"] and list(t["lines"]) == [2, 1, 1]
    assert metrics.cause_status(_frame([dict()])).empty                      # no analysis columns yet


def test_top_causes_rank_by_dollars_and_count_supported_lines():
    df = _frame([dict(primary_hypothesis="AUTH", primary_status="supported", most_likely_cause="No auth on claim",
                      outstanding_balance=300.0),
                 dict(primary_hypothesis="AUTH", primary_status="possible", most_likely_cause="No auth on claim",
                      outstanding_balance=100.0),
                 dict(primary_hypothesis="TF", primary_status="supported", most_likely_cause="Filed late",
                      outstanding_balance=500.0),
                 dict(primary_hypothesis=None, primary_status=None, most_likely_cause=None)])
    t = metrics.top_causes(df)
    assert list(t["hypothesis"]) == ["TF", "AUTH"] and list(t["supported"]) == [1, 1] and list(t["lines"]) == [1, 2]


@pytest.mark.parametrize("days, band", [
    (None, "No deadline known"), (np.nan, "No deadline known"), (-1, "Passed"), (0, "0-14 days"), (14, "0-14 days"),
    (15, "15-30 days"), (30, "15-30 days"), (31, "31-60 days"), (60, "31-60 days"), (61, "61+ days"), (400.0, "61+ days")])
def test_deadline_bands_use_inclusive_upper_limits(days, band):
    assert metrics.deadline_band(days) == band


def test_deadline_exposure_lists_every_band_and_only_worklist_lines():
    df = _frame([dict(tier="urgent", appeal_days_remaining=3), dict(tier="standard", appeal_days_remaining=90),
                 dict(tier="deadline_passed", appeal_days_remaining=-5, outstanding_balance=40.0),
                 dict(tier="standard", appeal_days_remaining=np.nan), dict(tier=None, appeal_days_remaining=np.nan)])
    t = metrics.deadline_exposure(df)
    assert list(t["time left to appeal"]) == list(metrics.DEADLINE_BANDS)
    assert t.set_index("time left to appeal")["lines"].to_dict() == {
        "Passed": 1, "0-14 days": 1, "15-30 days": 0, "31-60 days": 0, "61+ days": 1, "No deadline known": 1}
    assert t["lines"].sum() == 4                                              # the line not on the worklist is excluded
    assert t["share %"].sum() == pytest.approx(100.0)
    assert metrics.deadline_exposure(_frame([dict()])).empty


# ---- the assembled frame ------------------------------------------------------------------------------------------
def test_frame_before_classification_labels_lines_not_classified(db):
    with session_scope() as s:
        batch_id = ingest.commit_batch(s, prepare([_line("INV1", 500), _line("INV2", 20)]), "ana").id
        data = an.line_frame(s, batch_id)
    f = data.frame
    assert len(f) == 2 and set(f["category_group"]) == {metrics.UNCLASSIFIED_LABEL}
    assert set(f["class_status"]) == {"not classified"}
    assert data.analysis_run is None and data.priority_run is None and "primary_status" not in f.columns
    assert metrics.overview(f)["unclassified_lines"] == 2


def test_frame_after_classification_analysis_and_worklist(db):
    batch_id = _batch()
    with session_scope() as s:
        before = an.line_frame(s, batch_id)
        assert "tier" not in before.frame.columns and before.analysis_run is not None and before.priority_run is None
        pz.build_worklist(s, batch_id, "ana")
        data = an.line_frame(s, batch_id)
    f = data.frame.set_index("invoice_number")
    assert len(f) == 6 and data.analysis_stale == [] and data.priority_stale == []
    assert f.loc["INV3", "is_denial"] == "N" and f.loc["INV4", "category_group"] == metrics.UNMAPPED_LABEL
    assert f.loc["INV1", "tier"] == "urgent" and f.loc["INV1", "appeal_days_remaining"] == 4
    assert f.loc["INV1", "primary_status"] == "possible" and f.loc["INV1", "most_likely_cause"]   # no auth numbers anywhere: a blank is unknown, not "none"
    assert pd.isna(f.loc["INV3", "tier"])                                     # non-denials are not on the worklist
    denials = metrics.denial_lines(data.frame)
    total = 5000 + 100 + 800 + 10 + 3000                                      # the five denial lines; INV3 is an adjustment
    assert len(denials) == 5 and metrics.overview(data.frame)["outstanding"] == pytest.approx(total)
    assert metrics.by_dimension(denials, "category_group")["outstanding $"].sum() == pytest.approx(total)
    assert metrics.deadline_exposure(denials)["outstanding $"].sum() == pytest.approx(total)   # worklist view agrees


def test_frame_reports_stale_analysis_and_worklist(db):
    batch_id = _batch()
    with session_scope() as s:
        pz.build_worklist(s, batch_id, "ana")
        rc.run_analysis(s, batch_id, "ana", as_of=AS_OF)
        data = an.line_frame(s, batch_id)
    assert data.priority_stale and any("re-run" in r for r in data.priority_stale)


def test_frame_is_per_batch(db):
    first = _batch()
    with session_scope() as s:
        other = ingest.commit_batch(s, prepare([_line("ZZZ", 1)], file_name="b.csv"), "ana").id
        assert set(an.line_frame(s, other).frame["invoice_number"]) == {"ZZZ"}
        assert "ZZZ" not in set(an.line_frame(s, first).frame["invoice_number"])


# ---- chart specs --------------------------------------------------------------------------------------------------
def _spec(chart):
    return chart.to_dict()


def _all_colours(spec) -> set:
    found = set()

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "color" and isinstance(v, str):
                    found.add(v)
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(spec)
    return found


def test_ranked_bars_is_one_hue_one_axis_and_sorted_as_given():
    t = metrics.by_dimension(_frame([dict(payer_name="B", outstanding_balance=50.0), dict(payer_name="A", outstanding_balance=90.0)]),
                             "payer_name")
    spec = _spec(charts.ranked_bars(t, "payer_name", "outstanding $"))
    assert spec["mark"]["color"] == charts.SERIES_1 and spec["mark"]["cornerRadiusEnd"] == 4
    assert spec["encoding"]["y"]["sort"] == ["A", "B"]
    assert "color" not in spec["encoding"]                                    # no second encoding channel, no dual axis
    assert {"x", "y", "tooltip", "opacity"} <= set(spec["encoding"])
    assert {t["title"] for t in spec["encoding"]["tooltip"]} >= {"Outstanding $", "Lines"}


def test_ranked_bars_caps_to_the_limit_and_accepts_any_column_names():
    big = pd.DataFrame({"weird name.[1]": ["r{}".format(i) for i in range(30)], "outstanding $": np.arange(30.0, 0, -1),
                        "lines": range(30)})
    spec = _spec(charts.ranked_bars(big, "weird name.[1]", "outstanding $", limit=7))
    data = next(iter(spec["datasets"].values()))
    assert len(data) == 7 and [r["label"] for r in data][0] == "r0"


def test_heatmap_uses_the_sequential_ramp_darkest_for_most_dollars():
    grid = metrics.heatmap(_frame([dict(), dict(payer_name="B", category_group="Other", outstanding_balance=900.0)]))
    spec = _spec(charts.heatmap(grid, "payer_name", "category_group"))
    assert spec["encoding"]["color"]["scale"]["range"] == charts.SEQUENTIAL
    assert spec["mark"]["stroke"] == charts.SURFACE and spec["mark"]["strokeWidth"] == 2     # surface gap between cells


def test_ramp_gets_darker_step_by_step():
    def lightness(hex_):
        r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    ls = [lightness(c) for c in charts.SEQUENTIAL]
    assert ls == sorted(ls, reverse=True)


def test_monthly_and_ordered_columns_build_and_use_the_one_series_colour():
    months = metrics.monthly(_frame([dict(), dict(denial_date=dt.date(2026, 5, 1))]))
    assert _spec(charts.monthly_columns(months))["mark"]["color"] == charts.SERIES_1
    exposure = metrics.deadline_exposure(_frame([dict(tier="urgent", appeal_days_remaining=3)]))
    spec = _spec(charts.ordered_columns(exposure, "time left to appeal", "outstanding $", list(metrics.DEADLINE_BANDS)))
    assert spec["encoding"]["x"]["sort"] == list(metrics.DEADLINE_BANDS)


def test_chart_chrome_is_recessive_and_loads_nothing_from_outside():
    t = metrics.by_dimension(_frame([dict()]), "payer_name")
    text = str(_spec(charts.ranked_bars(t, "payer_name", "outstanding $")))
    assert "http" not in text.replace("https://vega.github.io/schema", "")      # only the schema URL, no data or fonts
    assert "strokeDash" not in text                                            # no dashed gridlines
    cfg = _spec(charts.ranked_bars(t, "payer_name", "outstanding $"))["config"]["axis"]
    assert cfg["gridColor"] == charts.GRID and cfg["domainColor"] == charts.BASELINE
