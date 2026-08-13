"""Fundamental derivation, including the guard against annual data posing as quarterly."""

from __future__ import annotations

from stock_hunter.fundamentals import (
    FundamentalInputs,
    derive_metrics,
    from_fmp,
    looks_quarterly,
)


def _statements(dates: list[str], period: str = "Q1", ocf: float = -5e6) -> dict[str, list[dict]]:
    rows = [
        {"date": d, "period": period, "revenue": 10e6, "grossProfit": 6e6,
         "operatingCashFlow": ocf, "weightedAverageShsOut": 100e6,
         "cashAndCashEquivalents": 40e6, "totalAssets": 60e6, "totalDebt": 0.0}
        for d in dates
    ]
    return {"income": rows, "balance": rows, "cash_flow": rows}


QUARTERLY_DATES = ["2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30",
                   "2025-06-30", "2025-03-31", "2024-12-31", "2024-09-30"]
ANNUAL_DATES = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]


# -- the quarterly guard -------------------------------------------------------


def test_quarterly_statements_are_recognised():
    assert looks_quarterly(_statements(QUARTERLY_DATES)["cash_flow"])


def test_annual_statements_are_rejected_by_date_spacing():
    """The silent failure this prevents: 4 annual figures averaged as quarterly burn."""
    assert not looks_quarterly(_statements(ANNUAL_DATES, period="Q1")["cash_flow"])


def test_annual_statements_are_rejected_by_period_label():
    assert not looks_quarterly(_statements(QUARTERLY_DATES, period="FY")["cash_flow"])


def test_a_single_statement_is_not_enough_to_confirm_cadence():
    assert not looks_quarterly(_statements(["2026-06-30"])["cash_flow"])


def test_from_fmp_defers_to_edgar_on_annual_data():
    assert from_fmp("TEST", _statements(ANNUAL_DATES, period="FY")) is None


def test_from_fmp_accepts_genuine_quarterly_data():
    inputs = from_fmp("TEST", _statements(QUARTERLY_DATES))
    assert inputs is not None
    assert inputs.source == "fmp"
    assert len(inputs.ocf_quarters) == 8


def test_annual_data_would_have_inflated_runway_fourfold():
    """Documents the magnitude of the bug the guard prevents."""
    quarterly_burn = 5e6
    cash = 40e6
    honest_runway = cash / quarterly_burn                    # 8 quarters
    if_annual_mistaken_for_quarterly = cash / (quarterly_burn / 4)  # 32 quarters
    assert honest_runway == 8.0
    assert if_annual_mistaken_for_quarterly == 32.0


# -- metric derivation ---------------------------------------------------------


def test_runway_uses_cash_plus_short_term_investments():
    metrics = derive_metrics(
        FundamentalInputs(
            ticker="T", as_of="2026-06-30",
            ocf_quarters=[-10e6, -10e6, -10e6, -10e6],
            cash=20e6, short_term_investments=20e6,
        )
    )
    assert metrics["quarterly_burn"] == 10e6
    assert metrics["runway_q"] == 4.0


def test_cash_generative_companies_get_the_runway_cap():
    metrics = derive_metrics(
        FundamentalInputs(ticker="T", as_of="2026-06-30", ocf_quarters=[5e6] * 4, cash=1e6)
    )
    assert metrics["quarterly_burn"] == 0.0
    assert metrics["runway_q"] == 20.0


def test_no_cash_and_burning_means_zero_runway():
    metrics = derive_metrics(
        FundamentalInputs(ticker="T", as_of="2026-06-30", ocf_quarters=[-1e6] * 4, cash=0.0)
    )
    assert metrics["runway_q"] == 0.0


def test_ttm_growth_needs_eight_quarters():
    four = derive_metrics(
        FundamentalInputs(ticker="T", as_of="2026-06-30", revenue_quarters=[10e6] * 4)
    )
    eight = derive_metrics(
        FundamentalInputs(
            ticker="T", as_of="2026-06-30", revenue_quarters=[15e6] * 4 + [10e6] * 4
        )
    )
    assert four["revenue_ttm"] == 40e6
    assert four["rev_growth_yoy"] is None
    assert eight["rev_growth_yoy"] == 0.5


def test_dilution_is_measured_year_over_year():
    metrics = derive_metrics(
        FundamentalInputs(
            ticker="T", as_of="2026-06-30", shares_out=150e6, shares_out_year_ago=100e6
        )
    )
    assert metrics["dilution_yoy"] == 0.5


def test_missing_inputs_produce_none_not_zero():
    """None means 'unknown' and goes neutral; zero would be scored as a real value."""
    metrics = derive_metrics(FundamentalInputs(ticker="T", as_of="2026-06-30"))
    for field in ("revenue_ttm", "rev_growth_yoy", "gross_margin", "runway_q", "dilution_yoy"):
        assert metrics[field] is None
