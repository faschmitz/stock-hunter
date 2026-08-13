"""Dashboard smoke tests: every page must render against real (seeded) data."""

from __future__ import annotations

from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "src" / "stock_hunter" / "dashboard" / "app.py"
VIEWS = ["ranking", "detail", "themes", "movers"]


def _clear_caches() -> None:
    from tests.helpers import clear_dashboard_caches

    clear_dashboard_caches()


def _point_at(cfg, monkeypatch) -> None:
    monkeypatch.setenv("STOCK_HUNTER_DATA_DIR", str(cfg.resolved_data_dir))
    _clear_caches()


def _view_script(view: str) -> str:
    return f"from stock_hunter.dashboard.views import {view}\n{view}.render()\n"


@pytest.fixture
def dashboard_env(seeded_db, monkeypatch):
    """Point the dashboard at the seeded database and give it a scan to display."""
    from stock_hunter import pipeline
    from stock_hunter.db import session

    with session(seeded_db.db_path) as conn:
        pipeline.run_scan(
            conn, seeded_db, skip_hype=True, skip_fundamentals=True,
            refresh_universe=False, collect=False,
        )
    _point_at(seeded_db, monkeypatch)
    yield seeded_db
    _clear_caches()


def test_navigation_builds(dashboard_env):
    """Guards the bug where all four pages shared the callable name `render`."""
    from streamlit.testing.v1 import AppTest

    test = AppTest.from_file(str(APP), default_timeout=60)
    test.run()
    assert not test.exception, [str(e) for e in test.exception]


@pytest.mark.parametrize("view", VIEWS)
def test_every_view_renders_without_exceptions(dashboard_env, view):
    from streamlit.testing.v1 import AppTest

    test = AppTest.from_string(_view_script(view), default_timeout=60)
    test.run()
    assert not test.exception, [str(e) for e in test.exception]


def test_ranking_view_shows_the_seeded_tickers(dashboard_env):
    from streamlit.testing.v1 import AppTest

    test = AppTest.from_string(_view_script("ranking"), default_timeout=60)
    test.run()
    assert not test.exception, [str(e) for e in test.exception]
    assert any("Daily ranking" in str(t.value) for t in test.title)
    assert any("tickers" in str(c.value) for c in test.caption)
    assert len(test.dataframe) >= 1


def test_detail_view_renders_a_pillar_breakdown(dashboard_env):
    from streamlit.testing.v1 import AppTest

    test = AppTest.from_string(_view_script("detail"), default_timeout=60)
    test.run()
    assert not test.exception, [str(e) for e in test.exception]
    assert any("Composite" in str(m.label) for m in test.metric)


@pytest.mark.parametrize("view", VIEWS)
def test_views_survive_an_empty_database(temp_config, monkeypatch, view):
    """A fresh install with no scans must show guidance, not a stack trace."""
    from streamlit.testing.v1 import AppTest

    from stock_hunter.db import init_db

    init_db(temp_config)
    _point_at(temp_config, monkeypatch)

    test = AppTest.from_string(_view_script(view), default_timeout=60)
    test.run()
    _clear_caches()

    assert not test.exception, [str(e) for e in test.exception]
    assert any("scan" in str(info.value).lower() for info in test.info)
