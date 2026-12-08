"""Experiment 1: point-in-time recovery at three sizes, on two table layouts.

For each size and layout: load, take a base backup, write for two minutes while recording
a named target in the middle, then restore to that target three times into an empty data
directory and check the restored table against what was recorded.

    python -m experiments.e1_pitr --rows 1 5 20 --layouts plain compressed
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

from coldrestore.db import Layout
from coldrestore.generator import TickGenerator
from ops import pg
from ops.common import RESULTS, machine_note, summarize, write_result

MAIN, RESTORED = "cr-exp-main", "cr-exp-restore"
PORT_MAIN, PORT_RESTORED = 15440, 15441
V_DATA, V_ARCHIVE, V_BACKUPS, V_RESTORE = (
    "cr-exp-data",
    "cr-exp-archive",
    "cr-exp-backups",
    "cr-exp-restore",
)
WRITE_RATE = 2000
WRITE_SECONDS = 120
TARGET_AT = 60
BATCH_SECONDS = 0.5
REPEATS = 3


async def write_with_target(conn: Any, loaded: int) -> dict[str, int]:
    """Write for two minutes on a fixed schedule; name a restore point halfway."""
    gen = TickGenerator(pg.SEED + 1, datetime.now(tz=UTC), WRITE_RATE, first_trade_id=loaded + 1)
    per_batch = int(WRITE_RATE * BATCH_SECONDS)
    written = 0
    target: dict[str, int] = {}
    started = time.monotonic()
    batches = int(WRITE_SECONDS / BATCH_SECONDS)
    for i in range(batches):
        await pg.copy_block(conn, gen.block(per_batch))
        written += per_batch
        if not target and (i + 1) * BATCH_SECONDS >= TARGET_AT:
            # The batch above has committed, and this connection is the only writer, so
            # the table holds exactly loaded + written rows at this point in the log.
            await conn.fetchval("SELECT pg_create_restore_point('target')")
            target = {"rows": loaded + written, "max_trade_id": loaded + written}
        delay = started + (i + 1) * BATCH_SECONDS - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    target["rows_at_end"] = loaded + written
    return target


async def one_config(rows: int, layout: Layout) -> dict[str, Any]:
    pg.remove(MAIN, RESTORED)
    for vol in (V_DATA, V_ARCHIVE, V_BACKUPS):
        pg.volume(vol)
    pg.own_by_postgres(V_ARCHIVE, "/archive")
    pg.own_by_postgres(V_BACKUPS, "/backups")
    # Archiving is on from the start but discards segments during the bulk load: the log
    # written before the base backup is never needed to restore from that backup.
    pg.start_db(
        MAIN, PORT_MAIN, V_DATA,
        mounts={V_ARCHIVE: "/archive", V_BACKUPS: "/backups"},
        settings={"archive_mode": "on", "archive_timeout": "60"},
    )  # fmt: skip
    conn = await pg.connect(PORT_MAIN)
    result: dict[str, Any] = {"rows": rows, "layout": layout}
    try:
        await pg.set_archive_command(conn, "/bin/true")
        result["load"] = await pg.load(conn, rows, layout)
        result["table_bytes"] = await conn.fetchval(
            "SELECT pg_total_relation_size('ticks')"
            if layout == "plain"
            else "SELECT hypertable_size('ticks')"
        )
        await pg.set_archive_command(conn, pg.ARCHIVE_CMD)
        result["backup_seconds"] = round(pg.base_backup(MAIN), 2)
        result["backup_bytes"] = pg.dir_bytes(MAIN, "/backups/base")
        target = await write_with_target(conn, rows)
        await pg.wait_archived(conn)
        result["target"] = target
        result["archive_bytes"] = pg.dir_bytes(MAIN, "/archive")
    finally:
        await conn.close()

    restores = []
    for repeat in range(REPEATS):
        pg.remove(RESTORED)
        started = time.monotonic()
        copy_s = pg.restore(
            RESTORED, PORT_RESTORED, V_RESTORE, V_BACKUPS,
            wal_mounts={V_ARCHIVE: "/archive:ro"},
            restore_command="cp /archive/%f %p",
            target_name="target",
        )  # fmt: skip
        rconn = await pg.wait_recovered(PORT_RESTORED, RESTORED)
        total = time.monotonic() - started
        try:
            got_rows = await rconn.fetchval("SELECT count(*) FROM ticks")
            got_max = await rconn.fetchval("SELECT max(trade_id) FROM ticks")
        finally:
            await rconn.close()
        restores.append(
            {
                "repeat": repeat,
                "recovery_seconds": round(total, 2),
                "copy_seconds": round(copy_s, 2),
                "replay_seconds": round(total - copy_s, 2),
                "rows": got_rows,
                "max_trade_id": got_max,
                "exact": got_rows == target["rows"] and got_max == target["max_trade_id"],
            }
        )
        print(json.dumps({"rows": rows, "layout": layout, **restores[-1]}), flush=True)
    result["restores"] = restores
    result["recovery_seconds"] = summarize([r["recovery_seconds"] for r in restores])
    result["all_exact"] = all(r["exact"] for r in restores)
    pg.remove(MAIN, RESTORED)
    for vol in (V_DATA, V_ARCHIVE, V_BACKUPS, V_RESTORE):
        pg.sh("docker", "volume", "rm", "-f", vol, check=False)
    return result


async def main_async(sizes: list[int], layouts: list[Layout], out: str) -> None:
    path = RESULTS / out
    configs: list[dict[str, Any]] = json.loads(path.read_text())["configs"] if path.exists() else []
    done = {(c["rows"], c["layout"]) for c in configs}
    for millions in sizes:
        for layout in layouts:
            rows = millions * 1_000_000
            if (rows, layout) in done:
                continue
            configs.append(await one_config(rows, layout))
            write_result(
                out,
                {
                    "write_rate_rows_per_s": WRITE_RATE,
                    "write_seconds": WRITE_SECONDS,
                    "target_at_seconds": TARGET_AT,
                    "page_cache": "warm: the backup had just been written when it was restored",
                    "configs": configs,
                    "machine": machine_note(),
                },
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, nargs="+", default=[1, 5, 20], help="millions")
    parser.add_argument("--layouts", nargs="+", default=["plain", "compressed"])
    parser.add_argument("--out", default="e1_pitr.json")
    args = parser.parse_args()
    asyncio.run(main_async(args.rows, args.layouts, args.out))


if __name__ == "__main__":
    main()
