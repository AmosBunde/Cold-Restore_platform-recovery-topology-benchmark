"""Paths, ports and small helpers shared by the operations scripts and the experiments."""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / ".bin"
RESULTS = ROOT / "results"
DATA = ROOT / "data"
SECRETS = ROOT / "secrets"
COMPOSE = ROOT / "deploy" / "compose"

REGISTRY_HOST = "localhost:15000"  # as seen from this machine
REGISTRY_CLUSTER = "cr-registry:5000"  # as seen from inside the k3s nodes
REPO = "coldrestore"
DB_IMAGE = (
    "timescale/timescaledb@sha256:6f3411aa5a369291e3962b5cfc0d17eafb2da95d4f14ee15bdea09c570845f58"
)
KUBECTL = str(BIN / "kubectl")
K3D = str(BIN / "k3d")
KUBECONFIG = str(DATA / "kubeconfig")
MIN_FREE_GB = 4.0


def sh(
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
) -> str:
    """Run a command and return its standard output. Raises with stderr on failure."""
    full_env = {**os.environ, "KUBECONFIG": KUBECONFIG, **(env or {})}
    proc = subprocess.run(
        args, capture_output=True, text=True, env=full_env, input=input_text, timeout=timeout
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def free_gb(path: Path = ROOT) -> float:
    return shutil.disk_usage(path).free / 1e9


def require_disk(need_gb: float = MIN_FREE_GB) -> None:
    """Stop before a run that could fill the disk."""
    have = free_gb()
    if have < need_gb:
        raise SystemExit(f"only {have:.1f} GB free; this step needs {need_gb:.1f} GB")


def http_json(url: str, timeout: float = 1.0) -> Any | None:
    """GET a URL and parse JSON. Returns None on any failure."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - local URLs
            return json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None


def http_ok(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - local URLs
            return bool(resp.status == 200)
    except (urllib.error.URLError, OSError):
        return False


def wait_until(
    predicate: Callable[[], bool], timeout: float, interval: float = 0.1, what: str = ""
) -> float:
    """Poll until predicate() is true. Returns seconds waited; raises on timeout."""
    started = time.monotonic()
    while True:
        if predicate():
            return time.monotonic() - started
        if time.monotonic() - started > timeout:
            raise TimeoutError(f"timed out after {timeout:.0f} s waiting for {what}")
        time.sleep(interval)


def summarize(values: list[float]) -> dict[str, float | int]:
    """Median, range and count: the form every figure in the report takes."""
    return {
        "median": round(statistics.median(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "n": len(values),
    }


def write_result(name: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / name
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path


def machine_note() -> dict[str, Any]:
    """Load on the machine at the time of a run, recorded with every result file."""
    load1, load5, _ = os.getloadavg()
    return {
        "load_1m": round(load1, 2),
        "load_5m": round(load5, 2),
        "free_disk_gb": round(free_gb(), 1),
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
