"""The api without a database: health, version, draining, fault injection, validation."""

import os
import signal
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from coldrestore import api as api_module
from coldrestore.config import Settings


class FakePool:
    async def close(self) -> None:
        return None


async def fake_create_pool(_: Settings) -> Any:
    return FakePool()


def settings(fault: bool) -> Settings:
    return Settings("x", 5432, "x", "x", "", "v-test", fault, 1, 1)


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(api_module, "create_pool", fake_create_pool)
    app = api_module.create_app(settings(fault=True))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


async def test_health_ready_version(client: httpx.AsyncClient) -> None:
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code == 200
    body = (await client.get("/version")).json()
    assert body["version"] == "v-test"
    assert body["pid"] == os.getpid()


async def test_drain_signal_makes_replica_not_ready_but_alive(client: httpx.AsyncClient) -> None:
    os.kill(os.getpid(), signal.SIGUSR1)
    import asyncio

    await asyncio.sleep(0.05)
    assert (await client.get("/readyz")).status_code == 503
    assert (await client.get("/healthz")).status_code == 200


async def test_bars_rejects_reversed_range(client: httpx.AsyncClient) -> None:
    r = await client.get(
        "/bars",
        params={
            "symbol": "BTC/USD",
            "start": "2026-12-02T00:00:00Z",
            "end": "2026-12-01T00:00:00Z",
        },
    )
    assert r.status_code == 422


async def test_fault_injection_fails_counted_routes_only(client: httpx.AsyncClient) -> None:
    assert (await client.post("/admin/fault", json={"error_rate": 1.0})).status_code == 200
    r = await client.get(
        "/bars",
        params={
            "symbol": "BTC/USD",
            "start": "2026-12-01T00:00:00Z",
            "end": "2026-12-02T00:00:00Z",
        },
    )
    assert r.status_code == 500
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.post("/admin/fault", json={"error_rate": 2.0})).status_code == 422
    metrics = (await client.get("/metrics")).text
    assert 'sli_requests_total{outcome="bad"}' in metrics


async def test_fault_endpoint_absent_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "create_pool", fake_create_pool)
    app = api_module.create_app(settings(fault=False))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.post("/admin/fault", json={"error_rate": 0.5})).status_code == 404


def test_bucket_widths_are_time_spans() -> None:
    # asyncpg rejects text for an interval parameter; every /bars request failed on this.
    from datetime import timedelta

    from coldrestore.api import _PG_INTERVAL

    assert all(isinstance(width, timedelta) for width in _PG_INTERVAL.values())
