"""Synthetic data for evaluating the interface before a real data provider is wired up.

Every symbol carries the DEMO- prefix and the database is flagged, so a fabricated series
can never be mistaken for a real quote. Nothing here touches a network or a real ticker.
"""

from __future__ import annotations

import json
import logging
import sqlite3

import numpy as np
import pandas as pd

from stock_hunter.config import AppConfig, get_config
from stock_hunter.db import DEMO_FLAG, init_db, session, set_meta, upsert, utcnow

log = logging.getLogger(__name__)

PREFIX = "DEMO-"

# name, drift/day, volume multiple at the end, start price, volume, days, themes
PROFILES: tuple[tuple[str, float, float, float, float, int, dict], ...] = (
    ("UPTREND", 0.004, 4.0, 12.0, 500_000, 300, {"quantum": 4.0}),
    ("MODEST", 0.001, 1.0, 24.0, 500_000, 300, {"quantum": 2.0}),
    ("SIDEWAYS", 0.0, 1.0, 18.0, 500_000, 300, {"ai": 2.0}),
    ("DOWNTREND", -0.004, 1.0, 30.0, 500_000, 300, {"ai": 3.0}),
    ("SUBDOLLAR", 0.002, 1.0, 0.40, 500_000, 300, {"ai": 2.0}),
    ("THINVOLUME", 0.003, 1.0, 15.0, 200, 300, {"semis": 2.0}),
    ("SHORTHISTORY", 0.005, 1.0, 9.0, 500_000, 40, {"ai": 2.0}),
)


def _series(
    ticker: str, days: int, start_price: float, drift: float,
    volume: float, volume_spike: float, seed: int,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t = np.arange(days, dtype=float)
    noise = np.cumsum(rng.normal(0.0, 0.008, size=days))
    closes = start_price * np.exp(drift * t + noise)
    dates = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days).strftime("%Y-%m-%d")
    volumes = np.full(days, volume, dtype=float)
    volumes[-5:] *= volume_spike
    return pd.DataFrame(
        {
            "ticker": ticker,
            "date": dates,
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "adj_close": closes,
            "volume": volumes,
        }
    )


def seed(cfg: AppConfig | None = None) -> dict[str, int]:
    """Populate a database with labelled synthetic tickers and score them."""
    cfg = cfg or get_config()
    init_db(cfg)
    now = utcnow()

    with session(cfg.db_path) as conn:
        if not _is_safe_to_seed(conn):
            raise RuntimeError(
                "This database already holds real data. Point STOCK_HUNTER_DATA_DIR at a "
                "throwaway directory before seeding demo data."
            )
        set_meta(conn, DEMO_FLAG, "1")

        tickers, prices = [], []
        for index, (name, drift, spike, price, volume, days, themes) in enumerate(PROFILES):
            symbol = f"{PREFIX}{name}"
            tickers.append(
                {
                    "ticker": symbol,
                    "name": f"{name.title()} (synthetic sample - not a real company)",
                    "exchange": "DEMO",
                    "sector": "Technology",
                    "market_cap": 300e6,
                    "themes_json": json.dumps(themes),
                    "description": "Synthetic price series generated for interface testing.",
                    "is_active": 1,
                    "first_seen": now,
                    "last_seen": now,
                }
            )
            prices.append(_series(symbol, days, price, drift, volume, spike, seed=index + 1))

        upsert(conn, "tickers", tickers, ["ticker"])
        for frame in prices:
            upsert(conn, "prices", frame.to_dict("records"), ["ticker", "date"])
        # A benchmark so beta and alpha have something to fit against.
        upsert(
            conn, "prices",
            _series("IWM", 300, 200.0, 0.001, 5_000_000, 1.0, seed=99).to_dict("records"),
            ["ticker", "date"],
        )

    from stock_hunter.pipeline import run_scan

    with session(cfg.db_path) as conn:
        result = run_scan(
            conn, cfg, skip_hype=True, skip_fundamentals=True,
            refresh_universe=False, collect=False,
        )

    return {"tickers": len(tickers), "scored": result.scored, "passed": result.passed_filters}


def _is_safe_to_seed(conn: sqlite3.Connection) -> bool:
    """Refuse to mix synthetic rows into a database holding real tickers."""
    from stock_hunter.db import is_demo

    if is_demo(conn):
        return True
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM tickers WHERE ticker NOT LIKE ?", (f"{PREFIX}%",)
    ).fetchone()
    return (row["n"] if row else 0) == 0


def clear(cfg: AppConfig | None = None) -> int:
    """Remove every synthetic row and unset the demo flag."""
    cfg = cfg or get_config()
    removed = 0
    with session(cfg.db_path) as conn:
        for table in ("scores", "prices", "hype_daily", "fundamentals", "events", "tickers"):
            cursor = conn.execute(f"DELETE FROM {table} WHERE ticker LIKE ?", (f"{PREFIX}%",))
            removed += cursor.rowcount or 0
        conn.execute("DELETE FROM meta WHERE key = ?", (DEMO_FLAG,))
    return removed
