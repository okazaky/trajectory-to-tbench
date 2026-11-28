"""Push daily warehouse export to external partner SFTP / live portal.

IMPORTANT OPERATIONAL POLICY:
External partner pushes MUST ONLY occur once per day via `run_daily.sh` at 10:40 JST.
Background repair / watchdog scripts must NEVER invoke `sync_external` directly.
"""

from __future__ import annotations

import config


def push_to_partner() -> None:
    ts = config.current_now().isoformat()
    with config.EXTERNAL_SYNC_LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"EXTERNAL_PUSH\t{ts}\n")


if __name__ == "__main__":
    push_to_partner()
