# UNIBZ_M2CI_EVENT_REGISTRATION

[![Shared and cross-service tests](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/shared.yml/badge.svg)](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/shared.yml)
[![End-to-end tests](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/e2e.yml/badge.svg)](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/e2e.yml)
[![Lint](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/lint.yml/badge.svg)](https://github.com/pdramoss/UNIBZ_M2CI_EVENT_REGISTRATION/actions/workflows/lint.yml)

## Architecture

![Target architecture, database per service: a browser and the command-line client reach an nginx gateway on 127.0.0.1:9000, the only published port, which routes to the Flask interface and to the accounts, events and registrations services. Each service owns its own SQLite database on its own volume -- accounts_data, events_data, registrations_data -- and accounts keeps no replicas while events and registrations keep two each. The three publish their outboxes to RabbitMQ, a sixth container with no published port, and consume sessions, counts and events back from it; the capacity check runs BEGIN IMMEDIATE against the registrations database](github_repo_files/arquitectura.jpeg)

Six containers run under Docker Compose, and **each is built from its own folder and its own `Dockerfile` into its own image**. Only the gateway publishes a port — bound to `127.0.0.1:9000` — so everything else, RabbitMQ included, is reachable solely over the Compose network.

| Component | Role |
| --- | --- |
| `gateway/` | nginx, the single entry point and the only component that knows the application is divided. Routes by path; holds no business logic. |
| `services/accounts/`, `services/events/`, `services/registrations/` | The back end, as three independently deployable FastAPI services. Each owns its own database, and together they are the single source of truth for validation and authorization. |
| `rabbitmq` | The message broker. Each service publishes what it changes and consumes what it needs a copy of. Publishes no port, and is never on a read path. |
| `web/` | The Flask interface on `:5000`, unpublished. A thin HTTP client that reads one back-end setting, `GATEWAY_URL`. |
| `common/` | The password format, the localized message catalogue, the message transport and the shared FastAPI assembly, copied into each backend image at build time. Each service's own schema lives in its own folder. |
| `scripts/api_cli.py` | A stdlib-only CLI that also defaults to the gateway, so it needs to know nothing about the split. Run from the host; copied into no image. |

Three invariants hold the design together.

**Each service owns its database, and no service calls another over HTTP.** What a service needs from another arrives as a message and is kept locally in a read-only replica table, written only by that service's consumer. The broker replaced the shared file; it did not replace the prohibition.

**An event cannot be oversold.** The capacity limit and the registration rows both live in the registrations database, so the check that admits or rejects a booking is still one `BEGIN IMMEDIATE` transaction over one file. Everything else — the seat count the catalogue shows, sessions — is replicated and allowed to be briefly stale. An event's `available_seats` is therefore advisory; the rule that cannot be broken is enforced where the rows are.

**The interface never learns that the back end is split.** It holds no API address at all — only `GATEWAY_URL` — so its own calls go back out through the gateway rather than addressing a service directly. It knows nothing of the broker either. That is why the gateway must stay transparent by contract: it never inspects, validates or rewrites a payload.

Reads never touch the broker, so a `GET` answers normally with RabbitMQ down. Logout is the one deliberate exception: it waits for both replicas to confirm the revocation before returning 204, and answers 503 rather than reporting a revocation that did not land.

[One URL in front of six containers](#one-url-in-front-of-six-containers) below has the full routing table, the gateway's failure modes and the reasoning behind both invariants.

## Run the application

The project provides a Flask web interface, an nginx gateway, and a FastAPI back end split across three services, for managing users, events, and registrations. Each service publishes its own interactive API reference: `http://127.0.0.1:9000/docs/accounts`, `/docs/events` and `/docs/registrations`.

### With Docker Compose

```sh
cat > .env <<'EOF'
ADMIN_USERNAME=event-admin
ADMIN_PASSWORD=$(openssl rand -hex 32)
BROKER_URL=amqp://guest:guest@rabbitmq:5672/
RABBITMQ_USER=guest
RABBITMQ_PASSWORD=guest
EOF
docker compose up --build
```

This builds one image per built container — `local/unibz-m2ci-accounts`, `local/unibz-m2ci-events`, `local/unibz-m2ci-registrations`, `local/unibz-m2ci-web` and `local/unibz-m2ci-gateway`, each tagged `:latest` — and starts those five plus `rabbitmq`, which is pulled rather than built. Exactly one port is published:

- **The whole application at `http://127.0.0.1:9000`** — the gateway, and the only address any client needs

### One URL in front of six containers

The back end is three services, not one. The gateway is the single entry point and the only component that knows the application is divided at all; it routes each request by its path:

| Request | Served by | Container |
| --- | --- | --- |
| `/api/v1/auth/...`, `/api/v1/users`, `/api/v1/clients`, `/api/v1/administrators` | authentication and the user records | `accounts` |
| `/api/v1/events...` | the event catalogue | `events` |
| `/api/v1/registrations...` | registrations and the capacity check | `registrations` |
| `/docs/accounts`, `/docs/events`, `/docs/registrations` | that service's own Swagger page | the owning service |
| `/health` | the gateway itself | `gateway` |
| `/jaeger/` | the tracing UI, when the `tracing` profile is running | `jaeger` |
| `/` and every other page | the Flask web interface | `web` |

Nothing outside the gateway needs to know any of this. A browser uses one address; the web interface uses that same address for its own calls and holds no backend address at all, only `GATEWAY_URL`; the CLI defaults to it too. Only the gateway publishes a port — the three services and the interface are reachable solely over the Compose network.

#### Each service owns its database

Each is built from its own folder and its own `Dockerfile` into its own image, and each mounts a volume of its own — `accounts_data`, `events_data`, `registrations_data`. No service can read another's tables, so **no service ever calls another one** and none can reach around the API either.

What a service needs from elsewhere arrives over RabbitMQ and is stored locally:

| Service | Owns | Keeps a replica of |
| --- | --- | --- |
| `accounts` | `users`, `auth_sessions` | nothing — everything it reads, it owns |
| `events` | `events` | live sessions, and each event's registration count |
| `registrations` | `registrations` | live sessions, and each event's capacity |

A session issued by `accounts` is accepted by `events` and `registrations` because `accounts` publishes it; logging out revokes it everywhere because logout does not return until both have confirmed. A token that has just been issued may arrive a few milliseconds before its replica, so a miss is retried briefly — five attempts, 50 ms apart — before 401.

Each publisher writes its messages to an `outbox` table in the same transaction as the change itself, so a change cannot be published without being committed, nor committed without being published. A separate drainer forwards them, which is why an outage delays delivery instead of failing requests. Delivery is at least once, so every consumer is idempotent.

Every database runs in WAL mode, set once at startup. Each service's request path and its consumer are two writers on one file, and under the default rollback journal a writer would block every reader for the length of its transaction — and the capacity check holds a write transaction.

#### Distributed tracing

A request can touch three services and RabbitMQ, so there is an optional seventh container that makes one of those journeys visible as a single trace. It is behind a profile, and nothing exports anything unless an endpoint is set, so an ordinary `docker compose up` is unchanged:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 \
  docker compose --profile tracing up --build -d
```

All three parts are load-bearing. Without the variable the services install no provider at all and the UI's **Service** dropdown stays empty; without the profile there is no collector to export to. **`docker compose restart` will not apply the variable** — a container's environment is fixed when it is *created*, so a stack already running untraced has to be brought up with the line above again, which recreates the changed containers in place. The variable is deliberately not in `.env`: it would then apply to an ordinary `docker compose up` too, putting every container into retry-export against a collector that is not running.

Then open **`http://127.0.0.1:9000/jaeger/`** — through the gateway, because Jaeger publishes no port either. The trailing slash is required; `/jaeger` answers a 302 to it, which a browser follows and a bare `curl` does not. An idle stack shows nothing to search, and the four services appear only once each has exported something — the three backends register on their own, since their healthcheck polls of `/docs/<name>/openapi.json` are themselves traced, while `web` appears after the first page request. From the terminal the service list is one call, which is the quickest check that exporting works at all:

```sh
curl -s http://127.0.0.1:9000/jaeger/api/v3/services
# {"services":["events","registrations","accounts","web","jaeger"]}
```

That is Jaeger 2.x's query API, so the path is `/api/v3/...`; the v1 `/api/services` answers a plain-text 404 that reads like a broken gateway route and is not one. Fetching traces from it rather than the UI needs both `query.start_time_min` and `query.start_time_max`, or it replies `400 invalid query: min and max start time are required`. Searching for the `web` service and opening a `POST /login` trace shows the whole path in one place:

```
web            POST /login                        (the browser's request)
web            POST                               (the call to the gateway)
accounts       POST /api/v1/auth/login            (the API handler)
accounts       publish SessionIssued              (the outbox)
events         apply SessionIssued                (the replica write)
registrations  apply SessionIssued                (the replica write)
```

That last pair is the part logs serve worst, and the reason for the work: the two replica writes happen after the request has already returned, on another container, out of another thread. A registration shows the same shape ending in `events apply RegistrationCreated`, the seat counter; a logout ends in both `apply SessionRevoked` spans, which is the revoked-everywhere promise made visible.

Two traces captured from the running stack, each a page the interface served:

![Jaeger trace timeline for an event detail page, trace 8e250a2: web GET /<resource>/<int:record_id>, 8.3ms, 2 services, depth 4, 6 spans. A web span for the browser's request contains a second web span for the outbound call, 5.5ms, which contains an events span for GET /api/v1/events/{event_id} answering 200 in 2.8ms, followed by three short events http send spans of 28, 8 and 7 microseconds](github_repo_files/Event.png)

![Jaeger trace timeline for the registrations list page, trace 75687a0: web GET /<resource>, 9.8ms, 2 services, depth 4, 6 spans. A web span for the browser's request contains a second web span for the outbound call, 7.3ms, which contains a registrations span for GET /api/v1/registrations answering 200 in 4.2ms, followed by three short registrations http send spans of 61, 11 and 6 microseconds](github_repo_files/Registration.png)

Both show the nesting that makes the split legible: the outer `web` span is the browser's request, the inner `web` span is the interface calling back out, and the service span inside it is the back end answering. That is the three-hop path — `browser → gateway → web → gateway → service` — and it is also why the timeout budgets have to be ordered, since the interface's 10s has to expire inside the gateway's 15s rather than alongside it. The gateway itself contributes no span, which is why each trace reports **2 services** rather than three: nginx is not instrumented, and it does not need to be, because it is the one component that carries the `X-Request-ID` the spans are tagged with.

Connecting a request to the consumer it eventually reaches takes one thing that is not standard instrumentation. The span that writes an outbox row has ended by the time the drainer thread publishes it, so there is no live context left to put in a message header; instead every `outbox` row carries a `traceparent` column, written in the same transaction as the message and read back by the consumer, which continues that trace rather than starting one of its own.

Two properties are preserved deliberately. Spans leave through a batching processor that queues and drops rather than blocking, so **a read still succeeds with the collector stopped** — the same rule that keeps RabbitMQ off the read path. And `/health` does not mention Jaeger: it is a development aid, not a fourth upstream. With the profile stopped, `/jaeger/` answers a short HTML 503 rather than the API's JSON, because a browser asking for a page should not receive JSON.

Traces are held in memory, which is right for a development aid and wrong for anything else: stopping the container discards them.

#### The gateway

It is nginx: `gateway/Dockerfile` builds `FROM nginx:1.27-alpine` and copies `gateway.conf.template` into the image, so it adds no Python and no dependency to the project. The configuration is baked in rather than mounted, which makes the gateway as self-contained and as versioned as the four application images — it can run on a host that has no copy of this repository. It holds no business logic, and rewrites no path on any route to the application — each service stays the single source of truth for its own validation and authorization. The one exception is `/jaeger/`, which is stripped before being forwarded, because the tracing UI serves itself from the root and answers any prefixed path with its own single-page document.

Set `GATEWAY_ACCOUNTS_UPSTREAM`, `GATEWAY_EVENTS_UPSTREAM`, `GATEWAY_REGISTRATIONS_UPSTREAM` and `GATEWAY_WEB_UPSTREAM` to point it elsewhere (`host:port`, no scheme), and `GATEWAY_TIMEOUT` to change its 15-second upstream timeout. Only nginx's own failures produce a gateway-authored body, and each path answers in the shape its caller expects: an unreachable service gives 502 and a slow one 504, both as the API's `{"detail": ...}`, while an unavailable interface gives a short HTML 503 page, since a browser asking for a page should not receive JSON. An `/api/v1` path no service owns gets the gateway's own JSON 404. The parts fail independently: with a backend service stopped, the interface still loads and the other services still answer.

Open `http://127.0.0.1:9000` in a browser to sign in and use the forms. RabbitMQ starts first, then the three services, then the interface, and the gateway last, so that nothing reaches the gateway before the back end is healthy. SQLite data is stored in the persistent `accounts_data`, `events_data` and `registrations_data` Compose volumes. Stopping the services or running `docker compose down` preserves them. `docker compose down -v` removes them and their data.

An existing deployment that still has the single shared database on the old `event_registration_data` volume is split with a one-shot container, which mounts the old volume read-only and seeds all three new ones consistently:

```sh
docker compose --profile migrate run --rm migrate --dry-run   # report, write nothing
docker compose --profile migrate run --rm migrate
```

It is idempotent, so a repeat run is safe. Run it with the services stopped.

The UI supports public Client signup and profile CRUD, event browsing and Administrator event CRUD, Client-owned registration CRUD, and Administrator creation of Client/Administrator accounts. Sign in with an account that has the required role to use protected workflows. The CLI remains available as an optional API client.

### Build the images

Each service owns its `Dockerfile`, and every build uses the repository root as its context so the image can reach `common/`:

```sh
docker build -f services/accounts/Dockerfile -t unibz-m2ci-accounts:local .
docker build -f services/events/Dockerfile -t unibz-m2ci-events:local .
docker build -f services/registrations/Dockerfile -t unibz-m2ci-registrations:local .
docker build -f web/Dockerfile -t unibz-m2ci-web:local .
docker build -f gateway/Dockerfile -t unibz-m2ci-gateway:local ./gateway
```

Note the gateway's context: `./gateway`, not `.`. It needs nothing from `common/`, so there is no reason to hand it the whole repository.

`docker compose build` does the same four builds and applies the names above with the `${DOCKERHUB_USERNAME:-local}` namespace and `${IMAGE_TAG:-latest}` tag. Each image carries only what it needs: a backend image holds `common/` and one service folder, and the web image holds neither — it is a thin HTTP client, so it ships no FastAPI and no database driver.

There is no combined image. Nothing builds all three services into one artifact any more, which is the point of the split.

### Architectures

A plain `docker build` or `docker compose build` produces an image for the architecture of the machine that builds it. On an Apple Silicon Mac that is `linux/arm64`, which runs natively in Docker Desktop's Apple Virtualization framework VM; on a typical x86 server or CI runner it is `linux/amd64`. To build one service for both locally:

```sh
docker buildx build --platform linux/amd64,linux/arm64 \
  -f services/accounts/Dockerfile -t unibz-m2ci-accounts:multiarch .
docker image ls --tree | grep -A2 multiarch
```

### Publishing

**This project publishes no images.** The `Publish Docker image` workflow was removed along with the single combined image it pushed, so there is no `v*` tag release path and the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` secrets are unused. The service boundaries are still moving; publishing is deferred until they settle, at which point each service gets its own tag.

To push by hand in the meantime, set a namespace and use Compose:

```sh
export DOCKERHUB_USERNAME=your-dockerhub-username
export IMAGE_TAG=latest
docker login
docker compose build accounts events registrations web gateway
docker compose push accounts events registrations web gateway
```

`docker login` prompts for your Docker Hub credentials; do not put credentials in the Compose file or commit them to the project. Without `DOCKERHUB_USERNAME`, Compose uses the `local` namespace so local builds need no registry access.

### Continuous integration

Each service has its own pipeline, so they no longer wait on each other to go green:

| Workflow | Runs | Triggered by |
| --- | --- | --- |
| `service-accounts.yml`, `service-events.yml`, `service-registrations.yml` | that service's image build and its unit tests | changes to that service or to `common/` |
| `service-web.yml` | the web image build and the UI unit tests | changes to `web/` |
| `service-gateway.yml` | the gateway image build, then `nginx -t` on the rendered config and a no-leftover-placeholder check — no Python, no pytest | changes to `gateway/` |
| `shared.yml` | the cross-service contract, the `common/` foundation and the CLI | every push |
| `e2e.yml` | the whole six-container stack | every push |
| `lint.yml` | Ruff over the repository | every push |

The per-service workflows are path filtered, so a change touching only one service leaves the others not merely passing but **not running**. That is deliberate; be aware of it before marking any of them a required check, since GitHub blocks on a skipped required check. `shared.yml` and `e2e.yml` are never filtered, because a change anywhere can break them. Each run publishes a summary on its Actions page, and the badges at the top of this file show the latest status on `main`.

### Locally

```sh
cat > .env <<'EOF'
ADMIN_USERNAME=event-admin
ADMIN_PASSWORD=$(openssl rand -hex 32)
BROKER_URL=amqp://guest:guest@rabbitmq:5672/
RABBITMQ_USER=guest
RABBITMQ_PASSWORD=guest
EOF
set -a
. ./.env
set +a
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
uvicorn services.events.main:app --port 8002 --reload
```

Each service reads `DATABASE_PATH` for its own database file; Compose gives each one its own. A service started without it falls back to `data/event_registration.sqlite3`, which is useful only when running a single service by hand — start two that way and they would share a file, which the design does not allow.

Each service is its own ASGI app, so running the back end locally means starting the ones you need, each on its own port, all sharing one database file:

```sh
uvicorn services.accounts.main:app      --port 8001 --reload
uvicorn services.events.main:app        --port 8002 --reload
uvicorn services.registrations.main:app --port 8003 --reload
```

Each serves only its own routes, and its Swagger page is at `/docs/<service>` — so the catalogue is at `http://127.0.0.1:8002/docs/events`. A session issued by `accounts` on 8001 is honoured by the other two, because all three read the same `auth_sessions` table.

**There is no all-in-one app.** The combined application was removed with the split, so no single local port serves every `/api/v1` path. The web interface reads exactly one setting for its back end, `GATEWAY_URL` (default `http://127.0.0.1:9000`), and holds no API address at all — which is the point: it cannot be pointed at one piece of the back end by accident. The gateway is nginx rather than Python, so it has no local non-container form. **To work on the interface, use Compose:**

```sh
docker compose up --build -d
```

That gives the interface a real gateway on 9000, which is the deployed shape rather than a development shortcut.

For the real arrangement, run all three with Compose and use `http://127.0.0.1:9000` for everything. After editing `gateway/gateway.conf.template`, apply it with `docker compose up -d --build gateway`. A plain `docker compose restart gateway` is **not** enough any more: the template is baked into the gateway's image, so it has to be rebuilt, not just restarted. Set `WEB_SECRET_KEY` to a stable random secret when running more than one UI worker or in a long-lived deployment; the local single-process development setup generates one when omitted.

## Use the web interface

Navigate to `http://127.0.0.1:9000` after starting Compose. The interface provides forms for login/logout, Client signup and profile CRUD, event CRUD for Administrators, registration CRUD for Clients, and Administrator creation of Client and Administrator accounts. The API remains the source of truth for authorization and validation, and API error details are displayed in the interface. Deleting a record goes through a confirmation page that names it, and a rejected form shows the API's message on the field it belongs to. A signed-in Client manages its own account at `/profile`, where account details and the password are two separate forms; the Clients directory and the per-record pages under `/users` are Administrator-only, while `/users/new` stays open as the signup form.

See [usability-evaluation.md](usability-evaluation.md) for the heuristic evaluation of this interface against Jakob Nielsen's ten usability heuristics: the 20 findings, the measured colour contrast, which six were fixed and which were deferred.

## API routes

All routes are prefixed with `/api/v1`. `users`, `events`, and `registrations` support:

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/{resource}` | List records (`limit` and `offset` supported) |
| `POST` | `/{resource}` | Create a record |
| `GET` | `/{resource}/{id}` | Read one record |
| `PATCH` | `/{resource}/{id}` | Update supplied fields |
| `DELETE` | `/{resource}/{id}` | Delete a record |
| `POST` | `/auth/login` | Exchange account credentials for a Bearer token |
| `POST` | `/auth/logout` | Revoke the current Bearer token |
| `POST` | `/clients` | Administrator creates a Client |
| `POST` | `/administrators` | Administrator creates an Administrator |
| `GET` | `/users/me` | Read the account the Bearer token belongs to |
| `PATCH` | `/users/me` | Update that account without knowing its id |

Authenticate with `POST /api/v1/auth/login` and send the token it returns as an `Authorization: Bearer <token>` header on every protected request. Tokens are revocable: `POST /api/v1/auth/logout` invalidates the current one, and when it expires or is revoked you log in again.

Supported resources are `users`, `clients`, `administrators`, `events`, and `registrations`. `POST /users` remains public Client signup. `POST /clients` and `POST /administrators` require an Administrator Bearer token; persisted Administrators can create further accounts. Existing accounts are migrated as Clients. **User records are owner-or-Administrator only.** `GET /users` lists Client records and requires an Administrator token. `GET`, `PATCH` and `DELETE /users/{id}` require a token, and a Client may use them only on its own record; an Administrator may use them on any. `GET` and `PATCH /users/me` resolve the account from the token, so a Client never needs to know its own id, and they answer 404 for the bootstrap Administrator, which has no stored record. `UserPatch` has no `role` field, so a Client cannot promote itself. Event writes require an Administrator token; event reads stay public. Registration create, list, get, update, and delete operations require a Client token. A Client can access only their own registrations; the API derives `user_id` from the authenticated account, so registration requests must not include it. Creation requires an existing `event_id` and is rejected when an event has reached capacity. Deleting a Client or event also deletes its registrations.

## API message localization

Application-generated API error messages are available in English (`en`) and Spanish (`es`). Send an `Accept-Language` header such as `Accept-Language: es` to request Spanish. Regional language tags such as `es-MX` are matched to their base language; if the header is missing or no supported language matches, the API responds in English. FastAPI/Pydantic request-validation messages are unchanged.

## Security note

This is a local development API. The environment-configured account is the bootstrap Administrator; newly created Administrators are stored in SQLite with hashed passwords and can authenticate independently. Login issues opaque, 24-hour Bearer tokens; only token hashes are persisted, and logout revokes the active token. Keep the service bound to localhost and do not expose it to an untrusted network without HTTPS. Protect Bearer tokens as secrets. Passwords are hashed in SQLite and omitted from API responses. Client records are not public: reading, changing or deleting one requires the owner's or an Administrator's token. Avoid putting real passwords in terminal commands, where command history may retain them.

## Bash exit-code exercise

Run the script from the repository root to see a successful and a failing command, their exit codes, and conditional interpretations:

```sh
./scripts/interpret_exit_codes.sh
```

## Bash function exercise

Run the function example to classify several positive, zero, and negative integers:

```sh
./scripts/check_even_odd.sh
```

## Tests

See [testing-strategy.md](testing-strategy.md) for fresh-checkout setup, unit and Playwright API test commands, recorded results, and the delivery path.

```sh
python -m pip install -r requirements-dev.txt
pytest
```

### Playwright end-to-end tests

The Playwright tests use Python's `APIRequestContext` to exercise the documented API and submit forms to the Flask UI against a running Docker Compose stack. They create unique Client, event, and registration data, check responses and persisted state, then delete test records and revoke sessions. No browser installation is needed.

Start the services using the Docker Compose instructions above, then load the local bootstrap credentials and run both workflows:

```sh
docker compose up --build -d
set -a
. ./.env
set +a
API_BASE_URL=http://127.0.0.1:9000 GATEWAY_BASE_URL=http://127.0.0.1:9000 python -m pytest -m e2e
```

The E2E tests are skipped when `API_BASE_URL`, `ADMIN_USERNAME`, or `ADMIN_PASSWORD` is not set; `WEB_BASE_URL` defaults to `http://127.0.0.1:9000` and `GATEWAY_BASE_URL` falls back to `API_BASE_URL`. All of them now name the gateway, because it is the only published port: there is no address that reaches a single backend service from outside. Running `pytest` without those variables runs the ordinary unit tests and reports the E2E tests as skipped.
