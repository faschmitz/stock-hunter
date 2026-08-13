"""Yahoo Finance via yfinance: universe screening, profiles and prices at zero cost.

Why this exists: FMP's free tier serves a whitelist of large caps. AAPL, MSFT and NVDA
return five years of history; IONQ, RGTI, QBTS and every other micro/small cap return
HTTP 402. That is precisely backwards for this project, so the default provider is
Yahoo, which covers the whole tape for free.

The trade-off is honest: yfinance is an unofficial client and Yahoo can change or throttle
without notice. Everything here is cached on disk and every failure is contained, so a bad
day at Yahoo degrades the scan instead of ending it -- and the database keeps its history
either way.
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from typing import Any

from stock_hunter.collectors.base import DiskCache, RateLimiter
from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)

DAY = 86_400.0

# Yahoo exchange codes: Nasdaq (GS/GM/CM), NYSE, NYSE American.
EXCHANGE_CODES = {"NASDAQ": ["NMS", "NGM", "NCM"], "NYSE": ["NYQ"], "AMEX": ["ASE"]}
SCREEN_PAGE = 250  # Yahoo's per-request ceiling
SCREEN_MAX_PAGES = 40
PRICE_BATCH = 100


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if result != result else result


class YahooCollector:
    """Same surface as FMPCollector, so the pipeline does not care which is in use."""

    source = "yahoo"

    TTL_SCREEN = 7 * DAY
    TTL_PROFILE = 30 * DAY
    TTL_NEWS = 6 * 3600.0

    def __init__(self, cfg: AppConfig | None = None):
        self.cfg = cfg or get_config()
        self.cache = DiskCache(self.cfg.cache_dir, self.source)
        # Yahoo starts returning 'Too Many Requests' well below 4/s on .info calls.
        self.limiter = RateLimiter(rate_per_sec=1.5, burst=4)
        self._yf = None

    @property
    def configured(self) -> bool:
        return True  # no credentials required

    def close(self) -> None:  # symmetry with the HTTP collectors
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def yf(self):
        if self._yf is None:
            import yfinance

            self._yf = yfinance
        return self._yf

    # -- universe -----------------------------------------------------------
    def screen_universe(self) -> list[dict[str, Any]]:
        """Every US common stock inside the configured market-cap band."""
        uni = self.cfg.universe
        codes: list[str] = []
        for exchange in uni.exchanges:
            codes.extend(EXCHANGE_CODES.get(exchange.upper(), []))
        if uni.include_otc:
            codes.append("PNK")
        if not codes:
            codes = ["NMS", "NYQ", "ASE"]

        key = (
            f"screen-{'-'.join(sorted(codes))}"
            f"-{int(uni.market_cap_min)}-{int(uni.market_cap_max)}"
        )
        cached = self.cache.get(key, self.TTL_SCREEN)
        if cached is not None:
            log.info("universe screen served from cache (%d rows)", len(cached))
            return cached

        yf = self.yf
        query = yf.EquityQuery(
            "and",
            [
                yf.EquityQuery(
                    "btwn",
                    ["intradaymarketcap", uni.market_cap_min, uni.market_cap_max],
                ),
                yf.EquityQuery("is-in", ["exchange", *codes]),
                yf.EquityQuery("eq", ["region", "us"]),
            ],
        )

        rows: dict[str, dict[str, Any]] = {}
        for page in range(SCREEN_MAX_PAGES):
            self.limiter.acquire()
            try:
                response = yf.screen(query, size=SCREEN_PAGE, offset=page * SCREEN_PAGE)
            except Exception as exc:  # noqa: BLE001 - unofficial API
                log.warning("Yahoo screen page %d failed: %s", page, exc)
                break
            quotes = (response or {}).get("quotes") or []
            if not quotes:
                break
            for quote in quotes:
                symbol = str(quote.get("symbol") or "").upper()
                # Screens sweep in closed-end funds and trusts; keep common stock only.
                if not symbol or quote.get("quoteType") != "EQUITY":
                    continue
                rows[symbol] = {
                    "symbol": symbol,
                    "companyName": quote.get("longName") or quote.get("shortName"),
                    "marketCap": _num(quote.get("marketCap")),
                    "exchangeShortName": quote.get("fullExchangeName") or quote.get("exchange"),
                    "price": _num(quote.get("regularMarketPrice")),
                    "sector": None,  # filled in later from the profile
                    "industry": None,
                }
            if len(quotes) < SCREEN_PAGE:
                break

        result = list(rows.values())
        log.info("Yahoo screen returned %d common stocks in the cap band", len(result))
        if result:
            self.cache.set(key, result)
        return result

    # -- profiles -----------------------------------------------------------
    def profile(self, symbol: str) -> dict[str, Any] | None:
        """Sector, industry and business description, for theme classification."""
        key = f"profile-{symbol}"
        cached = self.cache.get(key, self.TTL_PROFILE)
        if cached is not None:
            return cached or None

        info = None
        for attempt in range(3):
            self.limiter.acquire()
            try:
                info = self.yf.Ticker(symbol).info or {}
                break
            except Exception as exc:  # noqa: BLE001
                if "too many requests" in str(exc).lower() and attempt < 2:
                    backoff = 5.0 * (attempt + 1)
                    log.warning("Yahoo rate limited on %s; backing off %.0fs", symbol, backoff)
                    time.sleep(backoff)
                    continue
                log.debug("Yahoo profile failed for %s: %s", symbol, exc)
                return None
        if info is None:
            return None
        if not info.get("longBusinessSummary") and not info.get("sector"):
            self.cache.set(key, {})  # remember the miss; do not re-ask for 30 days
            return None

        profile = {
            "symbol": symbol,
            "companyName": info.get("longName") or info.get("shortName"),
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "description": info.get("longBusinessSummary"),
            "marketCap": _num(info.get("marketCap")),
            "sharesOutstanding": _num(info.get("sharesOutstanding")),
            "floatShares": _num(info.get("floatShares")),
            "shortRatio": _num(info.get("shortRatio")),
        }
        self.cache.set(key, profile)
        return profile

    def profiles(self, symbols: list[str], workers: int = 6) -> dict[str, dict[str, Any]]:
        from concurrent.futures import ThreadPoolExecutor

        if not symbols:
            return {}
        found: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for symbol, profile in zip(symbols, pool.map(self.profile, symbols), strict=False):
                if profile:
                    found[symbol] = profile
        log.info("Yahoo profiles: %d/%d resolved", len(found), len(symbols))
        return found

    # -- prices -------------------------------------------------------------
    def prices_many(
        self, symbols: list[str], start: date, end: date | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch download. One request per ~100 tickers, which is the whole point."""
        if not symbols:
            return {}
        end = end or (date.today() + timedelta(days=1))
        out: dict[str, list[dict[str, Any]]] = {}

        for index in range(0, len(symbols), PRICE_BATCH):
            batch = symbols[index : index + PRICE_BATCH]
            self.limiter.acquire()
            try:
                frame = self.yf.download(
                    batch,
                    start=start.isoformat(),
                    end=end.isoformat(),
                    auto_adjust=True,
                    progress=False,
                    threads=True,
                    group_by="ticker",
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Yahoo price batch %d failed: %s", index // PRICE_BATCH, exc)
                continue
            if frame is None or frame.empty:
                continue
            out.update(self._unpack(frame, batch))
            log.info("prices: %d/%d tickers", min(index + PRICE_BATCH, len(symbols)), len(symbols))
        return out

    def _unpack(self, frame, batch: list[str]) -> dict[str, list[dict[str, Any]]]:
        import pandas as pd

        out: dict[str, list[dict[str, Any]]] = {}
        multi = isinstance(frame.columns, pd.MultiIndex)
        for symbol in batch:
            try:
                sub = frame[symbol] if multi else frame
            except KeyError:
                continue
            sub = sub.dropna(how="all")
            if sub.empty:
                continue
            rows = []
            for timestamp, row in sub.iterrows():
                close = _num(row.get("Close"))
                if close is None:
                    continue
                rows.append(
                    {
                        "ticker": symbol,
                        "date": pd.Timestamp(timestamp).strftime("%Y-%m-%d"),
                        "open": _num(row.get("Open")),
                        "high": _num(row.get("High")),
                        "low": _num(row.get("Low")),
                        "close": close,
                        # auto_adjust=True already applies split and dividend adjustments.
                        "adj_close": close,
                        "volume": _num(row.get("Volume")),
                    }
                )
            if rows:
                out[symbol] = rows
        return out

    def prices(self, symbol: str, start: date, end: date | None = None) -> list[dict[str, Any]]:
        return self.prices_many([symbol], start, end).get(symbol, [])

    # -- news ---------------------------------------------------------------
    def news_counts(self, symbols: list[str], days: int = 45) -> dict[str, dict[str, int]]:
        """Article counts per ticker per day. Yahoo returns a shallow window, so this
        seeds the news baseline more thinly than a paid feed would."""
        from collections import defaultdict

        cutoff = (date.today() - timedelta(days=days)).isoformat()
        counts: dict[str, dict[str, int]] = {}
        for symbol in symbols:
            key = f"news-{symbol}"
            cached = self.cache.get(key, self.TTL_NEWS)
            if cached is None:
                self.limiter.acquire()
                try:
                    cached = self.yf.Ticker(symbol).news or []
                except Exception as exc:  # noqa: BLE001
                    log.debug("Yahoo news failed for %s: %s", symbol, exc)
                    cached = []
                self.cache.set(key, cached)

            per_day: dict[str, int] = defaultdict(int)
            for article in cached:
                content = article.get("content") or article
                published = str(
                    content.get("pubDate") or content.get("displayTime") or ""
                )[:10]
                if published and published >= cutoff:
                    per_day[published] += 1
            if per_day:
                counts[symbol] = dict(per_day)
        return counts

    # -- not available from this source -------------------------------------
    def statements(self, symbol: str, limit: int = 8, period: str = "quarter") -> dict[str, list]:
        """Empty by design: fundamentals come from SEC EDGAR, which is free and audited."""
        return {"income": [], "balance": [], "cash_flow": []}

    def insider_net_usd(self, symbol: str, months: int = 6) -> float | None:
        return None

    def probe(self) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        screened = self.screen_universe()
        checks.append(
            {"endpoint": "screener", "ok": bool(screened), "rows": len(screened),
             "note": "US common stock in the cap band"}
        )
        profile = self.profile("IONQ")
        checks.append(
            {"endpoint": "profile", "ok": bool(profile), "rows": 1 if profile else 0,
             "note": (profile or {}).get("industry") or ""}
        )
        prices = self.prices("IONQ", date.today() - timedelta(days=30))
        checks.append(
            {"endpoint": "historical prices", "ok": bool(prices), "rows": len(prices),
             "note": "split/dividend adjusted"}
        )
        checks.append(
            {"endpoint": "fundamentals", "ok": True, "rows": 0,
             "note": "sourced from SEC EDGAR, not Yahoo"}
        )
        return checks
