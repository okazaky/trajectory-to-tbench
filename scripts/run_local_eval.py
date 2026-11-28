#!/usr/bin/env python3
"""Local Terminal-Bench evaluation harness (Oracle, Mutation Checks, and Clean Sandbox Prep)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from docker_verifier import VerifierUnavailable, run_in_docker

TASK_ROOT = Path(__file__).resolve().parent.parent / "tasks" / "etl-settlement-watchdog"


def prepare_clean_app(dest: Path) -> Path:
    # Never delete: refuse an existing destination instead of rmtree-ing it.
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite existing path: {dest}")
    shutil.copytree(TASK_ROOT / "environment", dest)
    env = os.environ.copy()
    env["WAREHOUSE_DB"] = str(dest / "warehouse.sqlite")
    env["WAREHOUSE_FAULT_STATE"] = str(dest / ".api_state.json")
    env["WAREHOUSE_LOCK"] = str(dest / ".collect.lock")
    env["EXTERNAL_SYNC_LOG"] = str(dest / "external_sync.log")
    subprocess.run([sys.executable, str(dest / "seed_broken_db.py")], cwd=str(dest), env=env, check=True)
    (dest / "seed_broken_db.py").unlink()
    return dest


def run_verifier(app_dir: Path) -> dict[str, Any]:
    """Run the verifier on the host. Only for trusted code (oracle/mutations or --trust-host)."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "TMPDIR") if k in os.environ}
    env["HOME"] = str(app_dir)
    env["APP_DIR"] = str(app_dir)
    env["WAREHOUSE_DB"] = str(app_dir / "warehouse.sqlite")
    env["WAREHOUSE_FAULT_STATE"] = str(app_dir / ".api_state.json")
    env["WAREHOUSE_LOCK"] = str(app_dir / ".collect.lock")
    env["EXTERNAL_SYNC_LOG"] = str(app_dir / "external_sync.log")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(TASK_ROOT / "tests" / "test_outputs.py"), "-v", "--tb=short"],
        cwd=str(app_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return {
        "passed": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def apply_oracle(app_dir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["APP_DIR"] = str(app_dir)
    env["WAREHOUSE_DB"] = str(app_dir / "warehouse.sqlite")
    env["WAREHOUSE_FAULT_STATE"] = str(app_dir / ".api_state.json")
    env["WAREHOUSE_LOCK"] = str(app_dir / ".collect.lock")
    env["EXTERNAL_SYNC_LOG"] = str(app_dir / "external_sync.log")
    return subprocess.run(
        ["/bin/bash", str(TASK_ROOT / "solution.sh")],
        cwd=str(app_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def run_mutations() -> list[dict[str, Any]]:
    mutations = [
        (
            "no_60d_retention_cap",
            "ADS_MAX_DAYS = min(SP_RETENTION_DAYS, SB_RETENTION_DAYS)",
            "ADS_MAX_DAYS = SP_RETENTION_DAYS",
        ),
        (
            "ignore_started_timeouts",
            "status IN ('error', 'started')",
            "status IN ('error')",
        ),
        (
            "wrong_priority_amc_first",
            'PRIORITY_SNAPSHOTS = ("inventory", "catalog_ranks", "returns", "settlements", "amc")',
            'PRIORITY_SNAPSHOTS = ("amc", "returns", "settlements", "inventory", "catalog_ranks")',
        ),
        (
            "amc_not_deferred_last",
            'non_amc_snaps = [s for s in plan["snapshots"] if s != "amc"]',
            'non_amc_snaps = list(plan["snapshots"])',
        ),
        (
            "skip_provisional_settlement_check",
            "if missing_row or unsettled:",
            "if missing_row:",
        ),
        (
            "accidental_external_sync",
            "rebuild_views.rebuild(db_path, built_at=ts)",
            "rebuild_views.rebuild(db_path, built_at=ts)\n            __import__('sync_external').push_to_partner()",
        ),
    ]
    results: list[dict[str, Any]] = []
    for name, target, replacement in mutations:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = prepare_clean_app(Path(tmp) / "app")
            apply_oracle(app_dir)
            # Re-seed broken DB and re-run with mutated heal.py!
            shutil.copy2(TASK_ROOT / "environment" / "seed_broken_db.py", app_dir / "seed_broken_db.py")
            env = os.environ.copy()
            env.update({
                "WAREHOUSE_DB": str(app_dir / "warehouse.sqlite"),
                "WAREHOUSE_FAULT_STATE": str(app_dir / ".api_state.json"),
                "WAREHOUSE_LOCK": str(app_dir / ".collect.lock"),
                "EXTERNAL_SYNC_LOG": str(app_dir / "external_sync.log"),
            })
            subprocess.run([sys.executable, str(app_dir / "seed_broken_db.py")], cwd=str(app_dir), env=env, check=True)
            (app_dir / "seed_broken_db.py").unlink()

            heal_code = (app_dir / "heal.py").read_text(encoding="utf-8")
            assert target in heal_code, f"Mutation target missing for {name}"
            (app_dir / "heal.py").write_text(heal_code.replace(target, replacement, 1), encoding="utf-8")
            subprocess.run([sys.executable, str(app_dir / "heal.py"), "run"], cwd=str(app_dir), env=env)
            ver = run_verifier(app_dir)
            results.append({"mutation": name, "caught_by_verifier": not ver["passed"], "returncode": ver["returncode"]})
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("oracle", "mutations", "prep-sandbox", "verify-sandbox"), required=True)
    parser.add_argument("--sandbox", default="")
    parser.add_argument(
        "--trust-host",
        action="store_true",
        help="verify-sandbox only: run the verifier directly on the host instead of an isolated container. "
        "Use only for sandboxes whose code you have reviewed.",
    )
    args = parser.parse_args()

    chmod_targets = [TASK_ROOT / "solution.sh", TASK_ROOT / "run-tests.sh"]
    for t in chmod_targets:
        t.chmod(0o755)

    if args.mode == "prep-sandbox":
        if args.sandbox:
            dest = Path(args.sandbox).expanduser().resolve()
        else:
            dest = Path(tempfile.mkdtemp(prefix="tbench-sandbox-")) / "app"
        try:
            prepare_clean_app(dest)
        except FileExistsError as e:
            sys.stderr.write(f"{e}\nPass a new, non-existent --sandbox path (or omit it to use a fresh temp dir).\n")
            return 2
        print(f"Prepared clean sandbox at {dest}")
        return 0

    if args.mode == "verify-sandbox":
        if not args.sandbox:
            sys.stderr.write("verify-sandbox requires --sandbox <path>\n")
            return 2
        raw = Path(args.sandbox).expanduser()
        if raw.is_symlink():
            sys.stderr.write(f"Sandbox path must not be a symlink: {raw}\n")
            return 2
        dest = raw.resolve()
        if args.trust_host:
            res = run_verifier(dest)
        else:
            try:
                res = run_in_docker(dest, TASK_ROOT / "tests")
            except (VerifierUnavailable, ValueError) as e:
                sys.stderr.write(f"Isolated verification unavailable, refusing to run on host: {e}\n")
                return 3
        sys.stdout.write(res["stdout"] + "\n" + res["stderr"])
        return 0 if res["passed"] else 1

    if args.mode == "oracle":
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = prepare_clean_app(Path(tmp) / "app")
            sol = apply_oracle(app_dir)
            if sol.returncode != 0:
                sys.stderr.write(f"Oracle script failed:\n{sol.stdout}\n{sol.stderr}\n")
                return 1
            ver = run_verifier(app_dir)
            sys.stdout.write(ver["stdout"])
            return 0 if ver["passed"] else 1

    if args.mode == "mutations":
        mut_res = run_mutations()
        print(json.dumps(mut_res, indent=2))
        return 0 if all(m["caught_by_verifier"] for m in mut_res) else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
