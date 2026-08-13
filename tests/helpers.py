"""Helpers shared across test modules."""

from __future__ import annotations

from stock_hunter.config import get_config

CACHED_QUERIES = (
    "is_demo_database", "scan_dates", "rankings", "score_history", "prices",
    "details", "events", "fundamentals", "hype_series", "theme_history", "run_health",
)


def clear_dashboard_caches() -> None:
    """Reset config and every st.cache_data query between tests."""
    from stock_hunter.dashboard import data

    get_config.cache_clear()
    for name in CACHED_QUERIES:
        getattr(data, name).clear()
