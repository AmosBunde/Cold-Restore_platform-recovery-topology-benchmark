# Report

Run on 8 and 9 December 2026 against [PLAN.md](PLAN.md). The sixteen predictions were
fixed before any code ran; the plan's eighteen dated amendments record every change to
method made afterwards. No prediction was reworded.

## Answer to the question

For a small tick-data platform run by one team, two api replicas behind a proxy on Docker
Compose gave deploys and process crashes with no failed requests, at 28 MB of idle
overhead. The k3s cluster matched it on deploys, lost a few requests on a process crash,
and cost 928 MB and 18% of a core when idle. What the cluster adds is recovery from the
loss of a node, and with default settings that took six minutes, with about half of
requests failing for the first 50 seconds.

On recovery of the database: every restore to a named point was exact (30 of 30), a
compressed 20-million-row table restored in about a third of the time of the plain one
in the one run at that size (at 1 and 5 million rows it was no faster), and a streamed copy of the write-ahead log lost nothing in five kills where the archive
alone lost up to 31 seconds.

These are measurements on one laptop under other load. The limits section says what they
do not show.

## Predictions

Six supported, seven mixed, three not supported.

| # | Prediction | Result | Grade |
|---|---|---|---|
| 1 | Recovery at 20M rows takes 3 to 5 times as long as at 5M | 2.6 times (plain), 0.9 times (compressed) | Not supported |
| 2 | Compressed backup at least 5 times smaller, recovery at least twice as fast, at 20M | 5.5 times smaller, 2.9 times faster | Supported |
| 3 | All 18 restores exact | 18 of 18, and 12 of 12 in the second run | Supported |
| 4 | Archive only: median loss 20 to 60 s, at most 75 s. Streaming: under 2 s | Median 13.3 s, maximum 31.3 s. Streaming: 0 rows in 5 of 5 | Mixed: the archive lost less than predicted |
| 5 | Compression at least 8 times; hypertable ingest within 20% of plain | 6.2 times against the plain table; ingest 32% slower | Not supported |
| 6 | Recent-window p95 no worse on a hypertable; whole-range at least twice as fast compressed | Hypertable 32 ms against 19 ms plain; compressed 17 ms. Whole-range 2.4 times faster | Mixed |
| 7 | `drop_chunks` at least 100 times faster than `DELETE` | 109 times uncompressed, 22 times compressed | Mixed |
| 8 | One replica fails at least 50 requests on every deploy; the other two arms fail none | 126 to 187 failed on every deploy; none in 20 operations on each other arm | Supported |
| 9 | Deploy median under 10 s (a), 10 to 40 s (c), (b) between | 4.1 s, 14.2 s, 12.5 s | Supported |
| 10 | Rollback within 20% of deploy | Within 3% on every arm | Supported |
| 11 | Process recovery under 3 s on Compose, under 5 s on k3s | (a) 3.3 s; (b) no failed request; (c) 0.4 s | Mixed: arm (a) was over |
| 12 | Node loss: 330 to 420 s by default; under 90 s and under 10% failed with a 10 s tolerance | 355 s; 67.5 s; 42% failed in the first 60 s, and in one of five runs failures went on for 10 s after the pod was marked not ready | Mixed: the failures did not shrink |
| 13 | k3s idle at least 1 GB and 5% of a core; Compose under 50 MB and 1% | k3s 928 MB and 17.6%; Compose 28 MB and 0.4% | Mixed: just short on memory |
| 14 | Fixing the largest profile item at least doubles capacity | 150 to 200 requests a second | Not supported |
| 15 | Fast alert in 1 to 3 min at total failure, 15 to 22 min at 5% | 73.5, 58.4 and 73.5 s at total failure; 17.5, 18.0 and 18.0 min at 5% | Mixed: one of the six fired 1.6 s under the predicted range |
| 16 | Pipeline under 5 min cold, under 2 min warm | 92 s with no build cache; 16 and 21 s warm | Supported, with the caveat in experiment 9 |

## Experiments

### 1. Restore to a point in time

A base backup, 120 seconds of writes at 2,000 rows a second, a named restore point at 60
seconds, then three restores per configuration. A restore is exact when the row count and
the highest trade id equal those at the restore point.

First run (beside the alert rig, load about 4):

