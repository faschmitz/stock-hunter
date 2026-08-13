"""Daily ranking table with filters."""

from __future__ import annotations

import streamlit as st

from stock_hunter.dashboard import data
from stock_hunter.dashboard.common import (
    METRIC_HELP,
    empty_state,
    pick_scan_date,
    theme_options,
)


def render() -> None:
    st.title("Daily ranking")
    scan_date = pick_scan_date()
    if scan_date is None:
        return

    frame = data.rankings(scan_date)
    if frame.empty:
        empty_state("No scores for this date.")
        return

    with st.sidebar:
        st.subheader("Filters")
        only_passing = st.toggle("Only names that passed the hard filters", value=True)
        chosen_themes = st.multiselect("Themes", theme_options(frame))
        core_only = st.toggle(
            "Only core plays",
            value=False,
            help="Hide companies that merely list the theme as one of several end markets "
                 "(marked with * in the Themes column).",
        )
        buckets = st.multiselect("Market cap", ["micro", "small"], default=["micro", "small"])
        min_composite = st.slider("Minimum composite", 0, 100, 0)
        require_all_pillars = st.toggle("Only fully-scored names (3 pillars)", value=False)

    view = frame.copy()
    if only_passing:
        view = view[view["hard_filter_pass"] == 1]
    if chosen_themes:
        column = "core_themes" if core_only else "themes"
        view = view[view[column].map(lambda t: any(x in t for x in chosen_themes))]
    elif core_only:
        view = view[view["is_core"]]
    if buckets:
        view = view[view["cap_bucket"].isin(buckets)]
    view = view[view["composite"].fillna(-1) >= min_composite]
    if require_all_pillars:
        view = view[view["pillars_present"].fillna("").str.len() == 3]

    st.caption(
        f"{len(view)} of {len(frame)} tickers · scan {scan_date} · "
        "composite is a 0-100 percentile within the universe · "
        "a theme marked * is peripheral exposure, not a core play"
    )

    if view.empty:
        empty_state("No tickers match these filters.")
        return

    columns = [
        "ticker", "name", "theme_label", "market_cap", "composite",
        "quant", "fundamental", "hype", "rank", "rank_delta_1d", "rank_delta_5d",
        "pillars_present", "filter_reason",
    ]
    st.dataframe(
        view[[c for c in columns if c in view.columns]],
        hide_index=True,
        width="stretch",
        column_config={
            "ticker": st.column_config.TextColumn("Ticker", width="small"),
            "name": st.column_config.TextColumn("Company", width="medium"),
            "theme_label": st.column_config.TextColumn("Themes", width="small"),
            "market_cap": st.column_config.NumberColumn("Cap", format="compact"),
            "composite": st.column_config.ProgressColumn(
                "Composite", min_value=0, max_value=100, format="%.0f",
                help=METRIC_HELP["composite"],
            ),
            "quant": st.column_config.NumberColumn(
                "Quant", format="%.0f", help=METRIC_HELP["quant"]
            ),
            "fundamental": st.column_config.NumberColumn(
                "Fund", format="%.0f", help=METRIC_HELP["fundamental"]
            ),
            "hype": st.column_config.NumberColumn("Hype", format="%.0f", help=METRIC_HELP["hype"]),
            "rank": st.column_config.NumberColumn("#", format="%d"),
            "rank_delta_1d": st.column_config.NumberColumn("Δ1d", format="%+d"),
            "rank_delta_5d": st.column_config.NumberColumn("Δ5d", format="%+d"),
            "pillars_present": st.column_config.TextColumn(
                "Pillars", width="small", help="q=quant, f=fundamental, h=hype"
            ),
            "filter_reason": st.column_config.TextColumn("Excluded because", width="small"),
        },
    )

    st.download_button(
        "Download as CSV",
        view.drop(columns=["themes", "details_json"], errors="ignore").to_csv(index=False),
        file_name=f"stock-hunter-{scan_date}.csv",
        mime="text/csv",
    )
