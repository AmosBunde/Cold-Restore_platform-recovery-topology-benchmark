# Cold-Restore: platform recovery and topology benchmark

A small market-data platform, run on one host and on Kubernetes with the same images, with
every deploy, rollback, failure and database restore timed.

**Status, 9 December 2026: all nine experiments have run.** The plan and its 16
predictions were committed before any code was written ([PLAN.md](PLAN.md)). Six
predictions were supported, seven were mixed and three were not supported;
[REPORT.md](REPORT.md) grades each one and gives the limits.

## The question

A team runs a research platform on one host with Docker Compose, and it works. The usual
next step is Kubernetes. For a platform of this size, what does each topology cost and
what does it buy, in seconds of outage, requests lost and resources held? And how long
does it take to get the time-series database back to a chosen second?

## What is here

| Part | What it is |
|---|---|
| `src/coldrestore/` | Three typed asyncio services in Python 3.12: **ingest** (Kraken public trade feed to PostgreSQL), **events** (ticks to one-minute bars and large-move events), **api** (FastAPI: bars, events, health, metrics) |
| `deploy/compose/` | The platform on one host: arm (a), one api replica replaced in place; arm (b), two replicas behind a proxy, replaced one at a time |
| `deploy/k3s/` | Arm (c): the same image on a three-node k3s cluster, rolling update with a readiness check |
| `ops/promote.py` | Build once, promote by image digest, roll back by promoting the previous digest. One mechanism per environment |
| `ops/pg.py` | Base backup, log archiving, log streaming and point-in-time restore, using only what PostgreSQL ships |
| `ops/probe.py` | A client that sends requests on a fixed schedule, so an outage is counted in full |
| `experiments/` | One script per experiment; each writes one file in `results/` |
| `deploy/compose/alerts.yml` | A 99.9% service level with two burn-rate alerts |
| `runbooks/` | One per alert, and one for restoring the database |
| `scripts/ci.sh` | The whole pipeline as one script: lint, types, tests, pinned base images, build, bill of materials, vulnerability gate, image signature |

The database is PostgreSQL 16 with TimescaleDB. Each service has its own database role
with only the rights it uses. Containers run as a non-root user on a read-only file
system. Secrets are files, never environment variables or image layers. Base images and
CI actions are pinned by digest.

## Results

Medians, with the range where it matters, from one 8-core laptop that was also running a
desktop and other projects. Counts (failed requests, lost rows, exact restores) are
reliable; durations under about ten seconds moved by up to 2.4 times between runs.

**The three ways to run the api** (10 deploys, 10 rollbacks and 10 process kills each, with
50 requests a second arriving)

| | One replica, Compose | Two replicas and a proxy, Compose | k3s, three nodes |
|---|---|---|---|
| Deploy | 4.1 s | 12.5 s | 14.2 s |
| Requests failed per deploy | 154 (126–187) | 0 | 0 |
| Requests failed per process kill | 154 (121–163) | 0 | 11 (1–25) |
| Idle overhead of the orchestration | none | 28 MB, 0.4% of a core | 928 MB, 17.6% of a core |
| Survives the loss of a node | no | no | yes, see below |

A rollback is the previous image digest promoted again; it took the same time as a deploy
on every arm.

**Losing a k3s node** (5 runs each)

| | Default settings | 10-second tolerance |
|---|---|---|
| Two replicas serving again after | 355 s | 67.5 s |
| Requests failed in the first 60 s | 41% | 42% |

The tolerance shortens the time on one replica. It does not shorten the outage: requests
kept going to the dead pod for about 50 seconds either way.

**Restoring the database to a chosen second** (3 restores per row; 30 of 30 exact across
two runs)

| Rows | Layout | Base backup | Recovery time |
|---|---|---|---|
| 1 million | plain table | 166 MB | 2.5 s (2.5–2.7) |
| 1 million | compressed hypertable | 72 MB | 2.7 s (2.5–2.8) |
| 5 million | plain table | 615 MB | 3.3 s (2.2–4.0) |
| 5 million | compressed hypertable | 144 MB | 3.3 s (1.4–3.9) |
| 20 million | plain table | 2,298 MB | 8.5 s (7.8–14.8) |
| 20 million | compressed hypertable | 416 MB | 3.0 s (1.8–3.4) |

