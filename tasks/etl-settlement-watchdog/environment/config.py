"""Configuration for Acme Retail Warehouse ETL."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
APP_DIR = Path(__file__).resolve().parent

DB_PATH = Path(os.environ.get("WAREHOUSE_DB", str(APP_DIR / "warehouse.sqlite")))
LOCK_PATH = Path(os.environ.get("WAREHOUSE_LOCK", str(APP_DIR / ".collect.lock")))
FAULT_STATE_PATH = Path(os.environ.get("WAREHOUSE_FAULT_STATE", str(APP_DIR / ".api_state.json")))
EXTERNAL_SYNC_LOG = Path(os.environ.get("EXTERNAL_SYNC_LOG", str(APP_DIR / "external_sync.log")))

DAILY_START_HM = (10, 40)
QUIET_WINDOW_START_HM = (9, 45)
WATCHDOG_MAX_ATTEMPTS_PER_DAY = 3

DEFAULT_NOW_ISO = "2026-11-28T14:30:00+09:00"


def current_now(override_iso: str | None = None) -> datetime:
    raw = override_iso or os.environ.get("WAREHOUSE_NOW") or DEFAULT_NOW_ISO
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=JST)
    return dt.astimezone(JST)
