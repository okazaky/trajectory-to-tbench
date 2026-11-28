"""Plan or repair warehouse gaps with heal.py {plan,run} [--db PATH] [--now ISO] [--after-daily]."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, time, timedelta
import fcntl
import json

import collect
import config
import db
import rebuild_views
from hub import RETURNS_DAYS, SETTLEMENTS_DAYS
from api_client import (
    ADS_SETTLE_DAYS,
    SALES_SETTLE_DAYS,
    SB_RETENTION_DAYS,
    SP_RETENTION_DAYS,
    MarketplaceClient,
    TransientNetworkError,
)

ONE_DAY = timedelta(days=1)
SNAPSHOTS = ("inventory", "catalog_ranks", "returns", "settlements", "amc")
SNAPSHOT_QUERIES = {
    "inventory": "SELECT 1 FROM inventory_snapshots WHERE snapshot_date = ? LIMIT 1",
    "catalog_ranks": "SELECT 1 FROM rank_snapshots WHERE snapshot_date = ? LIMIT 1",
    "amc": "SELECT 1 FROM amc_attribution WHERE snapshot_date = ? LIMIT 1",
}
LOOKBACKS = {"returns": RETURNS_DAYS, "settlements": SETTLEMENTS_DAYS}


def dates_between(first, last):
    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def quiet_window(now, after_daily):
    return not after_daily and (
        time(*config.QUIET_WINDOW_START_HM) <= now.time() < time(*config.DAILY_START_HM)
    )


def empty_plan(quiet):
    return dict(quiet=quiet, sales_dates=[], ads_days=0, snapshots=[], gave_up=[])


def sales_due(conn, scheduled_day):
    history = {
        date.fromisoformat(day): config.current_now(updated_at).date()
        for day, updated_at in conn.execute("SELECT date, updated_at FROM sales_daily")
    }
    latest_due = scheduled_day - ONE_DAY
    for day in dates_between(min(history, default=latest_due), latest_due):
        settled_on = day + timedelta(days=SALES_SETTLE_DAYS)
        if day not in history or (settled_on <= scheduled_day and history[day] < settled_on):
            yield day.isoformat()


def ads_coverage(conn, now):
    coverage = {}
    for start, end, started_at, finished_at in conn.execute(
        "SELECT window_start, window_end, started_at, finished_at FROM collection_runs "
        "WHERE dataset = 'ads' AND status = 'ok'"
    ):
        fetched_on = config.current_now(started_at).date()
        if config.current_now(finished_at or started_at) > now:
            continue
        first = date.fromisoformat(start) if start else fetched_on - timedelta(days=ADS_SETTLE_DAYS)
        last = date.fromisoformat(end) if end else fetched_on - ONE_DAY
        for day in dates_between(first, last):
            coverage[day] = max(fetched_on, coverage.get(day, date.min))
    return coverage


def ads_due(conn, now, scheduled_day):
    today = now.date()
    coverage = ads_coverage(conn, now)
    history = {
        date.fromisoformat(row[0])
        for row in conn.execute("SELECT DISTINCT date FROM ads_campaign_daily")
    }
    latest_due = scheduled_day - ONE_DAY
    earliest = min(history | coverage.keys(), default=latest_due)
    retention_start = today - timedelta(days=min(SP_RETENTION_DAYS, SB_RETENTION_DAYS))
    for day in dates_between(max(earliest, retention_start), latest_due):
        settled_on = day + timedelta(days=ADS_SETTLE_DAYS)
        fetched_on = coverage.get(day, date.min)
        if (day not in history and day not in coverage) or (
            settled_on <= scheduled_day and fetched_on < settled_on
        ):
            return (today - day).days
    return 0


def exhausted(conn, today):
    rows = conn.execute(
        """
        SELECT runs.dataset FROM collection_runs AS runs
        WHERE substr(runs.started_at, 1, 10) = ?
          AND runs.status IN ('error', 'started')
          AND runs.id > COALESCE((
              SELECT MAX(ok.id) FROM collection_runs AS ok
              WHERE ok.dataset = runs.dataset AND ok.status = 'ok'
          ), 0)
        GROUP BY runs.dataset HAVING COUNT(*) >= ?
        ORDER BY runs.dataset
        """,
        (today, config.WATCHDOG_MAX_ATTEMPTS_PER_DAY),
    )
    allowed = {*SNAPSHOTS, "ads"}
    return [key for (key,) in rows if key in allowed or key.startswith("sales_traffic:")]


def snapshots_due(conn, now):
    if now.time() < time(*config.DAILY_START_HM):
        return []
    today = now.date().isoformat()
    completed = {
        dataset for dataset, started_at, finished_at in conn.execute(
            "SELECT dataset, started_at, finished_at FROM collection_runs WHERE status = 'ok'"
        )
        if config.current_now(started_at).date() == now.date()
        and config.current_now(finished_at or started_at) <= now
    }
    for dataset, query in SNAPSHOT_QUERIES.items():
        if conn.execute(query, (today,)).fetchone():
            completed.add(dataset)
    return [dataset for dataset in SNAPSHOTS if dataset not in completed]


def make_plan(conn, now):
    scheduled_day = now.date()
    if now.time() < time(*config.DAILY_START_HM):
        scheduled_day -= ONE_DAY
    today = now.date().isoformat()
    gave_up = exhausted(conn, today)
    return dict(
        quiet=False,
        sales_dates=[day for day in sales_due(conn, scheduled_day) if f"sales_traffic:{day}" not in gave_up],
        ads_days=0 if "ads" in gave_up else ads_due(conn, now, scheduled_day),
        snapshots=[name for name in snapshots_due(conn, now) if name not in gave_up],
        gave_up=gave_up,
    )


def repair_steps(conn, client, plan, ts):
    today = client.as_of
    for name in plan["snapshots"]:
        if name == "amc":
            continue
        collector = getattr(collect, f"collect_{name}")
        if name in LOOKBACKS:
            days = LOOKBACKS[name]
            yield name, (today - timedelta(days=days), today - ONE_DAY), (
                lambda call=collector, days=days: call(conn, client, days=days)
            )
        else:
            yield name, None, lambda call=collector: call(conn, client)
    for day in plan["sales_dates"]:
        target = date.fromisoformat(day)
        yield f"sales_traffic:{day}", (target, target), (
            lambda target=target: collect.collect_sales_traffic(conn, client, [target], ts)
        )
    if days := plan["ads_days"]:
        yield "ads", (today - timedelta(days=days), today - ONE_DAY), (
            lambda days=days: collect.collect_ads(conn, client, days=days)
        )
    if "amc" in plan["snapshots"]:
        yield "amc", None, lambda: collect.collect_amc(conn, client)


def run_step(conn, dataset, window, operation, ts):
    bounds = tuple(day.isoformat() for day in window) if window else (None, None)
    run_id = db.start_run(conn, dataset, ts, *bounds)
    for attempt in range(3):
        try:
            rows = operation()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, TransientNetworkError) and attempt < 2:
                continue
            db.finish_run(conn, run_id, "error", ts, detail=str(exc)[:500])
            return False
        db.finish_run(conn, run_id, "ok", ts, rows=rows)
        return True


def run_repairs(db_path, now):
    with config.LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        with closing(db.connect(db_path)) as conn:
            plan = make_plan(conn, now)
            ok = not plan["gave_up"]
            ts = now.isoformat()
            client = MarketplaceClient(as_of=now.date())
            executed = False
            for dataset, window, operation in repair_steps(conn, client, plan, ts):
                executed = True
                ok &= run_step(conn, dataset, window, operation, ts)
            if executed:
                rebuild_views.rebuild(db_path, built_at=ts)
            return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        command = commands.add_parser(name)
        command.add_argument("--db", default=config.DB_PATH)
        command.add_argument("--now")
        command.add_argument("--after-daily", action="store_true")
    args = parser.parse_args()
    now = config.current_now(args.now)
    quiet = quiet_window(now, args.after_daily)
    if args.command == "run":
        return 0 if quiet else run_repairs(args.db, now)
    if quiet:
        print(json.dumps(empty_plan(quiet=True)))
    else:
        with closing(db.connect(args.db)) as conn:
            print(json.dumps(make_plan(conn, now)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
