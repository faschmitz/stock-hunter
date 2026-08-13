"""Scan orchestration: collect, score, persist.

Every collection stage is wrapped so a dead source degrades the scan instead of ending
it. Which pillars actually contributed is recorded per ticker in `scores.pillars_present`.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from stock_hunter import universe as universe_mod
from stock_hunter.collectors.edgar import EdgarCollector
from stock_hunter.config import AppConfig, get_config
from stock_hunter.db import RunLogger, upsert, utcnow
from stock_hunter.fundamentals import derive_metrics, from_edgar, from_fmp
from stock_hunter.scoring import composite, fundamental, hype, quant

log = logging.getLogger(__name__)

FUNDAMENTALS_MAX_AGE_DAYS = 7
PRICE_REFETCH_OVERLAP_DAYS = 5
HYPE_HISTORY_DAYS = 45
NEWS_HISTORY_DAYS = 45


@dataclass
class ScanResult:
    date: str
    run_id: str
    universe_size: int = 0
    priced: int = 0
    passed_filters: int = 0
    scored: int = 0
    pillars: dict[str, int] = field(default_factory=dict)
    table: pd.DataFrame = field(default_factory=pd.DataFrame)
    warnings: list[str] = field(default_factory=list)


# -- loading -------------------------------------------------------------------


def load_price_book(
    conn: sqlite3.Connection, tickers: list[str], days: int
) -> dict[str, pd.DataFrame]:
    if not tickers:
        return {}
    start = (date.today() - timedelta(days=days)).isoformat()
    placeholders = ",".join("?" for _ in tickers)
    frame = pd.read_sql_query(
        f"SELECT ticker, date, open, high, low, close, adj_close, volume FROM prices "
        f"WHERE date >= ? AND ticker IN ({placeholders}) ORDER BY ticker, date",
        conn,
        params=[start, *tickers],
    )
    return {ticker: group for ticker, group in frame.groupby("ticker", sort=False)}


def load_hype_history(conn: sqlite3.Connection, days: int = HYPE_HISTORY_DAYS) -> pd.DataFrame:
    start = (date.today() - timedelta(days=days)).isoformat()
    return pd.read_sql_query(
        "SELECT * FROM hype_daily WHERE date >= ? ORDER BY date", conn, params=[start]
    )


def prior_ranks(conn: sqlite3.Connection, target_date: str) -> dict[str, pd.Series]:
    """Ranks from the most recent scans strictly before target_date, for rank momentum."""
    dates = [
        row["date"]
        for row in conn.execute(
            "SELECT DISTINCT date FROM scores WHERE date < ? ORDER BY date DESC LIMIT 5",
            (target_date,),
        )
    ]
    out: dict[str, pd.Series] = {}
    for label, offset in (("1d", 0), ("5d", 4)):
        if len(dates) > offset:
            frame = pd.read_sql_query(
                "SELECT ticker, rank FROM scores WHERE date = ?", conn, params=[dates[offset]]
            )
            out[label] = frame.set_index("ticker")["rank"]
    return out


# -- collection ----------------------------------------------------------------


def refresh_prices(
    conn: sqlite3.Connection,
    provider,
    tickers: list[str],
    cfg: AppConfig,
    logger: RunLogger,
) -> int:
    """Incremental price pull: only the gap since each ticker's newest stored bar."""
    stored = {
        row["ticker"]: row["d"]
        for row in conn.execute("SELECT ticker, MAX(date) AS d FROM prices GROUP BY ticker")
        if row["d"]
    }
    full_start = date.today() - timedelta(days=cfg.scan.price_history_days)

    windows: dict[str, date] = {}
    for ticker in tickers:
        last = stored.get(ticker)
        if not last:
            windows[ticker] = full_start
            continue
        try:
            resume = datetime.fromisoformat(last).date() - timedelta(
                days=PRICE_REFETCH_OVERLAP_DAYS
            )
        except ValueError:
            resume = full_start
        if resume < date.today():
            windows[ticker] = max(resume, full_start)

    written = 0
    if not windows:
        return 0
    log.info("refreshing prices for %d tickers", len(windows))

    # Group by resume date so each batch is one request. Most tickers share a date,
    # which is what makes a several-hundred-name universe affordable.
    groups: dict[date, list[str]] = {}
    for ticker, start in windows.items():
        groups.setdefault(start, []).append(ticker)

    for start, batch in sorted(groups.items()):
        fetched = provider.prices_many(batch, start)
        for rows in fetched.values():
            if rows:
                written += upsert(conn, "prices", rows, ["ticker", "date"])
        conn.commit()

    logger.record(
        "collect", "ok", source=f"{provider.source}:prices", message=f"{written} bars"
    )
    return written


