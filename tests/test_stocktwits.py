"""StockTwits circuit breaker: a dead source must fail fast, not burn the scan window."""

from __future__ import annotations

from stock_hunter.collectors.stocktwits import FAILURE_BUDGET, StockTwitsCollector, SymbolBuzz

SYMBOLS = [f"T{i}" for i in range(50)]


def _collector(temp_config, responses):
    collector = StockTwitsCollector(temp_config)
    attempted: list[str] = []

    def fake_buzz(symbol: str):
        attempted.append(symbol)
        return responses(symbol)

    collector.buzz = fake_buzz
    return collector, attempted


def test_a_gated_endpoint_stops_after_the_failure_budget(temp_config):
    """The failure this prevents: 150 symbols x 20s each against a blocked endpoint."""
    collector, attempted = _collector(temp_config, lambda _: None)

    result = collector.buzz_many(SYMBOLS)

    assert result == {}
    assert len(attempted) == FAILURE_BUDGET
    assert len(attempted) < len(SYMBOLS)


def test_a_working_endpoint_queries_every_symbol(temp_config):
    collector, attempted = _collector(
        temp_config, lambda s: SymbolBuzz(messages=5, bullish=3, bearish=2)
    )

    result = collector.buzz_many(SYMBOLS)

    assert len(result) == len(SYMBOLS)
    assert len(attempted) == len(SYMBOLS)


def test_intermittent_failures_do_not_trip_the_breaker(temp_config):
    """Once anything succeeds the source is alive; sparse gaps are normal."""
    collector, attempted = _collector(
        temp_config,
        lambda s: None if int(s[1:]) % 2 else SymbolBuzz(messages=1, bullish=1),
    )

    result = collector.buzz_many(SYMBOLS)

    assert len(attempted) == len(SYMBOLS)
    assert len(result) == len(SYMBOLS) // 2


def test_failures_after_a_success_never_abort_the_sweep(temp_config):
    """A long tail of quiet tickers must not look like an outage."""

    def responses(symbol: str):
        return SymbolBuzz(messages=9) if symbol == "T0" else None

    collector, attempted = _collector(temp_config, responses)
    result = collector.buzz_many(SYMBOLS)

    assert len(attempted) == len(SYMBOLS)
    assert set(result) == {"T0"}


def test_bull_ratio_handles_a_silent_symbol():
    assert SymbolBuzz(messages=0).bull_ratio is None
    assert SymbolBuzz(messages=4, bullish=3, bearish=1).bull_ratio == 0.75
