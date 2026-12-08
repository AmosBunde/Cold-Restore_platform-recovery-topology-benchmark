"""Throwaway PostgreSQL instances for the experiments: start, load, back up, restore.

Backup and recovery use only what PostgreSQL ships: pg_basebackup, archive_command,
restore_command and pg_receivewal.
"""

from __future__ import annotations

import asyncio
import io
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import numpy as np
import pyarrow as pa
import pyarrow.csv as pacsv

from coldrestore.db import Layout, apply_schema, compress_all_chunks
from coldrestore.generator import SYMBOLS, Block, TickGenerator
from ops.common import DB_IMAGE, require_disk, sh

SEED = 20261208
PASSWORD = "experiment-only"  # noqa: S105 - throwaway instances bound to localhost
DATA_END = datetime(2026, 12, 1, tzinfo=UTC)
ROWS_PER_DAY = 1_000_000
BLOCK_ROWS = 1_000_000
COLUMNS = ["ts", "symbol", "trade_id", "price", "qty", "side"]
_SYMBOLS = np.array(SYMBOLS)
PGDATA = "/var/lib/postgresql/data"
ARCHIVE_CMD = "test ! -f /archive/%f && cp %p /archive/%f"


def volume(name: str, fresh: bool = True) -> None:
    if fresh:
        sh("docker", "volume", "rm", "-f", name, check=False)
    sh("docker", "volume", "create", name)


def remove(*containers: str) -> None:
    for c in containers:
        sh("docker", "rm", "-f", "-v", c, check=False)


def own_by_postgres(vol: str, path: str) -> None:
    """A new volume is root-owned; the server writes to it as postgres."""
    sh(
        "docker", "run", "--rm", "--user", "root", "--network", "none",
        "-v", f"{vol}:{path}", "--entrypoint", "chown", DB_IMAGE, "postgres:postgres", path,
    )  # fmt: skip


def start_db(
    name: str,
    port: int,
    data_vol: str,
    mounts: dict[str, str] | None = None,
    settings: dict[str, str] | None = None,
    network: str | None = None,
) -> None:
    """Start an instance. mounts maps volume name to path inside the container."""
    args = [
        "docker", "run", "-d", "--name", name, "--shm-size", "1g",
        "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-e", "POSTGRES_DB=meridian",
        # Keep the image's self-tuning modest: this machine is shared.
        "-e", "TS_TUNE_MEMORY=4GB", "-e", "TS_TUNE_NUM_CPUS=4",
        "-p", f"127.0.0.1:{port}:5432", "-v", f"{data_vol}:{PGDATA}",
    ]  # fmt: skip
    if network:
        args += ["--network", network]
    for vol, path in (mounts or {}).items():
        args += ["-v", f"{vol}:{path}"]
    args += [DB_IMAGE, "postgres"]
    for key, value in {"max_wal_size": "2GB", **(settings or {})}.items():
        args += ["-c", f"{key}={value}"]
    sh(*args)