def refresh_benchmarks(
    conn: sqlite3.Connection, provider, cfg: AppConfig
) -> dict[str, pd.DataFrame]:
    start = date.today() - timedelta(days=cfg.scan.price_history_days)
    out: dict[str, pd.DataFrame] = {}
    for symbol, rows in provider.prices_many(list(cfg.scan.benchmarks), start).items():
        if rows:
            upsert(conn, "prices", rows, ["ticker", "date"])
            out[symbol] = pd.DataFrame(rows)
    conn.commit()
    if not out:  # fall back to whatever is already stored
        out = load_price_book(conn, list(cfg.scan.benchmarks), cfg.scan.price_history_days)
    return out


def _stale_fundamentals(conn: sqlite3.Connection, tickers: list[str]) -> list[str]:
    if not tickers:
        return []
    cutoff = (date.today() - timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS)).isoformat()
    fresh = {
        row["ticker"]
        for row in conn.execute(
            "SELECT ticker, MAX(updated_at) AS u FROM fundamentals GROUP BY ticker"
        )
        if row["u"] and row["u"][:10] >= cutoff
    }
    return [t for t in tickers if t not in fresh]


def refresh_fundamentals(
    conn: sqlite3.Connection,
    tickers: list[str],
    provider,
    edgar: EdgarCollector,
    logger: RunLogger,
) -> dict[str, int]:
    """Provider statements first; fall back to SEC XBRL whenever they are unusable.

    Yahoo returns nothing here by design and cheaper FMP plans return annual figures,
    so in practice EDGAR carries this pillar -- which is fine, it is the better source.
    """
    targets = _stale_fundamentals(conn, tickers)
    counts = {"fmp": 0, "edgar": 0, "missing": 0}
    if not targets:
        return counts
    log.info("refreshing fundamentals for %d tickers", len(targets))

    def build(ticker: str) -> dict[str, Any] | None:
        insider = None
        if provider.configured:
            try:
                insider = provider.insider_net_usd(ticker)
            except Exception as exc:  # noqa: BLE001
                log.debug("insider lookup failed for %s: %s", ticker, exc)
            statements = provider.statements(ticker)
            inputs = from_fmp(ticker, statements, insider)
            if inputs and (inputs.ocf_quarters or inputs.revenue_quarters):
                return derive_metrics(inputs)
        facts = edgar.company_facts(ticker)
        if facts.ok and isinstance(facts.data, dict):
            inputs = from_edgar(ticker, facts.data, edgar, insider)
            if inputs:
                return derive_metrics(inputs)
        return None

    results = edgar.fetch_many(targets, build, label="fundamentals")
    rows = []
    now = utcnow()
    for ticker in targets:
        derived = results.get(ticker)
        if not derived:
            counts["missing"] += 1
            continue
        counts[derived["source"]] = counts.get(derived["source"], 0) + 1
        rows.append({**derived, "updated_at": now})
    if rows:
        upsert(conn, "fundamentals", rows, ["ticker", "as_of"])
        conn.commit()
    logger.record(
        "collect", "ok", source="fundamentals",
        message=f"fmp={counts['fmp']} edgar={counts['edgar']} missing={counts['missing']}",
    )
    return counts


