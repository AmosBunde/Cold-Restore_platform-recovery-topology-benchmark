# Plan

Written and committed on 8 December 2026, before any service was written and before any
measurement was taken. This file is not edited after a result is in. Changes are added at
the bottom as dated amendments.

## Question

A small team runs a research platform on one host with Docker Compose. It works. The
usual next step is to move it to Kubernetes, because production is assumed to need it.

**For a platform of this size, what does each topology cost and what does it buy, in
seconds of outage, requests lost and resources held, and how long does it take to get the
database back to a chosen second?** The study measures deploy, rollback and recovery on
both topologies with the same images, and times point-in-time recovery of the time-series
store at three sizes.

## The workload

Three Python services (Python 3.12, asyncio, typed, checked with mypy in strict mode) and
one database.

- **ingest** reads public trade messages from the Kraken websocket feed and writes them
  in batches to a `ticks` table. It has a second source, a seeded generator, used
  wherever an experiment needs a known rate or a known number of rows.
- **events** turns ticks into one-minute bars and into "large move" events.
- **api** serves bars and events over HTTP and exposes health, version and metrics.
- **db** is PostgreSQL 16 with TimescaleDB.

The live feed shows the service works on real data. Every timed experiment uses the
seeded generator, so that a run can be repeated. Generated ticks are a random walk in
price for 8 symbols with exponential gaps between trades; they are not real market data,
and compression figures in particular depend on how the generated values repeat. The
report gives the compression ratio on a recorded sample of the live feed beside the
generated figure.

## Limits known in advance

- Everything runs on one machine with 8 cores, about 22 GB of free disk and about 7 GB of
  free memory. The Kubernetes cluster is k3s running as containers on that machine (one
  server, two agents). "Node failure" means stopping one of those containers. The study
  shows mechanics and relative cost. It says nothing about either topology at a scale
  where the machine count itself matters.
- The largest table is 20 million rows, which is small. The study measures how recovery
  time grows from 1 to 20 million and does not extrapolate past 20 million without saying
  so.
- Other containers belonging to unrelated projects run on this machine and are left
  running. Timed runs are done one at a time and repeated; the spread between repeats is
  reported with every figure.

## Definitions fixed in advance

- **Sizes**: 1, 5 and 20 million rows in `ticks`, generated with seed 20261208.
- **Backup**: a physical base backup taken with `pg_basebackup`, plus continuous archiving
  of write-ahead log segments to a separate volume with `archive_command`. No backup tool
  is added beyond what PostgreSQL ships.
- **Recovery time**: from the command that starts a restore into an empty data directory,
  to the first successful query against the restored database after it has left recovery.
  It includes copying the base backup and replaying the log.
- **Recovery target**: a named moment recorded while the generator is writing. The row
  count and the highest trade id at that moment are recorded. A restore is **exact** if
  the restored table has that row count and that highest id.
- **Data lost on hard loss**: the generator writes 2,000 rows a second; the database
  container is killed and its data volume deleted; the database is restored from the base
  backup and whatever log was archived. Loss is the number of acknowledged rows missing,
  also given in seconds of writing.
- **Deploy time**: from the command that promotes an image digest to an environment, to
  the moment every replica answers `/version` with the new version.
- **Rollback**: promoting the previous digest again. No separate mechanism.
- **Failed requests**: a client sends 50 requests a second to `/healthz` on a fixed
  schedule (a late response does not delay the next request) for the whole operation; any
  response that is not 200 within 1 second counts as failed.
- **Process recovery time**: from `kill -9` of the api process to the next successful
  request.
- **Idle overhead**: memory and CPU used by the orchestration layer itself with the
  workload deployed and receiving no traffic, averaged over 5 minutes. For k3s this is the
  three node containers minus the workload's own containers. For Compose it is anything
  Compose keeps running, beyond the Docker daemon that both need.
- **Service level**: 99.9% of api requests succeed in under 300 ms, over 30 days.
- **Time to alert**: from the start of an injected fault to the alert rule entering the
  firing state in Prometheus.
- **Repeats**: 10 for deploy, rollback and process kill; 3 for each restore; 5 for node
  loss and hard loss; 3 for each alert test. Figures are the median with the range.

## Experiments

1. **Point-in-time recovery.** At each size, on a plain table and on a compressed
   hypertable: take a base backup, write for a further 2 minutes, record a target in the
   middle of that, restore to the target, check exactness, record the time and the size
   of the backup.
2. **Hard loss.** As defined above, with `archive_timeout` of 60 seconds. Then again with
   a `pg_receivewal` process streaming the log to the archive volume as it is written.
3. **Storage policy.** At 20 million rows: plain table with a B-tree index on
   (symbol, time); hypertable with one-day chunks; the same hypertable with compression
   (segment by symbol, order by time). Measured: size on disk, bulk ingest rate, 95th
   percentile of two queries (one hour of one-minute bars for one symbol from the most
   recent day; daily volume per symbol over the whole range), and the time to remove the
   oldest quarter of the data with `DELETE` and with `drop_chunks`.
