# Monitoring

Exported traces from Jaeger and the analysis of where request time is actually
spent.

**[results.ipynb](results.ipynb) presents all of this visually** — six charts
over the committed dataset in `data/`, with outputs saved so it renders on
GitHub without being run. Its section 6 adds a resilience experiment from
18 December 2026 (one service stopped, then restored) and carries no chart,
because nothing there is a percentile.

Jaeger here stores traces **in memory**, so `docker compose down`, a restart, or
simple eviction destroys them. These scripts pull the spans out to a file that
survives, and analyse that file.

## Usage

With the stack up and the `tracing` profile running:

```sh
python Monitoring/export_traces.py --hours 3 --max-traces 2000 --label loadtest
python Monitoring/analyze_traces.py
```

`export_traces.py` flattens every span to one JSON object per line in
`Monitoring/traces/spans-<timestamp>.jsonl` (gitignored — the dumps run to tens
of MB). It drops `/docs/<service>/openapi.json` healthcheck spans, which
outnumber real traffic at any realistic container age, and de-duplicates by span
id: Jaeger answers a query with whole traces that *involve* a service, so the
same span comes back under several services.

`analyze_traces.py` reads the newest export and prints two views:

- **endpoints** — p50/p95/max per SERVER span, and each endpoint's share of all
  server-span time.
- **breakdown** — for one endpoint, how its time divides between its own work
  and the children it waits on. Self time is the parent's duration minus the
  *union* of its children's intervals, so overlapping children are not
  double-counted. Pass `--endpoint <substring>` to pick others.

This is deliberately not what `tests/performance/snapshot.py` does. That keeps
SERVER spans and discards their children, which answers "which endpoint is
slow"; it cannot answer "which part of the request consumed the time".

## Findings — 14 December 2026

From `spans-20261214T152036Z-loadtest.jsonl`: 14,619 spans across 2,111 traces,
captured after the Locust runs described in
[../docs/performance-testing.md](../docs/performance-testing.md).

**This is pre-fix evidence.** The broker now dispatches publishes to eight
dedicated workers, each using its own Pika connection and channel. That removes
the shared-channel serialization while keeping logout synchronous and requiring
both replica acknowledgements. The committed traces and figures have not yet
been regenerated, so they describe the earlier implementation.

### Where the time goes

Two endpoints account for essentially all of it:

| endpoint | n | p50 | p95 | max | share of all server time |
| --- | --- | --- | --- | --- | --- |
| `accounts POST /api/v1/auth/logout` | 791 | 6,293 ms | 21,987 ms | 24,893 ms | **81.0%** |
| `accounts POST /api/v1/auth/login` | 828 | 93 ms | 10,411 ms | 13,496 ms | **18.9%** |
| `registrations POST /api/v1/registrations` | 86 | 4.4 ms | 21.1 ms | 61.6 ms | 0.0% |
| `registrations DELETE /api/v1/registrations/{id}` | 87 | 3.7 ms | 14.3 ms | 36.4 ms | 0.0% |
| `registrations GET /api/v1/registrations` | 118 | 1.6 ms | 6.0 ms | 19.5 ms | 0.0% |
| `events GET /api/v1/events` | 201 | 1.2 ms | 3.6 ms | 10.8 ms | 0.0% |

Every endpoint that is not authentication answers in **single-digit
milliseconds** and contributes a rounding error to total time.

### Inside logout

| phase | n | p50 | p95 | max |
| --- | --- | --- | --- | --- |
| TOTAL (server span) | 791 | 6,293 ms | 21,987 ms | 24,893 ms |
| self time (not inside any child span) | 791 | 6,293 ms | 21,954 ms | 24,890 ms |
| delay before the publish starts | 791 | 5,833 ms | 21,903 ms | 24,886 ms |
| `publish SessionRevoked` | 791 | 510 ms | 526 ms | 531 ms |
| `events apply SessionRevoked` | 423 | 3.0 ms | 4.5 ms | 8.5 ms |
| `registrations apply SessionRevoked` | 423 | 3.0 ms | 4.4 ms | 8.3 ms |

**The replica acknowledgement is not the bottleneck.** The consumers apply a
revocation in about **3 ms**. The publish-and-wait itself is a near-constant
**510–531 ms** that does not grow with load. What grows is the delay *before*
the publish even begins: a median 5.8 s and a p95 of 21.9 s, and it appears as
untraced self time. Taking each request's own ratio and then the median,
**97.6%** of a logout is that wait.

(Quoting a ratio of medians instead would give 92.7% — a different and less
useful number, since the phase medians come from different requests. The
notebook and `data/logout_breakdown.json` both use the per-request share.)

### Root cause

In the implementation captured by these traces,
`RabbitMQBroker.publish_and_await` held a **single process-wide mutex** across
both the publish and the acknowledgement wait:

```python
with self._publish_lock, producer_span(...):
```

That lock was one `threading.Lock()` per process. Every logout therefore had to
take it and hold it for the whole ~510 ms round trip, so logouts were
**serialised at roughly two per second** no matter how many users or cores are
available. That is why measured logout throughput is flat at every concurrency
level — adding users adds only queue depth.

**The wait is invisible because the span opens inside the `with`.** The lock is
acquired before `producer_span` starts, so queueing for it is charged to no
span at all and surfaces only as the parent's self time. A trace shows a logout
that took 24.9 s whose only recorded work is a 523 ms publish and two 3 ms
applies.

The handler ordering is correct and not implicated: `services/accounts/routes.py:150`
collects the acknowledgement *before* opening the write transaction, exactly as
the design requires, so no SQLite write lock is held across the wait.

Login shows the same signature at p95 (10.4 s) with no child spans at all. Its
p50 of 93 ms is the expected cost of PBKDF2-SHA256 at 600,000 iterations; the
p95 is contention behind the same saturated service.

### Change since the measurement

The lock protecting that shared channel has been replaced by a bounded pool of
eight dedicated publisher threads. Each thread owns and reuses its own Pika
connection, and `close()` shuts them down with the service. This allows
concurrent publish-and-acknowledge waits without changing the logout guarantee.
The auth profile was rerun on 18 December 2026 and the gain is real: throughput
at 100 users went 9.5 -> 31.8 requests/second and the 21-27% failure rate went to
**zero**. The ceiling moved rather than disappeared, to about 16 logouts/second,
and it is arithmetic — `_publish_and_await` polls for replies in 250 ms steps and
needs two acknowledgements, so each logout holds its worker for ~500 ms, and
eight workers divided by that is the measured rate. Figures are in
[../docs/performance-testing.md](../docs/performance-testing.md); **the dataset
committed in `data/` is still the pre-fix baseline**, so the charts above have
not moved.

### A reporting gap worth fixing

SQLite instrumentation is installed, but **no database span appears in any
trace** in this export. Database time is therefore folded into self time and
cannot be separated from lock waiting. The conclusion above rests on reading
`common/messaging.py`, not on the traces alone.
