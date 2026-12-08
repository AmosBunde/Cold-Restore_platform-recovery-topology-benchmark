"""Experiment 7: capacity of one api replica on the bars endpoint, and where the time goes.

One api container limited to one CPU serves bars from a 5-million-row hypertable. A
client raises the request rate in steps, each on a fixed schedule, until the 99th
percentile passes 300 ms or a request fails. The api is then profiled at that rate.

    python -m experiments.e7_load --image <digest> --label before
    python -m experiments.e7_load --image <digest> --label after
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import urllib.parse
from datetime import timedelta
from pathlib import Path
from typing import Any

from coldrestore.generator import SYMBOLS
from ops import pg
from ops.common import (
    DATA,
    REGISTRY_HOST,
    REPO,
    RESULTS,
    http_ok,
    machine_note,
    sh,
    wait_until,
    write_result,
)
from ops.probe import load
from ops.probe import run as run_probe

DB, API, NET = "cr-exp-load-db", "cr-exp-load-api", "cr-exp-load"
PORT_DB, PORT_API = 15443, 18110
VOL = "cr-exp-load"
ROWS = 5_000_000
STEPS = [25, 50, 75, 100, 150, 200, 300, 400, 600, 800, 1200, 1600]
STEP_SECONDS = 20.0
LIMIT_MS = 300.0
PROFILE_SECONDS = 30


def urls(n: int = 500) -> list[str]:
    """Requests for one hour of one-minute bars, one symbol, within the most recent day."""
    rng = random.Random(pg.SEED)
    last_day = pg.DATA_END - timedelta(days=1)
    out = []
    for _ in range(n):
        start = last_day + timedelta(seconds=rng.randrange(0, 23 * 3600))
        query = urllib.parse.urlencode(
            {
                "symbol": rng.choice(SYMBOLS),
                "start": start.isoformat(),
                "end": (start + timedelta(hours=1)).isoformat(),
                "interval": "1m",
            }
        )
        out.append(f"http://127.0.0.1:{PORT_API}/bars?{query}")
    return out


async def ensure_db() -> None:
    if pg.running(DB):
        return
    pg.remove(DB)
    sh("docker", "network", "create", NET, check=False)
    pg.volume(VOL)
    pg.start_db(DB, PORT_DB, VOL, network=NET)
    conn = await pg.connect(PORT_DB)
    try:
        await pg.load(conn, ROWS, "hypertable")
    finally:
        await conn.close()


def start_api(digest: str) -> None:
    pg.remove(API)
    secret = DATA / "load-db-password"
    secret.write_text(pg.PASSWORD)
    sh(
        "docker", "run", "-d", "--name", API, "--network", NET, "--cpus", "1",
        "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",  # noqa: S108
        "-e", f"PGHOST={DB}", "-e", "PGDATABASE=meridian", "-e", "PGUSER=postgres",
        "-e", "PGPASSWORD_FILE=/run/secrets/pw", "-v", f"{secret}:/run/secrets/pw:ro",
        "-p", f"127.0.0.1:{PORT_API}:8000", f"{REGISTRY_HOST}/{REPO}@{digest}",
    )  # fmt: skip
    wait_until(lambda: http_ok(f"http://127.0.0.1:{PORT_API}/readyz"), 60, what="load api")


def step_stats(path: Path) -> dict[str, Any]:
    records = load(path)
    lat = sorted(r["latency"] * 1000 for r in records)
    failed = sum(1 for r in records if not r["ok"])
    q = statistics.quantiles(lat, n=100, method="inclusive")
    return {
        "requests": len(records),
        "failed": failed,
        "p50_ms": round(q[49], 1),
        "p95_ms": round(q[94], 1),
        "p99_ms": round(q[98], 1),
    }


async def ladder(label: str) -> tuple[list[dict[str, Any]], int]:
    targets = urls()
    out_dir = DATA / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    await run_probe(targets, 20, 2.0, out_dir / f"load-{label}-warm.jsonl", 10.0, keepalive=True)
    steps: list[dict[str, Any]] = []
    capacity = 0
    for rate in STEPS:
        path = out_dir / f"load-{label}-{rate}.jsonl"
        await run_probe(targets, float(rate), 2.0, path, STEP_SECONDS, keepalive=True)
        stats = {"rate_rps": rate, **step_stats(path)}
        steps.append(stats)
        print(json.dumps(stats), flush=True)
        if stats["failed"] or stats["p99_ms"] > LIMIT_MS:
            break
        capacity = rate
        await asyncio.sleep(3)
    return steps, capacity


async def profile(label: str, rate: int) -> str:
    """Record where the api process spends its time while under load at `rate`."""
    out_dir = RESULTS / "profiles"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir.chmod(0o777)
    targets = urls()
    probe = asyncio.create_task(
        run_probe(
            targets,
            float(rate),
            2.0,
            DATA / "probe" / f"load-{label}-profile.jsonl",
            PROFILE_SECONDS + 25.0,
            keepalive=True,
        )  # fmt: skip
    )
    await asyncio.sleep(3)
    # py-spy runs in a second container that shares the api's process namespace; the api
    # image itself carries no profiler.
    cmd = (
        "pip install -q py-spy >/dev/null 2>&1 && "
        f"py-spy record --pid $(cat /proc/1/task/1/children) --duration {PROFILE_SECONDS} "
        f"--rate 200 --format raw --output /out/{label}.txt >/dev/null 2>&1 ; "
        f"py-spy record --pid $(cat /proc/1/task/1/children) --duration 10 "
        f"--rate 200 --idle --format raw --output /out/{label}-with-idle.txt >/dev/null 2>&1"
    )
    await asyncio.to_thread(
        sh,
        "docker", "run", "--rm", "--pid", f"container:{API}", "--cap-add", "SYS_PTRACE",
        "--user", "root", "-v", f"{out_dir}:/out", "--entrypoint", "sh",
        "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
        "-c", cmd,
    )  # fmt: skip
    await probe
    return str(out_dir / f"{label}.txt")


def top_frames(raw_path: str, n: int = 12) -> list[dict[str, Any]]:
    """Share of samples by innermost frame and by any-frame, from py-spy's raw output."""
    leaf: dict[str, int] = {}
    anywhere: dict[str, int] = {}
    total = 0
    for line in Path(raw_path).read_text().splitlines():
        stack, _, count = line.rpartition(" ")
        if not stack or not count.isdigit():
            continue
        c = int(count)
        total += c
        frames = stack.split(";")
        leaf[frames[-1]] = leaf.get(frames[-1], 0) + c
        for frame in set(frames):
            anywhere[frame] = anywhere.get(frame, 0) + c
    if not total:
        return []
    top = sorted(leaf.items(), key=lambda kv: -kv[1])[:n]
    return [
        {
            "frame": f,
            "self_share": round(c / total, 3),
            "total_share": round(anywhere[f] / total, 3),
        }
        for f, c in top
    ]


async def main_async(digest: str, label: str, do_profile: bool) -> None:
    await ensure_db()
    start_api(digest)
    steps, capacity = await ladder(label)
    payload: dict[str, Any] = {
        "label": label,
        "image": digest,
        "rows": ROWS,
        "api_cpu_limit": 1,
        "limit_p99_ms": LIMIT_MS,
        "steps": steps,
        "capacity_rps": capacity,
        "machine": machine_note(),
    }
    if do_profile:
        failing = steps[-1]["rate_rps"]
        start_api(digest)
        raw = await profile(label, failing)
        payload["profile_at_rps"] = failing
        payload["profile_top_frames"] = top_frames(raw)
        stats = sh("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}", API, DB)
        payload["cpu_after_profile"] = stats.split("\n")
    write_result(f"e7_load_{label}.json", payload)
    pg.remove(API)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="image digest")
    parser.add_argument("--label", required=True)
    parser.add_argument("--no-profile", action="store_true")
    args = parser.parse_args()
    asyncio.run(main_async(args.image, args.label, not args.no_profile))


if __name__ == "__main__":
    main()
