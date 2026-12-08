# ApiErrorBudgetSlowBurn

**What it means.** Over the last six hours and the last thirty minutes, more than 0.6% of
api requests failed or were slow. Nothing is on fire. The budget for the month will be
gone in five days if nothing changes.

**What to do, within the working day.**

1. Find the route and the status code:
   `sum by (route, code) (rate(http_requests_total[30m]))`.
2. If the failures are slow requests and not errors, compare the 99th percentile with the
   request rate. The load test in REPORT.md (experiment 7) gives the capacity of one
   replica; if the rate is near it, add a replica before tuning anything.
3. If the failures are errors on one route, read that route's logs for the last 30
   minutes: `docker compose logs --since 30m api`.
4. Check whether a retention or compression job was running: both take locks on chunks.

**Do not** silence this alert for longer than the working day. A slow burn that is
silenced becomes a fast burn at night.
