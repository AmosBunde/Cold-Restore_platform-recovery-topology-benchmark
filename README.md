# Cold-Restore: platform recovery and topology benchmark

A small market-data platform, run on one host and on Kubernetes with the same images, with
every deploy, rollback, failure and database restore timed.

**Status, 9 December 2026: experiments are still running.** The plan and its 16
predictions were committed before any code was written ([PLAN.md](PLAN.md)). Results that
are in are listed below. `REPORT.md`, with every prediction graded, follows when the last
run finishes.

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

## Results so far

All figures are a median with the range, from one 8-core machine that was also running a
desktop and other projects. Read them as relative, not absolute.

**Point-in-time recovery** (experiment 1, 3 restores per row)

| Rows | Layout | Base backup | Recovery time | Restored exactly to the target |
|---|---|---|---|---|
| 1 million | plain table | 166 MB | 2.5 s (2.5–2.7) | 3 of 3 |
| 1 million | compressed hypertable | 72 MB | 2.7 s (2.5–2.8) | 3 of 3 |
| 5 million | plain table | 615 MB | 3.3 s (2.2–4.0) | 3 of 3 |
| 5 million | compressed hypertable | 144 MB | 3.3 s (1.4–3.9) | 3 of 3 |
| 20 million | plain table | 2,298 MB | 8.5 s (7.8–14.8) | 3 of 3 |
| 20 million | compressed hypertable | 416 MB | 3.0 s (1.8–3.4) | 3 of 3 |

Each backup had just been written when it was restored, so it was read from memory, not
from disk. A restore from cold storage will be slower.

**Losing the database and its disk** (experiment 2, 5 runs each, 2,000 rows written a
second)

| How the log leaves the host | Acknowledged writes lost |
|---|---|
| Archive closed segments, 60-second timeout | 13.3 s of writes (3.7–31.3) |
| Stream the log with `pg_receivewal` | 0 rows in 5 of 5 runs |

**Alert on total failure** (experiment 8, first half): the fast burn-rate alert fired 58,
74 and 74 seconds after every request began to fail.

**Pipeline** (experiment 9, first half): 54 seconds on a GitHub-hosted runner.

Still running or queued: storage policy at 20 million rows, deploy and rollback on the
three arms, killed process, node loss, idle overhead, the load test and profile, the 5%
alert test, and local pipeline timing.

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

## Limits

- One machine. The cluster's three nodes are containers on it, so "node loss" is a
  stopped container. The study compares mechanics and relative cost, and says nothing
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
