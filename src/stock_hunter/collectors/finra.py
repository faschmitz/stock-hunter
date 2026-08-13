"""FINRA consolidated short interest (free, no authentication).

Published biweekly and roughly eight days after settlement, so this is a slow signal:
useful as a squeeze bonus, useless as a timing trigger. Pulled in bulk for the newest
settlement date rather than per symbol.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from stock_hunter.collectors.base import BaseCollector

log = logging.getLogger(__name__)

DATASET = "/data/group/otcMarket/name/consolidatedShortInterest"
PAGE_SIZE = 5000
MAX_PAGES = 12  # ~60k rows covers the whole US tape
# Reports land biweekly, ~8 days after settlement; 45 days always contains one.
LOOKBACK_DAYS = 45


class FinraCollector(BaseCollector):
    source = "finra"
    base_url = "https://api.finra.org"
    rate_per_sec = 2.0
    burst = 3
    default_ttl = 3 * 86_400.0
    timeout = 60.0

    def short_interest(self, lookback_days: int = LOOKBACK_DAYS) -> dict[str, dict[str, Any]]:
        """Newest short-interest record per ticker.

        The dataset is partitioned, so the API refuses to sort by settlement date. We
        instead pull a window wide enough to contain at least one full report and keep
        the latest row for each symbol.
        """
        end = date.today()
        start = end - timedelta(days=lookback_days)
        window = {
            "dateRangeFilters": [
                {
                    "fieldName": "settlementDate",
                    "startDate": start.isoformat(),
                    "endDate": end.isoformat(),
                }
            ]
        }

        rows: dict[str, dict[str, Any]] = {}
        for page in range(MAX_PAGES):
            result = self.post_json(
                DATASET,
                {**window, "limit": PAGE_SIZE, "offset": page * PAGE_SIZE},
                cache_key=f"si-{start.isoformat()}-{end.isoformat()}-{page}",
            )
            if not result.ok or not isinstance(result.data, list) or not result.data:
                if not result.ok:
                    log.warning("FINRA page %d failed: %s", page, result.error)
                break
            for row in result.data:
                symbol = (row.get("symbolCode") or "").upper()
                if not symbol:
                    continue
                settled = str(row.get("settlementDate") or "")
                existing = rows.get(symbol)
                if existing is None or settled > str(existing.get("settlementDate") or ""):
                    rows[symbol] = row
            if len(result.data) < PAGE_SIZE:
                break

        if rows:
            newest = max(str(r.get("settlementDate") or "") for r in rows.values())
            log.info("FINRA short interest: %d symbols, newest settlement %s", len(rows), newest)
        return rows

    @staticmethod
    def days_to_cover(row: dict[str, Any]) -> float | None:
        """Short interest divided by average daily volume - the classic squeeze gauge."""
        value = row.get("daysToCoverQuantity")
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
        shares = row.get("currentShortPositionQuantity")
        volume = row.get("averageDailyVolumeQuantity")
        try:
            if shares and volume and float(volume) > 0:
                return float(shares) / float(volume)
        except (TypeError, ValueError):
            pass
        return None
