"""Experiments 4 and 5: deploy, rollback and a killed process, on each arm.

Every arm runs the same two image digests. A client sends 50 requests a second to the
arm's front door for the whole of each operation.

    python -m experiments.e4_deploy --arms arm-a arm-b          # single host
    python -m experiments.e4_deploy --arms arm-c                # k3s
"""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ops import promote
from ops.common import DATA, KUBECTL, RESULTS, http_json, machine_note, sh, summarize, write_result
from ops.probe import load

FRONT = {"arm-a": promote.PORT_A, "arm-b": promote.PORT_B_PROXY, "arm-c": promote.PORT_C}
RATE = 50.0
SETTLE_SECONDS = 3.0
REPEATS = 10
# Signals the service process from inside its container; tini (process 1) then exits and
# the container ends, which is what a crash looks like to the orchestrator.
KILL = "kill -9 $(cat /proc/1/task/1/children)"


class Probe:
    """Runs the fixed-schedule client around an operation."""

    def __init__(self, arm: str, label: str) -> None:
        self.path = DATA / "probe" / f"{arm}-{label}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.url = f"http://127.0.0.1:{FRONT[arm]}/healthz"
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> Probe:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ops.probe", "--url", self.url, "--rate", str(RATE),
             "--out", str(self.path)]
        )  # fmt: skip
        time.sleep(SETTLE_SECONDS)
        return self

    def __exit__(self, *_: object) -> None:
        time.sleep(SETTLE_SECONDS)
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        self.proc.wait(timeout=30)

    def outcome(self, since: float | None = None) -> dict[str, Any]:
        records = sorted(load(self.path), key=lambda r: r["t"])
        failed = [r for r in records if not r["ok"]]
        out: dict[str, Any] = {
            "requests": len(records),
            "failed": len(failed),
            "failure_kinds": sorted({str(r["status"]) for r in failed}),
        }
        if failed:
            out["first_to_last_failure_seconds"] = round(failed[-1]["t"] - failed[0]["t"], 2)
        if since is not None:
            # `since` is taken just before the kill command is sent, and requests keep
            # succeeding until the kill lands. So the outage starts at the first failure:
            # recovery is measured from `since` to the first success after that failure,
            # and is zero if nothing failed.
            after = [r for r in records if r["t"] >= since]
            first_bad = next((r for r in after if not r["ok"]), None)
            if first_bad is None:
                out["seconds_to_next_success"] = 0.0
                out["seconds_to_last_failure"] = 0.0
            else:
                later = [r for r in after if r["ok"] and r["t"] > first_bad["t"]]
                out["seconds_to_next_success"] = round(later[0]["t"] - since, 3) if later else None
                last_bad = [r for r in after if not r["ok"]][-1]
                out["seconds_to_last_failure"] = round(last_bad["t"] - since, 3)
        return out


def deploy_cycles(arm: promote.Arm, v1: str, v2: str, repeats: int) -> list[dict[str, Any]]:
    # One unmeasured pair first, so every node and the host have both images' layers.
    promote.promote(arm, v2)
    promote.promote(arm, v1)
    runs: list[dict[str, Any]] = []
    for i in range(repeats):
        for kind, digest in (("deploy", v2), ("rollback", v1)):
            with Probe(arm, f"{kind}-{i}") as probe:
                seconds = promote.promote(arm, digest)
            runs.append({"arm": arm, "kind": kind, "repeat": i, "seconds": round(seconds, 2),
                         **probe.outcome()})  # fmt: skip
            print(json.dumps(runs[-1]), flush=True)
    return runs


def _kill_compose(container: str, port: int) -> float:
    before = http_json(f"http://127.0.0.1:{port}/version")
    assert before is not None
    killed_at = time.time()
    sh("docker", "exec", container, "sh", "-c", KILL)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        now = http_json(f"http://127.0.0.1:{port}/version", timeout=0.5)
        if now is not None and promote.http_ok(f"http://127.0.0.1:{port}/readyz"):
            return killed_at
        time.sleep(0.05)
    raise TimeoutError(f"{container} did not come back")