Each backup had just been written when it was restored, so it was read from memory. A
second run at 1 and 5 million rows was up to 2.4 times slower; both are in the report.

**Losing the database and its disk** (5 runs each, 2,000 rows written a second)

| How the log leaves the host | Acknowledged writes lost |
|---|---|
| Archive closed segments, 60-second timeout | 13.3 s of writes (3.7–31.3) |
| Stream the log with `pg_receivewal` | 0 rows in 5 of 5 runs |

**Storage layout at 20 million rows**

| | Plain table | Hypertable | Compressed hypertable |
|---|---|---|---|
| Size | 2,244 MB | 3,065 MB | 361 MB |
| One symbol, one hour, p95 | 18.7 ms | 32.0 ms | 17.5 ms |
| Whole range, p50 | 9.3 s | 13.7 s | 3.8 s |
| Remove the oldest 5 million rows | 11.3 s, and the file does not shrink | 0.10 s | 0.52 s |

**Capacity, alerting and the pipeline**

- One api core served 150 requests a second before a fix and 200 after it. The fix was to
  the schema, not the code: the database was using an index on time alone.
- The fast burn-rate alert on a 99.9% objective fired 58 to 74 seconds after total
  failure and 17.5 to 18.0 minutes after a 5% error rate began.
- The pipeline (lint, types, tests, pin check, build, bill of materials, vulnerability
  gate, signing) took 92 s without a build cache, 16 to 21 s warm and 54 s on a
  GitHub-hosted runner.

## What went wrong on the way

These are kept because they are the useful part.

- **An archive command given on the server's command line silently beats `ALTER
  SYSTEM`.** The first restore failed because no log had been archived, although the
  command to switch archiving on had reported success. The restore runbook now says how
  to check.
- **"Light" background load was not light.** The alert test's 150 requests a second used
  about 2.5 cores and, once the machine was overloaded, its own requests breached the
  300 ms service level. One experiment was discarded and rerun, and the order of the
  runs was changed. The amendments in `PLAN.md` record each change and when it was made.
- **Kubernetes would not schedule anything on a disk that was 97% full.** The kubelet's
  default is to refuse a node with under 10% free.
- **The bars endpoint had never worked against a real database.** It passed its bucket
  width as text, which the driver rejects. No unit test ran the query, and the deploy
  probes request `/healthz`, so three experiments ran without noticing. The load test
  failed every request on its first run and found it.
- **A fix that removed the bottleneck raised capacity by a third, not the predicted
  double.** The limit moved from the database to the api's one core.

## Limits

- The deploy, kill and node-loss probes request a route that does not use the database.
- One machine. The cluster's three nodes are containers on it, so "node loss" is a
  stopped container, and the Compose arms were not tested against the loss of their host. The study compares mechanics and relative cost, and says nothing
  about scale.
- 20 million rows is small for a time-series store. The study measures how recovery
  grows from 1 to 20 million and does not extrapolate.
- Timed experiments use generated ticks (a seeded random walk), so that runs can be
  repeated. The live feed is used to show the services work on real data and to check
  the compression ratio against real ticks.

## Run it

Requires Docker, [uv](https://docs.astral.sh/uv/), and for arm (c) `k3d` and `kubectl`
in `.bin/`.

```sh
uv sync
scripts/make_secrets.sh
docker run -d --name cr-registry -p 127.0.0.1:15000:5000 registry:2

uv run python -m ops.promote build v1            # prints the image digest
uv run python -m ops.promote to arm-a <digest>   # database, ingest, events, api
curl localhost:18081/version

uv run pytest                                    # unit tests, no database needed
scripts/ci.sh                                    # the whole pipeline, timed

uv run python -m experiments.e1_pitr --rows 1    # one experiment at its smallest size
```

Each experiment's docstring says what it does and how long it takes.

## License

MIT.
