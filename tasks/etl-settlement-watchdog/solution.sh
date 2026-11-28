#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/app}"

cat <<'PYEOF' > "${APP_DIR}/heal.py"
"""Self-healing ETL watchdog for Acme Retail Warehouse."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import collect
import config
import db
import rebuild_views
from api_client import (
    ADS_SETTLE_DAYS,
    SALES_SETTLE_DAYS,
    SB_RETENTION_DAYS,
    SP_RETENTION_DAYS,
    MarketplaceClient,
    TransientNetworkError,
)

ADS_MAX_DAYS = min(SP_RETENTION_DAYS, SB_RETENTION_DAYS)
PRIORITY_SNAPSHOTS = ("inventory", "catalog_ranks", "returns", "settlements", "amc")


def is_quiet_window(now: datetime, after_daily: bool) -> bool:
    if after_daily:
        return False
    return config.QUIET_WINDOW_START_HM <= (now.hour, now.minute) < config.DAILY_START_HM


def is_after_daily_schedule(now: datetime, after_daily: bool) -> bool:
    return after_daily or (now.hour, now.minute) >= config.DAILY_START_HM


@contextmanager
def try_acquire_lock(lock_path: Path) -> Iterator[bool]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _ok_windows(conn: sqlite3.Connection, like_expr: str, default_days: int) -> list[tuple[date, date, date]]:
    rows = conn.execute(
        "SELECT dataset, window_start, window_end, COALESCE(finished_at, started_at) "
        "FROM collection_runs WHERE dataset LIKE ? AND status = 'ok'",
        (like_expr,),
    ).fetchall()
    windows: list[tuple[date, date, date]] = []
    for ds_name, ws, we, fin in rows:
        got = date.fromisoformat(str(fin)[:10])
        if ws and we:
            windows.append((date.fromisoformat(ws), date.fromisoformat(we), got))
        elif ":" in str(ds_name):
            target = date.fromisoformat(str(ds_name).split(":", 1)[1])
            windows.append((target, target, got))
        else:
            windows.append((got - timedelta(days=default_days), got - timedelta(days=1), got))
    return windows


def _due_sales_dates(conn: sqlite3.Connection, effective_end: date) -> list[str]:
    first_row = conn.execute("SELECT MIN(date) FROM sales_daily").fetchone()
    first_run = conn.execute(
        "SELECT MIN(COALESCE(finished_at, started_at)) FROM collection_runs "
        "WHERE dataset LIKE 'sales_traffic%' AND status = 'ok'"
    ).fetchone()
    anchors = [date.fromisoformat(r[0][:10]) for r in (first_row, first_run) if r and r[0]]
    if not anchors:
        return []
    scan_start = min(anchors)
    last_due = effective_end - timedelta(days=1)
    if scan_start > last_due:
        return []

    existing = {
        r[0]
        for r in conn.execute(
            "SELECT date FROM sales_daily WHERE date BETWEEN ? AND ?",
            (scan_start.isoformat(), last_due.isoformat()),
        ).fetchall()
    }
    windows = _ok_windows(conn, "sales_traffic%", SALES_SETTLE_DAYS)
    due: list[str] = []
    cur = scan_start
    while cur <= last_due:
        iso = cur.isoformat()
        missing_row = iso not in existing
        settle_at = cur + timedelta(days=SALES_SETTLE_DAYS)
        unsettled = settle_at <= effective_end and not any(
            ws <= cur <= we and got >= settle_at for ws, we, got in windows
        )
        if missing_row or unsettled:
            due.append(iso)
        cur += timedelta(days=1)
    return due


def _due_ads_days(conn: sqlite3.Connection, today: date, effective_end: date) -> int:
    first_run = conn.execute(
        "SELECT MIN(COALESCE(finished_at, started_at)) FROM collection_runs "
        "WHERE dataset = 'ads' AND status = 'ok'"
    ).fetchone()
    if not first_run or not first_run[0]:
        return 0
    first_got = date.fromisoformat(first_run[0][:10])
    scan_start = max(today - timedelta(days=ADS_MAX_DAYS), first_got - timedelta(days=ADS_SETTLE_DAYS))
    last_due = effective_end - timedelta(days=1)
    if scan_start > last_due:
        return 0

    windows = _ok_windows(conn, "ads", ADS_SETTLE_DAYS)
    unsettled: list[date] = []
    cur = scan_start
    while cur <= last_due:
        need_got = min(cur + timedelta(days=ADS_SETTLE_DAYS), effective_end)
        if not any(ws <= cur <= we and got >= need_got for ws, we, got in windows):
            unsettled.append(cur)
        cur += timedelta(days=1)
    if not unsettled:
        return 0
    span = (today - unsettled[0]).days
    return min(ADS_MAX_DAYS, max(1, span))


def _due_snapshots(conn: sqlite3.Connection, now: datetime, after_daily: bool) -> list[str]:
    if not is_after_daily_schedule(now, after_daily):
        return []
    today_iso = now.date().isoformat()
    ok_today = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT dataset FROM collection_runs "
            "WHERE status = 'ok' AND substr(COALESCE(finished_at, started_at), 1, 10) = ?",
            (today_iso,),
        ).fetchall()
    }
    return [name for name in PRIORITY_SNAPSHOTS if name not in ok_today]


def _tripped_circuit_breaker(conn: sqlite3.Connection, candidates: list[str], today_iso: str) -> set[str]:
    tripped: set[str] = set()
    for name in candidates:
        last_ok_row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM collection_runs WHERE dataset = ? AND status = 'ok'",
            (name,),
        ).fetchone()
        last_ok_id = int(last_ok_row[0]) if last_ok_row else 0
        fail_row = conn.execute(
            "SELECT COUNT(*) FROM collection_runs "
            "WHERE dataset = ? AND status IN ('error', 'started') "
            "AND substr(started_at, 1, 10) = ? AND id > ?",
            (name, today_iso, last_ok_id),
        ).fetchone()
        fails = int(fail_row[0]) if fail_row else 0
        if fails >= config.WATCHDOG_MAX_ATTEMPTS_PER_DAY:
            tripped.add(name)
    return tripped


def build_plan(conn: sqlite3.Connection, now: datetime, after_daily: bool = False) -> dict[str, Any]:
    if is_quiet_window(now, after_daily):
        return {"quiet": True, "sales_dates": [], "ads_days": 0, "snapshots": [], "gave_up": []}

    today = now.date()
    effective = today if is_after_daily_schedule(now, after_daily) else today - timedelta(days=1)
    raw_sales = _due_sales_dates(conn, effective)
    raw_ads = _due_ads_days(conn, today, effective)
    raw_snaps = _due_snapshots(conn, now, after_daily)

    candidate_keys = (
        list(raw_snaps)
        + (["ads"] if raw_ads > 0 else [])
        + [f"sales_traffic:{d}" for d in raw_sales]
    )
    tripped = _tripped_circuit_breaker(conn, candidate_keys, today.isoformat())
    return {
        "quiet": False,
        "sales_dates": sorted(d for d in raw_sales if f"sales_traffic:{d}" not in tripped),
        "ads_days": 0 if "ads" in tripped else raw_ads,
        "snapshots": [s for s in raw_snaps if s not in tripped],
        "gave_up": sorted(tripped),
    }


def _call_with_transient_retry(fn, max_tries: int = 3):
    for attempt in range(max_tries):
        try:
            return fn()
        except TransientNetworkError:
            if attempt == max_tries - 1:
                raise


def _run_logged_step(
    conn: sqlite3.Connection,
    dataset: str,
    ts: str,
    fn,
    window: tuple[str, str] | None = None,
) -> bool:
    ws, we = window or (None, None)
    run_id = db.start_run(conn, dataset, started_at=ts, window_start=ws, window_end=we)
    try:
        rows = _call_with_transient_retry(fn)
        db.finish_run(conn, run_id, "ok", finished_at=ts, rows=int(rows))
        return True
    except Exception as exc:
        db.finish_run(conn, run_id, "error", finished_at=ts, detail=str(exc)[:500])
        return False


def _execute_snapshot(conn: sqlite3.Connection, client: MarketplaceClient, name: str, ts: str) -> bool:
    dispatch = {
        "inventory": lambda: collect.collect_inventory(conn, client),
        "catalog_ranks": lambda: collect.collect_catalog_ranks(conn, client),
        "returns": lambda: collect.collect_returns(conn, client, days=14),
        "settlements": lambda: collect.collect_settlements(conn, client, days=30),
        "amc": lambda: collect.collect_amc(conn, client),
    }
    return _run_logged_step(conn, name, ts, dispatch[name])


def execute_heal(db_path: Path, now: datetime, after_daily: bool = False) -> int:
    if is_quiet_window(now, after_daily):
        return 0

    with try_acquire_lock(config.LOCK_PATH) as acquired:
        if not acquired:
            return 0
        conn = db.connect(db_path)
        try:
            plan = build_plan(conn, now, after_daily=after_daily)
            has_work = bool(plan["sales_dates"] or plan["ads_days"] > 0 or plan["snapshots"])
            if not has_work:
                return 1 if plan["gave_up"] else 0

            client = MarketplaceClient(as_of=now.date())
            ts = now.isoformat()
            all_ok = True

            non_amc_snaps = [s for s in plan["snapshots"] if s != "amc"]
            for snap in non_amc_snaps:
                all_ok &= _execute_snapshot(conn, client, snap, ts)

            for day_iso in plan["sales_dates"]:
                target = date.fromisoformat(day_iso)
                all_ok &= _run_logged_step(
                    conn,
                    f"sales_traffic:{day_iso}",
                    ts,
                    lambda t=target: collect.collect_sales_traffic(conn, client, [t], ts),
                    window=(day_iso, day_iso),
                )

            if plan["ads_days"] > 0:
                days_n = int(plan["ads_days"])
                ws = (now.date() - timedelta(days=days_n)).isoformat()
                we = (now.date() - timedelta(days=1)).isoformat()
                all_ok &= _run_logged_step(
                    conn,
                    "ads",
                    ts,
                    lambda: collect.collect_ads(conn, client, days=days_n),
                    window=(ws, we),
                )

            if "amc" in plan["snapshots"]:
                all_ok &= _execute_snapshot(conn, client, "amc", ts)

            rebuild_views.rebuild(db_path, built_at=ts)
            return 0 if (all_ok and not plan["gave_up"]) else 1
        finally:
            conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Self-healing ETL watchdog")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        p = sub.add_parser(name)
        p.add_argument("--db", default=None)
        p.add_argument("--now", default=None)
        p.add_argument("--after-daily", action="store_true")
    args = parser.parse_args()

    target_db = Path(args.db) if args.db else config.DB_PATH
    now = config.current_now(args.now)
    if args.cmd == "plan":
        conn = db.connect(target_db)
        try:
            sys.stdout.write(json.dumps(build_plan(conn, now, after_daily=args.after_daily), indent=2) + "\n")
            return 0
        finally:
            conn.close()
    return execute_heal(target_db, now, after_daily=args.after_daily)


if __name__ == "__main__":
    raise SystemExit(main())
PYEOF

cat <<'PYEOF' > "${APP_DIR}/hub.py"
"""Primary daily CLI for Acme Retail Warehouse ETL."""

from __future__ import annotations

import argparse
from datetime import timedelta

import collect
import config
import db
from api_client import MarketplaceClient


def _exec_step(conn, dataset: str, now_iso: str, fn, window: tuple[str, str] | None = None) -> bool:
    ws, we = window or (None, None)
    run_id = db.start_run(conn, dataset, started_at=now_iso, window_start=ws, window_end=we)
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
        sales_win = (sales_days[0].isoformat(), sales_days[-1].isoformat())
        ads_win = ((as_of - timedelta(days=14)).isoformat(), (as_of - timedelta(days=1)).isoformat())
        ok = True
        ok &= _exec_step(conn, "sales_traffic", ts, lambda: collect.collect_sales_traffic(conn, client, sales_days, ts), window=sales_win)
        ok &= _exec_step(conn, "returns", ts, lambda: collect.collect_returns(conn, client, days=14))
        ok &= _exec_step(conn, "settlements", ts, lambda: collect.collect_settlements(conn, client, days=30))
        ok &= _exec_step(conn, "inventory", ts, lambda: collect.collect_inventory(conn, client))
        ok &= _exec_step(conn, "catalog_ranks", ts, lambda: collect.collect_catalog_ranks(conn, client))
        ok &= _exec_step(conn, "ads", ts, lambda: collect.collect_ads(conn, client, days=14), window=ads_win)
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
PYEOF

set +e
python3 "${APP_DIR}/heal.py" run
rc=$?
set -e
if [ "$rc" -ne 1 ]; then
    echo "Expected exit code 1 due to tripped returns circuit breaker, got ${rc}" >&2
    exit 1
fi
