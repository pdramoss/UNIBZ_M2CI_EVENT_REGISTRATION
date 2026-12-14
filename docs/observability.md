# Observability

Two optional containers, each behind its own Compose profile and each off by
default. They answer different questions and **cannot be joined** -- see
"Why metrics and traces stay separate" at the end.

| Profile | Container | Signal | UI (through the gateway) |
| --- | --- | --- | --- |
| `tracing` | Jaeger | traces: one request's path across services | `http://127.0.0.1:9000/jaeger/` |
| `metrics` | cAdvisor | metrics: per-container CPU, memory, I/O | `http://127.0.0.1:9000/cadvisor/` |

Neither publishes a port of its own. The gateway stays the only published port,
which is why both URLs go through `127.0.0.1:9000`.

## Distributed tracing

A request can touch three services and RabbitMQ, so there is an optional seventh container that makes one of those journeys visible as a single trace. It is behind a profile, and nothing exports anything unless an endpoint is set, so an ordinary `docker compose up` is unchanged:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 \
  docker compose --profile tracing up --build -d
```

Both parts matter: without the variable the services install no provider and Jaeger's **Service** dropdown stays empty, without the profile there is no collector. Two traps:

- **`docker compose restart` will not apply the variable.** Environment is fixed when a container is *created*, so re-run the line above — it recreates the changed containers in place.
- **It is deliberately not in `.env`**, which would apply it to an ordinary `docker compose up` too and leave every container retry-exporting to a collector that is not running.

Then open **`http://127.0.0.1:9000/jaeger/`** — through the gateway, because Jaeger publishes no port either. The trailing slash is required (`/jaeger` answers a 302 a browser follows and a bare `curl` does not). Services appear only once each has exported something: the three backends register from their own healthcheck polls, `web` after the first page request. The quickest check that exporting works at all:

```sh
curl -s http://127.0.0.1:9000/jaeger/api/v3/services
# {"services":["events","registrations","accounts","web","jaeger"]}
```

Jaeger 2.x's query API is `/api/v3/...`; the v1 `/api/services` answers a plain-text 404 that reads like a broken gateway route and is not one. Searching for the `web` service and opening a `POST /login` trace shows the whole path in one place:

```
web            POST /login                        (the browser's request)
web            POST                               (the call to the gateway)
accounts       POST /api/v1/auth/login            (the API handler)
accounts       publish SessionIssued              (the outbox)
events         apply SessionIssued                (the replica write)
registrations  apply SessionIssued                (the replica write)
```

That last pair is the part logs serve worst, and the reason for the work: the two replica writes happen after the request has already returned, on another container, out of another thread. A registration ends in `events apply RegistrationCreated`, the seat counter; a logout ends in both `apply SessionRevoked` spans — the revoked-everywhere promise made visible.

Two page requests from the running stack:

![Jaeger trace timeline for an event detail page, trace 8e250a2: web GET /<resource>/<int:record_id>, 8.3ms, 2 services, depth 4, 6 spans. A web span for the browser's request contains a second web span for the outbound call, 5.5ms, which contains an events span for GET /api/v1/events/{event_id} answering 200 in 2.8ms, followed by three short events http send spans of 28, 8 and 7 microseconds](../github_repo_files/Event.png)

![Jaeger trace timeline for the registrations list page, trace 75687a0: web GET /<resource>, 9.8ms, 2 services, depth 4, 6 spans. A web span for the browser's request contains a second web span for the outbound call, 7.3ms, which contains a registrations span for GET /api/v1/registrations answering 200 in 4.2ms, followed by three short registrations http send spans of 61, 11 and 6 microseconds](../github_repo_files/Registration.png)

Each shows the same nesting: an outer `web` span for the browser's request, an inner `web` span for the interface calling back out, and the service span inside that — the three-hop `browser → gateway → web → gateway → service` path, and why the interface's 10s timeout must expire inside the gateway's 15s. Both report **2 services**, not three: nginx is not instrumented and need not be, being what carries the `X-Request-ID` the spans are tagged with.

Connecting a request to the consumer it eventually reaches takes one thing that is not standard instrumentation. The span that writes an outbox row has ended by the time the drainer thread publishes it, so there is no live context left to put in a message header; instead every `outbox` row carries a `traceparent` column, written in the same transaction as the message and read back by the consumer, which continues that trace rather than starting one of its own.

Two properties are preserved deliberately. Spans leave through a batching processor that queues and drops rather than blocking, so **a read still succeeds with the collector stopped** — the same rule that keeps RabbitMQ off the read path. And `/health` does not mention Jaeger: it is a development aid, not a fourth upstream. With the profile stopped, `/jaeger/` answers a short HTML 503 rather than the API's JSON, because a browser asking for a page should not receive JSON.

Traces are held in memory, which is right for a development aid and wrong for anything else: stopping the container discards them.

## Container metrics

cAdvisor reads the kernel's own cgroup accounting for every running container —
CPU, memory, filesystem and network — and needs no change to any service. It is
independent of the `tracing` profile:

```sh
docker compose --profile metrics up -d
```

Then open **`http://127.0.0.1:9000/cadvisor/`**, again through the gateway.

It is deliberately hardened, because a container-metrics endpoint exposes the
whole host's container topology:

- **No published port.** Upstream examples map `8080:8080`, which binds every
  interface and would put the host's container inventory on the LAN. Here it is
  `expose`d to the Compose network only and reached through the gateway, so the
  stack keeps exactly one published port, bound to `127.0.0.1`.
- **The Docker socket is mounted read-only**, and narrowly: `/var/run/docker.sock`
  itself, not the whole of `/var/run`. Write access to that socket is equivalent
  to root on the host.
- **`cap_drop: ALL`** and **`no-new-privileges:true`**.
- `--docker_only=true`, so it reports containers rather than every host cgroup.

Two things about this container are easy to get wrong:

- **It needs `/run/containerd/containerd.sock:ro` as well as the Docker socket.**
  Without it the Docker factory fails to register and every page lists zero
  containers while the container itself looks healthy.
- **Its healthcheck had to be overridden.** `--url_base_prefix=/cadvisor` moves
  the health endpoint to `/cadvisor/healthz`, but the image's own
  `healthcheck.sh` probes `/healthz` — a permanent 404 that reports the
  container `unhealthy` while it serves correctly, and fails
  `docker compose up --wait` for the whole stack.

## Why metrics and traces stay separate

cAdvisor cannot feed Jaeger, and no configuration makes it possible. They are
different signals with no join key:

- **Jaeger stores no metrics.** It indexes spans — one request's path, with
  parents and children. A CPU percentage is not a span and has nowhere to go.
- **cAdvisor emits no trace context.** It reports per-container resource counters
  with no trace id and no `X-Request-ID`, so there is nothing to correlate a
  measurement with a request. It also cannot attribute CPU to a request: cgroup
  accounting is per container, and a container serves many requests at once.

So they are read side by side rather than joined, which is exactly what
[performance-testing.md](performance-testing.md) does — Locust for what the
client saw, Jaeger for server-side span time, cAdvisor for which container
burned the CPU. Correlation there is by **time window**, not by identifier.
