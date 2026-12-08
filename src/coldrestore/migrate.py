"""Applies the schema and the per-service grants. Run by the owner role, once per release."""

from __future__ import annotations

import argparse
import asyncio
from typing import get_args

import asyncpg

from coldrestore.config import Settings
from coldrestore.db import Layout, apply_schema

GRANTS = """
GRANT INSERT ON ticks TO cr_ingest;
GRANT SELECT ON ticks TO cr_events, cr_api;
GRANT SELECT, INSERT, UPDATE ON bars_1m TO cr_events;
GRANT SELECT, INSERT ON events TO cr_events;
GRANT SELECT ON bars_1m, events TO cr_api;
"""


async def run(layout: Layout, grants: bool) -> None:
    cfg = Settings.from_env()
    conn = await asyncpg.connect(
        host=cfg.pg_host,
        port=cfg.pg_port,
        database=cfg.pg_database,
        user=cfg.pg_user,
        password=cfg.pg_password or None,
    )
    try:
        await apply_schema(conn, layout)
        if grants:
            await conn.execute(GRANTS)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layout", choices=get_args(Layout), default="hypertable")
    parser.add_argument("--no-grants", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.layout, not args.no_grants))


if __name__ == "__main__":
    main()
