import numpy as np
import pandas as pd

from stock_hunter.scoring import normalize


def test_winsorize_clips_outliers_without_dropping_them():
    series = pd.Series([1, 2, 3, 4, 5, 6, 7, 8, 9, 1000.0])
    out = normalize.winsorize(series)
    assert len(out) == len(series)
    assert out.iloc[-1] < 1000.0
    assert out.iloc[-1] >= out.iloc[-2]


def test_winsorize_passes_through_tiny_samples():
    series = pd.Series([1.0, 1000.0])
    pd.testing.assert_series_equal(normalize.winsorize(series), series)


def test_zscore_preserves_nan_and_centres_on_zero():
    series = pd.Series([1.0, 2.0, 3.0, np.nan])
    out = normalize.zscore(series)
    assert out.isna().iloc[-1]
    assert abs(out.dropna().mean()) < 1e-9


def test_zscore_of_constant_series_is_neutral_not_nan():
    out = normalize.zscore(pd.Series([5.0, 5.0, 5.0]))
    assert (out == 0.0).all()


def test_robust_z_respects_the_cap():
    series = pd.Series([0.0] * 50 + [1e9])
    assert normalize.robust_z(series, clip=4.0).abs().max() <= 4.0


def test_percentile_rank_spans_the_full_range():
    out = normalize.percentile_rank(pd.Series([10.0, 20.0, 30.0, 40.0]))
    assert out.min() == 25.0
    assert out.max() == 100.0


def test_weighted_blend_renormalises_when_a_metric_is_missing():
    """A ticker missing one input is scored on what it has, not penalised with a zero."""
    z = pd.DataFrame(
        {"a": [1.0, 1.0], "b": [1.0, np.nan]},
        index=["complete", "partial"],
    )
    out = normalize.weighted_blend(z, {"a": 0.5, "b": 0.5})
    assert out["complete"] == 1.0
    assert out["partial"] == 1.0


def test_weighted_blend_is_nan_when_nothing_is_available():
    z = pd.DataFrame({"a": [np.nan], "b": [np.nan]}, index=["empty"])
    assert normalize.weighted_blend(z, {"a": 0.5, "b": 0.5}).isna().all()


def test_coverage_reports_the_share_of_weight_backed_by_data():
    z = pd.DataFrame({"a": [1.0, 1.0], "b": [1.0, np.nan]}, index=["full", "half"])
    out = normalize.coverage(z, {"a": 0.5, "b": 0.5})
    assert out["full"] == 1.0
    assert out["half"] == 0.5
