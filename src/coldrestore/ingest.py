"""Reads trades from a feed and writes them to the ticks table in batches."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import websockets
from prometheus_client import start_http_server

from coldrestore.config import Settings
from coldrestore.db import create_pool
from coldrestore.generator import SYMBOLS, TickGenerator
from coldrestore.metrics import INGEST_LAG, INGEST_RECONNECTS, TICKS_WRITTEN

log = logging.getLogger("ingest")

Row = tuple[datetime, str, int, float, float, bytes]
COLUMNS = ("ts", "symbol", "trade_id", "price", "qty", "side")
KRAKEN_URL = "wss://ws.kraken.com/v2"


def parse_kraken(message: str) -> list[Row]:
    """Turn one Kraken v2 websocket message into rows. Non-trade messages give no rows."""
    payload: Any = json.loads(message)
    if not isinstance(payload, dict) or payload.get("channel") != "trade":
        return []
    rows: list[Row] = []
    for trade in payload.get("data", []):
        rows.append(
            (
                datetime.fromisoformat(trade["timestamp"].replace("Z", "+00:00")),
                str(trade["symbol"]),
                int(trade["trade_id"]),
                float(trade["price"]),
                float(trade["qty"]),
                b"b" if trade["side"] == "buy" else b"s",
            )
        )
    return rows


async def kraken_batches(symbols: tuple[str, ...], flush_s: float) -> AsyncIterator[list[Row]]:
    """Yield batches of rows from the live feed, reconnecting with backoff."""
    backoff = 1.0
    while True:
        try:
            async with websockets.connect(KRAKEN_URL, ping_interval=20) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "method": "subscribe",
                            "params": {
                                "channel": "trade",
                                "symbol": list(symbols),
                                "snapshot": False,
                            },
                        }
                    )
                )
                backoff = 1.0
                batch: list[Row] = []
                deadline = time.monotonic() + flush_s
                while True:
                    timeout = max(0.0, deadline - time.monotonic())
                    try:
                        message = await asyncio.wait_for(ws.recv(), timeout=timeout)
                        batch.extend(parse_kraken(str(message)))
                    except TimeoutError:
                        pass
                    if time.monotonic() >= deadline:
                        if batch:
                            yield batch
                            batch = []
                        deadline = time.monotonic() + flush_s
        except (OSError, websockets.WebSocketException) as exc:
            INGEST_RECONNECTS.inc()
            log.warning("feed disconnected (%s); retrying in %.0f s", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


async def synthetic_batches(rate: int, seed: int, flush_s: float) -> AsyncIterator[list[Row]]:
    """Yield batches from the seeded generator at a fixed rate, on a fixed schedule."""
    gen = TickGenerator(seed, datetime.now(tz=UTC), float(rate))
    per_batch = max(1, int(rate * flush_s))
    next_at = time.monotonic()
    while True:
        yield gen.block(per_batch).records()
        next_at += flush_s
        await asyncio.sleep(max(0.0, next_at - time.monotonic()))


async def write_batch(pool: asyncpg.Pool[Any], rows: list[Row]) -> None:
    async with pool.acquire() as conn:
        await conn.copy_records_to_table("ticks", records=rows, columns=COLUMNS)


async def run(source: str, rate: int, seed: int, flush_s: float) -> None:
    settings = Settings.from_env()
    pool = await create_pool(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    batches = (
        kraken_batches(SYMBOLS, flush_s)
        if source == "kraken"
        else synthetic_batches(rate, seed, flush_s)
    )
    try:
        async for rows in batches:
            await write_batch(pool, rows)
            TICKS_WRITTEN.labels(source=source).inc(len(rows))
            newest = max(r[0] for r in rows)
            INGEST_LAG.set(max(0.0, (datetime.now(tz=UTC) - newest).total_seconds()))
            if stop.is_set():
                break
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("kraken", "synthetic"), default="kraken")
    parser.add_argument("--rate", type=int, default=2000, help="rows per second (synthetic)")
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--flush-seconds", type=float, default=0.5)
    parser.add_argument("--metrics-port", type=int, default=9100)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    start_http_server(args.metrics_port)
    asyncio.run(run(args.source, args.rate, args.seed, args.flush_seconds))


if __name__ == "__main__":
    main()