async def connect(port: int, timeout: float = 120.0) -> asyncpg.Connection[Any]:
    """Connect, retrying while the instance starts."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn: asyncpg.Connection[Any] = await asyncpg.connect(
                host="127.0.0.1", port=port, user="postgres", password=PASSWORD,
                database="meridian", timeout=5,
            )  # fmt: skip
            return conn
        except (TimeoutError, OSError, asyncpg.PostgresError):
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.2)


def block_csv(block: Block) -> bytes:
    """Encode a block as CSV in the column order of the ticks table."""
    table = pa.table(
        {
            "ts": pa.array(block.ts_us, type=pa.timestamp("us", tz="UTC")),
            "symbol": pa.array(_SYMBOLS[block.symbol_idx]),
            "trade_id": pa.array(block.trade_id),
            "price": pa.array(block.price),
            "qty": pa.array(block.qty),
            "side": pa.array(np.where(block.is_buy, "b", "s")),
        }
    )
    buf = io.BytesIO()
    pacsv.write_csv(table, buf, write_options=pacsv.WriteOptions(include_header=False))
    return buf.getvalue()


async def copy_block(conn: asyncpg.Connection[Any], block: Block) -> float:
    """COPY one block into ticks. Returns the seconds the COPY itself took."""
    payload = io.BytesIO(block_csv(block))
    started = time.perf_counter()
    await conn.copy_to_table("ticks", source=payload, columns=COLUMNS, format="csv")
    return time.perf_counter() - started


async def load(conn: asyncpg.Connection[Any], rows: int, layout: Layout) -> dict[str, float]:
    """Create the schema and load `rows` generated ticks ending at DATA_END."""
    require_disk()
    await apply_schema(conn, layout)
    days = rows / ROWS_PER_DAY
    gen = TickGenerator(SEED, DATA_END - timedelta(days=days), ROWS_PER_DAY / 86400)
    copy_s = 0.0
    left = rows
    while left > 0:
        n = min(BLOCK_ROWS, left)
        copy_s += await copy_block(conn, gen.block(n))
        left -= n
    out = {"copy_seconds": round(copy_s, 2), "rows_per_second": round(rows / copy_s)}
    if layout == "compressed":
        started = time.perf_counter()
        await compress_all_chunks(conn)
        out["compress_seconds"] = round(time.perf_counter() - started, 2)
    await conn.execute("VACUUM (ANALYZE) ticks")
    await conn.execute("CHECKPOINT")
    return out


def base_backup(container: str, target: str = "/backups/base") -> float:
    """Take a physical base backup inside the container. Returns seconds taken."""
    sh("docker", "exec", "-u", "postgres", container, "rm", "-rf", target)
    started = time.monotonic()
    sh(
        "docker", "exec", "-u", "postgres", container,
        "pg_basebackup", "-D", target, "-Fp", "-Xs", "-c", "fast",
    )  # fmt: skip
    return time.monotonic() - started


def dir_bytes(container: str, path: str) -> int:
    return int(sh("docker", "exec", container, "du", "-sb", path).split()[0])


def restore(
    name: str,
    port: int,
    data_vol: str,
    backups_vol: str,
    wal_mounts: dict[str, str],
    restore_command: str,
    target_name: str | None,
) -> float:
    """Copy the base backup into an empty volume and start recovery.

    Returns the seconds spent copying. The caller waits for recovery to finish.
    """
    require_disk()
    volume(data_vol)
    conf = [f"restore_command = '{restore_command}'", "recovery_target_action = 'promote'"]
    if target_name:
        conf.append(f"recovery_target_name = '{target_name}'")
    script = (
        f"cp -a /backups/base/. {PGDATA}/ && chmod 700 {PGDATA} && touch {PGDATA}/recovery.signal"
        f" && printf '%s\\n' \"$@\" >> {PGDATA}/postgresql.auto.conf"
    )
    started = time.monotonic()
    sh(
        "docker", "run", "--rm", "--user", "postgres", "--network", "none",
        "-v", f"{backups_vol}:/backups:ro", "-v", f"{data_vol}:{PGDATA}",
        "--entrypoint", "sh", DB_IMAGE, "-c", script, "sh", *conf,
    )  # fmt: skip
    copied = time.monotonic() - started
    start_db(name, port, data_vol, mounts=wal_mounts, settings={"archive_mode": "off"})
    return copied


async def set_archive_command(conn: asyncpg.Connection[Any], command: str) -> None:
    """Change the archive command on a running server.

    It must not also be given on the server's command line: a command-line setting wins
    over ALTER SYSTEM, silently, and the change here would do nothing.
    """
    await conn.execute(f"ALTER SYSTEM SET archive_command = '{command}'")
    await conn.execute("SELECT pg_reload_conf()")
    for _ in range(50):
        if await conn.fetchval("SHOW archive_command") == command:
            return
        await asyncio.sleep(0.1)
    raise RuntimeError("archive_command did not take effect")


def running(container: str) -> bool:
    out = sh("docker", "inspect", "--format", "{{.State.Running}}", container, check=False)
    return out.strip() == "true"


async def wait_recovered(
    port: int, container: str, timeout: float = 1800.0
) -> asyncpg.Connection[Any]:
    """Wait until the instance has left recovery and answers a query."""
    deadline = time.monotonic() + timeout
    checks = 0
    while True:
        try:
            conn = await connect(port, timeout=0)
            if not await conn.fetchval("SELECT pg_is_in_recovery()"):
                return conn
            await conn.close()
        except (OSError, asyncpg.PostgresError, TimeoutError):
            pass
        checks += 1
        if checks % 20 == 0 and not running(container):
            logs = sh("docker", "logs", "--tail", "5", container, check=False)
            raise RuntimeError(f"{container} stopped during recovery: {logs}")
        if time.monotonic() > deadline:
            raise TimeoutError("recovery did not finish")
        await asyncio.sleep(0.1)


async def wait_archived(conn: asyncpg.Connection[Any], timeout: float = 120.0) -> None:
    """Close the current log segment and wait until the archiver has copied it."""
    segment = await conn.fetchval("SELECT pg_walfile_name(pg_switch_wal())")
    deadline = time.monotonic() + timeout
    while True:
        last = await conn.fetchval("SELECT last_archived_wal FROM pg_stat_archiver")
        if last is not None and last >= segment:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"segment {segment} was not archived")
        await asyncio.sleep(0.2)
