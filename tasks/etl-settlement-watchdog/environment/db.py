"""SQLite schema and run-logging utilities for Acme Retail Warehouse."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sales_daily (
    date TEXT PRIMARY KEY,
    orders INTEGER NOT NULL,
    gross_sales REAL NOT NULL,
    sessions INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ads_campaign_daily (
    date TEXT NOT NULL,
    ad_type TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    spend REAL NOT NULL,
    attributed_sales REAL NOT NULL,
    PRIMARY KEY (date, ad_type, campaign_id)
);

CREATE TABLE IF NOT EXISTS inventory_snapshots (
    snapshot_date TEXT NOT NULL,
    sku TEXT NOT NULL,
    available_qty INTEGER NOT NULL,
    PRIMARY KEY (snapshot_date, sku)
);

CREATE TABLE IF NOT EXISTS rank_snapshots (
    snapshot_date TEXT NOT NULL,
    sku TEXT NOT NULL,
    category_rank INTEGER NOT NULL,
    PRIMARY KEY (snapshot_date, sku)
);

CREATE TABLE IF NOT EXISTS returns_daily (
    date TEXT NOT NULL,
    sku TEXT NOT NULL,
    units INTEGER NOT NULL,
    PRIMARY KEY (date, sku)
);

CREATE TABLE IF NOT EXISTS settlements_daily (
    date TEXT PRIMARY KEY,
    net_proceeds REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS amc_attribution (
    snapshot_date TEXT PRIMARY KEY,
    multi_touch_orders INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS kpi_daily_summary (
    date TEXT PRIMARY KEY,
    gross_sales REAL NOT NULL,
    ad_spend REAL NOT NULL,
    net_contribution REAL NOT NULL,
    built_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset TEXT NOT NULL,
    status TEXT NOT NULL,
    rows INTEGER DEFAULT 0,
    window_start TEXT,
    window_end TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    detail TEXT
);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    target = Path(db_path) if db_path is not None else config.DB_PATH
    conn = sqlite3.connect(str(target))
    conn.executescript(SCHEMA)
    return conn


def start_run(
    conn: sqlite3.Connection,
    dataset: str,
    started_at: str,
    window_start: str | None = None,
    window_end: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO collection_runs (dataset, status, rows, window_start, window_end, started_at) "
        "VALUES (?, 'started', 0, ?, ?, ?)",
        (dataset, window_start, window_end, started_at),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    finished_at: str,
    rows: int = 0,
    detail: str | None = None,
) -> None:
    conn.execute(
        "UPDATE collection_runs SET status = ?, rows = ?, finished_at = ?, detail = ? WHERE id = ?",
        (status, rows, finished_at, detail, run_id),
    )
    conn.commit()


def log_run(
    conn: sqlite3.Connection,
    dataset: str,
    status: str,
    ts: str,
    rows: int = 0,
    window_start: str | None = None,
    window_end: str | None = None,
    detail: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO collection_runs "
        "(dataset, status, rows, window_start, window_end, started_at, finished_at, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (dataset, status, rows, window_start, window_end, ts, ts, detail),
    )
    conn.commit()
    return int(cur.lastrowid)
