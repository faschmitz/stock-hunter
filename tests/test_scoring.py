import numpy as np
import pandas as pd

from stock_hunter.config import FiltersConfig, UniverseConfig, load_config
from stock_hunter.scoring import composite, fundamental, hype, quant


def _metrics_frame(price_book):
    return pd.DataFrame(
        {t: quant.price_metrics(df) for t, df in price_book.items()}
    ).T.rename_axis("ticker")


# -- quant ---------------------------------------------------------------------


def test_price_metrics_capture_direction_and_liquidity(price_book):
    strong = quant.price_metrics(price_book["STRONG"])
    weak = quant.price_metrics(price_book["WEAK"])
    assert strong["r_3m"] > 0 > weak["r_3m"]
    assert strong["history_days"] == 300
    assert strong["volume_ratio"] > 3.0  # the seeded late spike
    assert 0 <= strong["rsi_14"] <= 100


def test_price_metrics_return_none_beyond_available_history(price_book):
    short = quant.price_metrics(price_book["NEW"])
    assert short["r_1m"] is not None
    assert short["r_6m"] is None


def test_rsi_tent_peaks_at_sixty():
    series = pd.Series(np.linspace(10, 20, 100))  # relentless uptrend -> RSI ~100
    value = quant.rsi(series)
    assert value > 90
    tent = 1.0 - abs(value - quant.RSI_PEAK) / quant.RSI_WIDTH
    assert tent < 0.3  # blow-off tops are not rewarded


def test_quant_score_ranks_the_strong_trend_top(price_book):
    metrics = _metrics_frame(price_book)
    weights = load_config().weights.quant
    pillar, z = quant.score(metrics, weights)
    assert pillar.idxmax() == "STRONG"
    assert pillar["STRONG"] > pillar["MILD"] > pillar["FLAT"] > pillar["WEAK"]
    assert set(z.columns) >= {"momentum", "rel_strength", "vol_anomaly"}


def test_alpha_separates_stock_specific_gains_from_market_beta(price_book):
    """Two names with identical returns, but one only rose because the market did."""
    from tests.conftest import make_prices

    benchmarks = {"IWM": make_prices("IWM", drift=0.003, volatility=0.006, seed=20)}
    book = {
        "HIGHBETA": make_prices("HIGHBETA", drift=0.003, volatility=0.006, seed=20),
        "SELFMADE": make_prices("SELFMADE", drift=0.003, volatility=0.006, seed=99),
    }
    metrics = pd.DataFrame({t: quant.price_metrics(d) for t, d in book.items()}).T
    metrics = quant.add_relative_metrics(metrics, book, benchmarks)

    # HIGHBETA is the benchmark itself: beta ~1 and essentially no alpha.
    assert abs(metrics.loc["HIGHBETA", "beta"] - 1.0) < 0.05
    assert abs(metrics.loc["HIGHBETA", "alpha_3m"]) < 0.05
    # SELFMADE moves independently, so its beta is far lower.
    assert metrics.loc["SELFMADE", "beta"] < 0.5


def test_alpha_is_not_a_constant_shift_of_momentum(price_book):
    """The bug this guards: subtracting a scalar benchmark leaves z-scores identical."""
    from tests.conftest import make_prices

    benchmarks = {"IWM": make_prices("IWM", drift=0.002, volatility=0.006, seed=31)}
    metrics = quant.add_relative_metrics(_metrics_frame(price_book), price_book, benchmarks)
    weights = load_config().weights.quant
    _, z = quant.score(metrics, weights)
    assert not np.allclose(
        z["rel_strength"].dropna(), z["momentum"].reindex(z["rel_strength"].dropna().index)
    )


def test_quant_falls_back_to_raw_return_without_benchmarks(price_book):
    metrics = quant.add_relative_metrics(_metrics_frame(price_book), price_book, {})
    assert metrics["alpha_3m"].isna().all()
    pillar, z = quant.score(metrics, load_config().weights.quant)
    assert not z["rel_strength"].isna().all()  # degraded, not dead
    assert pillar.idxmax() == "STRONG"


# -- fundamental ---------------------------------------------------------------


def test_pre_revenue_names_are_neutral_not_penalised(fundamentals_frame):
    prepared = fundamental.prepare(fundamentals_frame)
    assert pd.isna(prepared.loc["PREREV", "rev_growth"])
    assert pd.isna(prepared.loc["PREREV", "gross_margin"])
    assert prepared.loc["PREREV", "runway"] == 9.0


def test_runway_is_capped_for_scoring(fundamentals_frame):
    prepared = fundamental.prepare(fundamentals_frame)
    assert prepared["runway"].max() == fundamental.RUNWAY_SCORE_CAP


def test_insider_activity_is_scaled_by_market_cap(fundamentals_frame):
    prepared = fundamental.prepare(fundamentals_frame)
    assert prepared.loc["HEALTHY", "insider"] == 2e6 / 400e6
    assert prepared.loc["STRESSED", "insider"] < 0


def test_dilution_and_debt_are_inverted(fundamentals_frame):
    weights = load_config().weights.fundamental
    _, z = fundamental.score(fundamentals_frame, weights)
    # STRESSED has the worst dilution (85%/yr), so its inverted z must be the lowest.
    assert z["dilution"].idxmin() == "STRESSED"
    assert z["debt"].idxmin() == "STRESSED"


def test_fundamental_score_prefers_the_healthy_balance_sheet(fundamentals_frame):
    weights = load_config().weights.fundamental
    pillar, _ = fundamental.score(fundamentals_frame, weights)
    assert pillar["HEALTHY"] > pillar["STRESSED"]
    assert pillar.idxmin() == "STRESSED"