def _kill_k3s() -> float:
    pods = [p["metadata"]["name"] for p in promote._pods()]  # type: ignore[index]
    image = promote._pods()[0]["spec"]["containers"][0]["image"]  # type: ignore[index]
    killed_at = time.time()
    sh(KUBECTL, "exec", pods[0], "--", "sh", "-c", KILL)
    time.sleep(0.5)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline and not promote.rollout_done(image):
        time.sleep(0.2)
    return killed_at


def kill_cycles(arm: promote.Arm, repeats: int) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for i in range(repeats):
        with Probe(arm, f"kill-{i}") as probe:
            started = time.monotonic()
            if arm == "arm-a":
                killed_at = _kill_compose("cr-api-1", promote.PORT_A)
            elif arm == "arm-b":
                killed_at = _kill_compose("cr-api1-1", promote.PORTS_B["api1"])
            else:
                killed_at = _kill_k3s()
            replica_back = time.monotonic() - started
        runs.append({"arm": arm, "kind": "kill", "repeat": i,
                     "replica_ready_again_seconds": round(replica_back, 2),
                     **probe.outcome(since=killed_at)})  # fmt: skip
        print(json.dumps(runs[-1]), flush=True)
        if arm == "arm-c":
            # A pod that has crashed restarts more slowly each time (10 s, 20 s, 40 s…)
            # for ten minutes. Replace both pods so every repeat measures a first crash.
            image = promote._pods()[0]["spec"]["containers"][0]["image"]  # type: ignore[index]
            sh(KUBECTL, "delete", "pod", "-l", "app=api", "--wait=true")
            promote.wait_until(lambda: promote.rollout_done(image), 180, what="fresh pods")  # noqa: B023
        else:
            # Docker also backs off, and forgets after the container has run for 10 s.
            time.sleep(12)
    return runs


def summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for kind in ("deploy", "rollback"):
        subset = [r for r in runs if r["kind"] == kind]
        if subset:
            out[kind] = {
                "seconds": summarize([r["seconds"] for r in subset]),
                "failed_requests": summarize([float(r["failed"]) for r in subset]),
                "runs_with_any_failure": sum(1 for r in subset if r["failed"]),
            }
    kills = [r for r in runs if r["kind"] == "kill"]
    if kills:
        out["kill"] = {
            "seconds_to_next_success": summarize(
                [
                    r["seconds_to_next_success"]
                    for r in kills
                    if r["seconds_to_next_success"] is not None
                ]
            ),
            "replica_ready_again_seconds": summarize(
                [r["replica_ready_again_seconds"] for r in kills]
            ),
            "failed_requests": summarize([float(r["failed"]) for r in kills]),
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arms", nargs="+", default=["arm-a", "arm-b"])
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--skip", nargs="*", default=[], choices=["deploy", "kill"])
    args = parser.parse_args()
    v1 = (DATA / "v1.digest").read_text().strip()
    v2 = (DATA / "v2.digest").read_text().strip()
    for arm in args.arms:
        if arm == "arm-b":
            promote._compose("arm-b", v1, "up", "-d", "--no-deps", "api1", "api2", "proxy")
        runs: list[dict[str, Any]] = []
        name = f"e4_{arm.replace('-', '_')}.json"
        existing = RESULTS / name
        if existing.exists():
            runs = json.loads(Path(existing).read_text())["runs"]
            # Keep earlier runs only for the parts this invocation does not repeat.
            kept = ({"deploy", "rollback"} if "deploy" in args.skip else set()) | (
                {"kill"} if "kill" in args.skip else set()
            )
            runs = [r for r in runs if r["kind"] in kept]
        if "deploy" not in args.skip:
            runs += deploy_cycles(arm, v1, v2, args.repeats)
        else:
            promote.promote(arm, v1)
        if "kill" not in args.skip:
            runs += kill_cycles(arm, args.repeats)
        write_result(
            name,
            {"arm": arm, "probe_rate_rps": RATE, "v1": v1, "v2": v2, "runs": runs,
             "summary": summary(runs), "machine": machine_note()},
        )  # fmt: skip


if __name__ == "__main__":
    main()
