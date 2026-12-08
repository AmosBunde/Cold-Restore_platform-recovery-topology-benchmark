"""Experiment 3: what the storage policy costs and buys at 20 million rows.

Three layouts of the same data: a plain table with a B-tree index, a hypertable with
one-day chunks, and that hypertable compressed. Measured: size, bulk ingest rate, two
queries, and the time to remove the oldest quarter.

    python -m experiments.e3_storage
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from datetime import timedelta
from typing import Any

import asyncpg

from coldrestore.db import Layout
from coldrestore.generator import SYMBOLS
from ops import pg
from ops.common import SECRETS, machine_note, sh, write_result

NAME, PORT, VOL = "cr-exp-store", 15442, "cr-exp-store"
ROWS = 20_000_000
RECENT_RUNS, RECENT_WARMUP = 200, 20
RANGE_RUNS = 10

RECENT = """
SELECT time_bucket('1 minute', ts) AS bucket, first(price, ts), max(price), min(price),
       last(price, ts), sum(qty), count(*)
FROM ticks WHERE symbol = $1 AND ts >= $2 AND ts < $3
GROUP BY 1 ORDER BY 1
"""
WHOLE_RANGE = """
SELECT time_bucket('1 day', ts) AS day, symbol, sum(qty) FROM ticks GROUP BY 1, 2
"""


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=20, method="inclusive")[18]


async def time_query(conn: asyncpg.Connection[Any], sql: str, *args: Any) -> float:
    started = time.perf_counter()
    await conn.fetch(sql, *args)
    return (time.perf_counter() - started) * 1000


async def size_bytes(conn: asyncpg.Connection[Any], layout: Layout) -> int:
    sql = (
        "SELECT pg_total_relation_size('ticks')"
        if layout == "plain"
        else "SELECT hypertable_size('ticks')"
    )
    return int(await conn.fetchval(sql))


async def one_layout(layout: Layout, rows: int) -> dict[str, Any]:
    pg.remove(NAME)
    pg.volume(VOL)
    pg.start_db(NAME, PORT, VOL)
    conn = await pg.connect(PORT)
    days = rows // pg.ROWS_PER_DAY
    out: dict[str, Any] = {"layout": layout, "rows": rows}
    try:
        out["load"] = await pg.load(conn, rows, layout)
        out["bytes"] = await size_bytes(conn, layout)
        out["bytes_per_row"] = round(out["bytes"] / rows, 1)

        # Recent-window query: one hour of one-minute bars, most recent day, one symbol.
        rng = random.Random(pg.SEED)
        last_day = pg.DATA_END - timedelta(days=1)
        params = []
        for _ in range(RECENT_WARMUP + RECENT_RUNS):
            start = last_day + timedelta(seconds=rng.uniform(0, 23 * 3600))
            params.append((rng.choice(SYMBOLS), start, start + timedelta(hours=1)))
        times = [await time_query(conn, RECENT, *p) for p in params][RECENT_WARMUP:]
        out["recent_window_ms"] = {
            "p50": round(statistics.median(times), 2),
            "p95": round(p95(times), 2),
            "n": len(times),
        }
        await time_query(conn, WHOLE_RANGE)
        times = [await time_query(conn, WHOLE_RANGE) for _ in range(RANGE_RUNS)]
        out["whole_range_ms"] = {
            "p50": round(statistics.median(times), 1),
            "p95": round(p95(times), 1),
            "n": len(times),
        }

        # Retention: remove the oldest quarter.
        cutoff = pg.DATA_END - timedelta(days=days) + timedelta(days=days // 4)
        expected = rows // 4
        before = await conn.fetchval("SELECT count(*) FROM ticks")
        started = time.perf_counter()
        if layout == "plain":
            await conn.execute("DELETE FROM ticks WHERE ts < $1", cutoff, timeout=3600)
            method = "DELETE"
        else:
            await conn.fetch("SELECT drop_chunks('ticks', older_than => $1::timestamptz)", cutoff)
            method = "drop_chunks"
        elapsed = time.perf_counter() - started
        after = await conn.fetchval("SELECT count(*) FROM ticks")
        out["retention"] = {
            "method": method,
            "seconds": round(elapsed, 4),
            "rows_removed": before - after,
            "rows_expected": expected,
            "bytes_after": await size_bytes(conn, layout),
        }
        if layout == "plain":
            started = time.perf_counter()
            await conn.execute("VACUUM ticks", timeout=3600)
            out["retention"]["vacuum_seconds"] = round(time.perf_counter() - started, 2)
            out["retention"]["bytes_after_vacuum"] = await size_bytes(conn, layout)
    finally:
        await conn.close()
        pg.remove(NAME)
        sh("docker", "volume", "rm", "-f", VOL, check=False)
    return out


async def live_sample(source_port: int, password: str) -> dict[str, Any]:
    """Compression ratio on ticks recorded from the live feed, for comparison."""
    src = await asyncpg.connect(
        host="127.0.0.1", port=source_port, user="postgres", database="meridian",
        password=password,
    )  # fmt: skip
    try:
        records = await src.fetch("SELECT ts, symbol, trade_id, price, qty, side FROM ticks")
    finally:
        await src.close()
    pg.remove(NAME)
    pg.volume(VOL)
    pg.start_db(NAME, PORT, VOL)
    conn = await pg.connect(PORT)
    try:
        from coldrestore.db import apply_schema, compress_all_chunks

        await apply_schema(conn, "compressed")
        await conn.copy_records_to_table(
            "ticks", records=[tuple(r) for r in records], columns=pg.COLUMNS
        )
        await conn.execute("VACUUM (ANALYZE) ticks")
        before = await size_bytes(conn, "compressed")
        await compress_all_chunks(conn)
        after = await size_bytes(conn, "compressed")
    finally:
        await conn.close()
        pg.remove(NAME)
        sh("docker", "volume", "rm", "-f", VOL, check=False)
    return {
        "rows": len(records),
        "bytes_uncompressed_hypertable": before,
        "bytes_compressed": after,
        "ratio": round(before / after, 2),
    }


async def main_async(layouts: list[Layout], rows: int, out: str, live: bool, password: str) -> None:
    results = [await one_layout(layout, rows) for layout in layouts]
    for r in results:
        print(json.dumps(r), flush=True)
    payload: dict[str, Any] = {"layouts": results, "machine": machine_note()}
    if live:
        payload["live_sample"] = await live_sample(15432, password)
    write_result(out, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layouts", nargs="+", default=["plain", "hypertable", "compressed"])
    parser.add_argument("--rows", type=int, default=ROWS)
    parser.add_argument("--out", default="e3_storage.json")
    parser.add_argument("--no-live-sample", action="store_true")
    args = parser.parse_args()
    password = (SECRETS / "postgres_password").read_text().strip()
    asyncio.run(main_async(args.layouts, args.rows, args.out, not args.no_live_sample, password))


if __name__ == "__main__":
    main()
