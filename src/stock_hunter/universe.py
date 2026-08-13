"""Build the screening universe: cap-band screen plus theme classification."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

from stock_hunter.config import AppConfig, ThemeKeywords, get_config
from stock_hunter.db import upsert, utcnow

log = logging.getLogger(__name__)

STRONG_WEIGHT = 2.0
WEAK_WEIGHT = 0.5
# Weak phrases corroborate, they never qualify on their own: a theme requires the company
# to literally describe doing the thing at least once.
MAX_WEAK_CONTRIBUTION = 1.0
QUALIFY_SCORE = 2.0  # one strong phrase

# Two or more *distinct* strong phrases means the business IS the theme. Validated against
# known pure plays (IonQ, Rigetti, D-Wave all hit 2-3) versus suppliers that merely list
# the theme as one end market (SkyWater, Aeluma, ZenaTech all hit exactly 1).
CORE_SCORE = 4.0

TIER_CORE = "core"
TIER_EXPOSURE = "exposure"


def tier(score: float) -> str:
    """Core play or peripheral exposure.

    A semiconductor foundry that "serves quantum computing, aerospace and automotive"
    has genuine quantum exposure, but it is not a quantum company. Both are worth
    surfacing; conflating them is what makes a screener untrustworthy.
    """
    return TIER_CORE if score >= CORE_SCORE else TIER_EXPOSURE

# Phrases that identify a blank-check shell from its own description.
SHELL_PHRASES = (
    "does not have significant operations",
    "blank check company",
    "effecting a merger",
    "has not commenced operations",
    "no specific business combination",
)


@lru_cache(maxsize=2048)
def _pattern(keyword: str) -> re.Pattern[str]:
    """Word-boundary match that tolerates a trailing plural.

    Boundaries stop 'ai' firing inside 'chain'; the optional suffix keeps
    'quantum computers' and 'quantum processors' matching their singular keywords.
    """
    return re.compile(rf"(?<![a-z0-9]){re.escape(keyword.lower())}(?:e?s)?(?![a-z0-9])")


def classify(text: str, themes: dict[str, ThemeKeywords]) -> dict[str, float]:
    """Score each theme against a company's text. Only qualifying themes are returned."""
    haystack = " ".join((text or "").lower().split())
    if not haystack:
        return {}
    scored: dict[str, float] = {}
    for theme, keywords in themes.items():
        strong_hits = sum(1 for p in keywords.strong if _pattern(p).search(haystack))
        if not strong_hits:
            continue
        weak_hits = sum(1 for p in keywords.weak if _pattern(p).search(haystack))
        score = strong_hits * STRONG_WEIGHT + min(weak_hits * WEAK_WEIGHT, MAX_WEAK_CONTRIBUTION)
        if score >= QUALIFY_SCORE:
            scored[theme] = round(score, 1)
    return scored


def _profile_text(row: dict[str, Any], profile: dict[str, Any] | None) -> str:
    """Text used for theme matching: what the company *does*, never what it is *called*.

    Company names are marketing and produce confident nonsense: "Quantum Corporation"
    makes tape drives, "Quantum Leap Acquisition Corp" is a blank-check shell, and
    "QTREX Quantum Ltd." sells life-support equipment. The business description does not
    lie in the same way, and every genuine name (IonQ, Rigetti, D-Wave) describes its
    actual technology there anyway.
    """
    parts = [row.get("industry") or "", row.get("sector") or ""]
    if profile:
        parts.extend(
            [
                profile.get("industry") or "",
                profile.get("sector") or "",
                profile.get("description") or "",
            ]
        )
    return " ".join(p for p in parts if p)


def is_excluded(profile: dict[str, Any] | None, row: dict[str, Any], cfg: AppConfig) -> str | None:
    """Reason to drop a ticker outright, or None to keep it.

    Blank-check shells are the important case: they have no operations, no revenue and
    no product, but their filings describe the industries they *intend* to buy into --
    which reads to a keyword classifier exactly like a real quantum company.
    """
    industry = ((profile or {}).get("industry") or row.get("industry") or "").strip()
    if industry and industry in cfg.universe.excluded_industries:
        return f"industry:{industry}"

    description = ((profile or {}).get("description") or "").lower()
    for phrase in SHELL_PHRASES:
        if phrase in description:
            return "blank-check shell"
    return None