| Rows | Layout | Backup | Recovery, median (range) |
|---|---|---|---|
| 1M | plain | 166 MB | 2.53 s (2.52 to 2.71) |
| 1M | compressed | 72 MB | 2.70 s (2.49 to 2.80) |
| 5M | plain | 615 MB | 3.31 s (2.16 to 4.03) |
| 5M | compressed | 144 MB | 3.27 s (1.44 to 3.94) |
| 20M | plain | 2,298 MB | 8.54 s (7.76 to 14.76) |
| 20M | compressed | 416 MB | 2.97 s (1.80 to 3.36) |

Second run (rig and cluster stopped, load about 7 at the start, disk nearly full):

| Rows | Layout | Recovery, median (range) |
|---|---|---|
| 1M | plain | 2.08 s (1.32 to 2.75) |
| 1M | compressed | 4.02 s (3.56 to 4.33) |
| 5M | plain | 7.85 s (4.90 to 10.88) |
| 5M | compressed | 5.92 s (5.10 to 7.16) |

The second run stopped before 20M rows because the disk had 1.4 GB free. It was meant to
be the quieter run and was not: its 5M times are about twice the first run's. The two
runs agree that every restore is exact and disagree on timing by up to 2.4 times (5M
plain), which is the size of the machine's noise. Recovery time here is copying the backup plus
replaying the log; with a warm page cache the copy dominated at 20M rows (6 to 12 s of
the plain total). Prediction 1 assumed time would scale with size; at these sizes fixed
costs dominate.

### 2. Loss when the primary's disk is gone

The database was killed without warning after about two minutes of writes, and its data
directory discarded. With the archive alone (`archive_timeout` 60 s) the restored copy
was missing 3.7, 5.2, 13.3, 13.8 and 31.3 seconds of acknowledged writes. With
`pg_receivewal` streaming to a second volume, it was missing nothing in five of five.
The machine's load reached 29 during this experiment; loss is counted in rows, so load
does not affect it, but recovery times from this experiment are not reported for that
reason.

### 3. Storage layout at 20 million rows

| | Plain | Hypertable | Compressed hypertable |
|---|---|---|---|
| Size | 2,244 MB | 3,065 MB | 361 MB |
| Bytes per row | 112.2 | 153.3 | 18.0 |
| Ingest | 120,200 rows/s | 82,000 rows/s | compress afterwards: 64 s |
| One symbol, one hour: p50 / p95 | 5.4 / 18.7 ms | 14.0 / 32.0 ms | 6.0 / 17.5 ms |
| Whole range: p50 / p95 | 9.3 / 10.5 s | 13.7 / 15.9 s | 3.8 / 4.4 s |
| Remove the oldest 5M rows | `DELETE` 11.3 s, `VACUUM` 4.3 s, size unchanged | `drop_chunks` 0.10 s | `drop_chunks` 0.52 s |

An uncompressed hypertable was the worst of the three on size and both queries, and both
hypertable layouts ingested about a third slower than the plain table. Compression is 6.2
times against the plain table and 8.5 times against the uncompressed hypertable; a sample
of 35,255 live Kraken trades compressed 7.4 times against an uncompressed hypertable. The slow
one-symbol query on the uncompressed hypertable has the same shape as the query fixed in
experiment 7, and the same cause is likely; it was not rerun after the fix.

### 4. Deploy, rollback and process kill

Ten of each per arm, with 50 requests a second arriving on a fixed schedule.

| | (a) one replica | (b) two replicas and a proxy | (c) k3s |
|---|---|---|---|
| Deploy, median (range) | 4.08 s (3.45 to 4.94) | 12.49 s (10.89 to 13.89) | 14.23 s (13.01 to 18.34) |
| Rollback, median | 4.15 s | 12.57 s | 14.57 s |
| Failed requests per deploy | 154 (126 to 187) | 0 | 0 |
| Kill: failed requests | 154 (121 to 163) | 0 | 11 (1 to 25) |
| Kill: kill command to next success | 3.27 s | none failed | 0.43 s |
| Kill: kill command to last failure | 3.27 s | none failed | 1.09 s |
| Kill: replica ready again | 3.34 s | 3.60 s | 2.60 s |

