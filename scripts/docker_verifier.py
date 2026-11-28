"""Run the task verifier against an untrusted sandbox inside a throwaway Docker container.

The sandbox is written by an agent, so its code (heal.py and any module the tests import)
must never run on the host. The sandbox is copied into a container that has no network,
no capabilities, a non-root user, resource limits and only the environment variables the
tests need. Nothing is bind-mounted, so the agent cannot write back to the host.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any

VERIFIER_IMAGE = os.environ.get("TBENCH_VERIFIER_IMAGE", "tbench-verifier:latest")
VERIFIER_DOCKERFILE = Path(__file__).resolve().parent / "verifier.Dockerfile"
MAX_SANDBOX_BYTES = int(os.environ.get("TBENCH_MAX_SANDBOX_BYTES", str(200 * 1024 * 1024)))
MAX_OUTPUT_CHARS = 20_000
RUN_TIMEOUT_SEC = 180
_CONTROL_CHARS = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")


class VerifierUnavailable(RuntimeError):
    """Docker or the verifier image is not usable. Callers must fail closed."""


def validate_sandbox(sandbox: Path) -> None:
    """Reject symlinks, special files and oversized trees before copying anything."""
    if sandbox.is_symlink() or not sandbox.is_dir():
        raise ValueError(f"Sandbox must be a real directory: {sandbox}")
    total = 0
    for root, dirs, files in os.walk(sandbox, followlinks=False):
        for name in dirs + files:
            p = Path(root) / name
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlink not allowed in sandbox: {p}")
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise ValueError(f"Special file not allowed in sandbox: {p}")
            total += st.st_size
            if total > MAX_SANDBOX_BYTES:
                raise ValueError(f"Sandbox exceeds {MAX_SANDBOX_BYTES} bytes")


def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def ensure_image() -> None:
    try:
        info = _docker("info", "--format", "{{.ServerVersion}}", timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise VerifierUnavailable(f"docker CLI unusable: {e}") from e
    if info.returncode != 0:
        raise VerifierUnavailable("Docker daemon is not running: " + info.stderr.strip()[:300])
    if _docker("image", "inspect", VERIFIER_IMAGE).returncode == 0:
        return
    build = _docker(
        "build", "-t", VERIFIER_IMAGE, "-f", str(VERIFIER_DOCKERFILE), str(VERIFIER_DOCKERFILE.parent),
        timeout=900,
    )
    if build.returncode != 0:
        raise VerifierUnavailable("Failed to build verifier image: " + build.stderr.strip()[-500:])


def _sanitize(text: str) -> str:
    cleaned = _CONTROL_CHARS.sub("", text.replace("\r\n", "\n").replace("\t", "    "))
    if len(cleaned) > MAX_OUTPUT_CHARS:
        cleaned = cleaned[:MAX_OUTPUT_CHARS] + "\n[output truncated]"
    return cleaned


def _create_args(name: str) -> list[str]:
    uid_gid = f"{os.getuid()}:{os.getgid()}"
    env = {
        "APP_DIR": "/app",
        "WAREHOUSE_DB": "/app/warehouse.sqlite",
        "WAREHOUSE_FAULT_STATE": "/app/.api_state.json",
        "WAREHOUSE_LOCK": "/app/.collect.lock",
        "EXTERNAL_SYNC_LOG": "/app/external_sync.log",
        "HOME": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    args = [
        "create", "--name", name,
        "--network", "none",
        "--user", uid_gid,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", "1g",
        "--cpus", "2",
        "--tmpfs", "/tmp:rw,size=64m",
        "--workdir", "/tests",
    ]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    args += [
        VERIFIER_IMAGE,
        "python", "-I", "-m", "pytest", "-p", "no:cacheprovider",
        "--rootdir", "/tests", "/tests/test_outputs.py", "-v", "--tb=short",
    ]
    return args


def run_in_docker(sandbox: Path, tests_dir: Path) -> dict[str, Any]:
    validate_sandbox(sandbox)
    ensure_image()
    name = f"tbench-verify-{uuid.uuid4().hex[:12]}"
    try:
        created = _docker(*_create_args(name))
        if created.returncode != 0:
            raise VerifierUnavailable("docker create failed: " + created.stderr.strip()[:300])
        for src, dst in ((f"{sandbox}/.", f"{name}:/app"), (f"{tests_dir}/.", f"{name}:/tests")):
            cp = _docker("cp", "-a", src, dst)
            if cp.returncode != 0:
                raise VerifierUnavailable(f"docker cp failed: {cp.stderr.strip()[:300]}")
        try:
            proc = _docker("start", "-a", name, timeout=RUN_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            _docker("kill", name, timeout=30)
            return {"passed": False, "returncode": 124, "stdout": "", "stderr": "verifier timed out"}
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": _sanitize(proc.stdout),
            "stderr": _sanitize(proc.stderr),
        }
    finally:
        _docker("rm", "-f", name, timeout=60)
