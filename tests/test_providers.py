"""Provider selection. No network: only the choice logic is exercised."""

from __future__ import annotations

import pytest

from stock_hunter.collectors.yahoo import YahooCollector
from stock_hunter.providers import get_provider


def _with(cfg, provider: str, fmp_key: str = ""):
    clone = cfg.model_copy(deep=True)
    clone.provider = provider
    clone.secrets.fmp_api_key = fmp_key
    return clone


def test_yahoo_is_used_when_configured_explicitly(temp_config):
    provider = get_provider(_with(temp_config, "yahoo", fmp_key="anything"))
    try:
        assert provider.source == "yahoo"
    finally:
        provider.close()


def test_auto_prefers_fmp_when_a_key_is_present(temp_config):
    provider = get_provider(_with(temp_config, "auto", fmp_key="somekey"))
    try:
        assert provider.source == "fmp"
    finally:
        provider.close()


def test_auto_falls_back_to_yahoo_without_a_key(temp_config):
    provider = get_provider(_with(temp_config, "auto"))
    try:
        assert provider.source == "yahoo"
    finally:
        provider.close()


def test_fmp_without_a_key_degrades_to_yahoo_instead_of_failing(temp_config):
    """A misconfiguration must not leave the scan with no price source at all."""
    provider = get_provider(_with(temp_config, "fmp"))
    try:
        assert provider.source == "yahoo"
    finally:
        provider.close()


def test_yahoo_needs_no_credentials(temp_config):
    assert YahooCollector(temp_config).configured is True


def test_yahoo_defers_fundamentals_to_edgar(temp_config):
    """Empty statements are deliberate: the pipeline then asks SEC EDGAR."""
    statements = YahooCollector(temp_config).statements("IONQ")
    assert statements == {"income": [], "balance": [], "cash_flow": []}


def test_yahoo_exchange_codes_cover_the_configured_exchanges(temp_config):
    from stock_hunter.collectors.yahoo import EXCHANGE_CODES

    for exchange in temp_config.universe.exchanges:
        assert EXCHANGE_CODES.get(exchange.upper()), f"no Yahoo code mapped for {exchange}"


@pytest.mark.parametrize(
    "method", ["screen_universe", "profiles", "prices_many", "prices", "news_counts",
               "statements", "insider_net_usd", "close"]
)
def test_both_providers_expose_the_same_surface(temp_config, method):
    """The pipeline calls these blind; a missing method would only fail at scan time."""
    from stock_hunter.collectors.fmp import FMPCollector

    yahoo = YahooCollector(temp_config)
    fmp = FMPCollector(temp_config)
    try:
        assert callable(getattr(yahoo, method))
        assert callable(getattr(fmp, method))
    finally:
        yahoo.close()
        fmp.close()
