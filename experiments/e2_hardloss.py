"""Experiment 2: how much acknowledged data is lost when the database and its disk vanish?

A writer sends 2,000 rows a second. At a moment drawn from a seeded generator the
database container is killed and its data volume deleted. The database is rebuilt from
the base backup and whatever log reached a second volume. Two ways of getting the log
there are compared: archiving closed segments (with a 60-second timeout), and streaming
the log as it is written with pg_receivewal.

    python -m experiments.e2_hardloss
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from datetime import UTC, datetime
from typing import Any, Literal

import asyncpg

from coldrestore.generator import TickGenerator
from ops import pg
from ops.common import DB_IMAGE, machine_note, sh, summarize, write_result

Mode = Literal["archive", "stream"]
MAIN, RESTORED, RECEIVER = "cr-exp-main", "cr-exp-restore", "cr-exp-receiver"
PORT_MAIN, PORT_RESTORED = 15440, 15441
V_DATA, V_WAL, V_BACKUPS, V_RESTORE = (
    "cr-exp-data",
    "cr-exp-archive",
    "cr-exp-backups",
    "cr-exp-restore",
)
BASE_ROWS = 1_000_000
WRITE_RATE = 2000
BATCH_SECONDS = 0.1
KILL_WINDOW = (90.0, 150.0)
REPEATS = 5


async def write_until_killed(conn: asyncpg.Connection[Any], kill_at: float) -> int:
    """Write on a fixed schedule; kill the database at kill_at. Returns acknowledged rows."""
    gen = TickGenerator(pg.SEED + 2, datetime.now(tz=UTC), WRITE_RATE, first_trade_id=BASE_ROWS + 1)
    per_batch = int(WRITE_RATE * BATCH_SECONDS)
    acknowledged = 0
    started = time.monotonic()
    killer: asyncio.Task[str] | None = None
    i = 0
    while True:
        if killer is None and time.monotonic() - started >= kill_at:
            # SIGKILL from outside: no shutdown checkpoint, no final segment switch.
            killer = asyncio.create_task(asyncio.to_thread(sh, "docker", "kill", MAIN))
        try:
            await pg.copy_block(conn, gen.block(per_batch))
        except (asyncpg.PostgresError, OSError, asyncpg.InterfaceError):
            break
        acknowledged += per_batch
        i += 1
        delay = started + i * BATCH_SECONDS - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    if killer is not None:
        await killer
    return acknowledged


def start_receiver() -> None:
    """Stream the log to the second volume as it is written, through a replication slot."""
    common = [
        "docker", "run", "--user", "postgres", "--network", f"container:{MAIN}",
        "-v", f"{V_WAL}:/archive", "--entrypoint", "pg_receivewal",
    ]  # fmt: skip
    target = ["-h", "127.0.0.1", "-U", "postgres", "-D", "/archive", "--slot", "receiver"]
    sh(*common, "--rm", DB_IMAGE, *target, "--create-slot")
    sh(*common, "-d", "--name", RECEIVER, DB_IMAGE, *target, "--synchronous")


def finish_partial_segment() -> None:
    """The segment being received when the stream broke is kept as *.partial; restoring
    from it means giving it its final name, as the PostgreSQL documentation describes."""
    sh(
        "docker", "run", "--rm", "--user", "postgres", "--network", "none",
        "-v", f"{V_WAL}:/archive", "--entrypoint", "sh", DB_IMAGE, "-c",
        'for f in /archive/*.partial; do [ -e "$f" ] && mv "$f" "${f%.partial}"; done; true',
    )  # fmt: skip


async def one_run(mode: Mode, kill_at: float) -> dict[str, Any]:
    pg.remove(RECEIVER, MAIN, RESTORED)
    for vol in (V_DATA, V_WAL, V_BACKUPS):
        pg.volume(vol)
    pg.own_by_postgres(V_WAL, "/archive")
    pg.own_by_postgres(V_BACKUPS, "/backups")
    settings = {"archive_mode": "on", "archive_timeout": "60"} if mode == "archive" else {}
    pg.start_db(
        MAIN, PORT_MAIN, V_DATA,
        mounts={V_WAL: "/archive", V_BACKUPS: "/backups"}, settings=settings,
    )  # fmt: skip
    conn = await pg.connect(PORT_MAIN)
    if mode == "archive":
        await pg.set_archive_command(conn, "/bin/true")
    await pg.load(conn, BASE_ROWS, "hypertable")
    if mode == "archive":
        await pg.set_archive_command(conn, pg.ARCHIVE_CMD)
    else:
        start_receiver()
    pg.base_backup(MAIN)
    acknowledged = await write_until_killed(conn, kill_at)
    conn.terminate()

    pg.remove(RECEIVER, MAIN)
    sh("docker", "volume", "rm", "-f", V_DATA)
    if mode == "stream":
        finish_partial_segment()

    started = time.monotonic()
    pg.restore(
        RESTORED, PORT_RESTORED, V_RESTORE, V_BACKUPS,
        wal_mounts={V_WAL: "/archive:ro"},
        restore_command="cp /archive/%f %p",
        target_name=None,
    )  # fmt: skip
    rconn = await pg.wait_recovered(PORT_RESTORED, RESTORED)
    recovery_s = time.monotonic() - started
    try:
        restored = await rconn.fetchval("SELECT count(*) FROM ticks") - BASE_ROWS
    finally:
        await rconn.close()
    pg.remove(RESTORED)
    lost = acknowledged - restored
    return {
        "mode": mode,
        "killed_after_seconds": round(kill_at, 1),
        "acknowledged_rows": acknowledged,
        "restored_rows": restored,
        "lost_rows": lost,
        "lost_seconds": round(lost / WRITE_RATE, 2),
        "recovery_seconds": round(recovery_s, 2),
    }


async def main_async(modes: list[Mode], repeats: int, out: str) -> None:
    rng = random.Random(pg.SEED)
    kill_times = [rng.uniform(*KILL_WINDOW) for _ in range(repeats)]
    runs: list[dict[str, Any]] = []
    for mode in modes:
        for kill_at in kill_times:
            runs.append(await one_run(mode, kill_at))
            print(json.dumps(runs[-1]), flush=True)
            payload: dict[str, Any] = {
                "write_rate_rows_per_s": WRITE_RATE,
                "batch_seconds": BATCH_SECONDS,
                "archive_timeout_seconds": 60,
                "runs": runs,
                "machine": machine_note(),
            }
            for m in {r["mode"] for r in runs}:
                payload[f"lost_seconds_{m}"] = summarize(
                    [r["lost_seconds"] for r in runs if r["mode"] == m]
                )
            write_result(out, payload)
    for vol in (V_DATA, V_WAL, V_BACKUPS, V_RESTORE):
        sh("docker", "volume", "rm", "-f", vol, check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modes", nargs="+", default=["archive", "stream"])
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--out", default="e2_hardloss.json")
    args = parser.parse_args()
    asyncio.run(main_async(args.modes, args.repeats, args.out))


if __name__ == "__main__":
    main()
