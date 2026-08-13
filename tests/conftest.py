"""Shared fixtures. Everything here is synthetic: the test suite never touches a network."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest


def make_prices(
    ticker: str,
    days: int = 300,
    start_price: float = 10.0,
    drift: float = 0.0,
    volatility: float = 0.008,
    volume: float = 500_000,
    volume_spike: float = 1.0,
    seed: int = 0,
) -> pd.DataFrame:
    """Deterministic exponential trend plus a small random walk.

    The trend is a function of t rather than accumulated drifting shocks, so a ticker
    seeded as the strongest stays the strongest on every horizon regardless of seed —
    otherwise the assertions test the random draw instead of the scorer.
    """
    rng = np.random.default_rng(seed)
    t = np.arange(days, dtype=float)
    noise = np.cumsum(rng.normal(0.0, volatility, size=days))
    closes = start_price * np.exp(drift * t + noise)
    dates = pd.bdate_range(end="2026-08-06", periods=days).strftime("%Y-%m-%d")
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


@pytest.fixture
def price_book() -> dict[str, pd.DataFrame]:
    """A small universe with deliberately different quant profiles."""
    return {
        "STRONG": make_prices("STRONG", drift=0.004, volume_spike=4.0, seed=1),
        "WEAK": make_prices("WEAK", drift=-0.004, seed=2),
        "FLAT": make_prices("FLAT", drift=0.0, seed=3),
        "MILD": make_prices("MILD", drift=0.001, seed=4),
        "PENNY": make_prices("PENNY", start_price=0.40, drift=0.002, seed=5),
        "ILLIQUID": make_prices("ILLIQUID", drift=0.003, volume=200, seed=6),
        "NEW": make_prices("NEW", days=40, drift=0.005, seed=7),
    }


@pytest.fixture
def fundamentals_frame() -> pd.DataFrame:
    """Four archetypes: healthy, cash-strapped diluter, pre-revenue, cash-rich."""
    return pd.DataFrame(
        {
            "revenue_ttm": [50e6, 8e6, 0.0, 20e6],
            "rev_growth_yoy": [0.60, -0.10, None, 0.25],
            "gross_margin": [0.70, 0.20, None, 0.55],
            "runway_q": [15.0, 1.5, 9.0, 20.0],
            "dilution_yoy": [0.02, 0.85, 0.10, 0.05],
            "debt_to_assets": [0.05, 0.40, 0.00, 0.02],
            "insider_net_6m": [2e6, -5e6, 0.0, 1e6],
            "market_cap": [400e6, 120e6, 250e6, 800e6],
        },
        index=pd.Index(["HEALTHY", "STRESSED", "PREREV", "CASHRICH"], name="ticker"),
    )


@pytest.fixture
def hype_history() -> pd.DataFrame:
    """30 quiet days, then a mention explosion for SPIKE only."""
    rows = []
    dates = pd.bdate_range(end="2026-08-06", periods=31).strftime("%Y-%m-%d")
    rng = np.random.default_rng(11)
    for ticker, baseline, final in [("SPIKE", 2.0, 90.0), ("QUIET", 2.0, 2.0), ("BIG", 40.0, 42.0)]:
        for i, day in enumerate(dates):
            is_last = i == len(dates) - 1
            # Count noise scales with sqrt(mean), as real mention counts do.
            mentions = final if is_last else max(0.0, rng.normal(baseline, np.sqrt(baseline)))
            rows.append(
                {
                    "ticker": ticker,
                    "date": day,
                    "reddit_mentions": mentions,
                    "reddit_sent": 0.3,
                    "st_msgs": mentions * 3,
                    "st_bull_ratio": 0.6,
                    "news_count": 1.0,
                    "trends_val": 50.0 + (i * 2 if ticker == "SPIKE" else 0),
                    "short_interest_pct": 0.15 if ticker == "SPIKE" else 0.05,
                }
            )
    return pd.DataFrame(rows)


@pytest.fixture
def temp_config(tmp_path):
    """An AppConfig pointed at a throwaway data directory."""
    from stock_hunter.config import AppConfig, load_config

    base = load_config()
    cfg = AppConfig.model_validate(
        {**base.model_dump(exclude={"secrets"}), "data_dir": str(tmp_path)}
    )
    cfg.ensure_dirs()
    return cfg


@pytest.fixture
def seeded_db(temp_config, price_book):
    """A database holding the synthetic universe, its prices and a benchmark."""
    import json

    from stock_hunter.db import init_db, session, upsert, utcnow

    init_db(temp_config)
    now = utcnow()
    themes = {
        "STRONG": {"quantum": 4.0},
        "WEAK": {"ai": 3.0},
        "FLAT": {"ai": 2.0},
        "MILD": {"quantum": 2.0},
        "PENNY": {"ai": 2.0},
        "ILLIQUID": {"semis": 2.0},
        "NEW": {"ai": 2.0},
    }
    with session(temp_config.db_path) as conn:
        upsert(
            conn,
            "tickers",
            [
                {
                    "ticker": t,
                    "name": f"{t} Corp",
                    "exchange": "NASDAQ",
                    "sector": "Technology",
                    "market_cap": 300e6,
                    "themes_json": json.dumps(themes[t]),
                    "is_active": 1,
                    "first_seen": now,
                    "last_seen": now,
                }
                for t in price_book
            ],
            ["ticker"],
        )
        for frame in price_book.values():
            upsert(conn, "prices", frame.to_dict("records"), ["ticker", "date"])
        bench = make_prices("IWM", drift=0.001, seed=42)
        upsert(conn, "prices", bench.to_dict("records"), ["ticker", "date"])
    return temp_config
