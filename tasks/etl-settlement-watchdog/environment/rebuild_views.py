"""Rebuild local materialized KPI summary table from warehouse tables."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import config
import db


def rebuild(db_path: Path | str | None = None, built_at: str | None = None) -> int:
    ts = built_at or config.current_now().isoformat()
    conn = db.connect(db_path)
    try:
        conn.execute("DELETE FROM kpi_daily_summary")
        conn.execute(
            """
            INSERT INTO kpi_daily_summary (date, gross_sales, ad_spend, net_contribution, built_at)
            SELECT
                s.date,
                s.gross_sales,
                COALESCE(a.spend, 0.0) AS ad_spend,
                ROUND(s.gross_sales * 0.42 - COALESCE(a.spend, 0.0), 2) AS net_contribution,
                ?
            FROM sales_daily s
            LEFT JOIN (
                SELECT date, SUM(spend) AS spend
                FROM ads_campaign_daily
                GROUP BY date
            ) a ON a.date = s.date
            ORDER BY s.date
            """,
            (ts,),
        )
        conn.commit()
        row = conn.execute("SELECT COUNT(*) FROM kpi_daily_summary").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


if __name__ == "__main__":
    rebuild()
