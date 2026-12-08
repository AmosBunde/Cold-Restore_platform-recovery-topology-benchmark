"""Experiment 6: what the orchestration layer itself uses when nothing is happening.

Samples container memory and CPU every 10 seconds for 5 minutes with the workload
deployed and no traffic.

    python -m experiments.e6_idle --arm arm-b
    python -m experiments.e6_idle --arm arm-c
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from typing import Any

from ops.common import KUBECTL, RESULTS, machine_note, sh, write_result

SAMPLES, INTERVAL = 30, 10.0
UNITS = {"B": 1, "kB": 1e3, "KiB": 1024, "MB": 1e6, "MiB": 1024**2, "GB": 1e9, "GiB": 1024**3}
ORCHESTRATION = {
    # Compose keeps no process of its own. The proxy is what arm (b) adds to arm (a).
    "arm-b": ["cr-proxy-1"],
    "arm-c": ["k3d-cr-server-0", "k3d-cr-agent-0", "k3d-cr-agent-1"],
}
WORKLOAD = {"arm-b": ["cr-api1-1", "cr-api2-1"], "arm-c": []}


def to_bytes(text: str) -> float:
    for unit in sorted(UNITS, key=len, reverse=True):
        if text.endswith(unit):
            return float(text[: -len(unit)]) * UNITS[unit]
    raise ValueError(text)


def docker_stats(names: list[str]) -> dict[str, dict[str, float]]:
    out = sh("docker", "stats", "--no-stream", "--format", "{{json .}}", *names)
    stats = {}
    for line in out.strip().splitlines():
        row = json.loads(line)
        stats[row["Name"]] = {
            "cpu_percent_of_one_core": float(row["CPUPerc"].rstrip("%")),
            "memory_bytes": to_bytes(row["MemUsage"].split("/")[0].strip()),
        }
    return stats


def pod_usage() -> dict[str, float]:
    """Memory and CPU of the api pods themselves, from the cluster's metrics server."""
    out = sh(KUBECTL, "top", "pods", "-l", "app=api", "--no-headers", check=False)
    cpu = mem = 0.0
    for line in out.strip().splitlines():
        _, c, m = line.split()[:3]
        cpu += float(c.rstrip("m")) / 10  # millicores to percent of one core
        mem += to_bytes(m.replace("Mi", "MiB").replace("Ki", "KiB"))
    return {"cpu_percent_of_one_core": cpu, "memory_bytes": mem}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", required=True, choices=sorted(ORCHESTRATION))
    args = parser.parse_args()
    names = ORCHESTRATION[args.arm] + WORKLOAD[args.arm]
    samples: list[dict[str, Any]] = []
    for _ in range(SAMPLES):
        sample: dict[str, Any] = {"containers": docker_stats(names)}
        if args.arm == "arm-c":
            sample["api_pods"] = pod_usage()
        samples.append(sample)
        time.sleep(INTERVAL)

    def mean(key: str, group: list[str]) -> float:
        return statistics.mean(sum(s["containers"][n][key] for n in group) for s in samples)

    orch = ORCHESTRATION[args.arm]
    cpu = mean("cpu_percent_of_one_core", orch)
    mem = mean("memory_bytes", orch)
    result: dict[str, Any] = {
        "arm": args.arm,
        "samples": len(samples),
        "interval_seconds": INTERVAL,
    }
    if args.arm == "arm-c":
        # The node containers include the pods running inside them; take those out.
        pods_cpu = statistics.mean(s["api_pods"]["cpu_percent_of_one_core"] for s in samples)
        pods_mem = statistics.mean(s["api_pods"]["memory_bytes"] for s in samples)
        result["node_containers"] = {
            "cpu_percent_of_one_core": round(cpu, 2),
            "memory_mb": round(mem / 1e6, 1),
        }
        result["api_pods"] = {
            "cpu_percent_of_one_core": round(pods_cpu, 2),
            "memory_mb": round(pods_mem / 1e6, 1),
        }
        cpu, mem = cpu - pods_cpu, mem - pods_mem
    else:
        work = WORKLOAD[args.arm]
        result["api_replicas"] = {
            "cpu_percent_of_one_core": round(mean("cpu_percent_of_one_core", work), 2),
            "memory_mb": round(mean("memory_bytes", work) / 1e6, 1),
        }
    result["orchestration_overhead"] = {
        "cpu_percent_of_one_core": round(cpu, 2),
        "memory_mb": round(mem / 1e6, 1),
    }
    result["machine"] = machine_note()
    path = RESULTS / "e6_idle.json"
    merged = json.loads(path.read_text()) if path.exists() else {}
    merged[args.arm] = result
    write_result("e6_idle.json", merged)
    print(json.dumps(result["orchestration_overhead"]))


if __name__ == "__main__":
    main()
