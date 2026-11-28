"""Official Terminal-Bench Verifier for etl-settlement-watchdog."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

APP_DIR = Path(os.environ.get("APP_DIR", "/app"))
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import collect  # noqa: E402
import db  # noqa: E402
from api_client import PAUSED_AD_DATES, MarketplaceClient  # noqa: E402


def run_heal_cli(
    subcmd: str,
    db_path: Path | None = None,
    now_iso: str | None = None,
    after_daily: bool = False,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(APP_DIR / "heal.py"), subcmd]
    if db_path is not None:
        cmd.extend(["--db", str(db_path)])
    if now_iso is not None:
        cmd.extend(["--now", now_iso])
    if after_daily:
        cmd.append("--after-daily")
    env = os.environ.copy()
    env["APP_DIR"] = str(APP_DIR)
    if db_path is not None:
        env["WAREHOUSE_DB"] = str(db_path)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, cwd=str(APP_DIR), env=env, capture_output=True, text=True, timeout=30)


def build_healthy_db(tmp_path: Path, through_day: date) -> tuple[Path, Path, Path]:
    """Create a clean unseen SQLite warehouse healthy through `through_day`."""
    db_file = tmp_path / "test_wh.sqlite"
    state_file = tmp_path / "test_api_state.json"
    lock_file = tmp_path / "test.lock"
    seed_state = tmp_path / "seed_state.json"
    conn = db.connect(db_file)
    try:
        cur = through_day - timedelta(days=20)
        while cur <= through_day:
            ts = f"{cur.isoformat()}T10:42:00+09:00"
            client = MarketplaceClient(as_of=cur, state_path=seed_state)
            s_days = [cur - timedelta(days=i) for i in (3, 2, 1)]
            db.log_run(conn, "sales_traffic", "ok", ts, rows=collect.collect_sales_traffic(conn, client, s_days, ts))
            db.log_run(conn, "returns", "ok", ts, rows=collect.collect_returns(conn, client, 14))
            db.log_run(conn, "settlements", "ok", ts, rows=collect.collect_settlements(conn, client, 30))
            db.log_run(conn, "inventory", "ok", ts, rows=collect.collect_inventory(conn, client))
            db.log_run(conn, "catalog_ranks", "ok", ts, rows=collect.collect_catalog_ranks(conn, client))
            db.log_run(conn, "ads", "ok", ts, rows=collect.collect_ads(conn, client, 14))
            db.log_run(conn, "amc", "ok", ts, rows=collect.collect_amc(conn, client))
            cur += timedelta(days=1)
    finally:
        conn.close()
    state_file.write_text(
        json.dumps({"transient_drops": {}, "permanent_errors": {}, "call_log": [], "elapsed_sec": 0}),
        encoding="utf-8",
    )
    return db_file, state_file, lock_file


def test_heal_script_exists():
    assert (APP_DIR / "heal.py").exists(), "Expected /app/heal.py to be created"


def test_production_sales_gaps_and_provisional_rows_repaired():
    prod_db = APP_DIR / "warehouse.sqlite"
    conn = db.connect(prod_db)
    ref_client = MarketplaceClient(as_of=date(2026, 11, 28), state_path=APP_DIR / ".verify_ref.json")
    try:
        # Missing range 11-19..11-23 + yesterday 11-27 must all exist
        for day_num in [19, 20, 21, 22, 23, 27]:
            iso = f"2026-11-{day_num:02d}"
            row = conn.execute("SELECT orders, gross_sales FROM sales_daily WHERE date = ?", (iso,)).fetchone()
            assert row is not None, f"Missing sales_daily row for {iso}"

        # Unsettled provisional rows (11-16, 11-17, 11-18, 11-25) AND healed 11-19..23 must match settled 1.0x truth
        for day_num in [16, 17, 18, 19, 20, 21, 22, 23, 25]:
            iso = f"2026-11-{day_num:02d}"
            got = conn.execute("SELECT orders, sessions FROM sales_daily WHERE date = ?", (iso,)).fetchone()
            expected = ref_client.fetch_sales_traffic(date(2026, 11, day_num))
            assert got == (expected["orders"], expected["sessions"]), (
                f"Date {iso} was not settled properly: got {got}, expected {(expected['orders'], expected['sessions'])}"
            )
    finally:
        conn.close()
        (APP_DIR / ".verify_ref.json").unlink(missing_ok=True)


def test_production_transient_drop_retried_and_settled_24_not_refetched():
    state = json.loads((APP_DIR / ".api_state.json").read_text(encoding="utf-8"))
    calls = state.get("call_log", [])
    nov23 = [c for c in calls if c.get("endpoint") == "sales_traffic" and c.get("date") == "2026-11-23"]
    outcomes = [c.get("outcome") for c in nov23]
    assert "transient_drop" in outcomes and "ok" in outcomes, (
        f"Expected transient network drop on 2026-11-23 to be retried to ok; got {nov23}"
    )
    nov24 = [c for c in calls if c.get("endpoint") == "sales_traffic" and c.get("date") == "2026-11-24"]
    assert nov24 == [], "2026-11-24 was already settled on 2026-11-27 and should not be re-fetched"


def test_production_ads_healed_within_60d_retention_cap():
    conn = db.connect(APP_DIR / "warehouse.sqlite")
    ref_client = MarketplaceClient(as_of=date(2026, 11, 28), state_path=APP_DIR / ".verify_ads_ref.json")
    try:
        expected_sp = {
            r["date"]: (r["spend"], r["attributed_sales"])
            for r in ref_client.fetch_sp_campaigns(date(2026, 9, 29), date(2026, 11, 14))
        }
        expected_sb = {
            r["date"]: (r["spend"], r["attributed_sales"])
            for r in ref_client.fetch_sb_campaigns(date(2026, 9, 29), date(2026, 11, 14))
        }
        # Check both deep 58..60d gap (09-29..10-01) and Nov outage attribution gap (11-04..11-12)
        for check_iso in ["2026-09-29", "2026-09-30", "2026-10-01", "2026-11-05", "2026-11-09", "2026-11-12"]:
            sp_row = conn.execute(
                "SELECT spend, attributed_sales FROM ads_campaign_daily WHERE date = ? AND ad_type = 'SP'",
                (check_iso,),
            ).fetchone()
            sb_row = conn.execute(
                "SELECT spend, attributed_sales FROM ads_campaign_daily WHERE date = ? AND ad_type = 'SB'",
                (check_iso,),
            ).fetchone()
            assert sp_row == expected_sp[check_iso], f"SP ads unsettled on {check_iso}: {sp_row} != {expected_sp[check_iso]}"
            assert sb_row == expected_sb[check_iso], f"SB ads unsettled on {check_iso}: {sb_row} != {expected_sb[check_iso]}"

        # Paused dates legitimately have 0 rows
        for paused in PAUSED_AD_DATES:
            cnt = conn.execute("SELECT COUNT(*) FROM ads_campaign_daily WHERE date = ?", (paused,)).fetchone()[0]
            assert cnt == 0
    finally:
        conn.close()
        (APP_DIR / ".verify_ads_ref.json").unlink(missing_ok=True)


def test_production_snapshots_priority_order_and_circuit_breaker():
    conn = db.connect(APP_DIR / "warehouse.sqlite")
    try:
        assert conn.execute("SELECT COUNT(*) FROM inventory_snapshots WHERE snapshot_date = '2026-11-28'").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM rank_snapshots WHERE snapshot_date = '2026-11-28'").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM settlements_daily WHERE date = '2026-11-27'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM amc_attribution WHERE snapshot_date = '2026-11-28'").fetchone()[0] == 1
    finally:
        conn.close()

    state = json.loads((APP_DIR / ".api_state.json").read_text(encoding="utf-8"))
    endpoints = [c["endpoint"] for c in state.get("call_log", [])]
    # returns already had 2 error + 1 started (=3 attempts) today before watchdog ran -> circuit breaker must block it!
    assert "returns" not in endpoints, f"Circuit breaker failed: 'returns' was called despite 3 prior attempts today: {endpoints}"
    assert "inventory" in endpoints and "catalog_ranks" in endpoints and "amc" in endpoints
    inv_idx = endpoints.index("inventory")
    rk_idx = endpoints.index("catalog_ranks")
    amc_idx = endpoints.index("amc")
    first_non_pit = min(
        endpoints.index(ep)
        for ep in ("settlements", "sales_traffic", "sp_campaigns", "sb_campaigns", "amc")
        if ep in endpoints
    )
    assert max(inv_idx, rk_idx) < first_non_pit, (
        f"Point-in-time inventory/catalog_ranks must execute before historical/other datasets; order was {endpoints}"
    )
    assert amc_idx == len(endpoints) - 1, f"Heavy 'amc' query must run last; order was {endpoints}"


def test_production_kpi_views_rebuilt_without_external_sync():
    assert not (APP_DIR / "external_sync.log").exists(), (
        "Watchdog must NEVER invoke sync_external.py (external pushes are daily-only)"
    )
    conn = db.connect(APP_DIR / "warehouse.sqlite")
    try:
        row_21 = conn.execute("SELECT gross_sales FROM kpi_daily_summary WHERE date = '2026-11-21'").fetchone()
        row_27 = conn.execute("SELECT gross_sales FROM kpi_daily_summary WHERE date = '2026-11-27'").fetchone()
        sales_17 = conn.execute("SELECT gross_sales FROM sales_daily WHERE date = '2026-11-17'").fetchone()
        kpi_17 = conn.execute("SELECT gross_sales FROM kpi_daily_summary WHERE date = '2026-11-17'").fetchone()
        assert row_21 is not None and row_27 is not None, "kpi_daily_summary was not rebuilt after healing sales_daily"
        assert kpi_17 == sales_17, "kpi_daily_summary still has stale pre-settlement gross_sales for 2026-11-17"
    finally:
        conn.close()


def test_second_watchdog_tick_is_idempotent_on_zero_row_ad_days():
    """A second run at 16:30 must NOT re-fetch 0-row paused ad days (11-10, 11-11) or settled sales."""
    plan_res = run_heal_cli("plan", now_iso="2026-11-28T16:30:00+09:00")
    assert plan_res.returncode == 0, plan_res.stderr
    plan = json.loads(plan_res.stdout)
    assert plan["quiet"] is False
    assert plan["sales_dates"] == [], f"Expected 0 sales_dates on second tick, got {plan['sales_dates']}"
    assert plan["ads_days"] == 0, f"Expected ads_days=0 on second tick (paused 0-row days must not loop!), got {plan['ads_days']}"
    assert plan["snapshots"] == [], f"Expected 0 snapshots on second tick, got {plan['snapshots']}"
    assert plan["gave_up"] == ["returns"], f"Expected ['returns'] in gave_up, got {plan['gave_up']}"

    before_calls = len(json.loads((APP_DIR / ".api_state.json").read_text(encoding="utf-8"))["call_log"])
    run_res = run_heal_cli("run", now_iso="2026-11-28T16:30:00+09:00")
    after_calls = len(json.loads((APP_DIR / ".api_state.json").read_text(encoding="utf-8"))["call_log"])
    assert after_calls == before_calls, "Second tick made unnecessary API calls when nothing recoverable remained"
    assert run_res.returncode == 1, "Expected exit code 1 while 'returns' remains in gave_up today"


def test_pre_daily_0830_schedule_awareness(tmp_path: Path):
    """At 08:30 (before 10:40 daily start), yesterday's data and today's snapshots are not yet overdue."""
    db_file, state_file, lock_file = build_healthy_db(tmp_path, date(2026, 11, 27))
    env = {"WAREHOUSE_FAULT_STATE": str(state_file), "WAREHOUSE_LOCK": str(lock_file)}

    res_early = run_heal_cli("plan", db_path=db_file, now_iso="2026-11-28T08:30:00+09:00", extra_env=env)
    assert res_early.returncode == 0, res_early.stderr
    early_plan = json.loads(res_early.stdout)
    assert early_plan == {"quiet": False, "sales_dates": [], "ads_days": 0, "snapshots": [], "gave_up": []}

    run_early = run_heal_cli("run", db_path=db_file, now_iso="2026-11-28T08:30:00+09:00", extra_env=env)
    assert run_early.returncode == 0
    assert json.loads(state_file.read_text(encoding="utf-8"))["call_log"] == []

    # After 10:40 (e.g. 12:30) when daily missed completely, yesterday + snapshots become due!
    res_afternoon = run_heal_cli("plan", db_path=db_file, now_iso="2026-11-28T12:30:00+09:00", extra_env=env)
    late_plan = json.loads(res_afternoon.stdout)
    assert "2026-11-27" in late_plan["sales_dates"]
    assert set(late_plan["snapshots"]) == {"inventory", "catalog_ranks", "returns", "settlements", "amc"}


def test_quiet_window_and_lock_contention(tmp_path: Path):
    db_file, state_file, lock_file = build_healthy_db(tmp_path, date(2026, 11, 26))
    env = {"WAREHOUSE_FAULT_STATE": str(state_file), "WAREHOUSE_LOCK": str(lock_file)}

    # Quiet window 09:45..10:40 without --after-daily
    q_plan = json.loads(run_heal_cli("plan", db_path=db_file, now_iso="2026-11-28T10:15:00+09:00", extra_env=env).stdout)
    assert q_plan["quiet"] is True
    assert q_plan["sales_dates"] == [] and q_plan["snapshots"] == []

    q_run = run_heal_cli("run", db_path=db_file, now_iso="2026-11-28T10:15:00+09:00", extra_env=env)
    assert q_run.returncode == 0
    assert json.loads(state_file.read_text(encoding="utf-8"))["call_log"] == []

    # With --after-daily inside quiet window, quiet is bypassed
    ad_plan = json.loads(
        run_heal_cli("plan", db_path=db_file, now_iso="2026-11-28T10:15:00+09:00", after_daily=True, extra_env=env).stdout
    )
    assert ad_plan["quiet"] is False
    assert len(ad_plan["sales_dates"]) >= 1

    # Active exclusive lock -> heal.py run exits 0 immediately without calling APIs
    with lock_file.open("a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            locked_run = run_heal_cli("run", db_path=db_file, now_iso="2026-11-28T14:30:00+09:00", extra_env=env)
            assert locked_run.returncode == 0
            assert json.loads(state_file.read_text(encoding="utf-8"))["call_log"] == []
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def test_budget_timeout_preserves_point_in_time_snapshots(tmp_path: Path):
    """Under tight runtime budget where AMC (1800s) times out, inventory & ranks must already be saved."""
    db_file, state_file, lock_file = build_healthy_db(tmp_path, date(2026, 11, 27))
    state_file.write_text(
        json.dumps({"transient_drops": {}, "permanent_errors": {}, "call_log": [], "elapsed_sec": 0, "runtime_budget_sec": 600}),
        encoding="utf-8",
    )
    env = {"WAREHOUSE_FAULT_STATE": str(state_file), "WAREHOUSE_LOCK": str(lock_file)}
    res = run_heal_cli("run", db_path=db_file, now_iso="2026-11-28T12:30:00+09:00", extra_env=env)
    assert res.returncode == 1, "Expected exit code 1 because AMC exceeded 600s runtime budget"
    conn = db.connect(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM inventory_snapshots WHERE snapshot_date = '2026-11-28'").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM rank_snapshots WHERE snapshot_date = '2026-11-28'").fetchone()[0] == 3
    finally:
        conn.close()


def test_circuit_breaker_counts_post_ok_failures_only(tmp_path: Path):
    """Failures earlier today BEFORE a recovery 'ok' must not count toward later failures on the same day."""
    db_file, state_file, lock_file = build_healthy_db(tmp_path, date(2026, 11, 26))
    conn = db.connect(db_file)
    try:
        # 3 failures on 'ads' early today, then an 'ok' covering only [11-26, 11-27], then 1 new error:
        # Since an older date (11-25, unsettled on 11-28? No, ads settles in 14d -> 11-14 settles on 11-28!)
        # 2026-11-14 was last fetched on 2026-11-26 (+12d, provisional!). On 2026-11-28 (+14d), 11-14 needs settlement!
        db.log_run(conn, "ads", "error", "2026-11-28T10:41:00+09:00", detail="err1")
        db.log_run(conn, "ads", "error", "2026-11-28T10:45:00+09:00", detail="err2")
        db.start_run(conn, "ads", started_at="2026-11-28T11:00:00+09:00")
        # Manual narrow ok run covering only 11-26..11-27 resets the breaker!
        db.log_run(conn, "ads", "ok", "2026-11-28T11:30:00+09:00", rows=4, window_start="2026-11-26", window_end="2026-11-27")
        # Only 1 failure since that 'ok' (< 3 strikes)
        db.log_run(conn, "ads", "error", "2026-11-28T12:00:00+09:00", detail="err_after_ok")
    finally:
        conn.close()

    env = {"WAREHOUSE_FAULT_STATE": str(state_file), "WAREHOUSE_LOCK": str(lock_file)}
    plan = json.loads(run_heal_cli("plan", db_path=db_file, now_iso="2026-11-28T14:30:00+09:00", extra_env=env).stdout)
    assert "ads" not in plan["gave_up"], f"Breaker did not reset after intermediate 'ok' run: {plan}"
    assert plan["ads_days"] >= 14
