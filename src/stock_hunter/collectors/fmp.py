"""Financial Modeling Prep: universe screening, prices, fundamentals, news, insiders.

This is the only paid dependency. Endpoint paths target the current ``/stable`` API;
where FMP offers several shapes for the same data (notably EOD prices) we probe the
variants once and remember which one this API key is entitled to.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from stock_hunter.collectors.base import BaseCollector, CollectorResult, chunked
from stock_hunter.config import AppConfig

log = logging.getLogger(__name__)

DAY = 86_400.0

# Slice the market-cap band so no single screener call can silently hit the row cap.
CAP_SLICES = (50e6, 100e6, 150e6, 250e6, 400e6, 600e6, 900e6, 1.3e9, 2e9)

PRICE_ENDPOINTS = (
    "/stable/historical-price-eod/dividend-adjusted",
    "/stable/historical-price-eod/full",
    "/api/v3/historical-price-full",
)


def _as_list(result: CollectorResult) -> list[dict[str, Any]]:
    """Normalise FMP payloads (list, {"historical": [...]}, or an error dict) to a list."""
    if not result.ok:
        return []
    data = result.data
    if isinstance(data, dict):
        if "Error Message" in data or "error" in data:
            return []
        for key in ("historical", "data", "results"):
            if isinstance(data.get(key), list):
                return data[key]
        return []
    return data if isinstance(data, list) else []


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


class FMPCollector(BaseCollector):
    source = "fmp"
    base_url = "https://financialmodelingprep.com"
    rate_per_sec = 8.0
    burst = 16
    max_workers = 6

    TTL_SCREENER = 7 * DAY
    TTL_PROFILE = 30 * DAY
    TTL_PRICES = 12 * 3600.0
    TTL_STATEMENTS = 7 * DAY
    TTL_INSIDER = DAY
    TTL_NEWS = 6 * 3600.0

    def __init__(self, cfg: AppConfig | None = None, **kwargs):
        super().__init__(cfg, **kwargs)
        self._price_endpoint: str | None = None

    @property
    def api_key(self) -> str:
        return self.cfg.secrets.fmp_api_key

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def auth_params(self) -> dict[str, Any]:
        return {"apikey": self.api_key}

    # -- universe -----------------------------------------------------------
    def screen_slice(
        self,
        exchange: str,
        cap_min: float,
        cap_max: float,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        result = self.get_json(
            "/stable/company-screener",
            {
                "marketCapMoreThan": int(cap_min),
                "marketCapLowerThan": int(cap_max),
                "exchange": exchange,
                "country": "US",
                "isActivelyTrading": "true",
                "isEtf": "false",
                "isFund": "false",
                "limit": limit,
            },
            ttl=self.TTL_SCREENER,
        )
        rows = _as_list(result)
        if len(rows) >= limit:
            log.warning(
                "screener hit the %d-row cap for %s in $%.0fM-$%.0fM; narrow CAP_SLICES",
                limit, exchange, cap_min / 1e6, cap_max / 1e6,
            )
        return rows

    def screen_universe(self) -> list[dict[str, Any]]:
        """Full cap band across configured exchanges, deduplicated by ticker.

        Deliberately unfiltered by sector: quantum and AI-infrastructure names are
        routinely classified under Industrials or Communication Services.
        """
        uni = self.cfg.universe
        exchanges = list(uni.exchanges)
        if uni.include_otc:
            exchanges.append("OTC")

        bounds = [c for c in CAP_SLICES if uni.market_cap_min <= c <= uni.market_cap_max]
        edges = sorted({uni.market_cap_min, *bounds, uni.market_cap_max})
        slices = list(zip(edges, edges[1:], strict=False))

        seen: dict[str, dict[str, Any]] = {}
        for exchange in exchanges:
            for lo, hi in slices:
                for row in self.screen_slice(exchange, lo, hi):
                    symbol = (row.get("symbol") or "").upper()
                    if symbol and symbol not in seen:
                        seen[symbol] = row
        log.info("screener returned %d unique tickers", len(seen))
        return list(seen.values())

    def profile(self, symbol: str) -> dict[str, Any] | None:
        rows = _as_list(
            self.get_json("/stable/profile", {"symbol": symbol}, ttl=self.TTL_PROFILE)
        )
        return rows[0] if rows else None

    def profiles(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        fetched = self.fetch_many(symbols, self.profile, label="profiles")
        return {sym: prof for sym, prof in fetched.items() if prof}

    # -- prices -------------------------------------------------------------
    def _price_rows(self, endpoint: str, symbol: str, start: date, end: date) -> list[dict]:
        return _as_list(
            self.get_json(
                endpoint,
                {"symbol": symbol, "from": start.isoformat(), "to": end.isoformat()},
                ttl=self.TTL_PRICES,
            )
        )

    def resolve_price_endpoint(self, probe_symbol: str = "AAPL") -> str | None:
        """Pick the richest EOD endpoint this API key can actually reach."""
        if self._price_endpoint:
            return self._price_endpoint
        end = date.today()
        start = end - timedelta(days=10)
        for endpoint in PRICE_ENDPOINTS:
            if self._price_rows(endpoint, probe_symbol, start, end):
                self._price_endpoint = endpoint
                log.info("using price endpoint %s", endpoint)
                return endpoint
        log.error("no FMP price endpoint is reachable with this API key")
        return None

    def prices(self, symbol: str, start: date, end: date | None = None) -> list[dict[str, Any]]:
        """Daily OHLCV normalised to open/high/low/close/adj_close/volume."""
        endpoint = self.resolve_price_endpoint()
        if not endpoint:
            return []
        rows = self._price_rows(endpoint, symbol, start, end or date.today())
        out: list[dict[str, Any]] = []
        for row in rows:
            day = row.get("date")
            if not day:
                continue
            close = _num(row.get("close") or row.get("adjClose"))
            adj = _num(row.get("adjClose")) or close
            out.append(
                {
                    "ticker": symbol,
                    "date": str(day)[:10],
                    "open": _num(row.get("open") or row.get("adjOpen")),
                    "high": _num(row.get("high") or row.get("adjHigh")),
                    "low": _num(row.get("low") or row.get("adjLow")),
                    "close": close,
                    "adj_close": adj,
                    "volume": _num(row.get("volume")),
                }
            )
        out.sort(key=lambda r: r["date"])
        return out

    def prices_many(
        self, symbols: list[str], start: date, end: date | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        self.resolve_price_endpoint()  # resolve once, single-threaded
        return self.fetch_many(symbols, lambda s: self.prices(s, start, end), label="prices")

    # -- fundamentals -------------------------------------------------------
    def _statement(self, kind: str, symbol: str, limit: int, period: str) -> list[dict]:
        return _as_list(
            self.get_json(
                f"/stable/{kind}",
                {"symbol": symbol, "period": period, "limit": limit},
                ttl=self.TTL_STATEMENTS,
            )
        )

    def statements(self, symbol: str, limit: int = 8, period: str = "quarter") -> dict[str, list]:
        """Income, balance-sheet and cash-flow statements, newest first."""
        return {
            "income": self._statement("income-statement", symbol, limit, period),
            "balance": self._statement("balance-sheet-statement", symbol, limit, period),
            "cash_flow": self._statement("cash-flow-statement", symbol, limit, period),
        }

    def statements_many(
        self, symbols: list[str], limit: int = 8, period: str = "quarter"
    ) -> dict[str, dict[str, list]]:
        return self.fetch_many(
            symbols, lambda s: self.statements(s, limit, period), label="statements"
        )

    def insider_trades(self, symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        return _as_list(
            self.get_json(
                "/stable/insider-trading/search",
                {"symbol": symbol, "limit": limit, "page": 0},
                ttl=self.TTL_INSIDER,
            )
        )

    def insider_net_usd(self, symbol: str, months: int = 6) -> float | None:
        """Net open-market insider dollars (purchases minus sales) over the window."""
        rows = self.insider_trades(symbol)
        if not rows:
            return None
        cutoff = (date.today() - timedelta(days=int(months * 30.44))).isoformat()
        net = 0.0
        counted = 0
        for row in rows:
            when = str(row.get("transactionDate") or "")[:10]
            if not when or when < cutoff:
                continue
            code = str(row.get("transactionType") or row.get("acquisitionOrDisposition") or "")
            shares = _num(row.get("securitiesTransacted")) or 0.0
            price = _num(row.get("price")) or 0.0
            value = shares * price
            if value <= 0:
                continue
            upper = code.upper()
            if upper.startswith("P") or upper == "A":
                net += value
                counted += 1
            elif upper.startswith("S") or upper == "D":
                net -= value
                counted += 1
        return net if counted else None

    # -- news ---------------------------------------------------------------
    def news_counts(self, symbols: list[str], days: int = 45) -> dict[str, dict[str, int]]:
        """Article counts per ticker per day, used for news-volume spike detection."""
        end = date.today()
        start = end - timedelta(days=days)
        counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for batch in chunked(symbols, 20):
            result = self.get_json(
                "/stable/news/stock",
                {
                    "symbols": ",".join(batch),
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                    "limit": 250,
                },
                ttl=self.TTL_NEWS,
            )
            for row in _as_list(result):
                symbol = (row.get("symbol") or "").upper()
                day = str(row.get("publishedDate") or "")[:10]
                if symbol and day:
                    counts[symbol][day] += 1
        return {k: dict(v) for k, v in counts.items()}

    # -- diagnostics --------------------------------------------------------
    def probe(self) -> list[dict[str, Any]]:
        """Check what this API key can reach. Backs `stock-hunter check-provider`."""
        checks: list[dict[str, Any]] = []

        def record(name: str, rows: list, note: str = "") -> None:
            checks.append(
                {"endpoint": name, "ok": bool(rows), "rows": len(rows), "note": note}
            )

        record("company-screener", self.screen_slice("NASDAQ", 50e6, 100e6, limit=5))
        record("profile", [self.profile("IONQ")] if self.profile("IONQ") else [])

        endpoint = self.resolve_price_endpoint()
        record("historical prices", self.prices("IONQ", date.today() - timedelta(days=20)),
               f"via {endpoint}" if endpoint else "no reachable variant")

        quarterly = self.statements("IONQ", limit=6, period="quarter")
        for kind, rows in quarterly.items():
            periods = [str(r.get("period") or r.get("date") or "") for r in rows[:4]]
            looks_quarterly = any(p.startswith("Q") for p in periods) or len(rows) >= 4
            record(
                f"{kind} (quarterly)",
                rows,
                "quarterly data confirmed" if looks_quarterly and rows
                else "NOT quarterly - use the SEC EDGAR fallback",
            )

        record("insider-trading", self.insider_trades("IONQ", limit=5))
        news = self.news_counts(["IONQ"], days=14)
        record("stock news", [news] if news else [])
        return checks
