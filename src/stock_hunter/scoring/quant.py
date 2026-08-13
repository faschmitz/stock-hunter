"""Quant pillar: momentum, relative strength, volume anomaly, RSI shape, volatility."""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from stock_hunter.scoring.normalize import percentile_rank, robust_z, weighted_blend, zscore

log = logging.getLogger(__name__)

# Trading days, not calendar days.
LOOKBACK_1M = 21
LOOKBACK_3M = 63
LOOKBACK_6M = 126
LOOKBACK_52W = 252
RSI_PERIOD = 14

# RSI tent: peaks at 60 (trending but not blown off), zero at 20 and 100.
RSI_PEAK = 60.0
RSI_WIDTH = 40.0

# A single-session move this large usually means an unadjusted split, not a rally.
SPLIT_SUSPECT_MOVE = 0.60

MOMENTUM_MIX = {"r_1m": 0.25, "r_3m": 0.40, "r_6m": 0.35}


def _horizon_return(series: pd.Series, lookback: int) -> float | None:
    if len(series) <= lookback:
        return None
    start, end = series.iloc[-1 - lookback], series.iloc[-1]
    if not np.isfinite(start) or not np.isfinite(end) or start <= 0:
        return None
    return float(end / start - 1.0)


def rsi(series: pd.Series, period: int = RSI_PERIOD) -> float | None:
    if len(series) < period + 1:
        return None
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().iloc[-1]
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().iloc[-1]
    if not np.isfinite(avg_gain) or not np.isfinite(avg_loss):
        return None
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return float(100.0 - 100.0 / (1.0 + avg_gain / avg_loss))


def price_metrics(frame: pd.DataFrame) -> dict[str, float | None]:
    """Per-ticker raw metrics from a date-ascending OHLCV frame."""
    if frame.empty:
        return {}
    df = frame.sort_values("date")
    adj = pd.to_numeric(df["adj_close"], errors="coerce").ffill()
    close = pd.to_numeric(df["close"], errors="coerce").ffill()
    volume = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    adj = adj.dropna()
    if adj.empty:
        return {}

    daily = adj.pct_change().dropna()
    recent = daily.tail(LOOKBACK_52W)
    realized_vol = (
        float(daily.tail(LOOKBACK_3M).std(ddof=0) * np.sqrt(252))
        if len(daily) >= 20
        else None
    )
    r_3m = _horizon_return(adj, LOOKBACK_3M)

    dollar_volume = (close * volume).tail(20)
    window_52w = adj.tail(LOOKBACK_52W)
    high_52w = float(window_52w.max()) if not window_52w.empty else None
    low_52w = float(window_52w.min()) if not window_52w.empty else None

    vol_5d = float(volume.tail(5).mean()) if len(volume) >= 5 else None
    vol_60d = float(volume.tail(60).mean()) if len(volume) >= 20 else None

    rsi_value = rsi(adj)

    return {
        "history_days": int(len(adj)),
        "last_close": float(close.iloc[-1]) if not close.empty else None,
        "last_date": str(df["date"].iloc[-1]),
        "r_1m": _horizon_return(adj, LOOKBACK_1M),
        "r_3m": r_3m,
        "r_6m": _horizon_return(adj, LOOKBACK_6M),
        "avg_dollar_volume_20d": float(dollar_volume.mean()) if not dollar_volume.empty else None,
        "volume_ratio": (
            vol_5d / vol_60d if vol_5d is not None and vol_60d not in (None, 0) else None
        ),
        "rsi_14": rsi_value,
        "rsi_tent": (
            1.0 - abs(rsi_value - RSI_PEAK) / RSI_WIDTH if rsi_value is not None else None
        ),
        "pct_of_52w_high": (
            float(adj.iloc[-1] / high_52w) if high_52w not in (None, 0) else None
        ),
        "high_52w": high_52w,
        "low_52w": low_52w,
        "realized_vol_3m": realized_vol,
        "vol_adj_return": (
            r_3m / realized_vol if r_3m is not None and realized_vol not in (None, 0) else None
        ),
        "max_abs_daily_move": float(recent.abs().max()) if not recent.empty else None,
        "suspect_split": bool(
            not recent.empty and recent.abs().max() > SPLIT_SUSPECT_MOVE
        ),
    }


def _col(frame: pd.DataFrame, name: str) -> pd.Series:
    """Column as a numeric Series, or an all-NaN Series when the metric is absent."""
    if name in frame.columns:
        return pd.to_numeric(frame[name], errors="coerce")
    return pd.Series(np.nan, index=frame.index, dtype=float)


