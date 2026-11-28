"""Run the task verifier against an untrusted sandbox inside a throwaway Docker container.

The sandbox is written by an agent, so its code (heal.py and any module the tests import)
must never run on the host. The sandbox is copied into a container that has no network,
no capabilities, a non-root user, resource limits and only the environment variables the
tests need. Nothing is bind-mounted, so the agent cannot write back to the host.
"""

from __future__ import annotations

import io
import os
import re
import stat
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path
from typing import Any

VERIFIER_IMAGE = os.environ.get("TBENCH_VERIFIER_IMAGE", "tbench-verifier:latest")
VERIFIER_DOCKERFILE = Path(__file__).resolve().parent / "verifier.Dockerfile"
MAX_SANDBOX_BYTES = int(os.environ.get("TBENCH_MAX_SANDBOX_BYTES", str(200 * 1024 * 1024)))
MAX_OUTPUT_CHARS = 20_000
RUN_TIMEOUT_SEC = 180
_CONTROL_CHARS = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class VerifierUnavailable(RuntimeError):
    """Docker or the verifier image is not usable. Callers must fail closed."""


def validate_sandbox(sandbox: Path) -> None:
    """Reject symlinks, special files and oversized trees before copying anything."""
    if sandbox.is_symlink() or not sandbox.is_dir():
        raise ValueError(f"Sandbox must be a real directory: {sandbox}")
    total = 0
    def _raise(err: OSError) -> None:
        raise ValueError(f"Unreadable path in sandbox: {err}")

    for root, dirs, files in os.walk(sandbox, followlinks=False, onerror=_raise):
        for name in dirs + files:
            p = Path(root) / name
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlink not allowed in sandbox: {p}")
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise ValueError(f"Special file not allowed in sandbox: {p}")
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                raise ValueError(f"Hardlinked file not allowed in sandbox: {p}")
            total += st.st_size
            if total > MAX_SANDBOX_BYTES:
                raise ValueError(f"Sandbox exceeds {MAX_SANDBOX_BYTES} bytes")


def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    """Run a docker CLI command; infrastructure failures become VerifierUnavailable."""
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, errors="replace", timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise VerifierUnavailable(f"docker {args[0]} failed: {e}") from e


def _cleanup(name: str) -> None:
    try:
        _docker("rm", "-f", name, timeout=60)
    except VerifierUnavailable as e:
        sys.stderr.write(f"warning: could not remove container {name}: {e}\n")


def ensure_image() -> None:
    info = _docker("info", "--format", "{{.ServerVersion}}", timeout=30)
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
    if os.getuid() == 0:
        raise VerifierUnavailable("Refusing to grade as root; run the harness as a normal user")
    uid_gid = f"{os.getuid()}:{os.getgid()}"
    env = {
        "APP_DIR": "/app",
        "WAREHOUSE_DB": "/app/warehouse.sqlite",
        "WAREHOUSE_FAULT_STATE": "/app/.api_state.json",
        "WAREHOUSE_LOCK": "/app/.collect.lock",
        "EXTERNAL_SYNC_LOG": "/app/external_sync.log",
        "HOME": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",  # for heal.py subprocesses (pytest itself uses -B)
    }
    args = [
        "create", "--name", name,
        "--network", "none",
        "--user", uid_gid,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", "1g",
        "--memory-swap", "1g",
        "--cpus", "2",
        "--tmpfs", "/tmp:rw,size=64m",
        "--workdir", "/tests",
    ]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    args += [
        VERIFIER_IMAGE,
        "timeout", "-k", "5", str(RUN_TIMEOUT_SEC - 10),
        "python", "-I", "-B", "-m", "pytest", "-p", "no:cacheprovider",
        "--rootdir", "/tests", "/tests/test_outputs.py", "-v", "--tb=short",
    ]
    return args


def _root_owned_tar(src_dir: Path) -> bytes:
    def reown(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if "__pycache__" in Path(info.name).parts or not (info.isfile() or info.isdir()):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        info.mode = 0o755 if info.isdir() else 0o644
        return info

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for child in sorted(src_dir.iterdir()):
            tar.add(child, arcname=child.name, filter=reown)
    return buf.getvalue()


def run_in_docker(sandbox: Path, tests_dir: Path) -> dict[str, Any]:
    validate_sandbox(sandbox)
    ensure_image()
    name = f"tbench-verify-{uuid.uuid4().hex[:12]}"
    try:
        created = _docker(*_create_args(name))
        if created.returncode != 0:
            raise VerifierUnavailable("docker create failed: " + created.stderr.strip()[:300])
        # Sandbox keeps the host uid so the grader user can write it. Tests go in root-owned and
        # read-only (docker cp keeps host ownership, so stream a re-owned tar instead).
        cp = _docker("cp", "-a", f"{sandbox}/.", f"{name}:/app")
        if cp.returncode != 0:
            raise VerifierUnavailable(f"docker cp failed: {cp.stderr.strip()[:300]}")
        cp = subprocess.run(
            ["docker", "cp", "-", f"{name}:/tests"], input=_root_owned_tar(tests_dir),
            capture_output=True, timeout=120,
        )
        if cp.returncode != 0:
            raise VerifierUnavailable(f"docker cp tests failed: {cp.stderr.decode(errors='replace')[:300]}")
        try:
            proc = subprocess.run(
                ["docker", "start", "-a", name], capture_output=True, text=True, errors="replace",
                timeout=RUN_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "returncode": 124, "stdout": "", "stderr": "verifier timed out"}
        if proc.returncode >= 125:
            raise VerifierUnavailable(f"docker start failed ({proc.returncode}): {proc.stderr.strip()[:300]}")
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": _sanitize(proc.stdout),
            "stderr": _sanitize(proc.stderr),
        }
    finally:
        _cleanup(name)
