"""Altair chart builders for the analytics page.

Design rules (from the data-viz guidance): one series = one hue, so every chart here uses the validated blue; ordered
magnitude on a grid uses the one-hue sequential ramp (light = little, dark = a lot); marks are thin with rounded
data ends; gridlines are solid hairlines; no dual axes; no number printed on every mark (the axis, the tooltip and the
table view carry the values); every chart has a table twin on the page. The app is light-only, so one palette is used.
"""
from __future__ import annotations

import altair as alt
import pandas as pd

SURFACE = "#ffffff"
INK_SECONDARY = "#666666"
GRID = "#e7e7e7"
BASELINE = "#c2c2c2"
SERIES_1 = "#257de0"                       # categorical slot 1 (validated against the white surface)
SEQUENTIAL = ["#cce3fd", "#84b9f3", "#338ced", "#1b64be", "#0e3d7e"]   # blue 100 / 250 / 400 / 550 / 700
FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'


def _style(chart: alt.Chart) -> alt.Chart:
    return (chart.configure(background=SURFACE, font=FONT)
            .configure_view(stroke=None)
            .configure_axis(gridColor=GRID, gridWidth=1, domainColor=BASELINE, tickColor=BASELINE, labelColor=INK_SECONDARY,
                            titleColor=INK_SECONDARY, labelFontSize=12, titleFontSize=12, titleFontWeight="normal",
                            labelFont=FONT, titleFont=FONT)
            .configure_legend(labelColor=INK_SECONDARY, titleColor=INK_SECONDARY, labelFont=FONT, titleFont=FONT,
                              titleFontWeight="normal"))


def _dollars_axis(title: str) -> alt.Axis:
    return alt.Axis(title=title, format="$,.0f", labelOverlap=True, tickCount=5)


def ranked_bars(df: pd.DataFrame, label: str, value: str, value_title: str = "Outstanding $",
                label_title: str = "", limit: int = 12) -> alt.Chart:
    """Horizontal bars, largest first, one hue. `df` needs the `label` and `value` columns; `lines` is shown if present."""
    data = pd.DataFrame({"label": df[label].astype(str), "value": df[value].astype(float)}).head(limit)
    tips = [alt.Tooltip("label:N", title=label_title or label), alt.Tooltip("value:Q", title=value_title, format="$,.2f")]
    if "lines" in df.columns:
        data["lines"] = df["lines"].head(limit).values
        tips.append(alt.Tooltip("lines:Q", title="Lines", format=","))
    hover = alt.selection_point(name="hover", fields=["label"], on="pointerover", clear="pointerout", empty=False)
    chart = (alt.Chart(data).add_params(hover)
             .mark_bar(color=SERIES_1, cornerRadiusEnd=4, size=14)
             .encode(y=alt.Y("label:N", sort=list(data["label"]), title=None, axis=alt.Axis(labelLimit=260, ticks=False)),
                     x=alt.X("value:Q", axis=_dollars_axis(value_title)),
                     opacity=alt.condition(hover, alt.value(1.0), alt.value(0.82)), tooltip=tips)
             .properties(height=alt.Step(28), width="container"))
    return _style(chart)


def monthly_columns(df: pd.DataFrame, value: str = "outstanding $", value_title: str = "Outstanding $") -> alt.Chart:
    """One column per calendar month. `df` has `month` (timestamp), `lines` and the value column."""
    data = pd.DataFrame({"month": pd.to_datetime(df["month"]), "value": df[value].astype(float), "lines": df["lines"]})
    hover = alt.selection_point(name="hover", fields=["month"], on="pointerover", clear="pointerout", empty=False)
    chart = (alt.Chart(data).add_params(hover)
             .mark_bar(color=SERIES_1, cornerRadiusEnd=4, size=18)
             .encode(x=alt.X("month:T", timeUnit="yearmonth", title=None,
                             axis=alt.Axis(format="%b %Y", labelAngle=0, labelOverlap="greedy")),
                     y=alt.Y("value:Q", axis=_dollars_axis(value_title)),
                     opacity=alt.condition(hover, alt.value(1.0), alt.value(0.82)),
                     tooltip=[alt.Tooltip("month:T", title="Month", format="%B %Y"),
                              alt.Tooltip("value:Q", title=value_title, format="$,.2f"),
                              alt.Tooltip("lines:Q", title="Lines", format=",")])
             .properties(height=260, width="container"))
    return _style(chart)


def ordered_columns(df: pd.DataFrame, label: str, value: str, order: list, value_title: str = "Outstanding $") -> alt.Chart:
    """Columns for an ordered set of bands (for example time left to appeal), in the given order, one hue."""
    data = pd.DataFrame({"label": df[label].astype(str), "value": df[value].astype(float), "lines": df["lines"]})
    hover = alt.selection_point(name="hover", fields=["label"], on="pointerover", clear="pointerout", empty=False)
    chart = (alt.Chart(data).add_params(hover)
             .mark_bar(color=SERIES_1, cornerRadiusEnd=4, size=36)
             .encode(x=alt.X("label:N", sort=order, title=None, axis=alt.Axis(labelAngle=0, labelLimit=140, ticks=False)),
                     y=alt.Y("value:Q", axis=_dollars_axis(value_title)),
                     opacity=alt.condition(hover, alt.value(1.0), alt.value(0.82)),
                     tooltip=[alt.Tooltip("label:N", title="Band"), alt.Tooltip("value:Q", title=value_title, format="$,.2f"),
                              alt.Tooltip("lines:Q", title="Lines", format=",")])
             .properties(height=260, width="container"))
    return _style(chart)


def heatmap(df: pd.DataFrame, rows: str, cols: str, value: str = "outstanding $", value_title: str = "Outstanding $") -> alt.Chart:
    """Grid of rows x cols shaded by dollars on the one-hue sequential ramp. Cells with no lines stay empty."""
    data = pd.DataFrame({"row": df[rows].astype(str), "col": df[cols].astype(str), "value": df[value].astype(float),
                         "lines": df["lines"]})
    row_order = list(data.groupby("row")["value"].sum().sort_values(ascending=False).index)
    col_order = list(data.groupby("col")["value"].sum().sort_values(ascending=False).index)
    chart = (alt.Chart(data)
             .mark_rect(stroke=SURFACE, strokeWidth=2, cornerRadius=2)
             .encode(y=alt.Y("row:N", sort=row_order, title=None, axis=alt.Axis(labelLimit=200, ticks=False)),
                     x=alt.X("col:N", sort=col_order, title=None,
                             axis=alt.Axis(labelAngle=-30, labelLimit=160, ticks=False, orient="top")),
                     color=alt.Color("value:Q", title=value_title, scale=alt.Scale(range=SEQUENTIAL, zero=True),
                                     legend=alt.Legend(format="$,.0f", gradientLength=160)),
                     tooltip=[alt.Tooltip("row:N", title=rows.replace("_", " ")), alt.Tooltip("col:N", title=cols.replace("_", " ")),
                              alt.Tooltip("value:Q", title=value_title, format="$,.2f"), alt.Tooltip("lines:Q", title="Lines", format=",")])
             .properties(height=alt.Step(30), width="container"))
    return _style(chart)
