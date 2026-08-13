"""Synthetic data must be impossible to mistake for real market data."""

from __future__ import annotations

import pytest

from stock_hunter import demo
from stock_hunter.config import get_config
from stock_hunter.db import init_db, is_demo, session, upsert, utcnow


def test_seeding_flags_the_database_and_prefixes_every_ticker(temp_config):
    stats = demo.seed(temp_config)

    with session(temp_config.db_path, readonly=True) as conn:
        assert is_demo(conn)
        tickers = [r["ticker"] for r in conn.execute("SELECT ticker FROM tickers")]

    assert stats["tickers"] == len(demo.PROFILES)
    assert tickers, "expected synthetic tickers"
    assert all(t.startswith(demo.PREFIX) for t in tickers)


def test_synthetic_company_names_say_so(temp_config):
    demo.seed(temp_config)
    with session(temp_config.db_path, readonly=True) as conn:
        names = [r["name"] for r in conn.execute("SELECT name FROM tickers")]
    assert all("synthetic" in (n or "").lower() for n in names)


def test_seeding_refuses_to_contaminate_a_real_database(temp_config):
    """The guard that stops fabricated rows landing next to real holdings."""
    init_db(temp_config)
    now = utcnow()
    with session(temp_config.db_path) as conn:
        upsert(
            conn,
            "tickers",
            [{"ticker": "IONQ", "name": "IonQ, Inc.", "is_active": 1,
              "first_seen": now, "last_seen": now}],
            ["ticker"],
        )

    with pytest.raises(RuntimeError, match="real data"):
        demo.seed(temp_config)


def test_clear_removes_synthetic_rows_and_the_flag(temp_config):
    demo.seed(temp_config)
    demo.clear(temp_config)

    with session(temp_config.db_path, readonly=True) as conn:
        assert not is_demo(conn)
        remaining = conn.execute("SELECT COUNT(*) FROM tickers").fetchone()[0]
        scores = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]

    assert remaining == 0
    assert scores == 0


def test_a_real_database_is_not_flagged_as_demo(temp_config):
    init_db(temp_config)
    with session(temp_config.db_path, readonly=True) as conn:
        assert not is_demo(conn)


@pytest.mark.parametrize("view", ["ranking", "detail", "themes", "movers"])
def test_every_page_warns_when_showing_synthetic_data(temp_config, monkeypatch, view):
    """The failure this prevents: a fabricated ticker read as a real quote."""
    from streamlit.testing.v1 import AppTest

    from tests.helpers import clear_dashboard_caches

    demo.seed(temp_config)
    monkeypatch.setenv("STOCK_HUNTER_DATA_DIR", str(temp_config.resolved_data_dir))
    clear_dashboard_caches()

    test = AppTest.from_string(
        f"from stock_hunter.dashboard.views import {view}\n{view}.render()\n",
        default_timeout=60,
    )
    test.run()
    clear_dashboard_caches()
    get_config.cache_clear()

    assert not test.exception, [str(e) for e in test.exception]
    banners = " ".join(str(e.value) for e in test.error)
    assert "SINT" in banners.upper(), f"no synthetic-data warning on the {view} page"
    assert "DEMO-" in banners


def test_no_warning_appears_for_a_real_database(seeded_db, monkeypatch):
    """The banner must not cry wolf once real data is in place."""
    from streamlit.testing.v1 import AppTest

    from stock_hunter import pipeline
    from tests.helpers import clear_dashboard_caches

    with session(seeded_db.db_path) as conn:
        pipeline.run_scan(
            conn, seeded_db, skip_hype=True, skip_fundamentals=True,
            refresh_universe=False, collect=False,
        )
    monkeypatch.setenv("STOCK_HUNTER_DATA_DIR", str(seeded_db.resolved_data_dir))
    clear_dashboard_caches()

    test = AppTest.from_string(
        "from stock_hunter.dashboard.views import ranking\nranking.render()\n",
        default_timeout=60,
    )
    test.run()
    clear_dashboard_caches()
    get_config.cache_clear()

    assert not test.exception, [str(e) for e in test.exception]
    assert not [e for e in test.error if "SINT" in str(e.value).upper()]