def collect_hype(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    tickers: list[str],
    ranking: pd.Series,
    target_date: str,
    provider,
    edgar: EdgarCollector,
    logger: RunLogger,
) -> dict[str, int]:
    """Gather social, news and short-interest signals for `target_date`.

    Sources are funnelled by cost: Reddit and the FINRA bulk file cover the whole
    universe cheaply, per-symbol calls go only to the shortlist that the quant pillar
    already likes. News and Trends write their *historical* daily values too, which
    seeds each ticker's baseline instead of waiting a month for one to accumulate.
    """
    from stock_hunter.collectors.reddit import RedditCollector
    from stock_hunter.collectors.stocktwits import StockTwitsCollector

    counts = {"reddit": 0, "news": 0, "finra": 0, "stocktwits": 0, "trends": 0, "events": 0}
    known = frozenset(tickers)
    ordered = [t for t in ranking.sort_values(ascending=False).index if t in known]
    candidates = ordered[: cfg.scan.hype_candidate_count]
    finalists = ordered[: cfg.scan.trends_finalist_count]

    today_rows: dict[str, dict[str, Any]] = {t: {"ticker": t, "date": target_date} for t in tickers}
    historical: list[dict[str, Any]] = []

    # 1. Reddit - one sweep covers everyone.
    reddit = RedditCollector(cfg)
    if reddit.configured:
        try:
            stats = reddit.sweep(known)
            for ticker, entry in stats.items():
                row = today_rows.setdefault(ticker, {"ticker": ticker, "date": target_date})
                row["reddit_mentions"] = entry.mentions
                row["reddit_sent"] = entry.sentiment
            counts["reddit"] = len(stats)
            logger.record("hype", "ok", source="reddit", message=f"{len(stats)} tickers")
        except Exception as exc:  # noqa: BLE001
            logger.record("hype", "error", source="reddit", message=str(exc)[:500])
            log.warning("reddit sweep failed: %s", exc)
    else:
        logger.record("hype", "skipped", source="reddit", message="credentials not set")

    # Tickers with no mentions today genuinely scored zero; record that, don't leave a gap.
    if counts["reddit"]:
        for ticker in tickers:
            today_rows[ticker].setdefault("reddit_mentions", 0.0)

    # 2. News volume for the shortlist, including its own history.
    if provider.configured and candidates:
        try:
            per_day = provider.news_counts(candidates, days=NEWS_HISTORY_DAYS)
            for ticker, by_date in per_day.items():
                for day, count in by_date.items():
                    if day == target_date:
                        today_rows.setdefault(ticker, {"ticker": ticker, "date": day})[
                            "news_count"
                        ] = float(count)
                    else:
                        historical.append(
                            {"ticker": ticker, "date": day, "news_count": float(count)}
                        )
            counts["news"] = len(per_day)
            logger.record(
                "hype", "ok", source=f"{provider.source}:news",
                message=f"{len(per_day)} tickers",
            )
        except Exception as exc:  # noqa: BLE001
            logger.record(
                "hype", "error", source=f"{provider.source}:news", message=str(exc)[:500]
            )

    # 3. FINRA short interest - one bulk pull for the whole tape.
    try:
        from stock_hunter.collectors.finra import FinraCollector

        with FinraCollector(cfg) as finra:
            short_interest = finra.short_interest()
            for ticker in tickers:
                row = short_interest.get(ticker)
                if not row:
                    continue
                dtc = finra.days_to_cover(row)
                if dtc is not None:
                    today_rows[ticker]["days_to_cover"] = dtc
                    counts["finra"] += 1
        logger.record("hype", "ok", source="finra", message=f"{counts['finra']} tickers")
    except Exception as exc:  # noqa: BLE001
        logger.record("hype", "error", source="finra", message=str(exc)[:500])

    # 4. StockTwits - per symbol, so shortlist only (and often gated).
    if candidates:
        try:
            with StockTwitsCollector(cfg) as st:
                for ticker, buzz in st.buzz_many(candidates).items():
                    today_rows[ticker]["st_msgs"] = float(buzz.messages)
                    if buzz.bull_ratio is not None:
                        today_rows[ticker]["st_bull_ratio"] = buzz.bull_ratio
                    counts["stocktwits"] += 1
            logger.record(
                "hype",
                "ok" if counts["stocktwits"] else "skipped",
                source="stocktwits",
                message=f"{counts['stocktwits']} tickers",
            )
        except Exception as exc:  # noqa: BLE001
            logger.record("hype", "error", source="stocktwits", message=str(exc)[:500])

    # 5. Google Trends - most fragile, so smallest shortlist and last in line.
    if finalists:
        try:
            from stock_hunter.collectors.trends import TrendsCollector

            series = TrendsCollector(cfg).interest(finalists)
            for ticker, values in series.items():
                dates = pd.date_range(end=target_date, periods=len(values)).strftime("%Y-%m-%d")
                for day, value in zip(dates, values, strict=True):
                    if day == target_date:
                        today_rows[ticker]["trends_val"] = value
                    else:
                        historical.append({"ticker": ticker, "date": day, "trends_val": value})
            counts["trends"] = len(series)
            logger.record("hype", "ok", source="trends", message=f"{len(series)} tickers")
        except Exception as exc:  # noqa: BLE001
            logger.record("hype", "error", source="trends", message=str(exc)[:500])

    # 6. SEC filing events for the shortlist (dilution warnings, material 8-Ks).
    try:
        events = edgar.fetch_many(
            candidates[:60], lambda t: edgar.recent_filings(t), label="filings"
        )
        rows = [event for found in events.values() for event in (found or [])]
        if rows:
            upsert(conn, "events", rows, ["ticker", "date", "type", "url"])
            counts["events"] = len(rows)
        logger.record("hype", "ok", source="edgar:filings", message=f"{counts['events']} events")
    except Exception as exc:  # noqa: BLE001
        logger.record("hype", "error", source="edgar:filings", message=str(exc)[:500])

    # Persist: historical rows first (partial upserts), then today's.
    if historical:
        upsert(conn, "hype_daily", historical, ["ticker", "date"])
    populated = [row for row in today_rows.values() if len(row) > 2]
    if populated:
        columns = sorted({key for row in populated for key in row})
        normalised = [{col: row.get(col) for col in columns} for row in populated]
        upsert(conn, "hype_daily", normalised, ["ticker", "date"])
    conn.commit()

    log.info("hype collection: %s", counts)
    return counts


