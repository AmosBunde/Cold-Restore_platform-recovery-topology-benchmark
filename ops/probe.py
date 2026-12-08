"""A client that sends requests on a fixed schedule and records every outcome.

A late response does not delay the next request, so an outage shows up as the full count
of requests that would have been sent during it. Stop it with SIGTERM or SIGINT.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import time
from pathlib import Path
from typing import Any

import aiohttp


async def one(
    session: aiohttp.ClientSession, url: str, sent_at: float, timeout_s: float
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
            await resp.read()
            status: int | str = resp.status
    except TimeoutError:
        status = "timeout"
    except aiohttp.ClientError as exc:
        status = type(exc).__name__
    return {
        "t": round(sent_at, 4),
        "ok": status == 200,
        "status": status,
        "latency": round(time.perf_counter() - started, 4),
    }


async def run(
    urls: list[str],
    rate: float,
    timeout_s: float,
    out: Path,
    duration: float | None,
    keepalive: bool = False,
) -> None:
    """Send requests at `rate` per second, taking URLs from the list in turn."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    interval = 1.0 / rate
    pending: set[asyncio.Task[dict[str, Any]]] = set()
    # By default a new connection per request: a deploy must not be hidden by a kept-alive
    # connection to a replica that happens to survive. The load test keeps connections.
    connector = aiohttp.TCPConnector(force_close=not keepalive, limit=0)
    with out.open("w") as fh:

        def finished(task: asyncio.Task[dict[str, Any]]) -> None:
            # Each outcome is written as it arrives, so a long run holds nothing in memory.
            pending.discard(task)
            fh.write(json.dumps(task.result()) + "\n")

        async with aiohttp.ClientSession(connector=connector) as session:
            started = time.monotonic()
            n = 0
            while not stop.is_set():
                if duration is not None and time.monotonic() - started >= duration:
                    break
                url = urls[n % len(urls)]
                task = asyncio.create_task(one(session, url, time.time(), timeout_s))
                pending.add(task)
                task.add_done_callback(finished)
                n += 1
                delay = started + n * interval - time.monotonic()
                if delay > 0:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                    except TimeoutError:
                        pass
            if pending:
                await asyncio.wait(pending)


def load(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--rate", type=float, default=50.0)
    parser.add_argument("--timeout", type=float, default=1.0)
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run([args.url], args.rate, args.timeout, args.out, args.duration))


if __name__ == "__main__":
    main()
