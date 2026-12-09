"""HTTP service: bars, events, health, version and metrics."""

from __future__ import annotations

import asyncio
import os
import random
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

import asyncpg
from fastapi import FastAPI, HTTPException, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from coldrestore.config import Settings
from coldrestore.db import create_pool
from coldrestore.metrics import HTTP_DURATION, HTTP_REQUESTS, SLI_REQUESTS, SLOW_SECONDS

Interval = Literal["1m", "5m", "15m", "1h"]
# asyncpg binds an interval parameter from a timedelta, not from text.
_PG_INTERVAL: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
}
# User traffic, which counts against the service level; and every path the service has.
_COUNTED = frozenset({"/bars", "/events"})
_KNOWN = _COUNTED | {"/healthz", "/readyz", "/version", "/metrics", "/admin/fault"}


class Bar(BaseModel):
    bucket: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    trades: int


class Event(BaseModel):
    ts: datetime
    symbol: str
    kind: str
    magnitude: float


class Fault(BaseModel):
    error_rate: float


BARS_FROM_TICKS = """
SELECT time_bucket($1::interval, ts) AS bucket,
       first(price, ts) AS open, max(price) AS high, min(price) AS low,
       last(price, ts) AS close, sum(qty) AS volume, count(*)::int AS trades
FROM ticks
WHERE symbol = $2 AND ts >= $3 AND ts < $4
GROUP BY 1
ORDER BY 1
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    state: dict[str, Any] = {"pool": None, "error_rate": 0.0, "draining": False}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state["pool"] = await create_pool(cfg)
        # SIGUSR1 marks the replica as draining: it keeps serving but reports not ready,
        # so a proxy stops sending it new requests before it is replaced.
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGUSR1, lambda: state.update(draining=True)
        )
        yield
        await state["pool"].close()

    app = FastAPI(title="coldrestore api", version=cfg.version, lifespan=lifespan)

    @app.middleware("http")
    async def measure(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # The metric label is one of a fixed set, never the raw path: a caller cannot
        # create new series by requesting paths that do not exist.
        path = request.url.path
        label = path if path in _KNOWN else "unmatched"
        counted = path in _COUNTED
        started = time.perf_counter()
        if counted and state["error_rate"] > 0 and random.random() < state["error_rate"]:
            response: Response = Response(status_code=500, content="injected fault")
        else:
            response = await call_next(request)
        elapsed = time.perf_counter() - started
        HTTP_REQUESTS.labels(route=label, code=str(response.status_code)).inc()
        HTTP_DURATION.labels(route=label).observe(elapsed)
        if counted:
            good = response.status_code < 500 and elapsed < SLOW_SECONDS
            SLI_REQUESTS.labels(outcome="good" if good else "bad").inc()
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        if state["pool"] is None:
            raise HTTPException(status_code=503, detail="starting")
        if state["draining"]:
            raise HTTPException(status_code=503, detail="draining")
        return {"status": "ready"}

    @app.get("/version")
    async def version() -> dict[str, str | int]:
        return {"version": cfg.version, "pid": os.getpid()}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/bars")
    async def bars(
        symbol: str,
        start: datetime,
        end: datetime,
        interval: Interval = "1m",
    ) -> list[Bar]:
        if end <= start:
            raise HTTPException(status_code=422, detail="end must be after start")
        pool: asyncpg.Pool[Any] = state["pool"]
        async with pool.acquire() as conn:
            rows = await conn.fetch(BARS_FROM_TICKS, _PG_INTERVAL[interval], symbol, start, end)
        return [Bar(**dict(row)) for row in rows]

    @app.get("/events")
    async def events(
        since: datetime, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> list[Event]:
        pool: asyncpg.Pool[Any] = state["pool"]
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ts, symbol, kind, magnitude FROM events WHERE ts >= $1"
                " ORDER BY ts DESC LIMIT $2",
                since,
                limit,
            )
        return [Event(**dict(row)) for row in rows]

    if cfg.allow_fault_injection:

        @app.post("/admin/fault")
        async def set_fault(fault: Fault) -> Fault:
            if not 0.0 <= fault.error_rate <= 1.0:
                raise HTTPException(status_code=422, detail="error_rate must be in [0, 1]")
            state["error_rate"] = fault.error_rate
            return fault

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(),
        host="0.0.0.0",  # noqa: S104 - the service listens inside its container
        port=int(os.environ.get("PORT", "8000")),
        log_level="warning",
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
