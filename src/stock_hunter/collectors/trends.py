"""Google Trends search interest via pytrends.

Unofficial and rate-limited: queries go five keywords at a time and only for the
finalist shortlist. Any failure yields no data rather than a wrong number.
"""

from __future__ import annotations

import logging
import time

from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)

BATCH_SIZE = 5  # hard limit of the Trends comparison API
PAUSE_SECONDS = 2.0


class TrendsCollector:
    source = "trends"

    def __init__(self, cfg: AppConfig | None = None):
        self.cfg = cfg or get_config()
        self._client = None

    def client(self):
        if self._client is None:
            from pytrends.request import TrendReq

            self._client = TrendReq(hl="en-US", tz=0, timeout=(10, 25), retries=2, backoff_factor=1)
        return self._client

    def interest(self, symbols: list[str], timeframe: str = "today 1-m") -> dict[str, list[float]]:
        """Daily interest series per ticker, keyed by symbol.

        Queries the company ticker as a search term. Sparse coverage is expected for
        microcaps: nobody googles a $80M shell by its ticker.
        """
        if not symbols:
            return {}

        series: dict[str, list[float]] = {}
        pytrends = self.client()
        for start in range(0, len(symbols), BATCH_SIZE):
            batch = symbols[start : start + BATCH_SIZE]
            terms = [f"{symbol} stock" for symbol in batch]
            try:
                pytrends.build_payload(terms, timeframe=timeframe, geo="US")
                frame = pytrends.interest_over_time()
            except Exception as exc:  # noqa: BLE001 - unofficial API, fails often
                log.warning("Google Trends batch %s failed: %s", batch, exc)
                continue
            if frame is None or frame.empty:
                continue
            for symbol, term in zip(batch, terms, strict=True):
                if term in frame.columns:
                    values = [float(v) for v in frame[term].tolist()]
                    if any(values):
                        series[symbol] = values
            time.sleep(PAUSE_SECONDS)

        log.info("Google Trends returned series for %d/%d symbols", len(series), len(symbols))
        return series
