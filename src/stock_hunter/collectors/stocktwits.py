"""StockTwits message volume and bull/bear split.

The public streams endpoint now sits behind a bot challenge, so this frequently
returns nothing. It is wired as a strictly optional signal: on failure the metric
goes missing, its weight redistributes across the rest of the hype pillar, and the
scan carries on. Per-symbol calls also make it the most expensive source, so only
the hype-candidate shortlist is queried.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from stock_hunter.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# Consecutive failures tolerated before declaring the endpoint dead for this run.
FAILURE_BUDGET = 3


@dataclass(slots=True)
class SymbolBuzz:
    messages: int = 0
    bullish: int = 0
    bearish: int = 0

    @property
    def bull_ratio(self) -> float | None:
        total = self.bullish + self.bearish
        return self.bullish / total if total else None


class StockTwitsCollector(BaseCollector):
    source = "stocktwits"
    base_url = "https://api.stocktwits.com/api/2"
    rate_per_sec = 0.05  # documented budget is ~200 requests/hour
    burst = 5
    default_ttl = 6 * 3600.0
    max_workers = 2

    def user_agent(self) -> str:
        return "Mozilla/5.0 (compatible; stock-hunter/0.1)"

    def buzz(self, symbol: str) -> SymbolBuzz | None:
        result = self.get_json(f"/streams/symbol/{symbol}.json", ttl=self.default_ttl)
        if not result.ok or not isinstance(result.data, dict):
            return None
        messages = result.data.get("messages")
        if not isinstance(messages, list):
            return None

        buzz = SymbolBuzz(messages=len(messages))
        for message in messages:
            sentiment = ((message.get("entities") or {}).get("sentiment") or {}).get("basic")
            if sentiment == "Bullish":
                buzz.bullish += 1
            elif sentiment == "Bearish":
                buzz.bearish += 1
        return buzz

    def buzz_many(self, symbols: list[str]) -> dict[str, SymbolBuzz]:
        """Query the shortlist, but give up early if the endpoint is clearly dead.

        At the documented ~200 requests/hour this collector spends 20 seconds per symbol.
        Grinding through a 150-name shortlist against a gated endpoint would burn most of
        an hour to collect nothing, so consecutive failures trip a circuit breaker.
        """
        found: dict[str, SymbolBuzz] = {}
        consecutive_failures = 0

        for index, symbol in enumerate(symbols):
            buzz = self.buzz(symbol)
            if buzz is None:
                consecutive_failures += 1
                if consecutive_failures >= FAILURE_BUDGET and not found:
                    log.warning(
                        "StockTwits failed %d times in a row (endpoint is gated); "
                        "skipping the remaining %d symbols. Its weight redistributes "
                        "across the other hype metrics.",
                        consecutive_failures,
                        len(symbols) - index - 1,
                    )
                    break
                continue
            consecutive_failures = 0
            found[symbol] = buzz

        return found