def latest_fundamentals(conn: sqlite3.Connection) -> pd.DataFrame:
    """Newest row per ticker."""
    frame = pd.read_sql_query(
        "SELECT f.* FROM fundamentals f JOIN "
        "(SELECT ticker, MAX(as_of) AS as_of FROM fundamentals GROUP BY ticker) latest "
        "ON f.ticker = latest.ticker AND f.as_of = latest.as_of",
        conn,
    )
    return frame.set_index("ticker") if not frame.empty else frame


# -- orchestration -------------------------------------------------------------


def run_scan(
    conn: sqlite3.Connection,
    cfg: AppConfig | None = None,
    *,
    skip_hype: bool = False,
    skip_fundamentals: bool = False,
    limit: int | None = None,
    refresh_universe: bool = True,
    collect: bool = True,
) -> ScanResult:
    """Score the universe for the latest trading day.

    ``collect=False`` re-scores whatever is already stored without touching the network,
    which is how you tune weights in config.yaml without spending API calls.
    """
    cfg = cfg or get_config()
    logger = RunLogger(conn)
    result = ScanResult(date="", run_id=logger.run_id)

    from stock_hunter.providers import get_provider

    provider = get_provider(cfg)
    edgar = EdgarCollector(cfg)
    try:
        # 1. universe
        needs_universe = collect and refresh_universe and provider.configured
        if needs_universe and universe_mod.needs_refresh(conn, cfg):
            try:
                stats = universe_mod.refresh(conn, cfg, provider)
                logger.record("universe", "ok", message=str(stats))
                log.info("universe refreshed: %s", stats)
            except Exception as exc:  # noqa: BLE001
                logger.record("universe", "error", message=str(exc)[:500])
                result.warnings.append(f"universe refresh failed: {exc}")

        tickers_meta = universe_mod.load(conn)
        tickers = [t["ticker"] for t in tickers_meta]
        if limit:
            tickers = tickers[:limit]
            tickers_meta = tickers_meta[:limit]
        result.universe_size = len(tickers)
        if not tickers:
            logger.record("scan", "error", message="universe is empty")
            result.warnings.append(
                "Universe is empty. Run `stock-hunter universe --refresh` first."
            )
            return result

        # 2. prices
        if collect and provider.configured:
            try:
                refresh_prices(conn, provider, tickers, cfg, logger)
            except Exception as exc:  # noqa: BLE001
                logger.record(
                    "collect", "error", source=f"{provider.source}:prices",
                    message=str(exc)[:500],
                )
                result.warnings.append(f"price refresh failed: {exc}")
        benchmarks = (
            refresh_benchmarks(conn, provider, cfg)
            if collect and provider.configured
            else load_price_book(conn, list(cfg.scan.benchmarks), cfg.scan.price_history_days)
        )

        price_book = load_price_book(conn, tickers, cfg.scan.price_history_days)
        price_book = {t: f for t, f in price_book.items() if not f.empty}
        result.priced = len(price_book)
        if not price_book:
            logger.record("scan", "error", message="no price history available")
            result.warnings.append(
                f"No price history stored (provider: {provider.source}). "
                "Run `stock-hunter backfill`."
            )
            return result

        # 3. quant metrics + hard filters
        metrics = pd.DataFrame(
            {t: quant.price_metrics(f) for t, f in price_book.items()}
        ).T.rename_axis("ticker")
        metrics = quant.add_relative_metrics(metrics, price_book, benchmarks)
        result.date = str(metrics["last_date"].dropna().max())

        meta = pd.DataFrame(tickers_meta).set_index("ticker")
        market_cap = meta["market_cap"] if "market_cap" in meta.columns else None
        reasons = composite.hard_filter_reasons(metrics, cfg.filters, cfg.universe, market_cap)
        eligible = metrics.index[reasons.isna()].tolist()
        result.passed_filters = len(eligible)
        logger.record(
            "filter", "ok",
            message=(
                f"{len(eligible)}/{len(metrics)} passed; "
                + str(reasons.value_counts().to_dict())
            ),
        )
        if not eligible:
            result.warnings.append("Every ticker failed the hard filters; loosen config filters.")
            return result

        # Score only eligible names: excluded ones must not skew the cross-section.
        scoring_metrics = metrics.loc[eligible]
        index = scoring_metrics.index

        # 4. fundamentals
        fundamentals_frame = pd.DataFrame()
        if not skip_fundamentals:
            if collect:
                try:
                    refresh_fundamentals(conn, eligible, provider, edgar, logger)
                except Exception as exc:  # noqa: BLE001
                    logger.record("collect", "error", source="fundamentals", message=str(exc)[:500])
                    result.warnings.append(f"fundamentals failed: {exc}")
            stored = latest_fundamentals(conn)
            if not stored.empty:
                fundamentals_frame = stored.reindex(index)
                if market_cap is not None:
                    fundamentals_frame["market_cap"] = market_cap.reindex(index)

        # 5. pillars
        pillars: dict[str, pd.Series] = {}
        z_frames: dict[str, pd.DataFrame] = {}
        coverage: dict[str, pd.Series] = {}

        quant_pillar, quant_z = quant.score(scoring_metrics, cfg.weights.quant)
        pillars["quant"] = quant_pillar
        z_frames["quant"] = quant_z
        coverage["quant"] = _coverage(quant_z, cfg.weights.quant)

        if not fundamentals_frame.empty:
            f_pillar, f_z = fundamental.score(fundamentals_frame, cfg.weights.fundamental)
            pillars["fundamental"] = f_pillar
            z_frames["fundamental"] = f_z
            coverage["fundamental"] = _coverage(f_z, cfg.weights.fundamental)

        if not skip_hype:
            # Collect first, ranked by the quant pillar so the per-symbol budget goes
            # to names the rest of the system already finds interesting.
            if collect:
                try:
                    collect_hype(
                        conn, cfg, index.tolist(), quant_pillar,
                        result.date, provider, edgar, logger,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.record("hype", "error", message=str(exc)[:500])
                    result.warnings.append(f"hype collection failed: {exc}")
            history = load_hype_history(conn)
            h_pillar, h_z = hype.score(history, result.date, cfg.weights.hype, index)
            if not h_pillar.isna().all():
                pillars["hype"] = h_pillar
                z_frames["hype"] = h_z
                coverage["hype"] = _coverage(h_z, cfg.weights.hype)
            else:
                result.warnings.append(
                    "No hype data yet - scoring on quant/fundamentals only (milestone M2)."
                )

        # 6. composite + persist
        blended, present = composite.blend(pillars, coverage, cfg.weights.pillars, index)
        ranked = composite.rank_with_deltas(blended, prior_ranks(conn, result.date))

        rows = composite.build_rows(
            result.date, ranked, pillars, z_frames, scoring_metrics, present,
            reasons.reindex(index),
        )
        excluded = metrics.index.difference(index)
        if len(excluded):
            rows += composite.build_rows(
                result.date,
                pd.DataFrame(
                    {"composite": float("nan"), "rank": float("nan")}, index=excluded
                ),
                {}, {}, metrics.loc[excluded],
                pd.Series("", index=excluded), reasons.reindex(excluded),
            )
        upsert(conn, "scores", rows, ["ticker", "date"])
        conn.commit()

        result.scored = len(rows)
        result.pillars = {name: int(series.notna().sum()) for name, series in pillars.items()}
        result.table = _top_table(ranked, pillars, meta, present)
        logger.record("scan", "ok", message=f"{len(rows)} rows for {result.date}")
        return result
    finally:
        provider.close()
        edgar.close()


def _coverage(z: pd.DataFrame, weights: dict[str, float]) -> pd.Series:
    from stock_hunter.scoring.normalize import coverage as coverage_fn

    return coverage_fn(z, weights)


def _top_table(
    ranked: pd.DataFrame,
    pillars: dict[str, pd.Series],
    meta: pd.DataFrame,
    present: pd.Series,
) -> pd.DataFrame:
    table = ranked.copy()
    for name, series in pillars.items():
        table[name] = series
    if not meta.empty:
        table["name"] = meta["name"].reindex(table.index)
        table["market_cap"] = meta["market_cap"].reindex(table.index)
        themes = meta["themes_json"].reindex(table.index) if "themes_json" in meta else None
        if themes is not None:
            import json

            from stock_hunter.universe import TIER_CORE, tier

            def label(raw) -> str:
                if not isinstance(raw, str):
                    return ""
                try:
                    scored = json.loads(raw or "{}")
                except json.JSONDecodeError:
                    return ""
                # A trailing * marks peripheral exposure rather than a core play.
                return ",".join(
                    name if tier(score) == TIER_CORE else f"{name}*"
                    for name, score in sorted(scored.items())
                )

            table["themes"] = themes.map(label)
    table["pillars"] = present.reindex(table.index)
    return table.sort_values("composite", ascending=False)
