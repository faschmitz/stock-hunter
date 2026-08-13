"""Per-stock detail: pillar breakdown, price chart, score history, filings."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from stock_hunter.dashboard import data
from stock_hunter.dashboard.common import (
    METRIC_HELP,
    SUBMETRIC_HELP,
    empty_state,
    pick_scan_date,
    score_badge,
)

POSITIVE = "#2E9E6B"
NEGATIVE = "#D1495B"


def render() -> None:
    st.title("Stock detail")
    scan_date = pick_scan_date()
    if scan_date is None:
        return

    frame = data.rankings(scan_date)
    if frame.empty:
        empty_state("No scores for this date.")
        return

    labels = {
        f"{row.ticker} — {row.name or ''}".strip(" —"): row.ticker
        for row in frame.itertuples()
    }
    chosen = st.selectbox("Ticker", list(labels), index=0)
    ticker = labels[chosen]
    row = frame[frame["ticker"] == ticker].iloc[0]

    _header(row)
    st.divider()

    left, right = st.columns([3, 2])
    with left:
        _price_chart(ticker)
    with right:
        _pillar_breakdown(ticker, scan_date)

    st.divider()
    history, filings = st.columns([3, 2])
    with history:
        _score_history(ticker)
    with filings:
        _fundamentals(ticker)
        _events(ticker)


def _header(row) -> None:
    st.subheader(row.get("name") or row["ticker"])
    caption = " · ".join(
        part
        for part in [
            row.get("exchange"),
            row.get("industry"),
            row.get("theme_label") or None,
            f"${row['market_cap'] / 1e6:,.0f}M" if pd.notna(row.get("market_cap")) else None,
        ]
        if part
    )
    st.caption(caption)

    if row.get("hard_filter_pass") == 0:
        st.warning(
            f"Excluded from ranking: {row.get('filter_reason')}", icon=":material/filter_alt_off:"
        )

    columns = st.columns(5)
    with columns[0]:
        score_badge("Composite", row.get("composite"), METRIC_HELP["composite"])
    with columns[1]:
        score_badge("Quant", row.get("quant"), METRIC_HELP["quant"])
    with columns[2]:
        score_badge("Fundamental", row.get("fundamental"), METRIC_HELP["fundamental"])
    with columns[3]:
        score_badge("Hype", row.get("hype"), METRIC_HELP["hype"])
    with columns[4]:
        rank = row.get("rank")
        delta = row.get("rank_delta_5d")
        st.metric(
            "Rank",
            "-" if pd.isna(rank) else f"#{int(rank)}",
            None if pd.isna(delta) else f"{int(delta):+d} vs 5d",
            help="Positive means it climbed the table.",
        )


def _price_chart(ticker: str) -> None:
    frame = data.prices(ticker)
    if frame.empty:
        empty_state("No price history stored for this ticker.")
        return

    figure = go.Figure()
    figure.add_trace(
        go.Candlestick(
            x=frame["date"],
            open=frame["open"], high=frame["high"], low=frame["low"], close=frame["close"],
            name="Price",
            increasing_line_color=POSITIVE,
            decreasing_line_color=NEGATIVE,
        )
    )
    figure.update_layout(
        height=380,
        margin=dict(l=0, r=0, t=10, b=0),
        xaxis_rangeslider_visible=False,
        showlegend=False,
    )
    st.plotly_chart(figure, width="stretch")

    volume = go.Figure(
        go.Bar(x=frame["date"], y=frame["volume"], marker_color="#8E9AAF", name="Volume")
    )
    volume.update_layout(height=140, margin=dict(l=0, r=0, t=0, b=0), showlegend=False)
    st.plotly_chart(volume, width="stretch")


def _pillar_breakdown(ticker: str, scan_date: str) -> None:
    details = data.details(ticker, scan_date)
    if not details:
        empty_state("No sub-metric detail stored.")
        return

    st.markdown("**Why it scores what it scores**")
    st.caption("Sub-metric z-scores: 0 is the universe average, ±2 is a strong outlier.")

    for pillar in ("quant", "fundamental", "hype"):
        block = details.get(pillar)
        if not block:
            continue
        values = {k: v for k, v in block.items() if v is not None}
        if not values:
            continue
        series = pd.Series(values).sort_values()
        figure = go.Figure(
            go.Bar(
                x=series.to_numpy(),
                y=[f"{k}" for k in series.index],
                orientation="h",
                marker_color=[POSITIVE if v >= 0 else NEGATIVE for v in series],
                hovertext=[SUBMETRIC_HELP.get(k, "") for k in series.index],
                hovertemplate="%{y}: %{x:.2f}<br>%{hovertext}<extra></extra>",
            )
        )
        figure.update_layout(
            title=pillar.capitalize(),
            height=60 + 26 * len(series),
            margin=dict(l=0, r=0, t=30, b=0),
            xaxis_title=None,
        )
        st.plotly_chart(figure, width="stretch")


def _score_history(ticker: str) -> None:
    frame = data.score_history(ticker)
    if len(frame) < 2:
        empty_state("Score history builds up after a few daily scans.")
        return

    st.markdown("**Score history**")
    figure = go.Figure()
    for column in ("composite", "quant", "fundamental", "hype"):
        if column in frame and frame[column].notna().any():
            figure.add_trace(
                go.Scatter(x=frame["date"], y=frame[column], name=column.capitalize(), mode="lines")
            )
    figure.update_layout(
        height=300, margin=dict(l=0, r=0, t=10, b=0), yaxis_range=[0, 100],
        legend=dict(orientation="h", y=1.15),
    )
    st.plotly_chart(figure, width="stretch")


def _fundamentals(ticker: str) -> None:
    frame = data.fundamentals(ticker)
    if frame.empty:
        return
    row = frame.iloc[0]
    st.markdown("**Balance sheet**")

    def fmt(value, kind: str = "num") -> str:
        if value is None or pd.isna(value):
            return "-"
        if kind == "usd":
            return f"${value / 1e6:,.1f}M"
        if kind == "pct":
            return f"{value * 100:,.1f}%"
        return f"{value:,.1f}"

    st.dataframe(
        pd.DataFrame(
            {
                "Metric": [
                    "Cash runway", "Quarterly burn", "Cash", "Revenue (TTM)",
                    "Revenue growth", "Gross margin", "Dilution (YoY)", "Debt / assets",
                ],
                "Value": [
                    f"{fmt(row.get('runway_q'))} quarters",
                    fmt(row.get("quarterly_burn"), "usd"),
                    fmt(row.get("cash"), "usd"),
                    fmt(row.get("revenue_ttm"), "usd"),
                    fmt(row.get("rev_growth_yoy"), "pct"),
                    fmt(row.get("gross_margin"), "pct"),
                    fmt(row.get("dilution_yoy"), "pct"),
                    fmt(row.get("debt_to_assets"), "pct"),
                ],
            }
        ),
        hide_index=True,
        width="stretch",
    )
    st.caption(f"As of {row.get('as_of')} · source: {row.get('source')}")


def _events(ticker: str) -> None:
    frame = data.events(ticker)
    if frame.empty:
        return
    st.markdown("**Recent filings**")
    for row in frame.itertuples():
        icon = ":material/warning:" if row.type == "dilution" else ":material/description:"
        label = f"{row.date} · {row.title}"
        if row.url:
            st.markdown(f"{icon} [{label}]({row.url})")
        else:
            st.markdown(f"{icon} {label}")
