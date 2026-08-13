"""Market-data provider selection.

Yahoo is the default because FMP's free tier whitelists large caps and returns HTTP 402
for every micro/small cap -- the exact opposite of what this screener needs. An FMP key
on a paid tier takes over automatically when one is present.
"""

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)


@runtime_checkable
class MarketDataProvider(Protocol):
    source: str

    @property
    def configured(self) -> bool: ...

    def screen_universe(self) -> list[dict]: ...
    def profiles(self, symbols: list[str]) -> dict[str, dict]: ...
    def prices_many(self, symbols: list[str], start, end=None) -> dict[str, list[dict]]: ...
    def prices(self, symbol: str, start, end=None) -> list[dict]: ...
    def news_counts(self, symbols: list[str], days: int = 45) -> dict[str, dict[str, int]]: ...
    def statements(self, symbol: str, limit: int = 8, period: str = "quarter") -> dict: ...
    def insider_net_usd(self, symbol: str, months: int = 6) -> float | None: ...
    def close(self) -> None: ...


def get_provider(cfg: AppConfig | None = None) -> MarketDataProvider:
    """Build the configured provider.

    ``provider: auto`` (the default) uses FMP when an API key is set and Yahoo otherwise.
    """
    cfg = cfg or get_config()
    choice = (cfg.provider or "auto").lower()

    if choice == "fmp" or (choice == "auto" and cfg.secrets.fmp_api_key):
        from stock_hunter.collectors.fmp import FMPCollector

        provider = FMPCollector(cfg)
        if provider.configured:
            log.info("market data provider: FMP")
            return provider
        provider.close()
        log.warning("FMP selected but no API key is set; falling back to Yahoo")

    from stock_hunter.collectors.yahoo import YahooCollector

    log.info("market data provider: Yahoo (yfinance)")
    return YahooCollector(cfg)
