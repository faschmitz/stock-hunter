"""Fundamental pillar, adapted to microcaps.

Two departures from textbook screening, both forced by this universe:

* **Pre-revenue names are not penalised for having no revenue.** Growth and margin go
  neutral below a revenue floor and their weight flows to runway and dilution — the
  metrics that actually decide whether a pre-revenue quantum company survives.
* **Debt is measured against assets, not equity.** Microcap equity is frequently
  negative, which makes debt-to-equity meaningless or sign-flipped.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from stock_hunter.scoring.normalize import percentile_rank, robust_z, weighted_blend

# Below this TTM revenue a company is treated as pre-revenue.
PRE_REVENUE_FLOOR = 1_000_000.0
# Runway beyond three years stops being a differentiator.
RUNWAY_SCORE_CAP = 12.0
# Lower-is-better metrics.
INVERTED = {"dilution", "debt"}


def _col(frame: pd.DataFrame, name: str) -> pd.Series:
    if name in frame.columns:
        return pd.to_numeric(frame[name], errors="coerce")
    return pd.Series(np.nan, index=frame.index, dtype=float)


def prepare(frame: pd.DataFrame) -> pd.DataFrame:
    """Raw fundamentals -> the six scoring inputs, newest row per ticker."""
    revenue = _col(frame, "revenue_ttm")
    pre_revenue = revenue.isna() | (revenue < PRE_REVENUE_FLOOR)

    growth = _col(frame, "rev_growth_yoy").mask(pre_revenue)
    margin = _col(frame, "gross_margin").mask(pre_revenue)

    market_cap = _col(frame, "market_cap")
    insider = _col(frame, "insider_net_6m") / market_cap.where(market_cap > 0)

    return pd.DataFrame(
        {
            "rev_growth": growth,
            "gross_margin": margin,
            "runway": _col(frame, "runway_q").clip(upper=RUNWAY_SCORE_CAP),
            "dilution": _col(frame, "dilution_yoy"),
            "debt": _col(frame, "debt_to_assets"),
            "insider": insider,
        },
        index=frame.index,
    )


def score(
    frame: pd.DataFrame, weights: dict[str, float]
) -> tuple[pd.Series, pd.DataFrame]:
    """Cross-sectional fundamental pillar (0-100) plus its sub-metric z-scores."""
    if frame.empty:
        return pd.Series(dtype=float), pd.DataFrame(index=frame.index)

    metrics = prepare(frame)
    z = pd.DataFrame(index=frame.index)
    for column in metrics.columns:
        values = robust_z(metrics[column])
        z[column] = -values if column in INVERTED else values

    pillar = percentile_rank(weighted_blend(z, weights))
    return pillar, z