def _adjusted_series(frame: pd.DataFrame) -> pd.Series:
    """Date-indexed adjusted closes."""
    df = frame.sort_values("date")
    series = pd.to_numeric(df["adj_close"], errors="coerce")
    series.index = df["date"].astype(str)
    return series.dropna()


def benchmark_series(benchmarks: dict[str, pd.DataFrame]) -> pd.Series:
    """Equal-weighted benchmark index built from the configured ETFs."""
    curves = [_adjusted_series(f) for f in benchmarks.values() if f is not None and not f.empty]
    curves = [c for c in curves if len(c) > 1]
    if not curves:
        return pd.Series(dtype=float)
    returns = pd.concat([c.pct_change() for c in curves], axis=1).mean(axis=1)
    return (1.0 + returns.fillna(0.0)).cumprod()


def add_relative_metrics(
    metrics: pd.DataFrame,
    price_book: dict[str, pd.DataFrame],
    benchmarks: dict[str, pd.DataFrame],
    lookback: int = LOOKBACK_6M,
) -> pd.DataFrame:
    """Attach beta and beta-adjusted alpha.

    Plain excess return (r_3m minus the benchmark's r_3m) is useless cross-sectionally:
    subtracting the same constant from every ticker leaves the z-scores identical to
    raw momentum. Beta varies per ticker, so alpha genuinely separates a name that rose
    on its own from one that merely rode a small-cap rally.
    """
    bench = benchmark_series(benchmarks)
    metrics = metrics.copy()
    if bench.empty or len(bench) <= LOOKBACK_3M:
        metrics["beta"] = np.nan
        metrics["alpha_3m"] = np.nan
        return metrics

    bench_returns = bench.pct_change().dropna()
    bench_3m = _horizon_return(bench, LOOKBACK_3M) or 0.0

    betas: dict[str, float] = {}
    alphas: dict[str, float] = {}
    for ticker in metrics.index:
        frame = price_book.get(ticker)
        if frame is None or frame.empty:
            continue
        stock_returns = _adjusted_series(frame).pct_change().dropna()
        aligned = pd.concat(
            [stock_returns.rename("stock"), bench_returns.rename("bench")], axis=1, join="inner"
        ).tail(lookback)
        if len(aligned) < 40:
            continue
        variance = float(aligned["bench"].var(ddof=0))
        if not np.isfinite(variance) or variance <= 0:
            continue
        beta = float(aligned["stock"].cov(aligned["bench"], ddof=0) / variance)
        betas[ticker] = beta
        r_3m = metrics.at[ticker, "r_3m"] if "r_3m" in metrics.columns else None
        if r_3m is not None and pd.notna(r_3m):
            alphas[ticker] = float(r_3m) - beta * bench_3m

    metrics["beta"] = pd.Series(betas)
    metrics["alpha_3m"] = pd.Series(alphas)
    return metrics


def score(metrics: pd.DataFrame, weights: dict[str, float]) -> tuple[pd.Series, pd.DataFrame]:
    """Cross-sectional quant pillar (0-100) plus the sub-metric z-scores behind it."""
    if metrics.empty:
        return pd.Series(dtype=float), pd.DataFrame(index=metrics.index)

    momentum = pd.Series(0.0, index=metrics.index, dtype=float)
    weight_used = pd.Series(0.0, index=metrics.index, dtype=float)
    for column, share in MOMENTUM_MIX.items():
        z_horizon = robust_z(_col(metrics, column))
        momentum = momentum.add(z_horizon.fillna(0.0) * share, fill_value=0.0)
        weight_used = weight_used.add(z_horizon.notna() * share, fill_value=0.0)
    momentum = momentum.div(weight_used.where(weight_used > 0))

    # Fall back to raw 3m return only when no benchmark was available to fit beta.
    relative = _col(metrics, "alpha_3m")
    if relative.isna().all():
        relative = _col(metrics, "r_3m")

    z = pd.DataFrame(index=metrics.index)
    z["momentum"] = zscore(momentum)
    z["rel_strength"] = robust_z(relative)
    z["vol_anomaly"] = robust_z(_col(metrics, "volume_ratio"))
    z["high_52w"] = robust_z(_col(metrics, "pct_of_52w_high"))
    z["rsi_shape"] = robust_z(_col(metrics, "rsi_tent"))
    z["vol_adj_ret"] = robust_z(_col(metrics, "vol_adj_return"))

    pillar = percentile_rank(weighted_blend(z, weights))
    return pillar, z
