"""X publisher: composition, length budget, and the guards that prevent bad posts."""

from __future__ import annotations

import json

import pytest

from stock_hunter.db import session, upsert
from stock_hunter.publisher import x_poster


@pytest.fixture
def scored_db(seeded_db):
    """A database with a finished scan, ready to publish."""
    from stock_hunter import pipeline

    with session(seeded_db.db_path) as conn:
        pipeline.run_scan(
            conn, seeded_db, skip_hype=True, skip_fundamentals=True,
            refresh_universe=False, collect=False,
        )
    return seeded_db


def test_compose_fits_the_character_budget(scored_db):
    with session(scored_db.db_path, readonly=True) as conn:
        scan_date, picks = x_poster.fetch_picks(conn, 5)
    content = x_poster.compose(scan_date, picks, scored_db)

    assert len(content) <= x_poster.MAX_CHARS
    assert scan_date in content
    assert scored_db.posting.disclaimer in content
    assert "$STRONG" in content


def test_compose_drops_picks_rather_than_overflowing(scored_db):
    """Long tickers and theme labels must not push the post past 280 characters."""
    picks = [
        {"ticker": f"LONGTICK{i}", "composite": 90.0 - i,
         "themes_json": json.dumps({"ml_infra": 4.0})}
        for i in range(12)
    ]
    content = x_poster.compose("2026-08-06", picks, scored_db)
    assert len(content) <= x_poster.MAX_CHARS
    assert scored_db.posting.disclaimer in content


def test_theme_label_uses_the_strongest_theme(scored_db):
    picks = [{"ticker": "ABCD", "composite": 91.0,
              "themes_json": json.dumps({"ai": 2.0, "quantum": 7.0})}]
    assert "[quantum]" in x_poster.compose("2026-08-06", picks, scored_db)


def test_dry_run_does_not_record_a_live_post(scored_db):
    with session(scored_db.db_path) as conn:
        outcome = x_poster.publish(conn, scored_db, dry_run=True)
        live = conn.execute("SELECT COUNT(*) FROM posts WHERE dry_run = 0").fetchone()[0]

    assert outcome.status == "dry-run"
    assert outcome.content
    assert live == 0


def test_a_scan_date_is_never_published_twice(scored_db):
    with session(scored_db.db_path) as conn:
        scan_date, _ = x_poster.fetch_picks(conn, 5)
        upsert(
            conn,
            "posts",
            [{
                "posted_at": "2026-08-06T22:00:00+00:00",
                "scan_date": scan_date,
                "tweet_id": "1",
                "content": "already sent",
                "content_hash": "deadbeef",
                "dry_run": 0,
            }],
            ["content_hash"],
        )
        outcome = x_poster.publish(conn, scored_db, dry_run=False)

    assert outcome.status == "skipped"
    assert "Already posted" in outcome.message


def test_stale_scans_are_not_published(scored_db):
    with session(scored_db.db_path) as conn:
        conn.execute("UPDATE scores SET date = '2020-01-02'")
        conn.commit()
        outcome = x_poster.publish(conn, scored_db, dry_run=False)

    assert outcome.status == "skipped"
    assert "days old" in outcome.message


def test_publishing_without_a_scan_is_a_skip_not_a_crash(temp_config):
    from stock_hunter.db import init_db

    init_db(temp_config)
    with session(temp_config.db_path) as conn:
        outcome = x_poster.publish(conn, temp_config, dry_run=True)

    assert outcome.status == "skipped"
    assert "scan" in outcome.message.lower()


def test_missing_credentials_surface_as_an_error_not_an_exception(scored_db):
    """The cron job must survive a credential problem and still keep the scan."""
    with session(scored_db.db_path) as conn:
        outcome = x_poster.publish(conn, scored_db, dry_run=False)

    assert outcome.status == "error"
    assert "credential" in outcome.message.lower()
