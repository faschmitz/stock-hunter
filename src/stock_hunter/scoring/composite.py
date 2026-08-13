"""Hard filters, pillar blending and rank momentum."""

from __future__ import annotations

import json
import logging
from typing import Any

import numpy as np
import pandas as pd

from stock_hunter.config import FiltersConfig, UniverseConfig

log = logging.getLogger(__name__)

PILLARS = ("hype", "fundamental", "quant")
PILLAR_CODE = {"hype": "h", "fundamental": "f", "quant": "q"}
# A pillar backed by less than this share of its weight is treated as absent.
MIN_PILLAR_COVERAGE = 0.25


def hard_filter_reasons(
    metrics: pd.DataFrame,
    filters: FiltersConfig,
    universe: UniverseConfig,
    market_cap: pd.Series | None = None,
) -> pd.Series:
    """Why each ticker is excluded, or None if it passes.

    Applied *before* normalisation: illiquid and sub-dollar names would otherwise
    distort the cross-sectional statistics every other score depends on.
    """
    # Explicit None (not the NaN pandas would broadcast), so callers can test falsiness.
    reasons = pd.Series([None] * len(metrics.index), index=metrics.index, dtype=object)

    def flag(mask: pd.Series, reason: str) -> None:
        mask = mask.reindex(metrics.index).fillna(False)
        reasons.loc[mask & reasons.isna()] = reason

    price = pd.to_numeric(metrics.get("last_close"), errors="coerce")
    flag(price.isna(), "no_price")
    flag(price < filters.min_price, "price_below_min")

    dollar_volume = pd.to_numeric(metrics.get("avg_dollar_volume_20d"), errors="coerce")
    flag(dollar_volume.isna() | (dollar_volume < filters.min_avg_dollar_volume_20d), "illiquid")

    history = pd.to_numeric(metrics.get("history_days"), errors="coerce")
    flag(history.isna() | (history < filters.min_history_days), "short_history")

    if market_cap is not None:
        cap = pd.to_numeric(market_cap.reindex(metrics.index), errors="coerce")
        flag(cap.notna() & (cap < universe.market_cap_min), "below_cap_band")
        flag(cap.notna() & (cap > universe.market_cap_max), "above_cap_band")

    return reasons


def blend(
    pillars: dict[str, pd.Series],
    coverage: dict[str, pd.Series],
    weights: dict[str, float],
    index: pd.Index,
) -> tuple[pd.Series, pd.Series]:
    """Weighted mean of the pillars that actually have data, renormalised per row.

    Returns the composite and a per-ticker record of which pillars contributed, so a
    score built from two pillars is never silently compared as if it had three.
    """
    total = pd.Series(0.0, index=index, dtype=float)
    weight_used = pd.Series(0.0, index=index, dtype=float)
    present = pd.Series("", index=index, dtype=object)

    for name in PILLARS:
        series = pillars.get(name)
        if series is None or series.empty:
            continue
        values = pd.to_numeric(series.reindex(index), errors="coerce")
        covered = coverage.get(name)
        usable = values.notna()
        if covered is not None and not covered.empty:
            usable &= covered.reindex(index).fillna(0.0) >= MIN_PILLAR_COVERAGE

        weight = float(weights.get(name, 0.0))
        if weight <= 0:
            continue
        total = total.add(values.where(usable).fillna(0.0) * weight, fill_value=0.0)
        weight_used = weight_used.add(usable.astype(float) * weight, fill_value=0.0)
        present = present.str.cat(
            pd.Series(np.where(usable, PILLAR_CODE[name], ""), index=index), sep=""
        )

    composite = total.div(weight_used.where(weight_used > 0))
    return composite, present


def rank_with_deltas(composite: pd.Series, prior_ranks: dict[str, pd.Series]) -> pd.DataFrame:
    """Rank 1 = best. Positive delta = climbed the table since the reference day."""
    ranks = composite.rank(ascending=False, method="min")
    out = pd.DataFrame({"composite": composite, "rank": ranks})
    for label, prior in prior_ranks.items():
        if prior is None or prior.empty:
            out[f"rank_delta_{label}"] = np.nan
            continue
        aligned = pd.to_numeric(prior.reindex(composite.index), errors="coerce")
        out[f"rank_delta_{label}"] = aligned - ranks
    return out


def build_rows(
    date: str,
    composite: pd.DataFrame,
    pillars: dict[str, pd.Series],
    z_frames: dict[str, pd.DataFrame],
    metrics: pd.DataFrame,
    present: pd.Series,
    filter_reasons: pd.Series,
) -> list[dict]:
    """Assemble `scores` rows, embedding every sub-metric z-score for the dashboard."""
    def value(series: pd.Series | None, ticker: str) -> float | None:
        if series is None or ticker not in series.index:
            return None
        raw = series.loc[ticker]
        return None if pd.isna(raw) else round(float(raw), 3)

    def scalar(raw) -> Any:
        if pd.isna(raw):
            return None
        return float(raw) if isinstance(raw, (int, float, np.number)) else raw

    rows: list[dict] = []
    for ticker in composite.index:
        details: dict[str, dict] = {}
        for pillar, frame in z_frames.items():
            if frame is None or frame.empty or ticker not in frame.index:
                continue
            details[pillar] = {
                col: (None if pd.isna(val) else round(float(val), 4))
                for col, val in frame.loc[ticker].items()
            }
        if ticker in metrics.index:
            details["metrics"] = {
                col: scalar(val)
                for col, val in metrics.loc[ticker].items()
                if col != "last_date"
            }

        raw_reason = filter_reasons.get(ticker) if filter_reasons is not None else None
        reason = raw_reason if isinstance(raw_reason, str) else None  # NaN is truthy
        rows.append(
            {
                "ticker": ticker,
                "date": date,
                "hype": value(pillars.get("hype"), ticker),
                "fundamental": value(pillars.get("fundamental"), ticker),
                "quant": value(pillars.get("quant"), ticker),
                "composite": value(composite["composite"], ticker),
                "rank": (
                    None if pd.isna(composite.loc[ticker, "rank"])
                    else int(composite.loc[ticker, "rank"])
                ),
                "rank_delta_1d": (
                    None if pd.isna(composite.loc[ticker].get("rank_delta_1d", np.nan))
                    else int(composite.loc[ticker]["rank_delta_1d"])
                ),
                "rank_delta_5d": (
                    None if pd.isna(composite.loc[ticker].get("rank_delta_5d", np.nan))
                    else int(composite.loc[ticker]["rank_delta_5d"])
                ),
                "pillars_present": present.get(ticker, ""),
                "hard_filter_pass": 0 if reason else 1,
                "filter_reason": reason,
                "details_json": json.dumps(details),
            }
        )
    return rows
