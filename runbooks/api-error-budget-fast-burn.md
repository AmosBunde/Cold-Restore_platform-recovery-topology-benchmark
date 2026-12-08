# ApiErrorBudgetFastBurn

**What it means.** Over the last hour and the last five minutes, more than 1.44% of api
requests failed or took longer than 300 ms. At that rate the month's error budget is gone
in about two days. Someone is seeing errors now.

**First five minutes.**

1. Is it every request or some? In Prometheus: `api:sli_error_ratio:rate5m`. Near 1 means
   an outage; a few percent means one replica, one route or one dependency.
2. Was there a deploy in the last hour? `cat data/environments/<arm>.digest` and
   `.previous`. If yes, roll back first and investigate afterwards:
   `python -m ops.promote rollback <arm>`. Rollback is the same operation as deploy and
   has been timed (see REPORT.md, experiment 4).
3. Is the database answering? `docker exec cr-db-1 pg_isready -U postgres -d meridian`.
   If not, go to `restore-database.md`.
4. Which route? `sum by (route, code) (rate(http_requests_total[5m]))`. Failures on
   `/bars` alone with a healthy database usually mean slow queries: check
   `histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{route="/bars"}[5m])))`.

**If one replica is bad** (arm b or c): remove it. Arm b: `docker compose kill -s SIGUSR1
api1`, which makes it report not ready so the proxy stops using it, then recreate it.
Arm c: `kubectl delete pod <name>`.

**When it stops.** The alert clears when the five-minute ratio falls below 1.44%. The
one-hour ratio stays high for up to an hour; that is expected and does not page again.

**Afterwards.** Write down the start time, the detection time (this alert's firing time)
and what was changed. If the cause is a class of failure that can recur, the fix is a
change to the code or the pipeline, not a line in this file.
