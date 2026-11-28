"""Plan or run warehouse repairs with heal.py {plan,run} [--db PATH] [--now ISO] [--after-daily]."""

from __future__ import annotations

import argparse
import fcntl
import json
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from functools import partial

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
from hub import WINDOW_DAYS, _exec_step

DAY = timedelta(days=1)
SNAPSHOTS = ("inventory", "catalog_ranks", "returns", "settlements", "amc")


def schedule(now, after_daily):
    hm = (now.hour, now.minute)
    daily_due = after_daily or hm >= config.DAILY_START_HM
    quiet = not daily_due and hm >= config.QUIET_WINDOW_START_HM
    return quiet, daily_due


def run_history(conn, today):
    coverage = defaultdict(dict)
    successes_today = set()
    failures = Counter()
    for dataset, status, start, end, timestamp in conn.execute(
        "SELECT dataset, status, window_start, window_end, started_at "
        "FROM collection_runs ORDER BY id"
    ):
        run_day = config.current_now(timestamp).date()
        if run_day > today:
            continue
        if status != "ok":
            if run_day == today and status in ("error", "started"):
                failures[dataset] += 1
            continue
        failures[dataset] = 0
        if run_day == today:
            successes_today.add(dataset)
        if dataset.startswith("sales_traffic:"):
            family = "sales_traffic"
            default_start = default_end = date.fromisoformat(dataset.split(":", 1)[1])
        elif dataset in ("sales_traffic", "ads"):
            family = dataset
            default_start = run_day - WINDOW_DAYS[dataset] * DAY
            default_end = run_day - DAY
        else:
            continue
        first = date.fromisoformat(start) if start else default_start
        last = date.fromisoformat(end) if end else default_end
        for offset in range((last - first).days + 1):
            target = first + offset * DAY
            coverage[family][target] = max(run_day, coverage[family].get(target, date.min))
    gave_up = {
        key for key, count in failures.items()
        if count >= config.WATCHDOG_MAX_ATTEMPTS_PER_DAY
        and (key in SNAPSHOTS or key == "ads" or key.startswith("sales_traffic:"))
    }
    return coverage, successes_today, gave_up


_DATE_QUERIES = {
    "sales_daily": "SELECT DISTINCT date FROM sales_daily",
    "ads_campaign_daily": "SELECT DISTINCT date FROM ads_campaign_daily",
}


def unsettled_dates(conn, dataset, table, coverage, today, end, maturity, retention=None):
    rows = {date.fromisoformat(row[0]) for row in conn.execute(_DATE_QUERIES[table])}
    successful = coverage[dataset]
    # Ad reports can legitimately contain no rows for a date in a successful window.
    collected = rows if dataset == "sales_traffic" else rows | successful.keys()
    start = min(collected, default=end)
    if retention is not None:
        start = max(start, today - retention * DAY)
    for offset in range((end - start).days + 1):
        target = start + offset * DAY
        mature_on = target + maturity * DAY
        if target not in collected or (
            mature_on <= today and successful.get(target, date.min) < mature_on
        ):
            yield target


def plan(conn, now, after_daily=False):
    quiet, daily_due = schedule(now, after_daily)
    result = dict(quiet=quiet, sales_dates=[], ads_days=0, snapshots=[], gave_up=[])
    if quiet:
        return result

    today = now.date()
    end = today - (1 if daily_due else 2) * DAY
    coverage, successes_today, gave_up = run_history(conn, today)
    sales = unsettled_dates(conn, "sales_traffic", "sales_daily", coverage, today, end, SALES_SETTLE_DAYS)
    result["sales_dates"] = [str(day) for day in sales if f"sales_traffic:{day}" not in gave_up]
    if "ads" not in gave_up:
        ads = unsettled_dates(
            conn, "ads", "ads_campaign_daily", coverage, today, end, ADS_SETTLE_DAYS,
            min(SP_RETENTION_DAYS, SB_RETENTION_DAYS),
        )
        first = next(ads, None)
        if first is not None:
            result["ads_days"] = (today - first).days
    if daily_due:
        result["snapshots"] = [key for key in SNAPSHOTS if key not in successes_today | gave_up]
    result["gave_up"] = sorted(gave_up)
    return result


def repair_steps(work, conn, client, ts):
    for dataset in work["snapshots"]:
        if dataset != "amc":
            window = WINDOW_DAYS.get(dataset)
            start = client.as_of - window * DAY if window else None
            end = client.as_of - DAY if window else None
            yield dataset, partial(getattr(collect, f"collect_{dataset}"), conn, client), start, end
    for iso in work["sales_dates"]:
        target = date.fromisoformat(iso)
        yield f"sales_traffic:{iso}", partial(collect.collect_sales_traffic, conn, client, [target], ts), target, target
    days = work["ads_days"]
    if days:
        yield "ads", partial(collect.collect_ads, conn, client, days), client.as_of - days * DAY, client.as_of - DAY
    if "amc" in work["snapshots"]:
        yield "amc", partial(collect.collect_amc, conn, client), None, None


def retry_transient(conn, fn):
    for attempt in range(3):
        try:
            return fn()
        except TransientNetworkError:
            conn.rollback()
            if attempt == 2:
                raise


def run(db_path, now, after_daily):
    if schedule(now, after_daily)[0]:
        return 0
    with config.LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        with closing(db.connect(db_path)) as conn:
            work = plan(conn, now, after_daily)
            ok = not work["gave_up"]
            ts = now.isoformat()
            client = MarketplaceClient(as_of=now.date())
            executed = False
            for dataset, fn, start, end in repair_steps(work, conn, client, ts):
                executed = True
                ok &= _exec_step(conn, dataset, ts, partial(retry_transient, conn, fn), start, end)
            if executed:
                rebuild_views.rebuild(db_path, built_at=ts)
            return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run"))
    parser.add_argument("--db", default=config.DB_PATH)
    parser.add_argument("--now")
    parser.add_argument("--after-daily", action="store_true")
    args = parser.parse_args()
    now = config.current_now(args.now)
    if args.command == "run":
        return run(args.db, now, args.after_daily)
    with closing(db.connect(args.db)) as conn:
        print(json.dumps(plan(conn, now, args.after_daily)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
