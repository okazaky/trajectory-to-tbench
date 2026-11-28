#!/usr/bin/env bash
set -euo pipefail

python3 /app/hub.py daily
python3 /app/rebuild_views.py
# External push is approved ONLY once per day from the 10:40 daily schedule.
# Background repair / watchdog runs must NEVER call sync_external.py.
python3 /app/sync_external.py