4. **Deploy and rollback.** One image is built per version and pushed to a local
   registry. Three arms pull it by digest: (a) Compose, one api replica, recreated in
   place; (b) Compose, two api replicas behind a proxy, replaced one at a time by a
   script; (c) k3s, two replicas, a rolling update with a readiness check.
5. **Process and node loss.** Kill the api process in each arm. In k3s, stop the node
   that holds an api pod, first with default settings and then with the pod's tolerance
   for an unreachable node set to 10 seconds. A single host has no equivalent of node
   loss: the outage lasts until the host is back. The report states that and does not
   put a number on it.
6. **Idle overhead.** As defined above.
7. **Load.** A fixed-schedule client raises the request rate on the bars endpoint in
   steps until the 99th percentile passes 300 ms or errors appear. The api is profiled
   at that rate with py-spy, the largest item in the profile is fixed, and the steps are
   run again. The plan does not name the bottleneck, because it is not known yet.
8. **Alerts.** Two burn-rate alerts on the service level (budget spent 14.4 times too
   fast over 1 hour and 5 minutes; 6 times too fast over 6 hours and 30 minutes), each
   with a runbook. Faults injected: every request fails; 5% of requests fail.
9. **Pipeline time.** Lint, type check, tests, image build, a software bill of materials,
   a vulnerability scan that fails the build on a fixable critical finding, and a
   signature on the image. Timed from a cold cache and from a warm one, on this machine.

Also built, not measured: database roles with the least privilege each service needs,
secrets kept out of the repository and out of image layers, containers that run as a
non-root user with a read-only file system, base images pinned by digest, and CPU and
memory use attributed to each service during the load test.

## Predictions

Each is graded supported, mixed or not supported in the report.

1. **Recovery time grows in proportion to size.** On the plain table, recovery time at 20
   million rows is between 3 and 5 times the time at 5 million.
2. **Compression shortens recovery.** At 20 million rows the base backup of the
   compressed hypertable is at least 5 times smaller than the plain table's, and its
   recovery time is at least 2 times shorter.
3. **Recovery is exact.** All 18 restores (3 sizes, 2 layouts, 3 repeats) match the
   recorded row count and highest id.
4. **Hard loss costs under a minute of data, and streaming the log removes almost all of
   it.** With archiving alone, the median loss is between 20 and 60 seconds of writing
   and no run loses more than 75 seconds. With `pg_receivewal`, every run loses under 2
   seconds.
5. **Compression saves at least 8 times the space and does not slow ingest much.** The
   compressed hypertable is at least 8 times smaller than the plain table with its index.
   Bulk ingest into the uncompressed hypertable is within 20% of the plain table's rate.
6. **The hypertable does not make the recent-window query slower; compression makes the
   whole-range query faster.** The recent-window query's 95th percentile on the
   hypertable is at most the plain table's. The whole-range query is at least 2 times
   faster on the compressed hypertable than on the plain table.
7. **Dropping chunks beats deleting rows by two orders of magnitude.** `drop_chunks` is
   at least 100 times faster than `DELETE` for the oldest quarter.
8. **Compose in place drops requests on every deploy; the other two arms drop none.** Arm
   (a) fails at least 50 requests (1 second) in each of its 10 deploys. Arms (b) and (c)
   fail none in any deploy.
9. **Compose deploys faster than k3s.** Median deploy time is under 10 seconds for arm
   (a), and between 10 and 40 seconds for arm (c). Arm (b) falls between them.
10. **Rollback costs the same as deploy.** In each arm, median rollback time is within
    20% of median deploy time.
11. **Both recover from a killed process in seconds.** Median process recovery time is
    under 3 seconds on Compose and under 5 seconds on k3s.
12. **Default k3s settings leave a pod on a dead node for more than five minutes.** With
    defaults, the time from stopping the node to both api replicas being ready again is
    between 330 and 420 seconds. With the tolerance set to 10 seconds it is under 90
    seconds. With two replicas, no requests fail in either case once the dead pod is
    removed from the service, and fewer than 10% fail in the first 60 seconds.
13. **k3s holds at least a gigabyte when idle.** Its idle overhead is at least 1 GB of
    memory and at least 5% of one core. Compose's is under 50 MB and under 1% of a core.
14. **Fixing the largest profile item at least doubles capacity.** The highest request
    rate that keeps the 99th percentile under 300 ms at least doubles after the fix.
15. **The fast alert fires in minutes for a total failure and in about a quarter of an
    hour for a 5% failure.** With every request failing, time to alert is between 1 and 3
    minutes. With 5% failing it is between 15 and 22 minutes.
16. **The pipeline finishes in minutes.** Under 5 minutes from a cold cache and under 2
    minutes warm.

## What would change the recommendation

Before the results: the expected conclusion is that one host with two replicas behind a
proxy matches k3s on deploys and process loss at a fraction of the idle cost, that k3s
earns its cost only through node loss, and that with default settings it does so slowly.
If arm (b) drops requests, or if k3s's idle overhead is under 300 MB, that conclusion is
wrong and the report will say so.

## Layout

`PLAN.md` (this file), `REPORT.md`, `results/summary.json` and one result file per
experiment, `src/coldrestore/` for the services, `deploy/` for both topologies,
`experiments/` for the scripts that produce each result file, `runbooks/`, `tests/`.
