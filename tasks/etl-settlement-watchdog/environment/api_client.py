"""Upstream Marketplace & Ads API client with realistic retention and settlement rules."""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import config

SKUS = ("SKU-101", "SKU-202", "SKU-303")
PAUSED_AD_DATES = frozenset({"2026-11-10", "2026-11-11"})

SALES_SETTLE_DAYS = 3
ADS_SETTLE_DAYS = 14
SP_RETENTION_DAYS = 90
SB_RETENTION_DAYS = 60


class TransientNetworkError(ConnectionError):
    """Intermittent network drop (e.g. cellular link reset) that succeeds on retry."""


class ApiBadRequestError(ValueError):
    """HTTP 400 client error (invalid date range or retention window violation)."""


class ApiEndpointError(RuntimeError):
    """HTTP 403/501 non-retryable upstream permission or service error."""


class BudgetTimeoutError(TimeoutError):
    """Raised when simulated execution exceeds remaining watchdog runtime budget."""


def _det_int(seed: str, low: int, high: int) -> int:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return low + (int(digest[:8], 16) % (high - low + 1))


class MarketplaceClient:
    def __init__(self, as_of: date, state_path: Path | None = None) -> None:
        self.as_of = as_of
        self.state_path = state_path or config.FAULT_STATE_PATH

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"transient_drops": {}, "permanent_errors": {}, "call_log": [], "elapsed_sec": 0}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _gate(self, endpoint: str, key: str, cost_sec: int, meta: dict[str, Any]) -> None:
        state = self._load_state()
        budget = state.get("runtime_budget_sec")
        elapsed = int(state.get("elapsed_sec", 0))
        if budget is not None and elapsed + cost_sec > int(budget):
            state.setdefault("call_log", []).append({**meta, "endpoint": endpoint, "outcome": "timeout"})
            self._save_state(state)
            raise BudgetTimeoutError(f"Watchdog runtime budget ({budget}s) exceeded during {endpoint}")

        perm = state.get("permanent_errors", {})
        if endpoint in perm or key in perm:
            msg = perm.get(key) or perm.get(endpoint)
            state.setdefault("call_log", []).append({**meta, "endpoint": endpoint, "outcome": "perm_error"})
            self._save_state(state)
            raise ApiEndpointError(str(msg))

        drops = state.get("transient_drops", {})
        if int(drops.get(key, 0)) > 0:
            drops[key] = int(drops[key]) - 1
            state.setdefault("call_log", []).append({**meta, "endpoint": endpoint, "outcome": "transient_drop"})
            self._save_state(state)
            raise TransientNetworkError(f"Connection reset by peer while fetching {key}")

        state["elapsed_sec"] = elapsed + cost_sec
        state.setdefault("call_log", []).append({**meta, "endpoint": endpoint, "outcome": "ok"})
        self._save_state(state)

    def fetch_sales_traffic(self, target_date: date) -> dict[str, Any]:
        if target_date >= self.as_of:
            raise ApiBadRequestError(f"HTTP 400: future/incomplete date {target_date}")
        self._gate("sales_traffic", f"sales_traffic:{target_date.isoformat()}", 45, {"date": target_date.isoformat()})
        base_orders = _det_int(f"orders:{target_date.isoformat()}", 60, 140)
        base_sessions = _det_int(f"sessions:{target_date.isoformat()}", 900, 2200)
        settled = (self.as_of - target_date).days >= SALES_SETTLE_DAYS
        factor = 1.0 if settled else 0.90
        orders = int(round(base_orders * factor))
        return {
            "date": target_date.isoformat(),
            "orders": orders,
            "gross_sales": round(orders * 3200.0, 2),
            "sessions": int(round(base_sessions * factor)),
        }

    def fetch_sp_campaigns(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        if (self.as_of - start_date).days > SP_RETENTION_DAYS:
            raise ApiBadRequestError(
                f"HTTP 400: startDate ({start_date}) exceeds {SP_RETENTION_DAYS}-day retention for spCampaigns"
            )
        self._gate("sp_campaigns", "ads_sp", 60, {"start": start_date.isoformat(), "end": end_date.isoformat()})
        return self._build_ad_rows("SP", start_date, end_date)

    def fetch_sb_campaigns(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        if (self.as_of - start_date).days > SB_RETENTION_DAYS:
            raise ApiBadRequestError(
                f"HTTP 400: startDate ({start_date}) must be within {SB_RETENTION_DAYS}-day retention window for sbCampaigns"
            )
        self._gate("sb_campaigns", "ads_sb", 60, {"start": start_date.isoformat(), "end": end_date.isoformat()})
        return self._build_ad_rows("SB", start_date, end_date)

    def _build_ad_rows(self, ad_type: str, start_date: date, end_date: date) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cur = start_date
        while cur <= end_date:
            iso = cur.isoformat()
            if iso not in PAUSED_AD_DATES:
                settled = (self.as_of - cur).days >= ADS_SETTLE_DAYS
                factor = 1.0 if settled else 0.85
                spend = round(_det_int(f"{ad_type}:spend:{iso}", 8000, 25000) * factor, 2)
                sales = round(spend * 3.6 * factor, 2)
                rows.append({
                    "date": iso,
                    "ad_type": ad_type,
                    "campaign_id": f"{ad_type}-MAIN-01",
                    "spend": spend,
                    "attributed_sales": sales,
                })
            cur += timedelta(days=1)
        return rows

    def fetch_inventory(self) -> list[dict[str, Any]]:
        """Point-in-time live warehouse inventory; cannot retrieve historical dates."""
        self._gate("inventory", "inventory", 15, {"date": self.as_of.isoformat()})
        return [
            {"snapshot_date": self.as_of.isoformat(), "sku": sku, "available_qty": _det_int(f"inv:{self.as_of}:{sku}", 120, 600)}
            for sku in SKUS
        ]

    def fetch_catalog_ranks(self) -> list[dict[str, Any]]:
        """Point-in-time category sales rank; cannot retrieve historical dates."""
        self._gate("catalog_ranks", "catalog_ranks", 15, {"date": self.as_of.isoformat()})
        return [
            {"snapshot_date": self.as_of.isoformat(), "sku": sku, "category_rank": _det_int(f"rk:{self.as_of}:{sku}", 3, 45)}
            for sku in SKUS
        ]

    def fetch_returns(self, days: int = 14) -> list[dict[str, Any]]:
        self._gate("returns", "returns", 25, {"days": days})
        d = (self.as_of - timedelta(days=1)).isoformat()
        return [{"date": d, "sku": SKUS[0], "units": _det_int(f"ret:{d}", 0, 3)}]

    def fetch_settlements(self, days: int = 30) -> list[dict[str, Any]]:
        self._gate("settlements", "settlements", 25, {"days": days})
        d = (self.as_of - timedelta(days=1)).isoformat()
        return [{"date": d, "net_proceeds": float(_det_int(f"settle:{d}", 150000, 320000))}]

    def fetch_amc(self) -> dict[str, Any]:
        """Heavy multi-touch attribution query (~30 minutes runtime in production)."""
        self._gate("amc", "amc", 1800, {"date": self.as_of.isoformat()})
        return {"snapshot_date": self.as_of.isoformat(), "multi_touch_orders": _det_int(f"amc:{self.as_of}", 40, 110)}
