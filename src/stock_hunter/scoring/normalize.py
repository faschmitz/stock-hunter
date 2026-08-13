"""Cross-sectional normalisation shared by every pillar.

The universe is small and full of outliers (a microcap can triple in a week), so raw
metrics are winsorized before z-scoring: one runaway name must not flatten everyone else.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

DEFAULT_LOWER_PCT = 0.02
DEFAULT_UPPER_PCT = 0.98
MIN_OBSERVATIONS = 5


def winsorize(
    series: pd.Series, lower: float = DEFAULT_LOWER_PCT, upper: float = DEFAULT_UPPER_PCT
) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce")
    present = values.dropna()
    if len(present) < MIN_OBSERVATIONS:
        return values
    lo, hi = present.quantile(lower), present.quantile(upper)
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        return values
    return values.clip(lower=lo, upper=hi)


def zscore(series: pd.Series) -> pd.Series:
    """Standardise, leaving NaN as NaN. A degenerate spread yields all-zero (neutral)."""
    values = pd.to_numeric(series, errors="coerce")
    present = values.dropna()
    if present.empty:
        return values
    std = present.std(ddof=0)
    if not np.isfinite(std) or std == 0:
        return values.where(values.isna(), 0.0)
    return (values - present.mean()) / std


def robust_z(
    series: pd.Series,
    lower: float = DEFAULT_LOWER_PCT,
    upper: float = DEFAULT_UPPER_PCT,
    clip: float | None = 4.0,
) -> pd.Series:
    result = zscore(winsorize(series, lower, upper))
    return result.clip(-clip, clip) if clip is not None else result


def percentile_rank(series: pd.Series) -> pd.Series:
    """Map to 0-100. This is what humans read, so every pillar ends up here."""
    values = pd.to_numeric(series, errors="coerce")
    if values.dropna().empty:
        return values
    return values.rank(pct=True, method="average") * 100.0


def zframe(metrics: pd.DataFrame, invert: set[str] | None = None) -> pd.DataFrame:
    """Robust z-score every column, flipping the sign of lower-is-better metrics."""
    invert = invert or set()
    out = pd.DataFrame(index=metrics.index)
    for column in metrics.columns:
        z = robust_z(metrics[column])
        out[column] = -z if column in invert else z
    return out


def weighted_blend(z: pd.DataFrame, weights: dict[str, float]) -> pd.Series:
    """Weighted mean of available z-scores, renormalised per row.

    A ticker missing `insider` is scored on the metrics it does have instead of being
    silently penalised with a zero.
    """
    columns = [c for c in weights if c in z.columns]
    if not columns:
        return pd.Series(np.nan, index=z.index, dtype=float)
    w = pd.Series({c: float(weights[c]) for c in columns})
    subset = z[columns]
    available = subset.notna()
    weight_sum = available.mul(w, axis=1).sum(axis=1)
    total = subset.fillna(0.0).mul(w, axis=1).sum(axis=1)
    return total.div(weight_sum.where(weight_sum > 0))


def coverage(z: pd.DataFrame, weights: dict[str, float]) -> pd.Series:
    """Fraction of pillar weight actually backed by data, for the completeness flag."""
    columns = [c for c in weights if c in z.columns]
    if not columns:
        return pd.Series(0.0, index=z.index, dtype=float)
    w = pd.Series({c: float(weights[c]) for c in columns})
    total = float(w.sum()) or 1.0
    return z[columns].notna().mul(w, axis=1).sum(axis=1) / total
