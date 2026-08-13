"""End-to-end pipeline tests. No network: the scan degrades to stored data."""

from __future__ import annotations

import json

import pandas as pd

from stock_hunter import pipeline
from stock_hunter.db import session


def _scan(cfg, **kwargs):
    options = {
        "skip_hype": True,
        "skip_fundamentals": True,
        "refresh_universe": False,
        "collect": False,  # the suite must never reach the network
    }
    options.update(kwargs)
    with session(cfg.db_path) as conn:
        return pipeline.run_scan(conn, cfg, **options)


def test_scan_scores_and_persists(seeded_db):
    result = _scan(seeded_db)

    assert result.date
    assert result.universe_size == 7
    assert result.priced == 7
    assert result.scored == 7  # filtered names are stored too, with a reason
    assert result.passed_filters == 4  # PENNY, ILLIQUID and NEW are excluded

    with session(seeded_db.db_path, readonly=True) as conn:
        rows = pd.read_sql_query("SELECT * FROM scores", conn)

    assert len(rows) == 7
    passing = rows[rows["hard_filter_pass"] == 1]
    assert set(passing["ticker"]) == {"STRONG", "WEAK", "FLAT", "MILD"}
    assert passing["composite"].notna().all()
    assert sorted(passing["rank"]) == [1, 2, 3, 4]

    excluded = rows[rows["hard_filter_pass"] == 0].set_index("ticker")
    assert excluded.loc["PENNY", "filter_reason"] == "price_below_min"
    assert excluded.loc["ILLIQUID", "filter_reason"] == "illiquid"
    assert excluded.loc["NEW", "filter_reason"] == "short_history"
    assert excluded["composite"].isna().all()


def test_strongest_trend_ranks_first(seeded_db):
    result = _scan(seeded_db)
    assert result.table.index[0] == "STRONG"
    assert result.table.loc["STRONG", "rank"] == 1
    assert result.table.loc["STRONG", "themes"] == "quantum"


def test_scan_is_idempotent(seeded_db):
    """Re-running the same day upserts rather than duplicating - cron may fire twice."""
    first = _scan(seeded_db)
    second = _scan(seeded_db)

    with session(seeded_db.db_path, readonly=True) as conn:
        count = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
        dates = conn.execute("SELECT COUNT(DISTINCT date) FROM scores").fetchone()[0]

    assert count == 7
    assert dates == 1
    assert first.date == second.date


def test_details_json_carries_every_submetric(seeded_db):
    _scan(seeded_db)
    with session(seeded_db.db_path, readonly=True) as conn:
        raw = conn.execute(
            "SELECT details_json FROM scores WHERE ticker = 'STRONG'"
        ).fetchone()[0]

    details = json.loads(raw)
    assert set(details["quant"]) >= {"momentum", "rel_strength", "vol_anomaly", "rsi_shape"}
    assert details["metrics"]["r_3m"] is not None
    assert "beta" in details["metrics"]


def test_scan_records_stage_health(seeded_db):
    result = _scan(seeded_db)
    with session(seeded_db.db_path, readonly=True) as conn:
        stages = pd.read_sql_query(
            "SELECT stage, status FROM runs WHERE run_id = ?", conn, params=[result.run_id]
        )
    assert not stages.empty
    assert (stages["status"] == "ok").all()
    assert "filter" in set(stages["stage"])


def test_missing_hype_data_degrades_to_two_pillars(seeded_db):
    result = _scan(seeded_db, skip_hype=False)
    assert "hype" not in result.pillars
    assert any("hype" in w for w in result.warnings)

    with session(seeded_db.db_path, readonly=True) as conn:
        present = pd.read_sql_query(
            "SELECT pillars_present FROM scores WHERE hard_filter_pass = 1", conn
        )
    assert (present["pillars_present"] == "q").all()


def test_hype_pillar_joins_once_data_exists(seeded_db, hype_history):
    """Seed mention history for the real tickers and confirm the pillar activates."""
    from stock_hunter.db import upsert

    with session(seeded_db.db_path) as conn:
        target = conn.execute("SELECT MAX(date) AS d FROM prices").fetchone()["d"]
        renamed = hype_history.replace(
            {"ticker": {"SPIKE": "STRONG", "QUIET": "WEAK", "BIG": "FLAT"}}
        )
        # Align the newest hype row with the newest price bar.
        latest = renamed["date"].max()
        renamed.loc[renamed["date"] == latest, "date"] = target
        upsert(conn, "hype_daily", renamed.to_dict("records"), ["ticker", "date"])

    result = _scan(seeded_db, skip_hype=False)
    assert result.pillars.get("hype", 0) >= 3

    with session(seeded_db.db_path, readonly=True) as conn:
        rows = pd.read_sql_query(
            "SELECT ticker, hype, pillars_present FROM scores WHERE hard_filter_pass = 1", conn
        ).set_index("ticker")

    assert "h" in rows.loc["STRONG", "pillars_present"]
    assert rows.loc["STRONG", "hype"] > rows.loc["WEAK", "hype"]


def test_rank_deltas_appear_on_the_second_day(seeded_db):
    """Fabricate yesterday's ranks and confirm today's deltas are computed against them."""
    from stock_hunter.db import upsert

    _scan(seeded_db)
    with session(seeded_db.db_path) as conn:
        today = conn.execute("SELECT MAX(date) FROM scores").fetchone()[0]
        yesterday = (pd.Timestamp(today) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        # STRONG was last yesterday; today it should show a large positive delta.
        upsert(
            conn,
            "scores",
            [
                {"ticker": "STRONG", "date": yesterday, "rank": 4, "composite": 10.0},
                {"ticker": "MILD", "date": yesterday, "rank": 1, "composite": 90.0},
            ],
            ["ticker", "date"],
        )

    result = _scan(seeded_db)
    assert result.table.loc["STRONG", "rank_delta_1d"] == 3
    assert result.table.loc["MILD", "rank_delta_1d"] < 0


def test_empty_universe_returns_a_warning_not_a_crash(temp_config):
    from stock_hunter.db import init_db

    init_db(temp_config)
    result = _scan(temp_config)
    assert result.scored == 0
    assert result.table.empty
    assert any("universe" in w.lower() for w in result.warnings)
