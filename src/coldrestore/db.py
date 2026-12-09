"""Connection pool and schema for the three table layouts the study compares."""

from __future__ import annotations

from typing import Any, Literal

import asyncpg

from coldrestore.config import Settings

Layout = Literal["plain", "hypertable", "compressed"]

TICKS = """
CREATE TABLE IF NOT EXISTS ticks (
    ts        timestamptz      NOT NULL,
    symbol    text             NOT NULL,
    trade_id  bigint           NOT NULL,
    price     double precision NOT NULL,
    qty       double precision NOT NULL,
    side      "char"           NOT NULL
)
"""

DERIVED = """
CREATE TABLE IF NOT EXISTS bars_1m (
    bucket  timestamptz      NOT NULL,
    symbol  text             NOT NULL,
    open    double precision NOT NULL,
    high    double precision NOT NULL,
    low     double precision NOT NULL,
    close   double precision NOT NULL,
    volume  double precision NOT NULL,
    trades  integer          NOT NULL,
    PRIMARY KEY (symbol, bucket)
);
CREATE TABLE IF NOT EXISTS events (
    ts         timestamptz      NOT NULL,
    symbol     text             NOT NULL,
    kind       text             NOT NULL,
    magnitude  double precision NOT NULL,
    PRIMARY KEY (symbol, ts, kind)
);
"""


async def create_pool(settings: Settings) -> asyncpg.Pool[Any]:
    pool: asyncpg.Pool[Any] = await asyncpg.create_pool(
        host=settings.pg_host,
        port=settings.pg_port,
        database=settings.pg_database,
        user=settings.pg_user,
        password=settings.pg_password or None,
        min_size=settings.pool_min,
        max_size=settings.pool_max,
        command_timeout=30,
    )
    return pool


async def apply_schema(conn: asyncpg.Connection[Any], layout: Layout) -> None:
    """Create the tables for one layout. Safe to run again on the same layout."""
    await conn.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
    await conn.execute(TICKS)
    if layout == "plain":
        await conn.execute("CREATE INDEX IF NOT EXISTS ticks_symbol_ts ON ticks (symbol, ts)")
    else:
        await conn.execute(
            "SELECT create_hypertable('ticks', 'ts', chunk_time_interval => interval '1 day',"
            " if_not_exists => true, create_default_indexes => false)"
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS ticks_symbol_ts ON ticks (symbol, ts)")
        # TimescaleDB's default index on ts alone made the planner read every symbol's rows
        # for a one-symbol window, because that index returns rows already in bucket order.
        await conn.execute("DROP INDEX IF EXISTS ticks_ts_idx")
    if layout == "compressed":
        await conn.execute(
            "ALTER TABLE ticks SET (timescaledb.compress,"
            " timescaledb.compress_segmentby = 'symbol',"
            " timescaledb.compress_orderby = 'ts')"
        )
    await conn.execute(DERIVED)


async def compress_all_chunks(conn: asyncpg.Connection[Any]) -> int:
    """Compress every chunk of ticks that is not compressed yet. Returns how many."""
    rows = await conn.fetch(
        "SELECT compress_chunk(c, if_not_compressed => true) FROM show_chunks('ticks') c"
    )
    return len(rows)
