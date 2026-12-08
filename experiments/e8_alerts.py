"""Experiment 8: how long after a fault starts does the fast burn-rate alert fire?

Three api instances are scraped by one Prometheus and each gets its own steady traffic.
Each instance is one repeat. A test starts only when the instance has at least an hour of
clean history, because the one-hour window divides by whatever history exists: with less
history the alert fires sooner than it would in production.

    python -m experiments.e8_alerts            # both fault levels, about 2.5 hours
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any

from ops.common import DATA, http_json, machine_note, summarize, write_result

PROM = "http://127.0.0.1:19090"
INSTANCES = {"api-obs-1:8000": 18101, "api-obs-2:8000": 18102, "api-obs-3:8000": 18103}
ALERT = "ApiErrorBudgetFastBurn"
TRAFFIC_PATH = "/events?since=2026-01-01T00:00:00Z&limit=10"
RATE = 50.0


def query(expr: str) -> list[dict[str, Any]]:
    url = f"{PROM}/api/v1/query?query={urllib.parse.quote(expr)}"
    body = http_json(url, timeout=5.0)
    if not body or body.get("status") != "success":
        return []
    result: list[dict[str, Any]] = body["data"]["result"]
    return result


def firing() -> set[str]:
    body = http_json(f"{PROM}/api/v1/alerts", timeout=5.0) or {}
    alerts = body.get("data", {}).get("alerts", [])
    return {
        a["labels"]["instance"]
        for a in alerts
        if a["labels"].get("alertname") == ALERT and a["state"] == "firing"
    }


def set_fault(port: int, rate: float) -> None:
    req = urllib.request.Request(  # noqa: S310 - local URL
        f"http://127.0.0.1:{port}/admin/fault",
        data=json.dumps({"error_rate": rate}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - local URL
        resp.read()


def clean_history_seconds() -> dict[str, float]:
    """Seconds of history per instance in which no request was bad, up to one hour."""
    out: dict[str, float] = {}
    for instance in INSTANCES:
        bad = query(f'increase(sli_requests_total{{outcome="bad",instance="{instance}"}}[1h])')
        seen = query(
            f'count_over_time(sli_requests_total{{outcome="good",instance="{instance}"}}[1h])'
        )
        samples = float(seen[0]["value"][1]) if seen else 0.0
        dirty = bool(bad) and float(bad[0]["value"][1]) > 0
        out[instance] = 0.0 if dirty else samples * 15.0
    return out


def wait_for_clean_hour(poll_s: float = 30.0) -> None:
    while True:
        history = clean_history_seconds()
        if all(h >= 3540 for h in history.values()) and not firing():
            return
        print(f"waiting for a clean hour: {history}", flush=True)
        time.sleep(poll_s)


def run_test(error_rate: float, limit_s: float) -> list[dict[str, Any]]:
    started = time.time()
    for port in INSTANCES.values():
        set_fault(port, error_rate)
    fired: dict[str, float] = {}
    try:
        while len(fired) < len(INSTANCES) and time.time() - started < limit_s:
            for instance in firing():
                fired.setdefault(instance, time.time() - started)
            time.sleep(1.0)
    finally:
        for port in INSTANCES.values():
            set_fault(port, 0.0)
    return [
        {"instance": i, "error_rate": error_rate, "seconds_to_alert": round(fired[i], 1)}
        if i in fired
        else {"instance": i, "error_rate": error_rate, "seconds_to_alert": None}
        for i in INSTANCES
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-wait", action="store_true", help="exploratory: no clean hour")
    parser.add_argument("--rates", type=float, nargs="+", default=[1.0, 0.05])
    parser.add_argument("--out", default="e8_alerts.json")
    args = parser.parse_args()

    (DATA / "probe").mkdir(parents=True, exist_ok=True)
    probes = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ops.probe",
                "--url",
                f"http://127.0.0.1:{port}{TRAFFIC_PATH}",
                "--rate",
                str(RATE),
                "--out",
                str(DATA / "probe" / f"alerts-{port}.jsonl"),
            ]
        )
        for port in INSTANCES.values()
    ]
    tests: list[dict[str, Any]] = []
    try:
        for error_rate in args.rates:
            if not args.skip_wait:
                wait_for_clean_hour()
            print(f"injecting error rate {error_rate}", flush=True)
            tests.extend(run_test(error_rate, limit_s=2400.0))
            print(json.dumps(tests[-3:]), flush=True)
            payload: dict[str, Any] = {
                "alert": ALERT,
                "traffic_per_instance_rps": RATE,
                "scrape_and_evaluation_interval_s": 15,
                "clean_hour_before_each_test": not args.skip_wait,
                "tests": tests,
                "machine": machine_note(),
            }
            for rate in {t["error_rate"] for t in tests}:
                values = [
                    t["seconds_to_alert"]
                    for t in tests
                    if t["error_rate"] == rate and t["seconds_to_alert"] is not None
                ]
                if values:
                    payload[f"seconds_to_alert_at_{rate}"] = summarize(values)
            write_result(args.out, payload)
    finally:
        for p in probes:
            p.terminate()
        for p in probes:
            p.wait(timeout=60)


if __name__ == "__main__":
    main()
