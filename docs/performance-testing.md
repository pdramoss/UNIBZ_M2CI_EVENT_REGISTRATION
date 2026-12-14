# Performance testing

A [Locust](https://locust.io) load test that answers two questions about this
stack: how many concurrent users it serves, and **which service degrades first**.

It is not wired into CI. Load figures are machine-dependent and a run takes
minutes, so it is a deliberate, manual exercise.

## What it measures

Two profiles, run separately. That separation is the point: logout waits for
both replicas to acknowledge a revocation, which costs two orders of magnitude
more than any other operation. In a single mixed profile logout would dominate
every percentile and bury the per-service comparison.

| Profile | User class | What it exercises |
| --- | --- | --- |
| `work` | `ServiceWorkUser` | Each service's own work: the public catalogue, a client's own registrations, create/delete bookings, `/users/me`. Logs in once at start, never logs out. |
| `auth` | `AuthChurnUser` | Login and logout in a loop — nothing else. Isolates the credential hash and the replica-acknowledgement wait. |

Every request is named after the service that owns it (`events: GET /events`),
so Locust's own statistics group by service.

Each level is also bracketed by a snapshot of **Jaeger** (server-side span time)
and **cAdvisor** (per-container CPU and memory). That pairing is what separates
*"the service is slow"* from *"the request queued before reaching it"* — a
distinction client-side timings cannot make on their own.

## Running it

Locust lives in `tests/performance/requirements.txt` and **deliberately not in
`requirements-dev.txt`**, which all seven CI workflows install; it pulls gevent
and pyzmq, and no workflow runs a load test.

```sh
python -m pip install -r tests/performance/requirements.txt
```

Bring up a throwaway stack with both observability profiles, so the run starts
from an empty database:

```sh
docker compose --profile tracing --profile metrics down -v
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 \
  docker compose --profile tracing --profile metrics up -d --build --wait
```

Seed the fixtures — one very-high-capacity event and a pool of client accounts,
written to `tests/performance/seed.json` (gitignored):

```sh
set -a; . ./.env; set +a
SEED_CLIENTS=100 python tests/performance/seed.py
```

Run each profile. Every level writes Locust CSVs and a snapshot into
`reports/perf/`, then prints a comparison table:

```sh
PERF_DURATION=45s ./tests/performance/run.sh work
PERF_DURATION=45s ./tests/performance/run.sh auth
```

Regenerate the charts below from whatever is in `reports/perf/`:

```sh
python tests/performance/report.py --markdown work,auth
```

Tear down, discarding the load-test data:

```sh
docker compose --profile tracing --profile metrics down -v
```

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `PERF_DURATION` | `60s` | Time at each level |
| `PERF_LEVELS` | `10 20 50 100` | Concurrency levels |
| `PERF_REPORT_DIR` | `reports/perf` | Output directory (gitignored) |
| `API_BASE_URL` | `http://127.0.0.1:9000` | The gateway — the only published port |
| `SEED_CLIENTS` | `100` | Client accounts created by `seed.py` |

Locust runs on the host and shares its CPU with the Docker VM. Each level ramps
over about ten seconds, and spans are given 12 seconds to arrive before the
closing snapshot, because they leave through a batching processor.

---

## Results — 14 December 2026

45 seconds per level at 10, 20, 50 and 100 users, against a freshly created
stack on Docker Desktop (arm64, 18 cores allocated). The same results are presented as a notebook in
[../Monitoring/results.ipynb](../Monitoring/results.ipynb). Charts here render with Mermaid;
the table under each carries the same numbers, and names the series — the chart
type draws no legend.

### 1. Maximum response time vs load

The worst single request at each level, per profile.

```mermaid
xychart-beta
    title "Maximum response time vs concurrent users (ms)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "milliseconds" 0 --> 17263
    line [100, 103, 129, 188]
    line [2881, 5482, 12753, 15011]
```

| profile | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| work (max ms) | 100 | 103 | 129 | 188 |
| auth (max ms) | 2,881 | 5,482 | 12,753 | 15,011 |

### 2. Throughput and errors vs load

```mermaid
xychart-beta
    title "Throughput vs concurrent users (requests/second)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "requests/second" 0 --> 396
    line [33.9, 69.1, 171.3, 344.1]
    line [6.9, 7.8, 8.4, 9.5]
```

```mermaid
xychart-beta
    title "Failed requests vs concurrent users (%)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "percent failed" 0 --> 100
    line [0.0, 0.0, 0.0, 0.0]
    line [21.0, 22.7, 21.4, 27.5]
```

| profile | metric | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- | --- |
| work | requests/s | 33.9 | 69.1 | 171.3 | 344.1 |
| work | failed % | 0.0 | 0.0 | 0.0 | 0.0 |
| auth | requests/s | 6.9 | 7.8 | 8.4 | 9.5 |
| auth | failed % | 21.0 | 22.7 | 21.4 | 27.5 |

### 3. Where service time goes under load

Server-side span time from Jaeger: how long each service spent on the work,
excluding any wait ahead of it. Compare with chart 1 -- a client number that
climbs while this stays flat is queueing, not slowness.

```mermaid
xychart-beta
    title "Server-side p95 by endpoint vs concurrent users (ms)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "milliseconds" 0 --> 25251
    line [2783, 5169, 12573, 21957]
    line [94, 91, 1991, 11929]
    line [11, 10, 11, 14]
    line [7, 7, 7, 12]
    line [5, 4, 4, 5]
    line [4, 3, 2, 2]
```

| endpoint (server-side p95 ms) | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| `accounts POST /api/v1/auth/logout` | 2,783 | 5,169 | 12,573 | 21,957 |
| `accounts POST /api/v1/auth/login` | 94 | 91 | 1,991 | 11,929 |
| `registrations POST /api/v1/registrations` | 11 | 10 | 11 | 14 |
| `registrations DELETE /api/v1/registrations/{registration_id}` | 7 | 7 | 7 | 12 |
| `registrations GET /api/v1/registrations` | 5 | 4 | 4 | 5 |
| `accounts GET /api/v1/users/me` | 4 | 3 | 2 | 2 |

### 4. CPU and memory vs load

**work profile**

```mermaid
xychart-beta
    title "work: CPU seconds burned during each level, by container"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "CPU seconds" 0 --> 22
    line [4.5, 5.8, 8.1, 19.0]
    line [5.6, 5.0, 8.3, 13.1]
    line [3.1, 4.4, 7.2, 11.0]
    line [5.5, 5.6, 5.3, 6.5]
```

```mermaid
xychart-beta
    title "work: container memory at end of each level (MiB)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "MiB" 0 --> 292
    line [53.5, 54.7, 57.1, 59.8]
    line [51.7, 53.2, 53.7, 56.4]
    line [54.1, 55.7, 57.2, 59.1]
    line [244.4, 245.4, 245.1, 253.8]
```

| container | metric | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- | --- |
| `registrations` | CPU s | 4.5 | 5.8 | 8.1 | 19.0 |
| `registrations` | memory MiB | 54 | 55 | 57 | 60 |
| `accounts` | CPU s | 5.6 | 5.0 | 8.3 | 13.1 |
| `accounts` | memory MiB | 52 | 53 | 54 | 56 |
| `events` | CPU s | 3.1 | 4.4 | 7.2 | 11.0 |
| `events` | memory MiB | 54 | 56 | 57 | 59 |
| `rabbitmq` | CPU s | 5.5 | 5.6 | 5.3 | 6.5 |
| `rabbitmq` | memory MiB | 244 | 245 | 245 | 254 |

**auth profile**

```mermaid
xychart-beta
    title "auth: CPU seconds burned during each level, by container"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "CPU seconds" 0 --> 25
    line [15.0, 17.4, 18.3, 21.9]
    line [4.8, 7.2, 6.5, 6.7]
    line [1.5, 2.0, 1.9, 2.0]
    line [1.6, 1.9, 1.7, 1.7]
```

```mermaid
xychart-beta
    title "auth: container memory at end of each level (MiB)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "MiB" 0 --> 297
    line [62.7, 62.8, 79.3, 92.9]
    line [255.3, 256.5, 257.0, 257.9]
    line [57.2, 57.5, 57.4, 58.7]
    line [60.2, 59.9, 59.6, 60.4]
```

| container | metric | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- | --- |
| `accounts` | CPU s | 15.0 | 17.4 | 18.3 | 21.9 |
| `accounts` | memory MiB | 63 | 63 | 79 | 93 |
| `rabbitmq` | CPU s | 4.8 | 7.2 | 6.5 | 6.7 |
| `rabbitmq` | memory MiB | 255 | 256 | 257 | 258 |
| `events` | CPU s | 1.5 | 2.0 | 1.9 | 2.0 |
| `events` | memory MiB | 57 | 58 | 57 | 59 |
| `registrations` | CPU s | 1.6 | 1.9 | 1.7 | 1.7 |
| `registrations` | memory MiB | 60 | 60 | 60 | 60 |

---

## What the numbers mean

**`accounts` degrades the most, and the limit is not CPU.**

Everything except logout scales cleanly. The `work` profile served **344
requests/second at 100 users with zero failures**, and reads actually got
*faster* as load rose (8 ms → 4 ms p95) as caches and connections warmed. The
only honest degradation there is `registrations` writes — `POST` 11 → 14 ms and
`DELETE` 7 → 12 ms server-side — which is the capacity check serialising on
`BEGIN IMMEDIATE`, since SQLite allows one writer per file. It is the
slowest-scaling piece of real work, and it is still measured in milliseconds.

**Logout is a different story, and it does not fail gracefully.** Throughput is
pinned near **7–9 requests/second at every level** — adding users adds only
queue depth, the signature of a hard serialisation point. Failures start at
**21% with just 10 users** and reach **27.5% at 100**, all of them
`503 session_revocation_unconfirmed` or gateway `504`s.

Those percentages are of *all* requests in the profile, and login never fails,
so they understate the picture. Counting logouts alone, **43% fail at 10 users**
(65 of 151) and **69% at 100**. Chart 2's line is the profile total; this is the
operation's own rate. Chart 3 shows the wait
is real work inside `accounts`, not queueing in front of it: server-side p95
climbs 2,783 → 21,957 ms.

The cause is structural, and tracing identified it precisely: every logout in a
service takes the **same process-wide mutex** and holds it across the whole
publish-and-acknowledge round trip (`self._publish_lock` in
`RabbitMQBroker.publish_and_await`, `common/messaging.py:595`). That round trip
is a near-constant 510–531 ms, so logouts serialise at roughly **two per
second** regardless of users or cores.

The replica acknowledgement itself is **not** the bottleneck: the consumers
apply a revocation in about 3 ms. 97.6% of a logout's duration is spent waiting
to acquire the lock, before the publish begins — and because the span opens
*inside* the `with`, that wait is charged to no span and appears only as the
request's own self time. See
[../Monitoring/README.md](../Monitoring/README.md) for the span-level evidence.

The guarantee being bought is real: a revoked token stops working everywhere at
once, and the service answers 503 rather than reporting a revocation that did
not land. But the lock exists to protect one `pika` channel, which is not
thread-safe — so the ceiling is an implementation detail, not a cost the
guarantee requires.

**Login never fails** (0% at every level) but it is collateral damage: its
server-side p95 goes 94 → 11,929 ms, because it shares `accounts` with the
logouts queued ahead of it.

Chart 4 confirms nothing is starved. Under `work` the busiest container is
`registrations` (19.0 CPU-seconds across a 45-second level); under `auth` it is
`accounts` (21.9 s) with RabbitMQ second (6.7 s) — single-digit core
utilisation on an 18-core host. Memory is flat everywhere; `accounts` rises
63 → 93 MiB under `auth`, consistent with queued requests being held, not a
leak.

### If this needed to go faster

Listed as consequences, not recommendations — each trades away something the
design chose deliberately.

- **A `pika` channel per thread, or a connection pool.** The publish lock is
  the bottleneck and it exists only because one channel is shared; giving each
  thread its own removes the serialisation without touching the guarantee.
  Adding consumer threads would not help — the consumers already answer in 3 ms.
- **Make logout asynchronous.** Returns immediately, and gives up
  revoked-everywhere-at-once — the property the current design exists to
  provide.
- **More uvicorn workers per service.** Each service runs a single worker.
  Helps the CPU-bound paths; does nothing for the acknowledgement wait.
- **A networked database** would remove the single-writer limit on
  `registrations` writes, which is the only other thing that degraded at all.

## Caveats

These numbers rank the services **against each other on one machine**. They are
not a capacity figure for any other deployment.

- One host: Docker Desktop on arm64, with Locust competing for the same CPU.
- One uvicorn worker per service, and SQLite on a local volume rather than a
  networked database.
- 45 seconds per level. At the `auth` profile's ~8 requests/second that is a
  small sample, and its percentiles are correspondingly coarse.
- Tracing and metrics were both running, which adds some overhead to every
  request — the same overhead at every level, so comparisons hold.
