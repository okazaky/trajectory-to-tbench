"""Seed realistic post-outage warehouse.sqlite and .api_state.json, then removed at build time."""

from __future__ import annotations

import json
from datetime import date, timedelta

import collect
import config
import db
import rebuild_views
from api_client import MarketplaceClient


def run_simulated_daily(conn, run_day: date, state_path, skip_ads: bool = False) -> None:
    ts = f"{run_day.isoformat()}T10:42:00+09:00"
    client = MarketplaceClient(as_of=run_day, state_path=state_path)
    sales_days = [run_day - timedelta(days=d) for d in (3, 2, 1)]
    rows_s = collect.collect_sales_traffic(conn, client, sales_days, ts)
    db.log_run(conn, "sales_traffic", "ok", ts, rows=rows_s)
    rows_r = collect.collect_returns(conn, client, days=14)
    db.log_run(conn, "returns", "ok", ts, rows=rows_r)
    rows_st = collect.collect_settlements(conn, client, days=30)
    db.log_run(conn, "settlements", "ok", ts, rows=rows_st)
    rows_i = collect.collect_inventory(conn, client)
    db.log_run(conn, "inventory", "ok", ts, rows=rows_i)
    rows_rk = collect.collect_catalog_ranks(conn, client)
    db.log_run(conn, "catalog_ranks", "ok", ts, rows=rows_rk)
    if skip_ads:
        db.log_run(conn, "ads", "error", ts, detail="Ads OAuth refresh token expired")
    else:
        rows_a = collect.collect_ads(conn, client, days=14)
        db.log_run(conn, "ads", "ok", ts, rows=rows_a)
    rows_m = collect.collect_amc(conn, client)
    db.log_run(conn, "amc", "ok", ts, rows=rows_m)


def seed() -> None:
    for p in (config.DB_PATH, config.FAULT_STATE_PATH, config.EXTERNAL_SYNC_LOG):
        if p.exists():
            p.unlink()

    conn = db.connect(config.DB_PATH)
    tmp_state = config.APP_DIR / ".seed_tmp_state.json"
    try:
        # Phase 1: Initial healthy period 2026-09-12 .. 2026-09-18
        d = date(2026, 9, 12)
        while d <= date(2026, 9, 18):
            run_simulated_daily(conn, d, tmp_state, skip_ads=False)
            d += timedelta(days=1)

        # Phase 2: Ads-only outage 2026-09-19 .. 2026-10-15 while sales/snapshots stayed healthy.
        # On 2026-10-16 ads resumed (14d lookback = 2026-10-02..10-15), leaving:
        # - 2026-09-05..2026-09-28 (>60d old on Nov 28 -> outside 60d SB retention limit!)
        # - 2026-09-29..2026-10-01 (58..60d old on Nov 28 -> inside 60d SB retention limit, unsettled!)
        d = date(2026, 9, 19)
        while d <= date(2026, 10, 15):
            run_simulated_daily(conn, d, tmp_state, skip_ads=True)
            d += timedelta(days=1)

        # Phase 3: Healthy daily runs 2026-10-16 .. 2026-11-18
        d = date(2026, 10, 16)
        while d <= date(2026, 11, 18):
            run_simulated_daily(conn, d, tmp_state, skip_ads=False)
            d += timedelta(days=1)

        # Phase 4: Full outage 2026-11-19 .. 2026-11-26
        outage_d = date(2026, 11, 19)
        while outage_d <= date(2026, 11, 26):
            ts_err = f"{outage_d.isoformat()}T10:40:15+09:00"
            db.log_run(conn, "sales_traffic", "error", ts_err, detail="OAuth access token has expired")
            db.log_run(conn, "ads", "error", ts_err, detail="OAuth access token has expired")
            outage_d += timedelta(days=1)

        # Phase 5: Single successful daily run on 2026-11-27 masks earlier holes!
        run_simulated_daily(conn, date(2026, 11, 27), tmp_state, skip_ads=False)

        # Phase 6: Today 2026-11-28 10:40 daily failed mid-flight + returns hit 3 strikes today
        db.log_run(conn, "sales_traffic", "error", "2026-11-28T10:40:12+09:00", detail="Connection reset by peer")
        db.log_run(conn, "returns", "error", "2026-11-28T10:40:30+09:00", detail="HTTP 403: returns scope revoked")
        db.start_run(conn, "returns", started_at="2026-11-28T12:30:05+09:00")
        db.log_run(conn, "returns", "error", "2026-11-28T13:10:09+09:00", detail="HTTP 403: returns scope revoked")

        rebuild_views.rebuild(config.DB_PATH, built_at="2026-11-27T10:45:00+09:00")
    finally:
        conn.close()
        if tmp_state.exists():
            tmp_state.unlink()

    config.FAULT_STATE_PATH.write_text(
        json.dumps(
            {
                "transient_drops": {"sales_traffic:2026-11-23": 1},
                "permanent_errors": {"returns": "HTTP 403: returns scope revoked"},
                "call_log": [],
                "elapsed_sec": 0,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    seed()
