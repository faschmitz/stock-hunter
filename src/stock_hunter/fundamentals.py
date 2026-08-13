"""Derive microcap-relevant fundamentals from either FMP statements or SEC XBRL facts.

Both sources are reduced to the same :class:`FundamentalInputs` shape first, so the
metric math lives in one place and stays unit-testable without a network.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from stock_hunter.collectors.edgar import EdgarCollector

log = logging.getLogger(__name__)

# A cash-generative company has no meaningful runway limit; cap so it stays comparable.
RUNWAY_CAP_QUARTERS = 20.0


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if result != result else result  # drop NaN


def _first(row: dict, *keys: str) -> float | None:
    for key in keys:
        value = _num(row.get(key))
        if value is not None:
            return value
    return None


def _nearest(
    series: list[tuple[str, float]], target: str, tolerance_days: int = 120
) -> float | None:
    """Value whose date sits closest to `target`, within tolerance."""
    if not series:
        return None
    try:
        target_date = datetime.fromisoformat(target).date()
    except ValueError:
        return None
    best: tuple[int, float] | None = None
    for when, value in series:
        try:
            delta = abs((datetime.fromisoformat(when).date() - target_date).days)
        except ValueError:
            continue
        if delta <= tolerance_days and (best is None or delta < best[0]):
            best = (delta, value)
    return best[1] if best else None


def _shift_year(iso_date: str) -> str:
    try:
        d = datetime.fromisoformat(iso_date).date()
    except ValueError:
        return iso_date
    try:
        return d.replace(year=d.year - 1).isoformat()
    except ValueError:  # 29 Feb
        return d.replace(year=d.year - 1, day=28).isoformat()


@dataclass(slots=True)
class FundamentalInputs:
    """Raw quantities, newest-first for the quarterly lists."""

    ticker: str
    as_of: str
    revenue_quarters: list[float] = field(default_factory=list)
    gross_profit_quarters: list[float] = field(default_factory=list)
    ocf_quarters: list[float] = field(default_factory=list)
    cash: float | None = None
    short_term_investments: float | None = None
    total_assets: float | None = None
    total_debt: float | None = None
    shares_out: float | None = None
    shares_out_year_ago: float | None = None
    insider_net_6m: float | None = None
    source: str = "unknown"


# A quarterly series steps ~91 days; anything past this is an annual series in disguise.
MAX_QUARTER_GAP_DAYS = 200


def looks_quarterly(rows: list[dict]) -> bool:
    """Are these statements really quarterly?

    Cheaper FMP plans serve *annual* statements even when asked for ``period=quarter``.
    Summing four of those as a trailing twelve months, or averaging them as quarterly
    burn, understates the burn rate roughly fourfold and inflates cash runway to match --
    silently, with no error anywhere. Detect it from the spacing and hand over to EDGAR.
    """
    dates = sorted(
        {str(row.get("date") or "")[:10] for row in rows if row.get("date")}, reverse=True
    )
    if len(dates) < 2:
        return False

    periods = {str(row.get("period") or "").upper() for row in rows}
    if periods & {"FY", "ANNUAL", "YEAR"}:
        return False

    gaps = []
    for newer, older in zip(dates, dates[1:], strict=False):
        try:
            gaps.append(
                (datetime.fromisoformat(newer).date() - datetime.fromisoformat(older).date()).days
            )
        except ValueError:
            continue
    if not gaps:
        return False
    return sorted(gaps)[len(gaps) // 2] <= MAX_QUARTER_GAP_DAYS


def from_fmp(
    ticker: str, statements: dict[str, list[dict]], insider_net_6m: float | None = None
) -> FundamentalInputs | None:
    """FMP returns statements newest-first. Returns None unless they are truly quarterly."""
    income = statements.get("income") or []
    balance = statements.get("balance") or []
    cash_flow = statements.get("cash_flow") or []
    if not (income or balance):
        return None

    # Burn and runway are the whole point of this pillar for microcaps; annual data
    # cannot produce them honestly, so defer to the SEC rather than guess.
    reference = cash_flow or income
    if not looks_quarterly(reference):
        log.info("%s: FMP returned non-quarterly statements; deferring to SEC EDGAR", ticker)
        return None

    as_of = str((balance or income)[0].get("date") or "")[:10]
    if not as_of:
        return None

    latest_balance = balance[0] if balance else {}
    shares_series = [
        (str(row.get("date") or "")[:10], value)
        for row in income
        if (value := _first(row, "weightedAverageShsOutDil", "weightedAverageShsOut"))
    ]
    shares_now = shares_series[0][1] if shares_series else None

    return FundamentalInputs(
        ticker=ticker,
        as_of=as_of,
        revenue_quarters=[v for row in income if (v := _first(row, "revenue")) is not None][:8],
        gross_profit_quarters=[
            v for row in income if (v := _first(row, "grossProfit")) is not None
        ][:8],
        ocf_quarters=[
            v
            for row in cash_flow
            if (v := _first(row, "operatingCashFlow", "netCashProvidedByOperatingActivities"))
            is not None
        ][:8],
        cash=_first(latest_balance, "cashAndCashEquivalents", "cashAndShortTermInvestments"),
        short_term_investments=_first(latest_balance, "shortTermInvestments"),
        total_assets=_first(latest_balance, "totalAssets"),
        total_debt=_first(latest_balance, "totalDebt", "longTermDebt"),
        shares_out=shares_now,
        shares_out_year_ago=_nearest(sorted(shares_series), _shift_year(as_of)),
        insider_net_6m=insider_net_6m,
        source="fmp",
    )


def from_edgar(
    ticker: str, facts: dict, collector: EdgarCollector, insider_net_6m: float | None = None
) -> FundamentalInputs | None:
    """EDGAR series come oldest-first; reverse them into the newest-first convention."""
    revenue = collector.quarterly_flow(facts, "revenue")
    ocf = collector.quarterly_flow(facts, "operating_cash_flow")
    cash = collector.instant_series(facts, "cash")
    sti = collector.instant_series(facts, "short_term_investments")
    assets = collector.instant_series(facts, "assets")
    debt_nc = collector.instant_series(facts, "debt_noncurrent")
    debt_c = collector.instant_series(facts, "debt_current")
    shares = collector.shares_outstanding_series(facts)
    gross = collector.quarterly_flow(facts, "gross_profit")
    cost = collector.quarterly_flow(facts, "cost_of_revenue")

    candidates = [s[-1][0] for s in (revenue, ocf, cash, assets, shares) if s]
    if not candidates:
        return None
    as_of = max(candidates)

    if not gross and revenue and cost:
        cost_by_date = dict(cost)
        gross = [(d, v - cost_by_date[d]) for d, v in revenue if d in cost_by_date]

    debt_total = None
    latest_nc = debt_nc[-1][1] if debt_nc else None
    latest_c = debt_c[-1][1] if debt_c else None
    if latest_nc is not None or latest_c is not None:
        debt_total = (latest_nc or 0.0) + (latest_c or 0.0)

    return FundamentalInputs(
        ticker=ticker,
        as_of=as_of,
        revenue_quarters=[v for _, v in reversed(revenue)][:8],
        gross_profit_quarters=[v for _, v in reversed(gross)][:8],
        ocf_quarters=[v for _, v in reversed(ocf)][:8],
        cash=cash[-1][1] if cash else None,
        short_term_investments=sti[-1][1] if sti else None,
        total_assets=assets[-1][1] if assets else None,
        total_debt=debt_total,
        shares_out=shares[-1][1] if shares else None,
        shares_out_year_ago=_nearest(shares, _shift_year(as_of), tolerance_days=150),
        insider_net_6m=insider_net_6m,
        source="edgar",
    )


def derive_metrics(inputs: FundamentalInputs) -> dict[str, Any]:
    """Turn raw inputs into the row stored in `fundamentals`.

    Every metric may be None; the scorer treats missing values as neutral rather than
    bad, because half of this universe is pre-revenue and sparsely reported.
    """
    revenue_ttm = (
        sum(inputs.revenue_quarters[:4]) if len(inputs.revenue_quarters) >= 4 else None
    )
    revenue_prior = (
        sum(inputs.revenue_quarters[4:8]) if len(inputs.revenue_quarters) >= 8 else None
    )
    rev_growth = (
        revenue_ttm / revenue_prior - 1.0
        if revenue_ttm is not None and revenue_prior and revenue_prior > 0
        else None
    )

    gross_ttm = (
        sum(inputs.gross_profit_quarters[:4])
        if len(inputs.gross_profit_quarters) >= 4
        else None
    )
    gross_margin = (
        gross_ttm / revenue_ttm
        if gross_ttm is not None and revenue_ttm and revenue_ttm > 0
        else None
    )

    # Burn is the mean of recent operating cash flow, expressed as a positive number.
    recent_ocf = inputs.ocf_quarters[:4]
    burn: float | None = None
    runway: float | None = None
    if recent_ocf:
        mean_ocf = sum(recent_ocf) / len(recent_ocf)
        burn = max(0.0, -mean_ocf)
        liquid = (inputs.cash or 0.0) + (inputs.short_term_investments or 0.0)
        if burn <= 0:
            runway = RUNWAY_CAP_QUARTERS  # cash-generative
        elif liquid > 0:
            runway = min(liquid / burn, RUNWAY_CAP_QUARTERS)
        else:
            runway = 0.0

    dilution = None
    if inputs.shares_out and inputs.shares_out_year_ago and inputs.shares_out_year_ago > 0:
        dilution = inputs.shares_out / inputs.shares_out_year_ago - 1.0

    debt_to_assets = None
    if inputs.total_assets and inputs.total_assets > 0:
        debt_to_assets = (inputs.total_debt or 0.0) / inputs.total_assets

    return {
        "ticker": inputs.ticker,
        "as_of": inputs.as_of,
        "revenue_ttm": revenue_ttm,
        "rev_growth_yoy": rev_growth,
        "gross_margin": gross_margin,
        "cash": inputs.cash,
        "quarterly_burn": burn,
        "runway_q": runway,
        "shares_out": inputs.shares_out,
        "dilution_yoy": dilution,
        "debt_to_assets": debt_to_assets,
        "insider_net_6m": inputs.insider_net_6m,
        "source": inputs.source,
    }
