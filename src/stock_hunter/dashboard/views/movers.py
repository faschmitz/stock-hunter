"""Movers: what changed since the last scans.

This is the view that earns its keep over time. A high score is a snapshot; a score
that is *climbing* is the early signal, which is why acceleration gets its own page.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from stock_hunter.dashboard import data
from stock_hunter.dashboard.common import empty_state, pick_scan_date

HYPE_JUMP_THRESHOLD = 20.0


def render() -> None:
    st.title("Movers")
    scan_date = pick_scan_date()
    if scan_date is None:
        return

    dates = data.scan_dates()
    if len(dates) < 2:
        empty_state(
            "Movers compare consecutive scans. Run the daily scan for a couple of days "
            "and this page fills in."
        )
        _show_health()
        return

    today = data.rankings(scan_date)
    today = today[(today["hard_filter_pass"] == 1) & today["composite"].notna()]
    if today.empty:
        empty_state("No scored tickers for this date.")
        return

    previous_date = next((d for d in dates if d < scan_date), None)
    previous = data.rankings(previous_date) if previous_date else pd.DataFrame()

    climbers, fallers = _split(today, "rank_delta_5d")
    left, right = st.columns(2)
    with left:
        st.subheader("Climbing (5-day rank)")
        _table(climbers)
    with right:
        st.subheader("Falling (5-day rank)")
        _table(fallers)

    st.divider()
    st.subheader("New entrants to the top 20")
    if previous.empty:
        empty_state("No previous scan to compare against.")
    else:
        previous_top = set(previous.nsmallest(20, "rank")["ticker"])
        entrants = today[(today["rank"] <= 20) & (~today["ticker"].isin(previous_top))]
        if entrants.empty:
            empty_state("No new names broke into the top 20.")
        else:
            _table(entrants.sort_values("rank"))

    st.divider()
    st.subheader("Hype acceleration")
    st.caption(
        f"Names whose hype pillar gained more than {HYPE_JUMP_THRESHOLD:.0f} points since the "
        "previous scan — attention arriving before price, which is the whole point."
    )
    if previous.empty or "hype" not in previous:
        empty_state("Needs a previous scan with hype data.")
    else:
        joined = today.merge(
            previous[["ticker", "hype"]], on="ticker", how="inner", suffixes=("", "_prev")
        )
        joined["hype_jump"] = joined["hype"] - joined["hype_prev"]
        jumpers = joined[joined["hype_jump"] >= HYPE_JUMP_THRESHOLD].sort_values(
            "hype_jump", ascending=False
        )
        if jumpers.empty:
            empty_state("No hype spikes in this scan.")
        else:
            st.dataframe(
                jumpers[["ticker", "name", "theme_label", "hype_prev", "hype", "hype_jump",
                         "composite", "rank"]],
                hide_index=True,
                width="stretch",
                column_config={
                    "hype_prev": st.column_config.NumberColumn("Hype before", format="%.0f"),
                    "hype": st.column_config.NumberColumn("Hype now", format="%.0f"),
                    "hype_jump": st.column_config.NumberColumn("Jump", format="%+.0f"),
                    "composite": st.column_config.NumberColumn("Composite", format="%.0f"),
                },
            )

    st.divider()
    _show_health()


def _split(frame: pd.DataFrame, column: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    if column not in frame or frame[column].isna().all():
        empty = frame.iloc[0:0]
        return empty, empty
    ranked = frame.dropna(subset=[column])
    climbers = ranked[ranked[column] > 0].nlargest(10, column)
    fallers = ranked[ranked[column] < 0].nsmallest(10, column)
    return climbers, fallers


def _table(frame: pd.DataFrame) -> None:
    if frame.empty:
        empty_state("Nothing here yet.")
        return
    columns = [
        c for c in ("ticker", "name", "theme_label", "composite", "rank",
                    "rank_delta_1d", "rank_delta_5d")
        if c in frame.columns
    ]
    st.dataframe(
        frame[columns],
        hide_index=True,
        width="stretch",
        column_config={
            "ticker": "Ticker",
            "name": "Company",
            "theme_label": "Themes",
            "composite": st.column_config.NumberColumn("Composite", format="%.0f"),
            "rank": st.column_config.NumberColumn("#", format="%d"),
            "rank_delta_1d": st.column_config.NumberColumn("Δ1d", format="%+d"),
            "rank_delta_5d": st.column_config.NumberColumn("Δ5d", format="%+d"),
        },
    )


def _show_health() -> None:
    health = data.run_health(limit=25)
    if health.empty:
        return
    errors = health[health["status"] == "error"]
    with st.expander(
        f"Collection health · {len(errors)} error(s) in the last runs", expanded=not errors.empty
    ):
        st.dataframe(health, hide_index=True, width="stretch")
