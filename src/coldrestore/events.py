"""Turns ticks into one-minute bars and into "large move" events."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from typing import Any

import asyncpg
from prometheus_client import start_http_server

from coldrestore.config import Settings
from coldrestore.db import create_pool
from coldrestore.metrics import BARS_UPSERTED, EVENTS_WRITTEN

log = logging.getLogger("events")

# Recompute the last few minutes on every pass, so late ticks are picked up.
UPSERT_BARS = """
INSERT INTO bars_1m (bucket, symbol, open, high, low, close, volume, trades)
SELECT time_bucket('1 minute', ts), symbol,
       first(price, ts), max(price), min(price), last(price, ts), sum(qty), count(*)
FROM ticks
WHERE ts >= now() - make_interval(mins => $1)
GROUP BY 1, 2
ON CONFLICT (symbol, bucket) DO UPDATE SET
    open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
    close = EXCLUDED.close, volume = EXCLUDED.volume, trades = EXCLUDED.trades
"""

# A bar that has closed and moved more than the threshold becomes an event, once.
INSERT_EVENTS = """
INSERT INTO events (ts, symbol, kind, magnitude)
SELECT bucket, symbol, 'large_move', close / open - 1
FROM bars_1m
WHERE bucket >= now() - make_interval(mins => $1)
  AND bucket < date_trunc('minute', now())
  AND abs(close / open - 1) >= $2
ON CONFLICT DO NOTHING
"""


def rows_affected(status: str) -> int:
    """Read the row count from a command tag such as 'INSERT 0 12'."""
    parts = status.split()
    return int(parts[-1]) if parts and parts[-1].isdigit() else 0


async def one_pass(conn: asyncpg.Connection[Any], lookback_min: int, threshold: float) -> None:
    bars = rows_affected(await conn.execute(UPSERT_BARS, lookback_min))
    events = rows_affected(await conn.execute(INSERT_EVENTS, lookback_min, threshold))
    BARS_UPSERTED.inc(bars)
    if events:
        EVENTS_WRITTEN.labels(kind="large_move").inc(events)


async def run(interval_s: float, lookback_min: int, threshold: float) -> None:
    pool = await create_pool(Settings.from_env())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        while not stop.is_set():
            try:
                async with pool.acquire() as conn:
                    await one_pass(conn, lookback_min, threshold)
            except (asyncpg.PostgresError, OSError) as exc:
                log.warning("pass failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
            except TimeoutError:
                pass
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval-seconds", type=float, default=5.0)
    parser.add_argument("--lookback-minutes", type=int, default=3)
    parser.add_argument("--threshold", type=float, default=0.005)
    parser.add_argument("--metrics-port", type=int, default=9101)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    start_http_server(args.metrics_port)
    asyncio.run(run(args.interval_seconds, args.lookback_minutes, args.threshold))


if __name__ == "__main__":
    main()
