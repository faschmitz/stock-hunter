"""SQLite persistence: schema, connection factory, upsert helpers, run logging."""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)

SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tickers (
        ticker             TEXT PRIMARY KEY,
        name               TEXT,
        exchange           TEXT,
        sector             TEXT,
        industry           TEXT,
        market_cap         REAL,
        price              REAL,
        themes_json        TEXT,
        description        TEXT,
        is_active          INTEGER NOT NULL DEFAULT 1,
        first_seen         TEXT,
        last_seen          TEXT,
        profile_updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prices (
        ticker    TEXT NOT NULL,
        date      TEXT NOT NULL,
        open      REAL,
        high      REAL,
        low       REAL,
        close     REAL,
        adj_close REAL,
        volume    REAL,
        PRIMARY KEY (ticker, date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamentals (
        ticker           TEXT NOT NULL,
        as_of            TEXT NOT NULL,
        revenue_ttm      REAL,
        rev_growth_yoy   REAL,
        gross_margin     REAL,
        cash             REAL,
        quarterly_burn   REAL,
        runway_q         REAL,
        shares_out       REAL,
        dilution_yoy     REAL,
        debt_to_assets   REAL,
        insider_net_6m   REAL,
        source           TEXT,
        updated_at       TEXT,
        PRIMARY KEY (ticker, as_of)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hype_daily (
        ticker             TEXT NOT NULL,
        date               TEXT NOT NULL,
        reddit_mentions    REAL,
        reddit_sent        REAL,
        st_msgs            REAL,
        st_bull_ratio      REAL,
        news_count         REAL,
        trends_val         REAL,
        short_interest_pct REAL,
        days_to_cover      REAL,
        PRIMARY KEY (ticker, date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scores (
        ticker           TEXT NOT NULL,
        date             TEXT NOT NULL,
        hype             REAL,
        fundamental      REAL,
        quant            REAL,
        composite        REAL,
        rank             INTEGER,
        rank_delta_1d    INTEGER,
        rank_delta_5d    INTEGER,
        pillars_present  TEXT,
        hard_filter_pass INTEGER NOT NULL DEFAULT 1,
        filter_reason    TEXT,
        details_json     TEXT,
        PRIMARY KEY (ticker, date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        ticker TEXT NOT NULL,
        date   TEXT NOT NULL,
        type   TEXT NOT NULL,
        title  TEXT,
        url    TEXT,
        PRIMARY KEY (ticker, date, type, url)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS posts (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        posted_at    TEXT NOT NULL,
        scan_date    TEXT,
        tweet_id     TEXT,
        content      TEXT NOT NULL,
        content_hash TEXT NOT NULL UNIQUE,
        dry_run      INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id      TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        stage       TEXT NOT NULL,
        source      TEXT,
        status      TEXT NOT NULL,
        message     TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_scores_date_composite ON scores (date, composite DESC)",
    "CREATE INDEX IF NOT EXISTS idx_prices_ticker_date ON prices (ticker, date)",
    "CREATE INDEX IF NOT EXISTS idx_runs_run_id ON runs (run_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_ticker_date ON events (ticker, date)",
)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(db_path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    """Open the database, enabling WAL when the filesystem supports it."""
    path = db_path or get_config().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if readonly and path.exists():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    if not readonly:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            # drvfs/9p mounts (e.g. /mnt/c) do not support WAL locking.
            log.warning("WAL unavailable at %s; falling back to the default journal", path)
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def session(db_path: Path | None = None, *, readonly: bool = False):
    conn = connect(db_path, readonly=readonly)
    try:
        yield conn
        if not readonly:
            conn.commit()
    except Exception:
        if not readonly:
            conn.rollback()
        raise
    finally:
        conn.close()


# Columns added after the first release; applied to databases created before them.
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("hype_daily", "days_to_cover", "REAL"),
)


def init_db(cfg: AppConfig | None = None) -> Path:
    cfg = cfg or get_config()
    cfg.ensure_dirs()
    with session(cfg.db_path) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        for table, column, coltype in MIGRATIONS:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
                log.info("migrated %s: added %s", table, column)
    return cfg.db_path


def upsert(
    conn: sqlite3.Connection,
    table: str,
    rows: Sequence[dict[str, Any]],
    conflict_cols: Sequence[str],
) -> int:
    """Insert rows, updating non-key columns on conflict. Uses the first row's keys."""
    rows = [r for r in rows if r]
    if not rows:
        return 0
    cols = list(rows[0].keys())
    placeholders = ", ".join("?" for _ in cols)
    updatable = [c for c in cols if c not in conflict_cols]
    if updatable:
        action = "DO UPDATE SET " + ", ".join(f"{c}=excluded.{c}" for c in updatable)
    else:
        action = "DO NOTHING"
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({', '.join(conflict_cols)}) {action}"
    )
    payload = [tuple(row.get(c) for c in cols) for row in rows]
    conn.executemany(sql, payload)
    return len(payload)


class RunLogger:
    """Records per-stage outcomes so a scan's health is auditable after the fact."""

    def __init__(self, conn: sqlite3.Connection, run_id: str | None = None):
        self.conn = conn
        self.run_id = run_id or uuid.uuid4().hex[:12]

    def record(
        self,
        stage: str,
        status: str,
        *,
        source: str | None = None,
        message: str | None = None,
        started_at: str | None = None,
    ) -> None:
        now = utcnow()
        self.conn.execute(
            "INSERT INTO runs (run_id, started_at, finished_at, stage, source, status, message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.run_id, started_at or now, now, stage, source, status, message),
        )
        self.conn.commit()

    @contextmanager
    def stage(self, stage: str, source: str | None = None):
        started = utcnow()
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - a failed source must not kill the scan
            self.record(stage, "error", source=source, message=str(exc)[:500], started_at=started)
            raise
        else:
            self.record(stage, "ok", source=source, started_at=started)

    def summary(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT stage, source, status, message FROM runs WHERE run_id = ? ORDER BY id",
                (self.run_id,),
            )
        )


DEMO_FLAG = "demo_data"


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:  # database predates the meta table
        return None
    return row["value"] if row else None


def is_demo(conn: sqlite3.Connection) -> bool:
    """True when this database holds synthetic fixtures rather than market data."""
    return get_meta(conn, DEMO_FLAG) == "1"


def latest_scan_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(date) AS d FROM scores").fetchone()
    return row["d"] if row and row["d"] else None


def known_tickers(conn: sqlite3.Connection, *, active_only: bool = True) -> list[str]:
    sql = "SELECT ticker FROM tickers"
    if active_only:
        sql += " WHERE is_active = 1"
    return [r["ticker"] for r in conn.execute(sql)]


def last_price_dates(
    conn: sqlite3.Connection, tickers: Iterable[str] | None = None
) -> dict[str, str]:
    """Latest stored bar per ticker, so price pulls can be incremental."""
    rows = conn.execute("SELECT ticker, MAX(date) AS d FROM prices GROUP BY ticker")
    result = {r["ticker"]: r["d"] for r in rows if r["d"]}
    if tickers is not None:
        wanted = set(tickers)
        result = {k: v for k, v in result.items() if k in wanted}
    return result
