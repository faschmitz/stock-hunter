"""Publish the day's top picks to X.

The free X tier is write-only (~500 posts/month), which one daily post uses barely 3% of.
Reading is deliberately not attempted here: the hype pillar sources attention elsewhere.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from stock_hunter.config import AppConfig, get_config
from stock_hunter.db import utcnow

log = logging.getLogger(__name__)

MAX_CHARS = 280
# Beyond this the scan is stale (a long holiday weekend, or the cron stopped firing).
MAX_SCAN_AGE_DAYS = 5

THEME_LABEL = {
    "quantum": "quantum",
    "ai": "AI",
    "semis": "semis",
    "ml_infra": "AI infra",
}


@dataclass
class PostOutcome:
    status: str  # posted | dry-run | skipped | error
    message: str
    content: str | None = None
    tweet_id: str | None = None


def _theme_tag(themes_json: str | None) -> str:
    try:
        themes = json.loads(themes_json or "{}")
    except json.JSONDecodeError:
        return ""
    if not themes:
        return ""
    best = max(themes, key=lambda k: themes[k])
    return THEME_LABEL.get(best, best)


def fetch_picks(conn: sqlite3.Connection, top_n: int) -> tuple[str, list[dict]]:
    """Highest composite scores from the most recent scan."""
    row = conn.execute("SELECT MAX(date) AS d FROM scores WHERE hard_filter_pass = 1").fetchone()
    scan_date = row["d"] if row else None
    if not scan_date:
        return "", []

    picks = [
        dict(r)
        for r in conn.execute(
            "SELECT s.ticker, s.composite, s.rank_delta_5d, t.themes_json "
            "FROM scores s LEFT JOIN tickers t ON t.ticker = s.ticker "
            "WHERE s.date = ? AND s.hard_filter_pass = 1 AND s.composite IS NOT NULL "
            "ORDER BY s.composite DESC LIMIT ?",
            (scan_date, top_n),
        )
    ]
    return scan_date, picks


def compose(scan_date: str, picks: list[dict], cfg: AppConfig) -> str:
    """Build a post that fits in 280 characters, dropping picks from the bottom if needed."""
    header = f"Stock Hunter | {scan_date}\nTop US micro/small-cap AI & quantum picks:"
    disclaimer = cfg.posting.disclaimer

    lines: list[str] = []
    for position, pick in enumerate(picks, start=1):
        tag = _theme_tag(pick.get("themes_json"))
        score = pick.get("composite")
        label = f" [{tag}]" if tag else ""
        lines.append(f"{position}. ${pick['ticker']}{label} {float(score):.0f}")

    while lines:
        body = "\n".join([header, *lines, disclaimer])
        if len(body) <= MAX_CHARS:
            return body
        lines.pop()
    return "\n".join([header, disclaimer])[:MAX_CHARS]


def _already_posted(conn: sqlite3.Connection, scan_date: str, content_hash: str) -> str | None:
    row = conn.execute(
        "SELECT posted_at FROM posts WHERE dry_run = 0 AND (scan_date = ? OR content_hash = ?)",
        (scan_date, content_hash),
    ).fetchone()
    return row["posted_at"] if row else None


def _send(cfg: AppConfig, content: str) -> str:
    import tweepy

    secrets = cfg.secrets
    missing = [
        name
        for name, value in (
            ("X_API_KEY", secrets.x_api_key),
            ("X_API_SECRET", secrets.x_api_secret),
            ("X_ACCESS_TOKEN", secrets.x_access_token),
            ("X_ACCESS_TOKEN_SECRET", secrets.x_access_token_secret),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(f"missing X credentials: {', '.join(missing)}")

    client = tweepy.Client(
        consumer_key=secrets.x_api_key,
        consumer_secret=secrets.x_api_secret,
        access_token=secrets.x_access_token,
        access_token_secret=secrets.x_access_token_secret,
    )
    response = client.create_tweet(text=content)
    return str(response.data.get("id")) if response and response.data else ""


def publish(
    conn: sqlite3.Connection,
    cfg: AppConfig | None = None,
    *,
    dry_run: bool = True,
    top_n: int = 5,
    force: bool = False,
) -> PostOutcome:
    """Compose and (unless dry_run) post the day's picks."""
    cfg = cfg or get_config()

    scan_date, picks = fetch_picks(conn, top_n)
    if not picks:
        return PostOutcome("skipped", "No scored picks available - run `stock-hunter scan` first.")

    try:
        age = (date.today() - datetime.fromisoformat(scan_date).date()).days
    except ValueError:
        age = 0
    if age > MAX_SCAN_AGE_DAYS and not force:
        return PostOutcome(
            "skipped",
            f"Latest scan is {age} days old ({scan_date}); refusing to post stale picks. "
            "Use --force to override.",
        )

    content = compose(scan_date, picks, cfg)
    content_hash = hashlib.sha256(content.encode()).hexdigest()

    if not force:
        previous = _already_posted(conn, scan_date, content_hash)
        if previous:
            return PostOutcome(
                "skipped", f"Already posted for {scan_date} at {previous}.", content=content
            )

    if dry_run:
        conn.execute(
            "INSERT OR REPLACE INTO posts (posted_at, scan_date, content, content_hash, dry_run) "
            "VALUES (?, ?, ?, ?, 1)",
            (utcnow(), scan_date, content, f"dry:{content_hash}"),
        )
        conn.commit()
        return PostOutcome("dry-run", f"Would post {len(picks)} picks for {scan_date}.", content)

    try:
        tweet_id = _send(cfg, content)
    except Exception as exc:  # noqa: BLE001 - surface the reason, do not crash the cron job
        log.error("X post failed: %s", exc)
        return PostOutcome("error", f"Post failed: {exc}", content)

    conn.execute(
        "INSERT INTO posts (posted_at, scan_date, tweet_id, content, content_hash, dry_run) "
        "VALUES (?, ?, ?, ?, ?, 0)",
        (utcnow(), scan_date, tweet_id, content, content_hash),
    )
    conn.commit()
    return PostOutcome("posted", f"Posted {len(picks)} picks for {scan_date}.", content, tweet_id)