def needs_refresh(conn: sqlite3.Connection, cfg: AppConfig) -> bool:
    row = conn.execute("SELECT MAX(last_seen) AS seen FROM tickers").fetchone()
    if not row or not row["seen"]:
        return True
    try:
        last = datetime.fromisoformat(row["seen"]).date()
    except ValueError:
        return True
    return (date.today() - last) >= timedelta(days=cfg.universe.refresh_days)


def refresh(
    conn: sqlite3.Connection,
    cfg: AppConfig | None = None,
    provider=None,
    *,
    fetch_profiles: bool = True,
) -> dict[str, Any]:
    """Re-screen the market and re-classify themes. Never deletes a ticker.

    Names that fall out of the screen are flagged ``is_active = 0`` so historical
    scores survive and the database does not become survivorship-biased.
    """
    cfg = cfg or get_config()
    if provider is None:
        from stock_hunter.providers import get_provider

        provider = get_provider(cfg)
        owns_provider = True
    else:
        owns_provider = False
    try:
        if not provider.configured:
            raise RuntimeError(f"{provider.source} provider is not configured")

        screened = provider.screen_universe()
        if not screened:
            raise RuntimeError("screener returned no rows (check the provider and plan limits)")

        symbols = [(r.get("symbol") or "").upper() for r in screened]
        profiles: dict[str, dict] = {}
        if fetch_profiles:
            log.info("fetching profiles for %d tickers (cached 30 days)", len(symbols))
            profiles = provider.profiles([s for s in symbols if s])

        now = utcnow()
        rows: list[dict[str, Any]] = []
        theme_counts: dict[str, int] = {}
        excluded: dict[str, int] = {}
        for raw in screened:
            symbol = (raw.get("symbol") or "").upper()
            if not symbol:
                continue
            profile = profiles.get(symbol)
            reason = is_excluded(profile, raw, cfg)
            if reason:
                excluded[reason] = excluded.get(reason, 0) + 1
                continue

            themes = classify(_profile_text(raw, profile), cfg.themes)
            sector = (profile or {}).get("sector") or raw.get("sector") or ""
            is_tech = "technology" in sector.lower()
            if not themes and not (cfg.universe.keep_all_tech and is_tech):
                continue
            for theme in themes:
                theme_counts[theme] = theme_counts.get(theme, 0) + 1
            rows.append(
                {
                    "ticker": symbol,
                    "name": (profile or {}).get("companyName") or raw.get("companyName"),
                    "exchange": raw.get("exchangeShortName") or raw.get("exchange"),
                    "sector": sector,
                    "industry": (profile or {}).get("industry") or raw.get("industry"),
                    "market_cap": raw.get("marketCap"),
                    "price": raw.get("price"),
                    "themes_json": json.dumps(themes),
                    "description": ((profile or {}).get("description") or "")[:4000],
                    "is_active": 1,
                    "first_seen": now,
                    "last_seen": now,
                    "profile_updated_at": now if profile else None,
                }
            )

        keep = {r["ticker"] for r in rows}
        previously_active = {
            r["ticker"] for r in conn.execute("SELECT ticker FROM tickers WHERE is_active = 1")
        }

        # first_seen must not be clobbered on re-screen, so update it separately.
        for row in rows:
            row.pop("first_seen")
        upsert(conn, "tickers", rows, ["ticker"])
        conn.executemany(
            "UPDATE tickers SET first_seen = COALESCE(first_seen, ?) WHERE ticker = ?",
            [(now, r["ticker"]) for r in rows],
        )

        dropped = previously_active - keep
        if dropped:
            conn.executemany(
                "UPDATE tickers SET is_active = 0 WHERE ticker = ?", [(t,) for t in dropped]
            )
        conn.commit()

        return {
            "screened": len(screened),
            "kept": len(rows),
            "dropped": len(dropped),
            "new": len(keep - previously_active),
            "themes": theme_counts,
            "excluded": excluded,
        }
    finally:
        if owns_provider:
            provider.close()


def load(conn: sqlite3.Connection, *, active_only: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM tickers"
    if active_only:
        sql += " WHERE is_active = 1"
    out = []
    for row in conn.execute(sql):
        record = dict(row)
        try:
            record["themes"] = json.loads(record.get("themes_json") or "{}")
        except json.JSONDecodeError:
            record["themes"] = {}
        out.append(record)
    return out
