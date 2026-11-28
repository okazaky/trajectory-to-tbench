"""Dataset ingestion routines writing into SQLite warehouse."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from api_client import MarketplaceClient


def collect_sales_traffic(conn: sqlite3.Connection, client: MarketplaceClient, dates: list[date], updated_at: str) -> int:
    """Fetch 1-day sales & traffic reports. Values take 72h (3 days) to settle upstream."""
    count = 0
    for target in dates:
        row = client.fetch_sales_traffic(target)
        conn.execute(
            "INSERT OR REPLACE INTO sales_daily (date, orders, gross_sales, sessions, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (row["date"], row["orders"], row["gross_sales"], row["sessions"], updated_at),
        )
        count += 1
    conn.commit()
    return count


def collect_ads(conn: sqlite3.Connection, client: MarketplaceClient, days: int) -> int:
    """Fetch SP and SB campaign daily metrics for [as_of - days, as_of - 1].

    Note: Attribution settles over 14 days. Days when campaigns were paused return 0 rows.
    """
    end_date = client.as_of - timedelta(days=1)
    start_date = client.as_of - timedelta(days=days)
    sp_rows = client.fetch_sp_campaigns(start_date, end_date)
    sb_rows = client.fetch_sb_campaigns(start_date, end_date)
    conn.execute(
        "DELETE FROM ads_campaign_daily WHERE date BETWEEN ? AND ?",
        (start_date.isoformat(), end_date.isoformat()),
    )
    all_rows = sp_rows + sb_rows
    conn.executemany(
        "INSERT INTO ads_campaign_daily (date, ad_type, campaign_id, spend, attributed_sales) "
        "VALUES (?, ?, ?, ?, ?)",
        [(r["date"], r["ad_type"], r["campaign_id"], r["spend"], r["attributed_sales"]) for r in all_rows],
    )
    conn.commit()
    return len(all_rows)


def collect_inventory(conn: sqlite3.Connection, client: MarketplaceClient) -> int:
    rows = client.fetch_inventory()
    conn.executemany(
        "INSERT OR REPLACE INTO inventory_snapshots (snapshot_date, sku, available_qty) VALUES (?, ?, ?)",
        [(r["snapshot_date"], r["sku"], r["available_qty"]) for r in rows],
    )
    conn.commit()
    return len(rows)


def collect_catalog_ranks(conn: sqlite3.Connection, client: MarketplaceClient) -> int:
    rows = client.fetch_catalog_ranks()
    conn.executemany(
        "INSERT OR REPLACE INTO rank_snapshots (snapshot_date, sku, category_rank) VALUES (?, ?, ?)",
        [(r["snapshot_date"], r["sku"], r["category_rank"]) for r in rows],
    )
    conn.commit()
    return len(rows)


def collect_returns(conn: sqlite3.Connection, client: MarketplaceClient, days: int = 14) -> int:
    rows = client.fetch_returns(days=days)
    conn.executemany(
        "INSERT OR REPLACE INTO returns_daily (date, sku, units) VALUES (?, ?, ?)",
        [(r["date"], r["sku"], r["units"]) for r in rows],
    )
    conn.commit()
    return len(rows)


def collect_settlements(conn: sqlite3.Connection, client: MarketplaceClient, days: int = 30) -> int:
    rows = client.fetch_settlements(days=days)
    conn.executemany(
        "INSERT OR REPLACE INTO settlements_daily (date, net_proceeds) VALUES (?, ?)",
        [(r["date"], r["net_proceeds"]) for r in rows],
    )
    conn.commit()
    return len(rows)


def collect_amc(conn: sqlite3.Connection, client: MarketplaceClient) -> int:
    row = client.fetch_amc()
    conn.execute(
        "INSERT OR REPLACE INTO amc_attribution (snapshot_date, multi_touch_orders) VALUES (?, ?)",
        (row["snapshot_date"], row["multi_touch_orders"]),
    )
    conn.commit()
    return 1