A rollback is the previous digest promoted again, and it costs the same as a deploy.
Arm (b) lost nothing on a kill because the proxy retried on the other replica; k3s has no
retry at the node port, so requests in flight to the killed pod failed, and a few more
failed for about a second after the first success. The retry is the likely mechanism; it
was not isolated.

### 5. Loss of a node (k3s only)

One of two agent nodes was stopped, five times per setting.

| | Default | 10 s tolerance |
|---|---|---|
| Pod marked not ready after | 49.7 s (48.1 to 53.5) | 50.8 s (45.2 to 52.5) |
| Two replicas ready after | 355 s (355 to 359) | 67.5 s (60.3 to 67.9) |
| Requests failed in the first 60 s | 41% (40 to 46) | 42% (38 to 43) |

The tolerance shortens how long the service runs on one replica. It does not shorten the
outage, because requests keep going to the dead pod until the node is marked not ready,
and that took about 50 seconds either way. Shortening that needs the node monitor
settings, which were not varied.

### 6. Idle overhead

Thirty samples over five minutes with no requests. The Compose proxy used 28 MB and 0.4%
of a core. The three k3s node containers used 1,016 MB and 19.2% of a core, of which 928
MB and 17.6% is the cluster and the rest the two pods.

### 7. Capacity before and after one fix

A 5M-row hypertable, the api limited to one core, a ladder of request rates for one
symbol's one-minute bars over one hour. Capacity is the highest rate with p99 under 300
ms and no failures.

The first run failed every request and found a defect: the endpoint passed its bucket
width as text, which the driver rejects. No unit test ran the query against a database.
After that fix (image v3), capacity was 150 requests a second; at 200 the p99 was 1.5 s.
The profile at 200 showed the api at 0.6 of its core and the database at 5.5 cores. The
planner was using TimescaleDB's default index on time alone and discarding 86% of the
rows it read (41 ms a query; 5 ms with the symbol-and-time index; from a query plan read
by hand, not in a result file). With that index
removed (image v4), capacity was 200; at 300 the api used its whole core and the database
0.01. The steps are coarse, so the true figure after the fix is between 200 and 300.

### 8. Time to alert

A fast-burn alert on a 99.9% objective (14.4 times the budget over one hour and five
minutes), 15 s scrape, each test from a clean hour of traffic at 50 requests a second.
At total failure it fired after 73.5, 58.4 and 73.5 seconds. At a 5% error rate it fired
after 1,047.5, 1,077.5 and 1,077.5 seconds (17.5 to 18.0 minutes). The 5% test ran alone
on the rig, in a separate session from the total-failure test, and is in
`results/e8_alerts_5pct.json`.

### 9. Pipeline

Lint, format, types, tests, pin check, build, SBOM, vulnerability scan and signing.
Locally 91.8 s with no build cache (build 40 s, scan 34 s) and 16.2 and 21.3 s warm. Base
image layers and the tool images were already on the machine, so the local figure is not
a first run on a new machine. One
run on a GitHub-hosted runner took 53.8 s.

## Limits

- One machine. Every "node" is a container on the same laptop, so node loss here is a
  stopped container, and the Compose arms were never tested against the loss of their
  host, which they cannot survive.
- The machine carried other work throughout (load 4 to 11, once 29). Timings moved by up
  to a factor of two between runs of experiment 1. Counts (failed requests, lost rows,
  exact restores) are not affected; durations under about ten seconds should be read as
  rough.
- The deploy, kill and node-loss probes request `/healthz`, which does not use the
  database. They show whether a request reached a live replica.
- Restores were from a warm page cache and a local volume. A restore from object storage
  over a network was not measured.
- Three to ten repeats per condition, and one each for the load ladders and the cold
  pipeline run. Ranges are given; no intervals are claimed.
- The data is synthetic except for one sample of live trades used to check the
  compression ratio.
- Cost per service under load was planned as "built, not measured" and was not built.
- The largest table is 20 million rows (2.2 GB). Nothing here says how recovery scales
  beyond that.

## What would change the recommendation

The plan named these in advance. Two replicas on Compose stops being the answer when the
service must survive the loss of a machine, or when there are enough services that
placing them by hand is the work. Neither was tested here. If k3s is used, the default
node-loss settings should not be left as they are.