# -- hype ----------------------------------------------------------------------


def test_baseline_z_flags_acceleration_not_absolute_volume(hype_history):
    """BIG has 20x QUIET's mentions but is not accelerating; SPIKE is."""
    target = hype_history["date"].max()
    z = hype.baseline_z(hype_history, "reddit_mentions", target, hype.REDDIT_BASELINE_DAYS)
    assert z["SPIKE"] > z["BIG"]
    assert z["SPIKE"] == hype.SELF_Z_CAP  # clipped, as designed
    assert abs(z["BIG"]) < 1.0


def test_trend_slope_detects_rising_interest(hype_history):
    target = hype_history["date"].max()
    slope = hype.trend_slope(hype_history, "trends_val", target, hype.TRENDS_SLOPE_DAYS)
    assert slope["SPIKE"] > 0
    assert abs(slope["QUIET"]) < 1e-9


def test_hype_score_ranks_the_spiking_ticker_first(hype_history):
    target = hype_history["date"].max()
    index = pd.Index(["SPIKE", "QUIET", "BIG"], name="ticker")
    pillar, z = hype.score(hype_history, target, load_config().weights.hype, index)
    assert pillar.idxmax() == "SPIKE"
    assert not z["reddit_z"].isna().all()


def test_hype_score_degrades_to_nan_without_history():
    index = pd.Index(["A", "B"], name="ticker")
    pillar, z = hype.score(pd.DataFrame(), "2026-08-06", {"reddit_z": 1.0}, index)
    assert pillar.isna().all()
    assert len(z) == 2


# -- composite -----------------------------------------------------------------


def test_hard_filters_catch_price_liquidity_and_history(price_book):
    metrics = _metrics_frame(price_book)
    reasons = composite.hard_filter_reasons(metrics, FiltersConfig(), UniverseConfig())
    assert reasons["PENNY"] == "price_below_min"
    assert reasons["ILLIQUID"] == "illiquid"
    assert reasons["NEW"] == "short_history"
    assert reasons["STRONG"] is None


def test_hard_filters_enforce_the_market_cap_band(price_book):
    metrics = _metrics_frame(price_book)
    caps = pd.Series({t: 300e6 for t in metrics.index})
    caps["STRONG"] = 5e9
    caps["MILD"] = 10e6
    reasons = composite.hard_filter_reasons(metrics, FiltersConfig(), UniverseConfig(), caps)
    assert reasons["STRONG"] == "above_cap_band"
    assert reasons["MILD"] == "below_cap_band"


def test_blend_renormalises_over_available_pillars():
    index = pd.Index(["ALL", "QUANT_ONLY"])
    pillars = {
        "quant": pd.Series([80.0, 80.0], index=index),
        "fundamental": pd.Series([40.0, np.nan], index=index),
        "hype": pd.Series([40.0, np.nan], index=index),
    }
    full = pd.Series([1.0, 1.0], index=index)
    coverage = {"quant": full, "fundamental": full, "hype": full}
    weights = {"hype": 0.3, "fundamental": 0.3, "quant": 0.4}
    result, present = composite.blend(pillars, coverage, weights, index)

    assert result["ALL"] == 80 * 0.4 + 40 * 0.3 + 40 * 0.3
    assert result["QUANT_ONLY"] == 80.0  # scored on quant alone, not dragged toward zero
    assert set(present["ALL"]) == {"h", "f", "q"}
    assert present["QUANT_ONLY"] == "q"


def test_blend_drops_pillars_below_the_coverage_floor():
    index = pd.Index(["X"])
    pillars = {"quant": pd.Series([80.0], index=index), "hype": pd.Series([10.0], index=index)}
    coverage = {
        "quant": pd.Series([1.0], index=index),
        "hype": pd.Series([0.1], index=index),  # only 10% of hype weight has data
    }
    result, present = composite.blend(pillars, coverage, {"quant": 0.4, "hype": 0.3}, index)
    assert result["X"] == 80.0
    assert present["X"] == "q"


def test_rank_deltas_are_positive_when_a_ticker_climbs():
    composite_scores = pd.Series({"A": 90.0, "B": 50.0, "C": 10.0})
    prior = {"1d": pd.Series({"A": 3.0, "B": 2.0, "C": 1.0})}
    out = composite.rank_with_deltas(composite_scores, prior)
    assert out.loc["A", "rank"] == 1
    assert out.loc["A", "rank_delta_1d"] == 2  # was 3rd, now 1st
    assert out.loc["C", "rank_delta_1d"] == -2


def test_build_rows_embeds_submetrics_for_the_dashboard(price_book):
    metrics = _metrics_frame(price_book)
    weights = load_config()
    pillar, z = quant.score(metrics, weights.weights.quant)
    ranked = composite.rank_with_deltas(pillar, {})
    reasons = composite.hard_filter_reasons(metrics, FiltersConfig(), UniverseConfig())
    present = pd.Series("q", index=metrics.index)

    rows = composite.build_rows(
        "2026-08-06", ranked, {"quant": pillar}, {"quant": z}, metrics, present, reasons
    )
    assert len(rows) == len(metrics)
    row = next(r for r in rows if r["ticker"] == "STRONG")
    assert row["hard_filter_pass"] == 1
    assert row["pillars_present"] == "q"

    import json

    details = json.loads(row["details_json"])
    assert "momentum" in details["quant"]
    assert "r_3m" in details["metrics"]

    penny = next(r for r in rows if r["ticker"] == "PENNY")
    assert penny["hard_filter_pass"] == 0
    assert penny["filter_reason"] == "price_below_min"
