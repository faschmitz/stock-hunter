"""Theme comparison: is quantum outrunning AI this month?"""

from __future__ import annotations

import json

import plotly.graph_objects as go
import streamlit as st

from stock_hunter.dashboard import data
from stock_hunter.dashboard.common import empty_state, pick_scan_date

THEME_COLOURS = {
    "quantum": "#6A4C93",
    "ai": "#1F77B4",
    "semis": "#2E9E6B",
    "ml_infra": "#B58900",
}


def render() -> None:
    st.title("Themes")
    scan_date = pick_scan_date()
    if scan_date is None:
        return

    frame = data.rankings(scan_date)
    frame = frame[(frame["hard_filter_pass"] == 1) & frame["composite"].notna()]
    if frame.empty:
        empty_state("No scored tickers for this date.")
        return

    exploded = frame.explode("themes").dropna(subset=["themes"])
    if exploded.empty:
        empty_state("No tickers carry a theme label yet.")
        return

    summary = (
        exploded.groupby("themes")
        .agg(
            tickers=("ticker", "count"),
            mean_composite=("composite", "mean"),
            best=("composite", "max"),
            mean_quant=("quant", "mean"),
            mean_hype=("hype", "mean"),
        )
        .sort_values("mean_composite", ascending=False)
        .reset_index()
    )

    columns = st.columns(len(summary))
    for column, row in zip(columns, summary.itertuples(), strict=False):
        with column:
            st.metric(
                row.themes,
                f"{row.mean_composite:.0f}",
                help=f"{row.tickers} tickers · best score {row.best:.0f}",
            )

    st.dataframe(
        summary,
        hide_index=True,
        width="stretch",
        column_config={
            "themes": "Theme",
            "tickers": st.column_config.NumberColumn("Count", format="%d"),
            "mean_composite": st.column_config.NumberColumn("Avg composite", format="%.1f"),
            "best": st.column_config.NumberColumn("Best", format="%.1f"),
            "mean_quant": st.column_config.NumberColumn("Avg quant", format="%.1f"),
            "mean_hype": st.column_config.NumberColumn("Avg hype", format="%.1f"),
        },
    )

    st.divider()
    _trend_chart()

    st.divider()
    st.subheader("Leaders by theme")
    for theme in summary["themes"]:
        subset = exploded[exploded["themes"] == theme].nlargest(5, "composite")
        with st.expander(f"{theme} · top {len(subset)}", expanded=theme in ("quantum", "ai")):
            st.dataframe(
                subset[["ticker", "name", "composite", "quant", "fundamental", "hype"]],
                hide_index=True,
                width="stretch",
            )


def _trend_chart() -> None:
    history = data.theme_history()
    if history.empty:
        empty_state("Theme trends appear once a few days of scans have accumulated.")
        return

    history["themes"] = history["themes_json"].map(_themes_of)
    exploded = history.explode("themes").dropna(subset=["themes"])
    if exploded.empty:
        return

    daily = exploded.groupby(["date", "themes"])["composite"].mean().reset_index()
    if daily["date"].nunique() < 2:
        empty_state("Theme trends need at least two scan dates.")
        return

    st.subheader("Average composite over time")
    figure = go.Figure()
    for theme, group in daily.groupby("themes"):
        figure.add_trace(
            go.Scatter(
                x=group["date"], y=group["composite"], name=theme, mode="lines+markers",
                line=dict(color=THEME_COLOURS.get(theme)),
            )
        )
    figure.update_layout(
        height=340, margin=dict(l=0, r=0, t=10, b=0),
        legend=dict(orientation="h", y=1.15), yaxis_title="Mean composite",
    )
    st.plotly_chart(figure, width="stretch")


def _themes_of(raw) -> list[str]:
    try:
        return sorted(json.loads(raw or "{}"))
    except (json.JSONDecodeError, TypeError):
        return []
