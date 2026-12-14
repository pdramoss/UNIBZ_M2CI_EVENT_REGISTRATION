# Performance testing

A [Locust](https://locust.io) load test that answers two questions about this
stack: how many concurrent users it serves, and **which service degrades first**.

It is not wired into CI. Load figures are machine-dependent and a run takes
minutes, so it is a deliberate, manual exercise.

## What it measures

Three profiles, run separately. That separation is the point: two of these
operations cost two orders of magnitude more than everything else — logout,
which waits for both replicas to acknowledge a revocation, and any page, which
takes three gateway hops to an endpoint's one. In a single mixed profile either
would dominate every percentile and bury the comparison.

| Profile | User class | What it exercises |
| --- | --- | --- |
| `work` | `ServiceWorkUser` | Each service's own work: the public catalogue, a client's own registrations, create/delete bookings, `/users/me`. Logs in once at start, never logs out. |
| `auth` | `AuthChurnUser` | Login and logout in a loop — nothing else. Isolates the credential hash and the replica-acknowledgement wait. |
| `web` | `WebPageUser` | The interface's own pages, as a browser walks them: form login, catalogue, own registrations, profile, and a booking taken through the UI. The only profile that exercises template rendering, the server-side session and CSRF. |

Every request is named after the component that serves it — the owning service
for the API profiles (`events: GET /events`), `web` for the pages (`web: POST
/registrations/new`) — so Locust's own statistics group by component rather
than keying on a URL that carries a record id.

**What `web` adds over `work` is the hop count, not new endpoints.** A page that
needs data goes `browser → gateway → web:5000 → gateway → service`, because the
UI holds no back-end address and calls back through the same gateway. So `work`
answers *what does an endpoint cost*, and `web` answers *what does a click
cost* — one booking is two requests through the API and four through the
interface, the extra pair being the form the CSRF token comes from and the
confirmation page standing in front of every delete. Form posts deliberately do
not follow their redirect: a 302 is the whole cost of the write, and the page it
lands on is measured by its own task.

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
PERF_DURATION=45s ./tests/performance/run.sh web
```

Regenerate the charts below from whatever is in `reports/perf/`. Name only the
profiles that directory actually holds: `read_stats` treats a missing CSV as no
rows, so a profile you did not run is charted as a flat zero line rather than
reported as an error:

```sh
python tests/performance/report.py --markdown work,auth,web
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

## Results — 18 December 2026

Same method as the run below — 45 seconds per level at 10, 20, 50 and 100 users,
same host (Docker Desktop, arm64, 18 cores), both observability profiles
running — against images **rebuilt from `f94e4e1`**, so this is the first
measurement of the bounded publisher pool. Raw CSVs are in `reports/perf/`; the
pre-fix set was kept as `reports/perf-baseline-2026-12-14/`.

One difference in method: the stack kept its volumes rather than starting from
an empty database, so the 14 December seed was reused (one event, capacity
1,000,000, two leftover registrations). At that capacity the admit/reject check
never rejects, so this does not affect the write path being measured.

### How many concurrent users it handles

Against a p95 under one second, on this host:

| Workload | Concurrent users served | What stops it |
| --- | --- | --- |
| Ordinary work — browse, read own registrations, read profile, book and cancel | **100+, limit not reached** | nothing yet: 0 failures, p95 18 ms, busiest container under half a core of 18 |
| Continuous login/logout churn | **~10** (20 at a 2-second budget) | logout's replica acknowledgement, now bounded by the publisher pool at **~16 logouts/second** |

The two numbers differ by an order of magnitude because they measure different
things. A `work` user issues ~3.4 requests/second, which is an order of
magnitude more than a human browsing; 100 of them is 339 requests/second with
room to spare. Session churn is the opposite: logout is the one request that
waits on the broker, so its ceiling is a **rate**, not a user count — about 16
per second, or roughly 57,000 session-ends per hour, which no plausible number
of real users reaches. What a user count cannot capture, and the reason to state
the ceiling as a rate, is a **sign-in or sign-out storm**: 100 users logging out
at once takes about six seconds, and the hundredth of them waits all six.

### 1. Maximum response time vs load

```mermaid
xychart-beta
    title "Maximum response time vs concurrent users (ms)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "milliseconds" 0 --> 7500
    line [114, 118, 164, 544]
    line [1200, 2029, 3573, 6487]
```

| profile | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| work (first line) | 114 | 118 | 164 | 544 |
| auth (second line) | 1,200 | 2,029 | 3,573 | 6,487 |

The worst single `auth` request more than halved against the baseline's 15,011 ms
at 100 users, and `work`'s worst stayed inside 544 ms.

### 2. Throughput and failures vs load

```mermaid
xychart-beta
    title "Throughput vs concurrent users (requests/second)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "requests/second" 0 --> 390
    line [34.4, 69.2, 170.4, 339.0]
    line [17.7, 27.5, 30.9, 31.8]
```

| profile | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| work req/s (first line) | 34.4 | 69.2 | 170.4 | 339.0 |
| auth req/s (second line) | 17.7 | 27.5 | 30.9 | 31.8 |
| work failures | 0 | 0 | 0 | 0 |
| auth failures | 0 | 0 | 0 | 0 |

**No chart of failures, because there were none** — at any level, in either
profile. That is the headline change: the baseline failed 21% of `auth`
requests at 10 users and 27.5% at 100, all `503 session_revocation_unconfirmed`
or gateway `504`s.

`work` scales linearly (3.39 requests/second per user at every level). `auth`
flattens between 20 and 50 users: adding users past that adds only queue depth.

| client-side percentile | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| work p50 / p95 (ms) | 6 / 13 | 4 / 10 | 4 / 10 | 4 / 18 |
| auth p50 / p95 (ms) | 130 / 870 | 120 / 1,600 | 480 / 3,100 | 2,400 / 5,200 |

### 3. Where service time goes under load

Server-side span time from Jaeger — the work itself, excluding any wait ahead of it.

```mermaid
xychart-beta
    title "Server-side p95 by endpoint vs concurrent users (ms)"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "milliseconds" 0 --> 6500
    line [967, 1724, 3376, 5667]
    line [105, 104, 454, 2614]
    line [15, 11, 17, 40]
```

| endpoint | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| `accounts POST /auth/logout` (first line) | 967 | 1,724 | 3,376 | 5,667 |
| `accounts POST /auth/login` (second line) | 105 | 104 | 454 | 2,614 |
| `registrations POST /registrations` (third line, work profile) | 14.5 | 11.4 | 16.8 | 39.8 |

Logout's server-side p95 fell from 21,957 ms to 5,667 ms at 100 users. Login is
still collateral damage once `accounts` is saturated (105 → 2,614 ms), since it
shares the service with the logouts queued ahead of it. Writes in
`registrations` remain the slowest-scaling piece of real work and are still
measured in tens of milliseconds.

### 4. CPU and memory vs load

CPU seconds burned during each 45-second level.

**work profile**

```mermaid
xychart-beta
    title "work: CPU seconds burned during each level, by container"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "CPU seconds" 0 --> 26
    line [5.2, 6.7, 13.0, 24.3]
    line [3.9, 5.7, 10.3, 17.2]
    line [3.8, 4.7, 8.8, 15.1]
    line [7.5, 7.6, 9.0, 9.3]
```

| container | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| registrations (first line) | 5.2 | 6.7 | 13.0 | 24.3 |
| accounts (second line) | 3.9 | 5.7 | 10.3 | 17.2 |
| events (third line) | 3.8 | 4.7 | 8.8 | 15.1 |
| rabbitmq (fourth line) | 7.5 | 7.6 | 9.0 | 9.3 |

24.3 CPU-seconds across a 45-second level is about half of one core, on 18.

**auth profile**

```mermaid
xychart-beta
    title "auth: CPU seconds burned during each level, by container"
    x-axis "concurrent users" [10, 20, 50, 100]
    y-axis "CPU seconds" 0 --> 85
    line [42.3, 63.3, 73.1, 76.9]
    line [11.1, 10.1, 10.9, 13.0]
    line [2.9, 2.2, 3.8, 2.7]
```

| container | 10u | 20u | 50u | 100u |
| --- | --- | --- | --- | --- |
| accounts (first line) | 42.3 | 63.3 | 73.1 | 76.9 |
| rabbitmq (second line) | 11.1 | 10.1 | 10.9 | 13.0 |
| registrations (third line) | 2.9 | 2.2 | 3.8 | 2.7 |

This is the one number that rose sharply against the baseline, and it is the
good kind of rise: `accounts` burned 21.9 CPU-seconds per level before and
76.9 now, because it is doing 3.3× the work instead of waiting on a mutex. At
10 users it already burns 42.3 s — roughly 400 logins × the ~95 ms of
PBKDF2-SHA256 at 600k iterations that a password check costs by design. Memory
stays flat: `accounts` 63 → 104 MiB across the `auth` sweep, consistent with
queued requests being held.

### What the numbers mean — the ceiling moved, and it is arithmetic

The process-wide mutex is gone and the guarantee is intact: every logout in
this run was confirmed by both replicas, and none answered 503. Throughput at
100 users went 9.5 → 31.8 requests/second, a 3.3× gain.

**The new ceiling is the acknowledgement poll, and it can be predicted exactly.**
`RabbitMQBroker._publish_and_await` collects replies by polling — it calls
`process_data_events(time_limit=min(remaining, 0.25))` and then a single
`basic_get` per iteration. Because the reply queue has no consumer, nothing
wakes that call early, so each iteration costs the full **250 ms** and collects
**one** acknowledgement. Logout needs `SESSION_CONSUMER_COUNT` = 2 of them
(`events` and `registrations`), so every logout occupies its publisher worker
for about **500 ms** no matter how fast the replicas actually apply it — they
take about 3 ms. With `PUBLISHER_WORKER_COUNT = 8`:

    8 workers ÷ 0.5 s per logout = 16 logouts/second

The measurement agrees to within 2%: **16.3 logouts/second at 100 users** (732
in 45 seconds), and 15.8 at 50. The low-load latency agrees too — p50 520 ms at
10 users is one logout's two polls with nothing queued ahead of it.

So the remaining limit is neither RabbitMQ, nor the replicas, nor CPU: it is
that the fast path waits out a timer. Draining the reply queue with
`basic_consume` instead of polling, or shortening the `time_limit`, would lift
the ceiling without touching the revoked-everywhere guarantee or adding
connections — unlike a larger pool, which raises the same ceiling by
multiplying the number of 500 ms waits in flight.

## Results — 14 December 2026

45 seconds per level at 10, 20, 50 and 100 users, against a freshly created
stack on Docker Desktop (arm64, 18 cores allocated). The same results are presented as a notebook in
[../Monitoring/results.ipynb](../Monitoring/results.ipynb). Charts here render with Mermaid;
the table under each carries the same numbers, and names the series — the chart
type draws no legend.

**These results are the pre-fix baseline.** The broker now has eight dedicated
publisher workers, each owning its own Pika connection and channel, so confirmed
publishes can proceed concurrently without weakening logout's
revoked-everywhere guarantee. The improvement was measured on
18 December and is reported above; the charts and trace files in this section
have not been regenerated and remain the pre-fix picture.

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

The cause in the measured run was structural, and tracing identified it
precisely: every logout in a service took the **same process-wide mutex** and
held it across the whole publish-and-acknowledge round trip in
`RabbitMQBroker.publish_and_await`. That round trip was a near-constant
510–531 ms, so logouts serialised at roughly **two per second** regardless of
users or cores. The mutex has since been replaced by the bounded publisher
worker pool described above.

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

### Further options

The publisher-worker change addresses the measured lock bottleneck while
retaining synchronous revocation. Other options remain consequences rather
than recommendations — each trades away something the design chose deliberately.

- **A larger publisher pool.** More publisher workers can raise the concurrent
  acknowledgement ceiling, at the cost of more RabbitMQ connections per
  service. The 18 December run measured what size buys: eight workers give
  16 logouts/second, because each logout holds its worker for two 250 ms
  acknowledgement polls. **Draining the reply queue with `basic_consume` instead
  of polling is the cheaper lever** — it removes the 500 ms rather than
  multiplying how many run at once. Adding consumer threads would not help
  either way, while consumers apply revocations in about 3 ms.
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
- 45 seconds per level. At the `auth` profile's rate — ~8 requests/second before
  the publisher-pool fix, ~31 after — that is a small sample, and its
  percentiles are correspondingly coarse.
- Tracing and metrics were both running, which adds some overhead to every
  request — the same overhead at every level, so comparisons hold.
