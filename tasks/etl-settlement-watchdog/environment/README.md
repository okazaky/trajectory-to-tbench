# Acme Retail Warehouse (`acme-retail-hub`)

Daily ETL warehouse collecting sales, advertising, fulfillment snapshots, and multi-touch attribution into `/app/warehouse.sqlite`.

## Existing Layout

- `config.py` — paths, JST timezone, schedule constants, and `current_now()`.
- `scheduler.conf` — production cron schedule (`10:40` daily run + `08:30, 12:30..22:30` watchdog).
- `run_daily.sh` — daily orchestration (`hub.py daily` -> `rebuild_views.py` -> `sync_external.py`).
- `db.py` — SQLite schema and `collection_runs` audit helpers.
- `api_client.py` — upstream Marketplace & Ads SDK (`MarketplaceClient`).
- `collect.py` — dataset ingestion routines (`sales_traffic`, `ads`, `inventory`, `catalog_ranks`, `returns`, `settlements`, `amc`).
- `rebuild_views.py` — materializes `kpi_daily_summary` locally inside SQLite.
- `sync_external.py` — partner SFTP export (daily-only; never invoke from watchdog).
- `hub.py` — primary daily CLI (`python3 /app/hub.py daily`).
