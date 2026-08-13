"""Cached read-only queries for the dashboard."""

from __future__ import annotations

import json

import pandas as pd
import streamlit as st

from stock_hunter.config import get_config
from stock_hunter.db import session

TTL = 300


def _read(sql: str, params: list | None = None) -> pd.DataFrame:
    with session(get_config().db_path, readonly=True) as conn:
        return pd.read_sql_query(sql, conn, params=params or [])


@st.cache_data(ttl=TTL)
def is_demo_database() -> bool:
    from stock_hunter.db import is_demo

    with session(get_config().db_path, readonly=True) as conn:
        return is_demo(conn)


@st.cache_data(ttl=TTL)
def scan_dates() -> list[str]:
    frame = _read("SELECT DISTINCT date FROM scores ORDER BY date DESC")
    return frame["date"].tolist() if not frame.empty else []


@st.cache_data(ttl=TTL)
def rankings(scan_date: str) -> pd.DataFrame:
    frame = _read(
        "SELECT s.*, t.name, t.exchange, t.sector, t.industry, t.market_cap, t.themes_json "
        "FROM scores s LEFT JOIN tickers t ON t.ticker = s.ticker "
        "WHERE s.date = ? ORDER BY s.composite DESC",
        [scan_date],
    )
    if frame.empty:
        return frame
    frame["themes"] = frame["themes_json"].map(_theme_list)
    frame["core_themes"] = frame["themes_json"].map(_core_theme_list)
    frame["is_core"] = frame["core_themes"].map(bool)
    # Mark peripheral exposure so a supplier is never read as a pure play.
    frame["theme_label"] = frame.apply(
        lambda r: ", ".join(
            t if t in r["core_themes"] else f"{t}*" for t in r["themes"]
        ),
        axis=1,
    )
    frame["cap_bucket"] = pd.cut(
        frame["market_cap"].fillna(0),
        bins=[0, 300e6, 2e9, float("inf")],
        labels=["micro", "small", "above band"],
    )
    return frame


def _theme_list(raw: str | None) -> list[str]:
    try:
        return sorted(json.loads(raw or "{}"))
    except json.JSONDecodeError:
        return []


def _core_theme_list(raw: str | None) -> list[str]:
    """Themes where the business IS the theme, not merely exposed to it."""
    from stock_hunter.universe import TIER_CORE, tier

    try:
        scored = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return []
    return sorted(t for t, score in scored.items() if tier(score) == TIER_CORE)


@st.cache_data(ttl=TTL)
def score_history(ticker: str) -> pd.DataFrame:
    return _read(
        "SELECT date, composite, hype, fundamental, quant, rank FROM scores "
        "WHERE ticker = ? ORDER BY date",
        [ticker],
    )


@st.cache_data(ttl=TTL)
def prices(ticker: str, days: int = 180) -> pd.DataFrame:
    frame = _read(
        "SELECT date, open, high, low, close, adj_close, volume FROM prices "
        "WHERE ticker = ? ORDER BY date DESC LIMIT ?",
        [ticker, days],
    )
    return frame.sort_values("date") if not frame.empty else frame


@st.cache_data(ttl=TTL)
def details(ticker: str, scan_date: str) -> dict:
    frame = _read(
        "SELECT details_json FROM scores WHERE ticker = ? AND date = ?", [ticker, scan_date]
    )
    if frame.empty or not frame.iloc[0]["details_json"]:
        return {}
    try:
        return json.loads(frame.iloc[0]["details_json"])
    except json.JSONDecodeError:
        return {}


@st.cache_data(ttl=TTL)
def events(ticker: str, limit: int = 25) -> pd.DataFrame:
    return _read(
        "SELECT date, type, title, url FROM events WHERE ticker = ? ORDER BY date DESC LIMIT ?",
        [ticker, limit],
    )


@st.cache_data(ttl=TTL)
def fundamentals(ticker: str) -> pd.DataFrame:
    return _read(
        "SELECT * FROM fundamentals WHERE ticker = ? ORDER BY as_of DESC LIMIT 1", [ticker]
    )


@st.cache_data(ttl=TTL)
def hype_series(ticker: str, days: int = 45) -> pd.DataFrame:
    return _read(
        "SELECT * FROM hype_daily WHERE ticker = ? ORDER BY date DESC LIMIT ?", [ticker, days]
    ).sort_values("date")


@st.cache_data(ttl=TTL)
def theme_history(days: int = 60) -> pd.DataFrame:
    return _read(
        "SELECT s.date, s.ticker, s.composite, t.themes_json FROM scores s "
        "JOIN tickers t ON t.ticker = s.ticker "
        "WHERE s.hard_filter_pass = 1 AND s.composite IS NOT NULL "
        "AND s.date >= date('now', ?) ",
        [f"-{days} days"],
    )


@st.cache_data(ttl=TTL)
def run_health(limit: int = 40) -> pd.DataFrame:
    return _read(
        "SELECT run_id, finished_at, stage, source, status, message FROM runs "
        "ORDER BY id DESC LIMIT ?",
        [limit],
    )
