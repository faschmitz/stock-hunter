"""Hype pillar: attention *acceleration*, not attention level.

Absolute mention counts just rediscover the largest names every day. Every volume
metric is therefore scored against the ticker's own trailing baseline first, and only
then compared across the universe.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from stock_hunter.scoring.normalize import percentile_rank, robust_z, weighted_blend

log = logging.getLogger(__name__)

REDDIT_BASELINE_DAYS = 30
STOCKTWITS_BASELINE_DAYS = 14
NEWS_BASELINE_DAYS = 30
TRENDS_SLOPE_DAYS = 14

# Below this many baseline observations a ticker borrows the universe's typical spread.
MIN_BASELINE_DAYS = 10
# Counts are small integers; without a floor, a quiet ticker's near-zero sigma explodes.
MIN_STD = 1.0
SELF_Z_CAP = 4.0


def _pivot(history: pd.DataFrame, column: str) -> pd.DataFrame:
    if history.empty or column not in history.columns:
        return pd.DataFrame()
    frame = history.pivot_table(index="date", columns="ticker", values=column, aggfunc="last")
    return frame.sort_index()


def baseline_z(
    history: pd.DataFrame,
    column: str,
    target_date: str,
    window: int,
    *,
    min_std: float = MIN_STD,
) -> pd.Series:
    """How unusual is today's value versus this ticker's own trailing window."""
    pivot = _pivot(history, column)
    if pivot.empty or target_date not in pivot.index:
        return pd.Series(dtype=float)

    current = pd.to_numeric(pivot.loc[target_date], errors="coerce")
    prior = pivot.loc[pivot.index < target_date].tail(window)
    if prior.empty:
        return pd.Series(np.nan, index=current.index, dtype=float)

    counts = prior.notna().sum()
    means = prior.mean()
    stds = prior.std(ddof=0)

    # Thin-history tickers fall back to the universe's typical baseline for the day.
    sparse = counts < MIN_BASELINE_DAYS
    if sparse.any():
        means = means.mask(sparse, means[~sparse].median() if (~sparse).any() else 0.0)
        stds = stds.mask(sparse, stds[~sparse].median() if (~sparse).any() else min_std)

    # Mention counts are Poisson-ish, so sigma scales with sqrt(mean). Without that floor
    # a busy ticker that happened to have a calm month reads every wobble as a 2-sigma event.
    poisson_floor = np.sqrt(means.clip(lower=0.0).fillna(0.0))
    spread = pd.concat([stds.fillna(0.0), poisson_floor], axis=1).max(axis=1).clip(lower=min_std)
    return ((current - means.fillna(0.0)) / spread).clip(-SELF_Z_CAP, SELF_Z_CAP)


def trend_slope(history: pd.DataFrame, column: str, target_date: str, window: int) -> pd.Series:
    """Normalised OLS slope of the trailing window: rising interest, scale-free."""
    pivot = _pivot(history, column)
    if pivot.empty:
        return pd.Series(dtype=float)
    recent = pivot.loc[pivot.index <= target_date].tail(window)
    if len(recent) < 4:
        return pd.Series(np.nan, index=pivot.columns, dtype=float)

    slopes: dict[str, float] = {}
    for ticker in recent.columns:
        series = pd.to_numeric(recent[ticker], errors="coerce").dropna()
        if len(series) < 4:
            continue
        mean = series.mean()
        if not np.isfinite(mean) or mean == 0:
            continue
        x = np.arange(len(series), dtype=float)
        slope = float(np.polyfit(x, series.to_numpy(dtype=float), 1)[0])
        slopes[ticker] = slope / abs(mean)
    return pd.Series(slopes, dtype=float)


def latest_value(history: pd.DataFrame, column: str, target_date: str) -> pd.Series:
    """Most recent observation at or before the target date (short interest is biweekly)."""
    pivot = _pivot(history, column)
    if pivot.empty:
        return pd.Series(dtype=float)
    upto = pivot.loc[pivot.index <= target_date]
    if upto.empty:
        return pd.Series(dtype=float)
    return upto.ffill().iloc[-1]


def score(
    history: pd.DataFrame,
    target_date: str,
    weights: dict[str, float],
    index: pd.Index,
) -> tuple[pd.Series, pd.DataFrame]:
    """Cross-sectional hype pillar (0-100) plus its sub-metric z-scores."""
    z = pd.DataFrame(index=index)
    if history.empty:
        for column in weights:
            z[column] = np.nan
        return pd.Series(np.nan, index=index, dtype=float), z

    raw = {
        "reddit_z": baseline_z(history, "reddit_mentions", target_date, REDDIT_BASELINE_DAYS),
        "reddit_sent": latest_value(history, "reddit_sent", target_date),
        "st_vol_z": baseline_z(history, "st_msgs", target_date, STOCKTWITS_BASELINE_DAYS),
        "st_bull": latest_value(history, "st_bull_ratio", target_date),
        "news_z": baseline_z(history, "news_count", target_date, NEWS_BASELINE_DAYS),
        "trends_slope": trend_slope(history, "trends_val", target_date, TRENDS_SLOPE_DAYS),
        # Days-to-cover needs no float estimate and is what actually fuels a squeeze.
        "squeeze": latest_value(history, "days_to_cover", target_date),
    }

    for column, series in raw.items():
        aligned = series.reindex(index) if not series.empty else pd.Series(np.nan, index=index)
        z[column] = robust_z(aligned)

    pillar = percentile_rank(weighted_blend(z, weights))
    return pillar, z
