"""SEC EDGAR: XBRL company facts and filing events.

Free and authoritative. Serves two roles: the primary source for shares-outstanding
history (dilution is the microcap killer and FMP's balance sheets lag for tiny filers),
and a complete fallback for fundamentals if the FMP plan gates quarterly statements.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from stock_hunter.collectors.base import BaseCollector, CollectorResult
from stock_hunter.config import AppConfig

log = logging.getLogger(__name__)

DAY = 86_400.0

# XBRL concepts in priority order; the first one with usable data wins.
CONCEPTS: dict[str, tuple[str, ...]] = {
    "cash": (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    ),
    "short_term_investments": (
        "ShortTermInvestments",
        "MarketableSecuritiesCurrent",
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    ),
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ),
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
    ),
    "gross_profit": ("GrossProfit",),
    "cost_of_revenue": ("CostOfRevenue", "CostOfGoodsAndServicesSold"),
    "assets": ("Assets",),
    "debt_noncurrent": ("LongTermDebtNoncurrent", "LongTermDebt"),
    "debt_current": ("LongTermDebtCurrent", "DebtCurrent"),
    "shares_outstanding": ("CommonStockSharesOutstanding", "CommonStockSharesIssued"),
}

DILUTIVE_FORMS = {"S-1", "S-3", "424B5", "424B4", "424B3", "S-1/A", "S-3/A"}
MATERIAL_FORMS = {"8-K"} | DILUTIVE_FORMS


def _days(start: str, end: str) -> int:
    try:
        return (datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()).days
    except ValueError:
        return -1


class EdgarCollector(BaseCollector):
    source = "edgar"
    base_url = "https://data.sec.gov"
    rate_per_sec = 6.0  # SEC asks for <= 10 req/s
    burst = 6
    max_workers = 4
    default_ttl = 7 * DAY

    def __init__(self, cfg: AppConfig | None = None, **kwargs):
        super().__init__(cfg, **kwargs)
        self._cik_map: dict[str, str] | None = None

    def user_agent(self) -> str:
        # SEC blocks requests without a descriptive UA carrying a contact address.
        return self.cfg.secrets.sec_user_agent or "stock-hunter contact@example.com"

    # -- ticker -> CIK ------------------------------------------------------
    def cik_map(self) -> dict[str, str]:
        if self._cik_map is not None:
            return self._cik_map
        result = self.get_json(
            "https://www.sec.gov/files/company_tickers.json",
            cache_key="company_tickers",
            ttl=7 * DAY,
        )
        mapping: dict[str, str] = {}
        if result.ok and isinstance(result.data, dict):
            for entry in result.data.values():
                ticker = str(entry.get("ticker", "")).upper()
                cik = entry.get("cik_str")
                if ticker and cik is not None:
                    mapping[ticker] = f"{int(cik):010d}"
        self._cik_map = mapping
        return mapping

    def cik(self, ticker: str) -> str | None:
        return self.cik_map().get(ticker.upper())

    # -- company facts ------------------------------------------------------
    def company_facts(self, ticker: str) -> CollectorResult:
        cik = self.cik(ticker)
        if not cik:
            return CollectorResult.skipped(f"no CIK for {ticker}")
        return self.get_json(
            f"/api/xbrl/companyfacts/CIK{cik}.json",
            cache_key=f"companyfacts-{cik}",
            ttl=7 * DAY,
        )

    # -- fact extraction ----------------------------------------------------
    @staticmethod
    def _units(facts: dict, concept_names: tuple[str, ...]) -> list[dict]:
        gaap = facts.get("facts", {}).get("us-gaap", {})
        for name in concept_names:
            concept = gaap.get(name)
            if not concept:
                continue
            for unit_key in ("USD", "shares", "USD/shares"):
                if unit_key in concept.get("units", {}):
                    return concept["units"][unit_key]
        return []

    @classmethod
    def instant_series(cls, facts: dict, key: str) -> list[tuple[str, float]]:
        """Point-in-time values (cash, assets, share counts), oldest first.

        Keeps the most recently *filed* value for each balance-sheet date, so
        restatements supersede the original filing.
        """
        best: dict[str, tuple[str, float]] = {}
        for row in cls._units(facts, CONCEPTS.get(key, ())):
            end, val = row.get("end"), row.get("val")
            if not end or val is None or row.get("start"):
                continue
            filed = row.get("filed", "")
            if end not in best or filed >= best[end][0]:
                best[end] = (filed, float(val))
        return sorted((end, val) for end, (_, val) in best.items())

    @classmethod
    def duration_series(
        cls, facts: dict, key: str, min_days: int = 80, max_days: int = 100
    ) -> list[tuple[str, float]]:
        """Flow values (revenue, cash burn) over a duration window, oldest first."""
        best: dict[str, tuple[str, float]] = {}
        for row in cls._units(facts, CONCEPTS.get(key, ())):
            start, end, val = row.get("start"), row.get("end"), row.get("val")
            if not (start and end) or val is None:
                continue
            if not (min_days <= _days(start, end) <= max_days):
                continue
            filed = row.get("filed", "")
            if end not in best or filed >= best[end][0]:
                best[end] = (filed, float(val))
        return sorted((end, val) for end, (_, val) in best.items())

    @classmethod
    def quarterly_flow(cls, facts: dict, key: str) -> list[tuple[str, float]]:
        """Quarterly flows, deriving Q4 as (fiscal year - sum of its first three quarters).

        10-Ks report Q4 only inside the annual figure, so without this the most recent
        quarter is routinely missing for December filers.
        """
        quarters = dict(cls.duration_series(facts, key, 80, 100))
        annuals = cls.duration_series(facts, key, 350, 380)
        for year_end, annual_val in annuals:
            if year_end in quarters:
                continue
            try:
                end_date = datetime.fromisoformat(year_end).date()
            except ValueError:
                continue
            priors = [
                val
                for q_end, val in quarters.items()
                if 0 < (end_date - datetime.fromisoformat(q_end).date()).days <= 275
            ]
            if len(priors) == 3:
                quarters[year_end] = annual_val - sum(priors)
        return sorted(quarters.items())

    def shares_outstanding_series(self, facts: dict) -> list[tuple[str, float]]:
        """Prefer the DEI cover-page count: it is the freshest share count a filer reports."""
        dei = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {})
        best: dict[str, tuple[str, float]] = {}
        for row in dei.get("units", {}).get("shares", []):
            end, val = row.get("end"), row.get("val")
            if not end or val is None:
                continue
            filed = row.get("filed", "")
            if end not in best or filed >= best[end][0]:
                best[end] = (filed, float(val))
        series = sorted((end, val) for end, (_, val) in best.items())
        return series or self.instant_series(facts, "shares_outstanding")

    # -- filing events ------------------------------------------------------
    def recent_filings(self, ticker: str, days: int = 30) -> list[dict[str, Any]]:
        """Recent 8-K and dilution-related registration filings."""
        cik = self.cik(ticker)
        if not cik:
            return []
        result = self.get_json(
            f"/submissions/CIK{cik}.json", cache_key=f"submissions-{cik}", ttl=DAY
        )
        if not result.ok or not isinstance(result.data, dict):
            return []
        recent = result.data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        docs = recent.get("primaryDocument", [])
        cutoff = (date.today() - timedelta(days=days)).isoformat()

        events: list[dict[str, Any]] = []
        for i, form in enumerate(forms):
            filed = dates[i] if i < len(dates) else ""
            if form not in MATERIAL_FORMS or filed < cutoff:
                continue
            accession = (accessions[i] if i < len(accessions) else "").replace("-", "")
            doc = docs[i] if i < len(docs) else ""
            events.append(
                {
                    "ticker": ticker,
                    "date": filed,
                    "type": "dilution" if form in DILUTIVE_FORMS else "material",
                    "title": form,
                    "url": (
                        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}/{doc}"
                        if accession
                        else ""
                    ),
                }
            )
        return events
