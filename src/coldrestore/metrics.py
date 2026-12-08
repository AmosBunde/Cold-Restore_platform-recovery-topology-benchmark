"""Prometheus metrics shared by the services."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# The service-level indicator: a request is good if it succeeded in under 300 ms.
SLI_REQUESTS = Counter(
    "sli_requests_total", "Requests counted against the service level", ["outcome"]
)
HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests", ["route", "code"])
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration",
    ["route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.3, 0.5, 1.0, 2.5),
)
TICKS_WRITTEN = Counter("ingest_ticks_written_total", "Ticks written to the store", ["source"])
INGEST_RECONNECTS = Counter("ingest_reconnects_total", "Feed reconnections")
INGEST_LAG = Gauge("ingest_last_tick_age_seconds", "Age of the newest tick written")
BARS_UPSERTED = Counter("events_bars_upserted_total", "One-minute bars written")
EVENTS_WRITTEN = Counter("events_written_total", "Events written", ["kind"])

SLOW_SECONDS = 0.3

# Create both series at start, so a ratio over them is defined before the first failure.
for _outcome in ("good", "bad"):
    SLI_REQUESTS.labels(outcome=_outcome)
