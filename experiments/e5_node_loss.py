"""Experiment 5, second part: a k3s node that holds an api pod stops.

Run once with the default tolerance for an unreachable node (300 seconds) and once with
it set to 10 seconds. A single host has no equivalent: when the host stops, everything
stops until it is back.

    python -m experiments.e5_node_loss --toleration default
    python -m experiments.e5_node_loss --toleration 10
"""

from __future__ import annotations

import argparse
import json
import time
from typing import Any

from experiments.e4_deploy import Probe
from ops import promote
from ops.common import DATA, KUBECTL, RESULTS, machine_note, sh, summarize, write_result

REPEATS = 5
AGENTS = ("k3d-cr-agent-0", "k3d-cr-agent-1")
TOLERATION_PATCH = """
spec:
  template:
    spec:
      tolerations:
        - key: node.kubernetes.io/unreachable
          operator: Exists
          effect: NoExecute
          tolerationSeconds: SECONDS
        - key: node.kubernetes.io/not-ready
          operator: Exists
          effect: NoExecute
          tolerationSeconds: SECONDS
"""


def pods_by_node() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for pod in promote._pods():
        meta: Any = pod["metadata"]
        spec: Any = pod["spec"]
        if not meta.get("deletionTimestamp"):
            out.setdefault(spec.get("nodeName", ""), []).append(meta["name"])
    return out


def ready_replicas() -> int:
    out = sh(KUBECTL, "get", "deployment", "api", "-o", "jsonpath={.status.readyReplicas}")
    return int(out or 0)


def nodes_ready() -> bool:
    out = sh(KUBECTL, "get", "nodes", "--no-headers")
    return all(" Ready" in line for line in out.strip().splitlines())


def spread_pods(image: str) -> None:
    """Start each repeat with one pod on each agent node."""
    sh(KUBECTL, "delete", "pod", "-l", "app=api", "--wait=true")
    promote.wait_until(lambda: promote.rollout_done(image), 300, what="pods after reset")


def one_run(image: str, repeat: int, label: str) -> dict[str, Any]:
    spread_pods(image)
    placement = pods_by_node()
    victim = next(n for n in AGENTS if placement.get(n))
    with Probe("arm-c", f"node-{label}-{repeat}") as probe:
        stopped_at = time.time()
        started = time.monotonic()
        sh("docker", "stop", "--time", "0", victim)
        # First the dead pod must be noticed (ready count drops), then replaced.
        promote.wait_until(lambda: ready_replicas() < 2, 120, interval=0.5, what="node noticed")
        noticed = time.monotonic() - started
        promote.wait_until(lambda: ready_replicas() >= 2, 900, interval=0.5, what="replacement")
        replaced = time.monotonic() - started
    outcome = probe.outcome(since=stopped_at)
    records_first_minute = [
        r for r in __import__("ops.probe", fromlist=["load"]).load(probe.path)
        if stopped_at <= r["t"] < stopped_at + 60
    ]  # fmt: skip
    failed_first_minute = sum(1 for r in records_first_minute if not r["ok"])
    sh("docker", "start", victim)
    promote.wait_until(nodes_ready, 300, interval=1.0, what="node back")
    return {
        "toleration": label,
        "repeat": repeat,
        "stopped_node": victim,
        "seconds_until_pod_marked_not_ready": round(noticed, 1),
        "seconds_until_two_replicas_ready": round(replaced, 1),
        "failed_share_first_60s": round(failed_first_minute / max(1, len(records_first_minute)), 4),
        **outcome,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toleration", required=True, help="'default' or a number of seconds")
    parser.add_argument("--repeats", type=int, default=REPEATS)
    args = parser.parse_args()
    v1 = (DATA / "v1.digest").read_text().strip()
    promote.promote("arm-c", v1)
    image = f"{promote.REGISTRY_CLUSTER}/{promote.REPO}@{v1}"
    if args.toleration != "default":
        patch = TOLERATION_PATCH.replace("SECONDS", str(int(args.toleration)))
        sh(KUBECTL, "patch", "deployment", "api", "--patch", patch)
        promote.wait_until(lambda: promote.rollout_done(image), 300, what="patched rollout")
    runs = []
    for i in range(args.repeats):
        runs.append(one_run(image, i, args.toleration))
        print(json.dumps(runs[-1]), flush=True)
    name = "e5_node_loss.json"
    path = RESULTS / name
    earlier = json.loads(path.read_text())["runs"] if path.exists() else []
    runs = [r for r in earlier if r["toleration"] != args.toleration] + runs
    payload: dict[str, Any] = {"runs": runs, "machine": machine_note()}
    for label in {r["toleration"] for r in runs}:
        subset = [r for r in runs if r["toleration"] == label]
        payload[f"toleration_{label}"] = {
            "seconds_until_two_replicas_ready": summarize(
                [r["seconds_until_two_replicas_ready"] for r in subset]
            ),
            "failed_requests": summarize([float(r["failed"]) for r in subset]),
            "failed_share_first_60s": summarize([r["failed_share_first_60s"] for r in subset]),
        }
    write_result(name, payload)
    if args.toleration != "default":
        sh(KUBECTL, "rollout", "undo", "deployment/api")


if __name__ == "__main__":
    main()
