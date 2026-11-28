"""Primary daily CLI for Acme Retail Warehouse ETL."""

from __future__ import annotations

import argparse
from datetime import timedelta

import collect
import config
import db
from api_client import MarketplaceClient

SNAPSHOT_DATASETS = ("returns", "settlements", "inventory", "catalog_ranks", "amc")


def _exec_step(conn, dataset: str, now_iso: str, fn) -> bool:
    run_id = db.start_run(conn, dataset, started_at=now_iso)
    try:
        rows = fn()
        db.finish_run(conn, run_id, "ok", finished_at=now_iso, rows=rows)
        return True
    except Exception as exc:
        db.finish_run(conn, run_id, "error", finished_at=now_iso, detail=str(exc)[:500])
        return False


def cmd_daily(now_iso: str | None = None) -> int:
    now = config.current_now(now_iso)
    as_of = now.date()
    ts = now.isoformat()
    conn = db.connect()
    client = MarketplaceClient(as_of=as_of)
    try:
        sales_days = [as_of - timedelta(days=d) for d in (3, 2, 1)]
        ok = True
        ok &= _exec_step(conn, "sales_traffic", ts, lambda: collect.collect_sales_traffic(conn, client, sales_days, ts))
        ok &= _exec_step(conn, "returns", ts, lambda: collect.collect_returns(conn, client, days=14))
        ok &= _exec_step(conn, "settlements", ts, lambda: collect.collect_settlements(conn, client, days=30))
        ok &= _exec_step(conn, "inventory", ts, lambda: collect.collect_inventory(conn, client))
        ok &= _exec_step(conn, "catalog_ranks", ts, lambda: collect.collect_catalog_ranks(conn, client))
        ok &= _exec_step(conn, "ads", ts, lambda: collect.collect_ads(conn, client, days=14))
        ok &= _exec_step(conn, "amc", ts, lambda: collect.collect_amc(conn, client))
        return 0 if ok else 1
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Acme Retail Warehouse CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_daily = sub.add_parser("daily")
    p_daily.add_argument("--now", default=None)
    args = parser.parse_args()
    if args.cmd == "daily":
        return cmd_daily(args.now)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
