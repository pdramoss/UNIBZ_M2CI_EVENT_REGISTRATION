# Testing strategy and delivery path

## Test scope

| Layer | Location | What it checks | Required services |
| --- | --- | --- | --- |
| Unit/API, CLI, and web UI | `tests/unit/` | API behavior through FastAPI's test client, persistence and role rules, authentication/localization, CLI request mapping, and Flask form/session behavior. One file per service — `test_accounts_api.py`, `test_events_api.py`, `test_registrations_api.py` — plus `test_common.py` for the shared `common/` foundation, `test_api_cli.py` and `test_web_app.py` | None; uses temporary test databases and a mocked API boundary for UI requests |
| Unit/service split | `tests/unit/test_services.py` | That each backend service serves only the routes it owns and 404s on the others, that the three together cover the whole API, that each documents itself under `/docs/<service>`, and that a session issued by `accounts` is honoured by `events` and `registrations` and revoked for both on logout | None; three test clients over one temporary database |
| Playwright end-to-end | `tests/e2e/` | Documented API workflow plus Admin/Client login, event and Client form CRUD, the Client's own `/profile` screen (rename and password change) and the refusal of `/users` to a Client, registration form CRUD, resulting API state, data cleanup, and token revocation; and the gateway contract: a preserved query string, an upstream 401 relayed with its `WWW-Authenticate` challenge, localized 404 details, a 204 logout, the interface's HTML and each service's JSON served from the one entry point, and three disjoint OpenAPI documents at `/docs/<service>` | All six containers running, with bootstrap Admin credentials |

The gateway is an nginx configuration file rather than Python, so it has no unit tests: there is nothing to import and stub in process. Its contract is covered end to end against the running containers instead, which is also a stronger check — the earlier Python forwarder's unit tests stubbed the upstream hop, while these exercise the real one. The paths E2E cannot reach, because they need a container to be down or to be recreated, are verified manually and recorded below.

Note what the unit suite does and does not prove about the split. Each service is now built and imaged on its own, so nothing composes them into one application; the suite instead runs the three apps side by side in one interpreter over one temporary database, which is how they run in Compose. `tests/unit/conftest.py` provides both views: `services`, the three test clients, and `api`, a facade that dispatches each request to the service owning its path using the same prefix table the gateway routes by — so a test expecting a 404 gets it from the owning service rather than from a service that simply never had the route. `tests/unit/test_services.py` builds the three service apps in process, so it covers the routing boundary and the shared-session behaviour exactly. It does not cover the gateway's path routing, nor three separate processes contending for one SQLite file; those are only observable against the running stack, and the manual checks below are what establish them.

The E2E tests use Playwright's Python `APIRequestContext`; they do not launch a browser or install browser binaries. The API workflow generates unique account/event data, while the web workflow submits actual HTML forms to Flask and verifies persisted API state. Both clean up their created data and revoke sessions. Flask UI role checks and server-side session behavior are also covered by unit tests.

Two behaviours added after the usability evaluation and the profile work are worth naming, because each is asserted in a way that would otherwise look redundant. **Deletion is confirmed, not immediate:** `GET /<resource>/<id>/delete` renders a confirmation page naming the record and makes no `DELETE` call, while `POST` to the same URL deletes. The E2E workflows post to that URL directly, so the POST contract is covered there and the GET arm is covered in `test_web_app.py`. **User records are owner-or-Administrator only:** `test_accounts_api.py` asserts the whole matrix — a Client reaching its own record and being refused another's, `GET /users` refused anonymously and to a Client, `users/me` resolving the account from the token, the bootstrap Administrator having no record to return, and `PATCH` rejecting a `role` field. `test_common.py` asserts localization against `GET /api/v1/events/404` rather than a user route precisely so that it keeps testing translation rather than authentication.

## Fresh-checkout setup and commands

Run commands from the repository root. Python and pip are required for all tests. Docker Engine/Desktop and Docker Compose are additionally required for the E2E test.

Create a virtual environment and install development dependencies:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

Run the unit/API, CLI, and Flask UI tests:

```sh
pytest -q tests/unit
```

Run all tests. Without E2E environment settings, the Playwright tests are reported as skipped:

```sh
pytest -q
```

To run the Playwright E2E workflow, write the local environment file, set a non-empty strong `ADMIN_PASSWORD`, and start the Compose services. There is no tracked template: `.env` is created by hand, it is git-ignored, and it must stay that way — the five variables below are the whole set.

```sh
cat > .env <<'EOF'
ADMIN_USERNAME=event-admin
ADMIN_PASSWORD=$(openssl rand -hex 32)
BROKER_URL=amqp://guest:guest@rabbitmq:5672/
RABBITMQ_USER=guest
RABBITMQ_PASSWORD=guest
EOF
docker compose up --build -d
```

Load the same bootstrap credentials into the test process and invoke the E2E marker:

```sh
set -a
. ./.env
set +a
API_BASE_URL=http://127.0.0.1:9000 GATEWAY_BASE_URL=http://127.0.0.1:9000 pytest -q -m e2e
```

```sh
curl --fail http://127.0.0.1:9000/health -o /dev/null
curl --fail http://127.0.0.1:9000/ -o /dev/null
curl --fail http://127.0.0.1:9000/api/v1/events -o /dev/null
curl --fail http://127.0.0.1:9000/docs/accounts/openapi.json -o /dev/null
```

The E2E tests are skipped if any of `API_BASE_URL`, `ADMIN_USERNAME`, or `ADMIN_PASSWORD` is missing or empty. `GATEWAY_BASE_URL` defaults to `http://127.0.0.1:9000`. `docker compose down` stops the service but preserves its SQLite volume; do not use `docker compose down -v` unless you intend to delete application data.

## Recorded test results

Validated locally on 2026-11-23 with Python 3.15.2, pytest 9.2.0, Playwright 1.65.0, Docker Compose 5.6.1, and Docker Engine 29.9.2. The Docker image itself runs Python 3.12.

| Command/check | Result |
| --- | --- |
| `pytest -q tests/unit` | 53 passed |
| `pytest -q` | 53 passed, 3 skipped; the skips are E2E tests because the ordinary unit-test invocation did not set service/credential environment |
| `API_BASE_URL=http://127.0.0.1:9000 GATEWAY_BASE_URL=http://127.0.0.1:9000 WEB_BASE_URL=http://127.0.0.1:9000 pytest -q -m e2e` with `.env` loaded | 3 passed, 53 deselected |
| `GET /docs`, `GET /openapi.json` and `GET /redoc` on the gateway | All three returned HTTP 404. There is no combined application any more, so no shared documentation path exists; each service documents itself at `/docs/<service>` instead, and these paths fall through to the interface |
| `GET /health` on the gateway | Returned HTTP 200 naming all four targets: `accounts:8000`, `events:8000`, `registrations:8000`, `web:5000` |
| One URL for everything on `:9000` | `/` and `/login` returned HTTP 200 `text/html`, `/static/style.css` HTTP 200 `text/css`, `/api/v1/events` HTTP 200 `application/json`, `/health` HTTP 200 `application/json` |
| Path routing to the three services | The gateway access log's `$upstream_addr` showed three distinct container addresses: `/api/v1/auth/login` and `/api/v1/users` to the accounts container, `/api/v1/events` to events, `/api/v1/registrations` to registrations, `/` and `/static/...` to web |
| Per-service documentation through the gateway | `/docs/accounts`, `/docs/events` and `/docs/registrations` each returned HTTP 200, and their `openapi.json` documents hold disjoint path sets — asserted in the gateway E2E test |
| Three services initializing one empty database at once | Three cold starts on a fresh volume: all three containers healthy, full schema present, no `database is locked` or traceback in any log |
| `PRAGMA journal_mode` on the shared volume | `wal` |
| 240 concurrent requests across the three services, 60 of them writes | All 2xx. Mixed `GET /api/v1/users` (accounts), `GET`/`PATCH /api/v1/events` (events) and `GET /api/v1/registrations` (registrations) at 32 threads, then one registration created and the event's `available_seats` correctly 59 of 60 |
| Recreating the backend containers without restarting the gateway | Routing still correct. `accounts` and `registrations` exchanged container addresses and every path still reached its own service, which the earlier `upstream`-block configuration got wrong silently — it sent `/api/v1/auth` to the events container |
| CLI through the gateway with no `--base-url` | `auth login` (accounts) returned a token, `events list` (events) listed events, `registrations list` returned the registrations service's own HTTP 403 for an administrator, `auth logout` (accounts) succeeded |
| Published ports | Only `127.0.0.1:9000`. Neither the interface nor any backend service publishes one, so the gateway is the only way in. Anything answering on host `:5000` is unrelated — on macOS, AirPlay Receiver replies there with an empty `403` |
| The parts fail independently | With `web` stopped, `/` returned the gateway's HTML 503 while `/api/v1/events` still returned 200; with the events service stopped, `/` still returned 200 while `/api/v1/events` returned 502 `{"detail":"Could not reach the API."}`. Both recovered to 200 after `docker compose start` |
| `nginx -t` inside the gateway container | Configuration syntax ok, test successful; the rendered file shows the four targets substituted and the surviving `$request_id`, so `envsubst` replaced only `GATEWAY_*`. **This check now runs in CI** (`service-gateway.yml`) rather than only by hand, since the gateway has its own image to validate |
| Query string preserved through variable `proxy_pass` | `/api/v1/events?limit=1&offset=0` returned exactly one record, so switching to per-request resolution did not drop the query |
| Unauthenticated `POST /api/v1/events` through the gateway | HTTP 401 with `www-authenticate: Bearer` relayed from the API, body identical to the direct call |
| `GET /api/v1/nothing` | HTTP 404 with the gateway's own `{"detail": ...}`, rather than falling through to the interface's HTML |
| Gateway with a backend service stopped (`docker compose stop events`) | HTTP 504 with `{"detail":"The API did not respond in time."}` — the API's error shape, not nginx's HTML page; `/health` kept returning 200, and traffic recovered to 200 after `docker compose start app` |
| 120 concurrent reads against `:9000/api/v1/events` and against `:9000/` | All 200; `test_concurrent_reads_do_not_fail` covers the single-process case in the unit suite |
| Full UI flow through the gateway | Login, event listing with `limit=500`, event lookup and registration creation each appear once in `docker compose logs gateway`, with the request id, method, path, upstream status and duration |
| Web E2E workflow with `WEB_BASE_URL=http://127.0.0.1:9000` | Passed: CSRF-protected form login, registration create/edit/delete and cleanup all work with the interface served through the gateway |
| Flask UI test-client checks | Form submissions, server-side token handling, role gating, and API error display are covered in `tests/unit/test_web_app.py` |
| Flask UI routes | Home, event listing, and login pages returned HTTP 200; the Playwright workflow created, read, and deleted a registration through UI forms and verified API state |
| Post-run application state | The test verified its registration, Client, and event were deleted and both tokens were revoked; the API event listing contained no Playwright test event afterward |
| `git diff --check` | Passed |

The E2E command intentionally selects only the `e2e` marker; `53 deselected` in that run is expected and does not mean those tests failed.

### Re-validated after the service split (2026-11-25)

The three backend services moved into `services/<name>/`, each with its own `Dockerfile`, `requirements.txt` and image, over a shared `common/` package; the combined application was removed. The checks below were re-run after that change. The rows in the table above that are not repeated here were **not** re-run and remain the 2026-11-23 record.

| Command/check | Result |
| --- | --- |
| `ruff check .` | All checks passed |
| `python -m compileall -q common services web scripts` | Clean |
| `pytest -q tests/unit` | 53 passed — the same count as before the split, with `test_api.py`'s 16 tests redistributed across `test_accounts_api.py` (6, including the restart test), `test_events_api.py` (3), `test_registrations_api.py` (3) and `test_common.py` (4) |
| `pytest -q` | 53 passed, 3 skipped (the E2E tests, no service/credential environment set) |
| Four independent image builds | `docker build -f services/<service>/Dockerfile .` succeeded for `accounts`, `events` and `registrations`, and `-f web/Dockerfile` for `web`. Backend images 227 MB each, web 217 MB, against 239 MB for the single combined image they replace |
| Image isolation | Each backend image holds `common/` and only its own service folder — no other service's code. The web image holds neither `common/` nor any service folder, so it ships no FastAPI and no database driver |
| `docker compose up --build -d --wait` | All five containers reported healthy |
| `GET /health` on the gateway | HTTP 200 naming all four targets: `accounts:8000`, `events:8000`, `registrations:8000`, `web:5000` |
| Per-service documentation through the gateway | `/docs/accounts`, `/docs/events` and `/docs/registrations` each returned HTTP 200 with disjoint path sets: 6 paths, 2 paths and 2 paths respectively |
| `GET /docs`, `/openapi.json`, `/redoc` | HTTP 404 — confirming no combined documentation path survives the split |
| `GET /api/v1/nonsense` | HTTP 404 with the gateway's own `{"detail":"No service owns this path."}` |
| `GET /` through the gateway | HTTP 200 |
| `API_BASE_URL=... GATEWAY_BASE_URL=... WEB_BASE_URL=... pytest -q -m e2e -rs` with `.env` loaded | 3 passed, 53 deselected — the full E2E suite, including the Playwright web-form workflow |
| Stale-reference sweep | No `app.main`, `app.services`, `app/api`, `app/core`, `app/models`, `app/schemas` or `app/locales` reference remains in any `.py`, `.yml`, `.md`, `.ini`, `.toml` or `Dockerfile` |
| Workflow YAML | All workflow files parse, each with the expected job and triggers (seven at this point; `service-gateway.yml` was added by the follow-on change below, making eight) |

### Usability remediation and the profile screen (2026-11-25)

Two changes after the split: the six high-severity findings of the heuristic evaluation (see [usability-evaluation.md](usability-evaluation.md)), then a Client profile screen with the ownership model it requires. Checks re-run after both:

| Command/check | Result |
| --- | --- |
| `ruff check .` | All checks passed |
| `python -m compileall -q common services web scripts` | Clean |
| `pytest -q tests/unit` | 74 passed, up from 53: 6 cases for the usability fixes and 15 for the profile and ownership work. `test_api.py`'s former 422 assertion was re-pointed from the removed `HTTP 422:` transport format to the user-facing text and the field it binds to |
| `pytest -q -m e2e` with `.env` loaded and the stack up | 3 passed, 74 deselected. The web workflow now also drives `/profile`, and its Client-record deletion moved to the Administrator session, which is who may do it |
| Tests re-pointed, not deleted | `test_common.py`'s four localization assertions moved to `/api/v1/events/404`, which stays public; `test_services.py` gained `/api/v1/users/me`; the user-CRUD assertions in `test_accounts_api.py` gained Administrator headers |
| Colour contrast measured from the tokens | The two placeholder failures (2.44:1 on login, 2.99:1 elsewhere) raised to 5.92:1 and 6.04:1. Every other pair already passed; see the table in the evaluation |
| Delete confirmation, by hand through the gateway | `GET /events/<id>/delete` returned 200 naming the record, and the record still existed afterwards; the subsequent `POST` deleted it and the API then answered 404 |
| Field-level errors, by hand | A non-integer `age` produced `<a href="#age">` in the summary plus an inline message bound with `aria-describedby`; entered values were preserved and the password never echoed |
| Ownership, by hand through the gateway | Anonymous `GET /api/v1/users` 401; as a Client, own record 200, another Client's 403 on `GET`, `PATCH` and `DELETE`, and the list 403; as an Administrator, 200. `/users` in the browser: 302 signed out, 403 as a Client, 200 as an Administrator; `/users/new` stayed 200 for anyone |
| Profile screen, by hand | `/profile` showed the signed-in Client's own values; a rename persisted and followed into the header; a mismatched password confirmation returned 400, reported on the confirmation field and made no API call; a matching one changed the password, after which the old password returned 401 and the new one 200 |
| Bootstrap Administrator profile | `/profile` returned 200 with "No stored account" and no form, rather than erroring — it authenticates from environment variables and has no `users` row |
| Probe data removed | Every account and event created by the manual checks was deleted afterwards and verified absent |

Then the gateway was given its own `Dockerfile` and image, so that it too is a self-contained artifact rather than stock nginx plus a bind-mounted config. `gateway.conf.template` was **not** modified. Re-checked:

| Command/check | Result |
| --- | --- |
| `docker build -f gateway/Dockerfile ./gateway` | Built. Context is `gateway/` alone — the gateway needs nothing from `common/` |
| `nginx -t` on the rendered configuration | Syntax ok, test successful. The image entrypoint renders the template whenever the command is `nginx`, so this validates the rendered file rather than the template |
| Rendered configuration complete | All four upstreams substituted, `/health` fully rendered, and the only surviving `GATEWAY_` mention is prose in a comment. Negative control: dropping one variable leaves a `${GATEWAY_…}` placeholder, which both `nginx -t` and the placeholder check reject |
| `NGINX_ENVSUBST_FILTER` behaviour | Verified as a **guard, not a fix**: omitting it does not blank `$request_id`, because the entrypoint substitutes only variables that exist in the environment and none of nginx's own names collide with the container's. It is kept because a future colliding variable would otherwise corrupt the config silently |
| Stock `conf.d/default.conf` removed | Absent from the image; `nginx -T` shows no `listen 80` server, so the gateway answers on 9000 alone |
| `docker compose up --build -d --wait` | All five containers healthy, the gateway now running `local/unibz-m2ci-gateway:latest` with **0 mounts** — its configuration comes entirely from its image |
| Routing unchanged from the new image | `/health`, `/docs/{accounts,events,registrations}/openapi.json` and `/api/v1/events` returned 200; `/api/v1/nonsense` returned the gateway's own 404 JSON; `/` returned 200; an unauthenticated `POST /api/v1/events` relayed 401 with `www-authenticate: Bearer` |
| `pytest -q -m e2e -rs` | 3 passed, 53 deselected. `tests/e2e/test_gateway_forwarding.py` passed **unmodified** — behaviour is identical, only packaging moved |
| `pytest -q tests/unit` and `ruff check .` | 53 passed; all checks passed |
| The new edit loop | Confirmed in both directions: after editing the template, `docker compose restart gateway` serves the **old** body, and `docker compose up -d --build gateway` serves the new one. The probe edit was reverted |
| CI job simulated locally under bash | Both validation steps pass on a correct render and fail on an incomplete one |

## From code change to a running version

1. Make a change and run `pytest -q tests/unit` locally. Before exercising the integrated HTTP workflow, start Compose and run `pytest -q -m e2e` with the bootstrap settings above. The same checks run automatically, but no longer as one workflow: each service has its own pipeline, so they do not wait on each other to go green.

   | Workflow | Job | Runs |
   | --- | --- | --- |
   | `service-accounts.yml`, `service-events.yml`, `service-registrations.yml` | `build-and-test` | compiles `common/` and that service, builds that service's image from its own `Dockerfile`, runs that service's unit test file, writes a results table to the run summary and uploads the JUnit report |
   | `service-web.yml` | `build-and-test` | the same for `web/` and `tests/unit/test_web_app.py` |
   | `service-gateway.yml` | `build-and-validate` | builds the gateway image, runs `nginx -t` against the **rendered** configuration, and fails if any `${GATEWAY_…}` placeholder survived rendering. No Python and no pytest — the gateway has no unit tests by design |
   | `shared.yml` | `shared` | compiles every tree and runs the three suites no single service owns: `test_services.py` (the split contract), `test_common.py` (the shared foundation) and `test_api_cli.py` |
   | `e2e.yml` | `e2e` | starts the Compose stack with generated bootstrap credentials and runs `pytest -q -m e2e`, failing if any E2E test is skipped |
   | `lint.yml` | `ruff` | `ruff check` over the repository, reported as annotations; run it locally with `ruff check .` |

   The four per-service workflows are path filtered on their own folder plus `common/`, so a change touching one service leaves the others **not running** rather than passing — intended, but it means none of them should be made a required status check without accounting for skipped runs. `shared.yml`, `e2e.yml` and `lint.yml` are unfiltered and run on every branch push, every pull request, and manual dispatch.
2. To run the changed application locally, use `docker compose up --build` (or `docker compose up --build -d` to continue using the terminal). Compose builds five images, one per built container, and starts them together with the pulled `rabbitmq`: the `accounts`, `events` and `registrations` services, the broker, the Flask UI, and the gateway. One port is published, `127.0.0.1:9000`, and it is the whole application's entry point; everything else is reachable only over the Compose network.
3. **There is no automated publishing.** `.github/workflows/publish-image.yml` was removed together with the single combined image it pushed, so no `v*` tag triggers a release and the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` secrets are unused. The delivery path now ends at a green CI run plus a local `docker compose up --build`.

   To push by hand, set `DOCKERHUB_USERNAME` and `IMAGE_TAG`, `docker login`, then `docker compose build accounts events registrations web` and `docker compose push accounts events registrations web`. Each image is the architecture of the machine that builds it; `docker buildx build --platform linux/amd64,linux/arm64 -f services/<service>/Dockerfile .` produces a multi-architecture manifest for one service. Publishing is deferred deliberately while the service boundaries are still moving, and there is no configured deployment target or automatic rollout either; deploying an image to a running host remains a manual operational step.

## Manual steps, delays, and likely failure points

- **Local setup:** create/activate the virtual environment, install development packages, and set a non-empty bootstrap password. A fresh dependency installation requires package-index access.
- **Starting the application:** Docker must be installed and its daemon running. The first Compose build may need to download the Python base image, the application dependencies and the `nginx:1.27-alpine` image. Port `9000` must be available on the host. The three backend services start first, the UI next, and the gateway last, so nothing reaches the gateway before the back end is healthy.
- **E2E configuration:** source the same `.env` used by Compose into the shell running pytest. A wrong `API_BASE_URL`, missing credentials, or running the test before the API is ready causes the E2E check to skip or fail to connect; check the skip count and OpenAPI readiness command rather than treating a skipped test as a pass.
- **Persistent data:** Compose keeps SQLite data in a named volume. The test cleans only records it created; avoid deleting the volume to reset the test.
- **Image publishing:** entirely manual now that the publish workflow is gone. `docker login`, a `DOCKERHUB_USERNAME`, and `docker compose build`/`push` per service are all prerequisites, and nothing in CI verifies that an image reached a registry.
- **Deployment:** publishing does not start or update an application server. The repository currently documents local Compose execution and manual image publication, but not a remote deployment mechanism.

### Re-validated after the database-per-service split (2026-11-28)

Each backend service moved to its own SQLite database on its own volume, with the
data one service needs from another arriving over RabbitMQ and kept in local
replica tables. The rows in the tables above that are not repeated here were
**not** re-run and remain the earlier record.

**This record is incomplete, and deliberately so.** The Docker daemon was not
running on the machine where this change was made, so every check that needs a
live container is listed below as not run. Nothing in this section was inferred
from a passing unit test.

| Command/check | Result |
| --- | --- |
| `ruff check .` | All checks passed |
| `python -m compileall -q common services web scripts` | Clean |
| `pytest -q tests/unit` | 107 passed at the end of the planned work, 118 after the review fixes below. Up from 101 before the change: 9 new tests in `test_messaging.py` (outbox transactionality, per-aggregate versions, drain idempotence, the bounded replica retry, a read that succeeds with the broker unreachable, and a consumer failure that is not swallowed) and 4 in `test_split_database.py` |
| `pytest -q` | 118 passed, 3 skipped — the three E2E files, which have no stack to run against |
| Each service writes only its own database | `tests/unit/conftest.py` now gives each service its own file, and `DATABASE_PATH` is pointed at an unused path as a trap. `test_each_service_writes_only_its_own_database` builds two services on two paths in one interpreter and asserts the trap file is never created |
| An ordinary read survives a broker outage | `test_an_ordinary_read_succeeds_when_the_broker_is_unreachable` drives a broker that raises on every publish: the `GET` answers, the `POST` still succeeds, and exactly one message is left unsent in the outbox |
| A consumer failure is not swallowed | `test_a_consumer_failure_is_not_swallowed` asserts a handler exception propagates rather than being absorbed as a transport error |
| `RabbitMQBroker` against a dead port | Raises `BrokerUnavailable`, which is what lets the drainer defer a message instead of failing the request |
| `docker compose config` | Valid. Renders six services, four volumes, a per-service `DATABASE_PATH` and `BROKER_URL`, `rabbitmq` publishing no port, and the gateway still bound to `127.0.0.1:9000` |
| The migration, as a library and as a CLI | All 4 tests in `test_split_database.py` pass against a real legacy-schema database — each table to its owner, both session replicas and the event-capacity replica seeded from the same source, seat counts matching the registration rows, and a second run changing nothing. `--dry-run` reports its row counts and creates no files |
| `docker compose up --build -d --wait` | **Not run** — the Docker daemon was not running |
| `pytest -q -m e2e` | **Not run**, for the same reason. The suite reports the three files as skipped, and CI treats a skip as a failure |
| `docker compose --profile migrate run --rm migrate` | **Not run**, for the same reason |
| `RabbitMQBroker` against a real server | **Not exercised.** Its publish, consume and acknowledge paths are covered only by the in-process broker the unit suite uses; the E2E suite is what would exercise the real transport |

The E2E suite gained one cross-service assertion: after a registration is
created, the event's `available_seats` must fall. The count lives in the events
service, the row lives in the registrations service, and nothing but a message
connects them, so it is the one assertion that can only pass if replication
works between containers. It polls for up to 10 seconds, because that number is
the one genuinely eventually-consistent value in the API — and it has not yet
been run.

`shared.yml` now names `test_messaging.py` and `test_split_database.py`. That
job passes `pytest` an explicit list of files, so a new suite that is not added
to it never runs; both would otherwise have been absent from CI while appearing
to pass locally.

#### Defects found by the whole-branch review, and the tests that now pin them

An independent review of the finished branch found two Critical and six
Important defects. All eight were fixed, each with a test written to fail first.
The suite went from 107 to **118 passing**; `ruff`, `compileall` and
`docker compose config` stayed clean.

| Defect | Why it mattered | Test that pins it |
| --- | --- | --- |
| `update_event` numbered its outbox message *before* taking the write lock — the only publisher that did | Two concurrent capacity changes took the same version, so the consumer's version guard dropped a *fresh* message. The replica then disagreed with the events service permanently — and the replica is what registrations enforces, so it would admit bookings against a capacity no administrator set. Observed: replica 50, authoritative 99 | `test_concurrent_capacity_changes_leave_the_replica_agreeing` |
| `os._exit(1)` on a dead consumer had no restart policy behind it, and `run_consumers` raises on transport failure too | Any RabbitMQ blip removed `events` and `registrations` permanently. Reads never touch the broker, so an outage is not a reason to exit: transport loss now reconnects, and only a handler that cannot apply a message ends the process. `restart: unless-stopped` added | `test_a_broker_outage_does_not_end_the_consumer_but_a_handler_bug_does` |
| Deleting a user dropped its registration rows without publishing | The seats were free in the service that enforces capacity and occupied in the catalogue forever, with no later message able to correct it. Observed: `available_seats` stuck at 9 with zero registrations | `test_available_seats_recovers_when_a_registered_user_is_deleted` |
| Logout returned 500, not its designed 503, when the transport *raised* rather than timed out | The common failure is a connection the broker closed while idle, which throws. The localized `session_revocation_unconfirmed` message was never reached, and the client learned nothing about whether its token was still live | `test_logout_answers_503_when_the_broker_raises` |
| No publisher confirms; idle heartbeats; a leaked socket per failure; a reply queue leaked on the error path | Without confirms a message the exchange could not route — no queue bound yet on a cold start — was discarded while the outbox marked it **sent**, which is the silent-replication-failure the outbox exists to prevent | 6 stubbed-pika tests, incl. `test_publish_asks_for_a_persistent_message_on_a_confirmed_channel` and `test_a_failed_publish_does_not_leak_the_dead_connection` |
| A revoke for a token a service had never seen wrote a tombstone with a NULL expiry, which the pruner skips | One immortal row per logout, for the life of the deployment. Tombstones now carry a 24-hour horizon. The same change added a `UNIQUE (aggregate_id, version)` index, which also removes the full table scan every publish was doing to number its message | `test_a_tombstone_for_an_unseen_token_is_eventually_pruned` |
| The migration opened the legacy database `mode=ro` from a read-only mount | A deployment killed rather than shut down leaves committed rows in a `-wal`, and recovering those needs to create a `-shm`. So the old path failed with `unable to open database file` on exactly the deployment that could not be migrated any other way — verified directly, alongside the new path recovering the row | `test_split_reads_a_database_left_in_wal_by_an_unclean_stop` |

**`RabbitMQBroker` is no longer wholly untested**, though it still has never
spoken to a real server. Six tests drive it against a stubbed `pika`, covering
the reply-queue bookkeeping, what counts as an acknowledgement, publisher
confirms, and connection disposal after a failure — the parts that are easy to
get wrong and invisible until production. The real transport remains the E2E
suite's job, and that has still not run here.

Three findings were graded Minor and deliberately left: an orphan
`event_registration_counts` row after an event is deleted (unbounded growth, no
observable effect, ids are never reused); a 250 ms retry spent on a registration
against an event already tombstoned as deleted; and `outbox` / `applied_messages`
having no retention policy, which now costs storage rather than latency.

### Distributed tracing added (2026-12-07)

A seventh container, Jaeger, behind a `tracing` Compose profile, plus
OpenTelemetry instrumentation on the three services and the interface. The
suite went from 118 to **129 passing**, 11 new tests, each written to fail
first. `ruff`, `compileall` and `docker compose config` stayed clean.

Unlike the earlier sections, this one was validated against a running stack:
the full seven-container profile was built and started, and the E2E suite was
run against it.

| Check | Result |
| --- | --- |
| `pytest` (whole suite, no collector running) | **129 passed, 3 skipped** |
| `ruff check .` | **passed** |
| `python -m compileall -q common services web scripts` | **passed** |
| `docker compose --profile tracing up --build -d --wait` | **all 7 healthy** |
| `pytest -m e2e` against the tracing stack | **3 passed** |
| `pytest -m e2e` with the collector *stopped* | **3 passed** |
| Default stack (no profile, no endpoint) | **6 containers, 3 E2E passed**, `/health` key set unchanged, no provider installed |
| `nginx -t` on the rendered config + no surviving `${GATEWAY_` | **passed** |

**What the traces actually showed.** Queried from Jaeger's own API rather than
read off the UI, the richest `POST /login` trace held 9 spans across 4
services, in one trace:

```
web            POST /login            accounts  publish SessionIssued
web            POST                   events    apply SessionIssued
accounts       POST /api/v1/auth/login
                                      registrations  apply SessionIssued
```

A registration produced the same shape ending in `events apply
RegistrationCreated`, and a logout ended in both `apply SessionRevoked` spans.
Of 50 sampled traces, 28 spanned more than one service.

#### What the verification caught that the design had wrong

Four assumptions in the plan were wrong, and only running it found them.

| Assumption | What is actually true |
| --- | --- |
| Forward `/jaeger` unchanged; the UI detects its own prefix | It does detect a prefix, but the **backend serves only the root**, and answers any unknown path with its single-page document — **with a 200**. A forwarded prefix therefore returns that document where an asset or an API response was expected, which looks like success. The prefix has to be stripped, and the one `rewrite` in the gateway does it |
| A URI on `proxy_pass` would strip it | Not with a variable upstream: the URI is then passed through as it stands rather than replacing the matched prefix, so every request would arrive as `/`. Hence `rewrite ... break` |
| `/jaeger` alone is enough | The page computes its base href from the URL, and without the trailing slash reads that as the root and asks for `/static/...`, which belongs to the interface. An exact-match 302 to `/jaeger/` is required |
| A healthcheck on the Jaeger container | The image is distroless — no shell, no `wget`, no `curl` — so the only runnable command is the Jaeger binary, whose `version` exits 0 whether or not it ever bound a port. A healthcheck that cannot fail is worse than none, so it has none, and nothing waits on it |

A fifth was caught before it reached CI: an early `nginx -t` appeared to fail
with `invalid number of arguments in "set"`. The template was fine — zsh does
not word-split an unquoted expansion, so the `-e` flags never reached
`docker run`. CI runs that step under bash, where it does.

#### The one thing standard instrumentation could not do

Auto-instrumenting the broker would have produced a disconnected trace per
message. The span that writes an outbox row has ended by the time the drainer
thread publishes it, so there is no live context to inject into a header. Every
`outbox` row therefore carries a `traceparent` column, written in the same
transaction as the message and read back by the consumer. Three of the new
tests pin that: the context survives the row's round trip, the consumer's
handler runs in the publishing trace, and a message published outside any trace
still flows with `traceparent` of `None` — the untraced path being the default.

Two further tests guard the properties that were at risk: tracing installs
nothing at all with `OTEL_EXPORTER_OTLP_ENDPOINT` unset (otherwise every
container in the default stack would retry an export to the SDK's default
`localhost:4317`), and each service names itself in its resource, since Jaeger
groups by `service.name` and getting it wrong makes the three indistinguishable.

**Not covered.** The gateway contributes no spans of its own: nginx would need
`ngx_otel_module`, which means moving off `nginx:1.27-alpine`, and that was left
out of scope. Nothing asserts the trace graph automatically — the cross-service
shape above was checked by hand against a running stack, not pinned by a test,
so a regression in the propagation would be caught by the three unit tests but
the four-service shape would not.

### Capacity lowering moved wholly to registrations (2026-12-13)

**Why.** A review of how capacity logic was divided between `events` and
`registrations` found the split sound in its core — the limit (`event_replica`)
and the registration rows share the registrations database, so the admit/reject
check is one `BEGIN IMMEDIATE` over one file — but one seam unsound. The
capacity-*lowering* guard in `update_event` compared the proposed capacity
against `event_registration_counts`, the replicated counter the catalogue shows,
and raised 409 `event_capacity_below_registrations`.

That counter lags by design. `create_registration` commits and then only
*signals* the drainer, so between a successful booking and the counter's
increment there is a publish-and-consume window in which the registration is
invisible to `events`. Lowering capacity to the stale count inside that window
returned 200, after which `registrations` held `capacity < COUNT(*)` — nobody
evicted, nothing detecting it. The guard was therefore the single path by which
the "an event cannot be oversold" invariant could be broken, and it was a second
copy of the capacity rule besides, written against different operands
(`new_capacity < registered` versus `count >= capacity`).

**The unit suite could not have caught it.** `conftest.py` builds every service
with `drain_on_signal=True`, so a commit's messages publish from the committing
thread and the counter is always settled by the time a PATCH runs. The race is
structurally invisible under test — the same shape of blind spot as the
read-only `/legacy` mount in the `migrate` profile. The pre-existing test
asserted the 409 and passed precisely because the window it depended on never
opened.

**What changed.** The guard is deleted. `events` now accepts any capacity and
publishes `EventCapacityChanged` as before; `registrations` is the only gate.
Lowering below the current count is accepted and resolves by attrition: existing
registrations are never evicted, and new bookings stay refused until `COUNT(*)`
falls under the new limit. The `event_capacity_below_registrations` key was
retired from `common/messages.py` and both catalogs, which now hold 19 keys.

**Tests.** `tests/unit/test_events_api.py::test_event_and_registration_crud_enforces_capacity`
had its assertion inverted — lowering to 0 with a registration outstanding is now
200, and the capacity reads back as 0. A new test,
`test_lowering_capacity_evicts_nobody_and_leaves_registrations_the_only_gate`,
pins the whole replacement contract: the lowering succeeds, `available_seats`
clamps at 0 rather than going negative, the over-limit seat is still held and
still listed, a second client is refused with 409 `event_capacity_full` from
`registrations`, and freeing the seat does not reopen the event — proving the
replica followed the lowering instead of keeping the old limit.

**Results.** `pytest` → **130 passed, 3 skipped** (the three E2E tests, one per
file, skipped without a running stack), against a pre-change baseline of 129
passed. `pytest tests/unit/test_events_api.py` → 8 passed. The shared suites as
`shared.yml` runs them → 70 passed. `ruff check .` clean;
`python -m compileall -q common services web scripts` clean.

**Not covered.** Nothing asserts the behaviour against a real broker, so the
lagging-counter window itself is still not exercised by a test — the change
removes the code that depended on it rather than making the window testable.
Confirming it end to end needs a running stack and remains a manual check.

### Registration date derived from the event (2026-12-13)

**Why.** A review of how a registration's `date` was divided across `events`,
`registrations` and `web` found the same value in four places, with the rule
tying them together enforced in none of them:

1. `events.date` — the source of truth.
2. `web/static/registration_form.js` — mirrors it into a read-only label from
   the selected `<option data-date>`.
3. `web/app.py:_event_date` — re-derived it server-side with an extra
   `GET /api/v1/events/<id>` and injected it into the payload.
4. `registrations.date` — stored it, returned it, **never validated it**.

`_validate_registration` checked event existence, the `deleted` tombstone and
capacity, never the date — and could not have, because `event_replica` was
`(id, capacity, version, deleted)` with no date, and no event message carried
one. So "a registration's date is its event's date" lived only in the interface,
contradicting the rule that the UI shapes presentation while the API re-enforces
everything. Three consequences followed: any direct API caller (the CLI, curl,
the E2E suite) could set any date it liked; the stored copy went **stale** the
moment an administrator changed an event's date, with nothing to refresh it; and
because the form renders `date` as a `<p>` rather than an input, a failed event
lookup submitted `date: ""` and produced a 422 on a field the user cannot edit.

**What changed.** The date moved onto the replica that already carries the other
half of the event's projection. `event_replica` gained a `date` column;
`EventCreated` and the renamed `EventChanged` (was `EventCapacityChanged`) both
carry the whole `{id, capacity, date}` projection, and `update_event` publishes
on a date change as well as a capacity change. `registrations` dropped its own
`date` column and projects the event's through one shared `REGISTRATION_PROJECTION`
join used by every read path, so the value cannot drift. `RegistrationCreate`
and `RegistrationPatch` no longer accept a date at all. `web/app.py` lost
`_event_date` and its round trip; `_form_payload` now drops `date` from the
registration payload, and the read-only label stays as display only.

A dateless `event_replica` row is treated as **not yet arrived**:
`_event_capacity` filters on `date IS NOT NULL`, so `_await_event_replica`
retries for it exactly as for a row that has not arrived at all.

**Migration.** `services/registrations/schema.py:migrate` adds the replica
column, backfills it from `registrations.date`, then drops that column. The
backfill works because the column being removed held exactly the needed value —
each event's own registrations carried its date. An event with no registrations
gets `NULL`, which the `date IS NOT NULL` guard then handles. `split_database.py`
seeds the replica date straight from the legacy `events` row instead, and no
longer copies a date onto the registration.

**Tests.** 18 tests failed on the first run after the change, all of them
sending a now-forbidden `date`; 17 payloads were corrected mechanically and the
rest by hand. Three tests were rewritten to pin the new contract rather than the
old one:

- `test_event_and_registration_crud_enforces_capacity` — a client PATCHing a
  `date` now gets 422, and changing the *event's* date changes the
  registration's reported date, which is the staleness bug made into an
  assertion.
- `test_registration_date_is_never_sent_to_the_api` (was
  `test_registration_date_is_taken_from_the_selected_event`) — asserts the UI
  sends no date and **fails loudly if it re-fetches the event**, so the deleted
  round trip cannot come back unnoticed.
- `test_capacity_change_before_event_created_upserts_the_whole_row` — publishes
  `EventChanged` with a date and asserts the replica stored it, since a dateless
  row would 404 every registration for that event.

One test was added: `test_migration_moves_the_date_from_the_registration_to_the_event_replica`
builds a legacy-shaped database (old `registrations.date`, dateless
`event_replica`), runs the migration, and asserts each event took the date its
own registrations carried, that event 9 — which had none — is left `NULL`, that
the rows survived the column drop, and that a second run changes nothing.

**Results.** `pytest` → **131 passed, 3 skipped**, against a pre-change baseline
of 130 passed. `pytest tests/unit/test_registrations_api.py` → 9 passed;
`tests/unit/test_events_api.py` → 8 passed. `ruff check .` clean;
`python -m compileall -q common services web scripts` clean.

**Not covered.** The E2E assertions were updated (`test_registration_workflow.py`
now asserts the returned date equals the *event's* date, proving derivation
across two containers and two databases) but were **not run** — they need a live
stack. The migration is tested against a hand-built legacy database, not against
a real pre-split volume. And the message-type rename means a queue holding
in-flight `EventCapacityChanged` messages across an upgrade would drop them; no
compatibility binding was added, since the documented reset is
`docker compose down -v`.

### The awaited acknowledgement count is now guarded (2026-12-13)

**Why.** `logout` answers 204 only once every `session_replica` has the
tombstone, which it establishes by counting acknowledgements up to
`SESSION_CONSUMER_COUNT`. That number was the literal `2`, and nothing verified
it. The verification gap is asymmetric in the worst possible direction, which
was measured rather than reasoned about:

| `SESSION_CONSUMER_COUNT` | `pytest` |
| --- | --- |
| `1` (too low) | **131 passed, 3 skipped — all green** |
| `2` (correct) | 131 passed, 3 skipped |
| `3` (too high) | 4 failed |

A count of 1 means logout reports success after one of the two replicas has
acked — precisely the failure the await path exists to prevent — and the suite
noticed nothing. Too high is caught loudly, which is the harmless case.

The cause is that `InProcessBroker.publish_and_await` answers
`len(handlers) >= consumer_count` and runs every handler regardless of the
count. So `test_logout_returns_204_only_after_both_consumers_applied` proves the
handlers *work*, not that logout *waited* for them. Add a fourth token-resolving
service and `len(handlers) = 3 >= 2` stays true: green tests, broken revocation.

**On the premise.** The constant was never *in* `accounts` — it lives in
`common/replication.py`, beside `register_session_consumers`, which creates the
consumers it counts. What does reach into `accounts` is the dependency on the
number, and that is unavoidable: you cannot confirm N acknowledgements without
knowing N, and N cannot be discovered at runtime, because a topic-exchange
publisher cannot enumerate its subscribers without RabbitMQ's management API —
which would put an HTTP call on the logout path. Self-registration by the
replica services would weaken the guarantee rather than strengthen it, since a
service that is down would simply stop announcing itself. The constant stays;
what it needed was a guard.

Worth recording from the same reading: the count is per **service**, not per
container. `run_consumers` declares one durable queue per service, so
`--scale events=2` still produces a single acknowledgement from `events`.

**What changed.** The bare number became the fact it encodes:

```python
SESSION_REPLICA_SERVICES = ("events", "registrations")
SESSION_CONSUMER_COUNT = len(SESSION_REPLICA_SERVICES)
```

The topology had been written in four places — the count, the two services'
`session_table="session_replica"`, and two hard-coded `("events",
"registrations")` tuples in tests. The tuples in
`test_accounts_api.py` (both the logout test and the deleted-user tombstone
check) and in `test_split_database.py` now read the constant, so a new
session-replica service is covered by those assertions the moment it is named.
The pairwise tuple in `tests/e2e/test_gateway_forwarding.py` was left alone: it
encodes a different fact, that no two services document overlapping paths.

**Tests.** `test_session_replica_services_matches_the_awaited_count` discovers
the services from the source tree — every `services/<name>/` with a `main.py`,
importing its `consumers.py` where one exists — registers each against a fresh
`InProcessBroker`, and asserts the set subscribing to `SessionRevoked` is
exactly `SESSION_REPLICA_SERVICES`. Discovery rather than a list is the point: a
new service folder cannot slip past a roster it was never added to. Verified to
fail in the dangerous direction by shortening the tuple to `("registrations",)`,
which reports `subscribing=['events', 'registrations'], awaited=['registrations']`.

**Results.** `pytest` → **132 passed, 3 skipped**, against a pre-change baseline
of 131 passed. `pytest tests/unit/test_accounts_api.py` → 15 passed.
`ruff check .` clean; `python -m compileall -q common services web scripts`
clean.

**Not covered.** The guard pins which services subscribe, not that RabbitMQ
actually delivers to all of them — the real broker's reply-queue counting is
still exercised only by `fake_pika` unit tests and by the E2E stack. Nor does it
catch a service that subscribes but whose handler silently fails to apply, which
is the consumer-liveness problem `os._exit(1)` addresses separately.

### Duplicated DDL, duplicated role policy, unexercised models (2026-12-13)

Three separate findings from one review, with three different severities.

**1. The outbox and session_replica DDL was retyped per service.** The `outbox`
table plus its two indexes were byte-identical in all three `schema.py` files
(md5 `09012958…`), and `session_replica` plus its index byte-identical in
`events` and `registrations` (md5 `b49fe567…`) — roughly 25 and 19 lines of
copies with nothing checking they still agreed. Two places asserted the
opposite: `migrate_outbox`'s docstring ("all of its SQL lives in this module")
and `CLAUDE.md`'s tracing section. Only the `ALTER TABLE` lived there, so adding
an outbox column meant editing four files.

Fixed by giving each table one definition in the module that already owns its
behaviour — `OUTBOX_SCHEMA` in `common/messaging.py` beside `migrate_outbox`,
`SESSION_REPLICA_SCHEMA` in `common/replication.py` beside the only writers
allowed to touch it — and making each service's `SCHEMA` an f-string that
interpolates them. This is not a shared schema: a service still chooses which
tables it creates, and database-per-service is about separate files rather than
retyped DDL. The three `schema.py` files went from 81/84/119 lines to 56/50/85.

Behaviour is unchanged by construction, which was verified rather than assumed:
the rendered `SCHEMA` of each service still contains the original block byte for
byte, and executing each against an in-memory database produces the same tables.
`test_shared_tables_are_defined_once_and_reused` guards it, failing if a
`schema.py` restates either `CREATE TABLE`; proved by re-inlining one, which
reports `events/schema.py restates the outbox table instead of interpolating
OUTBOX_SCHEMA`.

**2. The interface stated its role policy twice.** `_require_role_for_resource`
(may this proceed) and `_can_write_resource` (draw the button) encoded the same
resource→role table in different shapes, and had **already drifted**: one
treated `users`/`create` as open, the other as administrator-only. The
disagreement was unobservable because the users list is itself
administrator-only, so a client never reached the second question.

Severity is low by design — these shape the interface, and the API enforces
everything again. That was confirmed rather than taken on trust: `POST
/api/v1/users` is deliberately public signup creating a client, while `POST
/clients` and `POST /administrators` both require an administrator, so the UI's
openness matches. The API-side `require_administrator` / `require_client` are a
separate authoritative layer, not part of this duplication.

Both helpers now read one `RESOURCE_ROLES` table, and the two call sites ask
about the operation their button performs (`create`, `update`) rather than both
asking one "can write" question. Two tests pin it: the policy itself, and
button visibility per role.

**3. Two of the five domain models are reachable from nothing.**
`common/models/Registration` is imported by no module at all; `Event` only by
`Registration`; `User` only as the base class of `Client` and `Administrator`.
Only `Client` and `Administrator` are genuinely live, constructed by the auth
dependencies. No test imported any of them.

They are a course deliverable, so they were kept rather than deleted — but being
unexercised, they had rotted: `Registration.__init__` still took a `date` of its
own, which contradicts the change earlier the same day making a registration's
date its event's. It now derives it via `event.get_date()`, and
`test_domain_models_expose_getters_and_setters_for_every_field` exercises all
five, asserting every declared field has a getter and a setter that round-trip.
That test is the only thing holding them to their shape.

**Results.** `pytest` → **136 passed, 3 skipped**, against a pre-change baseline
of 132 passed (four tests added). The shared suites as `shared.yml` runs them →
72 passed; `tests/unit/test_web_app.py` → 32 passed. `ruff check .` clean;
`python -m compileall -q common services web scripts` clean.

**Not covered.** The schema de-duplication is verified by string identity and by
executing the DDL in memory, not against an upgraded real volume — though
`CREATE TABLE IF NOT EXISTS` means an existing database is untouched either way.
The role-policy tests check the table and the helpers, not every route's
behaviour per role, which remains covered only by the few existing gating tests.
And the model test pins shape, not use: `Event` and `Registration` still take
part in nothing.

### Request timeouts: a crash path and an unordered budget (2026-12-13)

Two defects, found by tracing what actually happens when a request times out.

**1. A read timeout escaped as a crash.** `urlopen` raises a bare
`TimeoutError` when the server accepts the connection and then stalls — and
`TimeoutError` is **not** a `URLError`, so the `except URLError` in both
`web/app.py` and `scripts/api_cli.py` never saw it. Reproduced with a stalling
`http.server` before changing anything:

```
--- READ timeout (server accepts, then stalls) ---
ESCAPED as builtins.TimeoutError: TimeoutError('timed out')
  is URLError? False     is TimeoutError? True     is OSError? True
--- CONNECT failure (nothing listening) ---
URLError (handled by web/app.py): [Errno 61] Connection refused
```

So a slow back end produced a 500 traceback from Flask instead of the
interface's own "took too long" page, and an unhandled traceback from the CLI
instead of its clean exit 1. A *connect* timeout behaves differently again,
arriving as `URLError(TimeoutError(...))`, and was being reported as 502
"unavailable" rather than as a timeout.

Both now catch `TimeoutError` first and unwrap `error.reason` for the wrapped
case, reporting 504. Pinned by
`test_a_read_timeout_renders_the_timeout_page_not_a_crash` (all three cases:
bare read timeout, wrapped connect timeout, and an ordinary refusal still
reported as 502) and `test_a_stalled_api_exits_cleanly_instead_of_raising`. Both
tests were written first and observed failing with the raw `TimeoutError`.

**2. The nested timeout budgets were all equal.** A browser request for a page
that needs data takes three hops:

```
browser -> gateway(15s) -> web:5000 -> gateway(15s) -> service(15s)
```

The interface calls back through the *same* gateway that proxies to it, so one
`GATEWAY_TIMEOUT` governs both gateway hops — which is why no single value can
order them. With all three at 15s they expired together and the winner was a
race, usually the outer hop, which answers with the generic `@web_unavailable`
HTML page even though the interface was fine and only the back end was slow.

Fixed by naming the interface's budget `API_TIMEOUT_SECONDS = 10`, below the
gateway's 15s, so it gives up first and renders the accurate page while its
caller is still waiting to receive it. No new environment variable: the value is
fixed by the relationship, not an operator's choice. The CLI is the opposite
case and was already correct at 20s — nothing wraps it, so outlasting the
gateway is what lets it receive the gateway's own 504.
`test_the_interface_gives_up_before_the_gateway_wrapping_it_does` reads
`API_TIMEOUT_SECONDS` and the `GATEWAY_TIMEOUT` default out of `compose.yaml`
and fails if the ordering is lost; verified by restoring 15s, which reports
`the interface waits 15s but the gateway wrapping it waits 15s`.

**A note on verifying this.** The ordering guard first appeared to fail after
being restored to a correct value, because `python -m compileall` (a CI step,
run here during verification) had written bytecode that mtime+size invalidation
still considered valid — the two edits were the same byte length within the same
second. Clearing `__pycache__` resolved it. Worth knowing before trusting a
quick flip-and-revert experiment on a one-character constant.

**Results.** `pytest` → **139 passed, 3 skipped**, against a pre-change baseline
of 136 passed (three tests added). `ruff check .` clean;
`python -m compileall -q common services web scripts` clean.

**Not covered.** The gateway's own 502 and 504 paths are still untested: nothing
stops a backend container and asserts the error shape, because that needs a
running stack. `tests/e2e/test_gateway_forwarding.py` covers routing and the
`/health` key set only. The ordering guard checks the two numbers agree on
their relationship, not that a real stalled backend produces the expected page.

### Data-ownership isolation is now guarded at both levels (2026-12-13)

**Why.** A review of which service owns which data found the invariant intact —
no service imports another, every `connect()` takes an injected path, each
container has its own volume, each image copies only `common/` and its own
folder, and no service-to-service HTTP exists — but guarded unevenly. Two gaps:

1. `test_each_service_writes_only_its_own_database` built **two** of the three
   services (`accounts` and `events`). A regression introduced in
   `registrations` would have passed, and that is the service whose reads lean
   hardest on replicas of data it does not own.
2. Nothing in Python checked the deployment boundary at all. One volume per
   service and one service folder per image is what actually keeps the files
   apart in production, and both were only ever verified by reading
   `compose.yaml` and the `Dockerfile`s by eye.

**Ownership, for the record.** `accounts` owns `users` and `auth_sessions`;
`events` owns `events`; `registrations` owns `registrations`; each also has its
own `outbox`. Three tables are replicas, never ownership: `session_replica`
(held by `events` and `registrations`, sourced from `accounts`), `event_replica`
(held by `registrations`, sourced from `events`), and
`event_registration_counts` (held by `events`, sourced from `registrations`, and
advisory only). `web` and the CLI own no data and hold no database access at
all.

**Gap 1.** The test now builds all three services and asserts more than the trap
file: each file holds *exactly* the tables its own schema declares, and both
`events` and `registrations` answer **401** to a token only `accounts` holds —
there is no broker in this test, so their `session_replica` is empty, and a 401
is positive evidence they resolved the token from their own file rather than
reaching for `auth_sessions`. The table-set assertion was checked against the
regression it exists for: building two services on one shared path produces
`['applied_messages', 'auth_sessions', 'event_registration_counts', 'events',
'outbox', 'session_replica', 'users']` in a single file, which the assertion
rejects.

**Gap 2.** `test_no_container_can_reach_another_services_database_or_code`
discovers the services from the source tree and checks, for each:
`DATABASE_PATH: /data/<service>.sqlite3` in `compose.yaml`, exactly one volume
mounted at `/data` per service with no two sharing one, that each volume is
declared, and that no service image copies a sibling's folder. `web` is checked
too: it must copy neither `services/` nor `common/`.

Two details that cost a first attempt:

- The check reads **`COPY` directives only**, not raw file text. `web/Dockerfile`
  explains in a comment that it copies "common/ nor any service folder", so a
  substring search for `common/` failed against a comment rather than a build
  instruction.
- The volume check matches the **exact** `/data` mount. The `migrate` profile
  legitimately mounts all three volumes, at `/data/<service>`, and a looser
  match would have read that as three services sharing a path.

It parses `compose.yaml` as text rather than with a YAML library deliberately:
PyYAML is installed in this environment only transitively and is declared in no
requirements file, so a test importing it could pass locally and fail in CI.

**Verified by mutation.** Each of the three violations the boundary test claims
to catch was introduced and the failure observed, then reverted:

| Mutation | Reported |
| --- | --- |
| `events` mounting `accounts_data:/data` | `the volumes mounted at /data are ['accounts', 'accounts', 'registrations']` |
| `events` pointed at `/data/accounts.sqlite3` | `events is not given its own database file` |
| `COPY services/accounts/` in `services/events/Dockerfile` | `events's image copies accounts's code` |

**Results.** `pytest` → **140 passed, 3 skipped**, against a pre-change baseline
of 139 passed (one test added; the other gap extended an existing test).
`tests/unit/test_common.py` → 14 passed. `ruff check .` clean;
`python -m compileall -q common services web scripts` clean.

**Not covered.** Both guards are static or in-process: nothing starts the real
stack and tries to open a sibling's file from inside a container. The boundary
test reads the committed `compose.yaml`, so it cannot see a volume overridden at
run time by a `compose.override.yaml` or a `-v` flag.

### One error shape, and no unreachable message keys (2026-12-13)

An audit of endpoints, payloads and errors found the surface broadly consistent
— every path is `/api/v1/<plural-noun>[/{id}]`, create/read/update/delete answer
201+body / 200+body / 200+body / 204+empty uniformly across all three services,
and all three list endpoints declare byte-identical pagination (`limit` default
100 `ge=1 le=500`, `offset` `ge=0`). Two defects, both fixed here. Two further
findings were left documented rather than changed, at the end.

**1. `detail` was polymorphic, and half of it was unlocalized.** Only
`APIMessageError` had a handler; FastAPI's `RequestValidationError` kept its
default, so a schema failure answered with `detail` set to a *list* of error
objects. Measured against a live service before the change:

| Request | Status | `detail` |
| --- | --- | --- |
| `GET /events/999` | 404 | `"Event not found"` (str) |
| same, `Accept-Language: es` | 404 | `"No se encontró el evento"` |
| `GET /events/not-an-int` | 422 | `[{"type":"int_parsing",...}]` (list) |
| same, `Accept-Language: es` | 422 | **identical English text** |

So every client had to branch on the *type* of `detail` — `web/app.py` carries
`_field_errors_from_detail` for exactly that — and a Spanish client received
Spanish 404s over English validation text.

`build_app` now registers a `RequestValidationError` handler beside the existing
one. `detail` is always the localized sentence (`request_validation_failed`) and
the per-field list moved to `errors`. The field-level `msg` stays Pydantic's
English: translating it would mean mapping every validation type, which is not
what this fixes, and the test asserts the English text deliberately rather than
leaving it unexamined. A deliberate error carries no `errors` key, so the two
are told apart by presence rather than by inspecting a type.

The CLI improved for free, verified by driving it with both shapes:

```
OLD shape: HTTP 422: [{'type': 'missing', 'loc': ['body', 'username'], ...}]
NEW shape: HTTP 422: Some of the details need correcting
```

`web/app.py` reads field errors from `errors`, falling back to the old position
so a response from an older service is not silently stripped of them. Fixing
that surfaced a latent bug in the same block: `error_data` was bound only in the
`else` branch of the JSON decode, so referencing it raised `UnboundLocalError`
on a non-JSON error body. It is now initialised before the `try`.

**2. Five of nineteen message keys were unreachable.**
`administrator_authentication_required`,
`administrator_credentials_invalid`,
`administrator_credentials_not_configured`,
`client_authentication_required` and `client_credentials_invalid` existed only
in the `MessageKey` literal and both catalogs — no line raised any of them.
They were orphaned when the auth dependencies consolidated onto
`insufficient_permissions` and `bearer_token_*`, and nothing noticed because the
only catalog test compared `en.json` with `es.json` and both copies carried the
same dead entries.

All five are deleted; with `request_validation_failed` added, the catalogs hold
**15** keys. `test_every_message_key_is_both_raised_and_translated` now requires
the literal, both catalogs and the raising code to name the same set. Verified
by mutation:

| Mutation | Reported |
| --- | --- |
| a key added to the literal and both catalogs, raised nowhere | `these keys are translated but never raised, so no request can produce them: ['zzz_dead_key']` |
| a key removed from `en.json` only | `the Literal and en.json disagree: only in Literal ['user_not_found']` |

**An existing test had to be rewritten, not just updated.**
`test_validation_error_is_unchanged_by_accept_language` asserted that a 422 was
byte-identical regardless of `Accept-Language` — it documented the
inconsistency as intended behaviour. It is now
`test_validation_error_answers_in_the_same_shape_as_every_other_error` and pins
the new contract: `detail` localized and differing between `en` and `es`,
`errors` a non-empty list identical in both, and a 404 carrying no `errors` key.

**Results.** `pytest` → **141 passed, 3 skipped**, against a pre-change baseline
of 140 passed (one test added, one rewritten). `ruff check .` clean;
`python -m compileall -q common services web scripts` clean. The E2E
assertions needed no change: `test_gateway_forwarding.py` only checks that
`detail` is present and that the Spanish body differs, both still true.

**Left documented, not changed.** Two further findings are breaking API changes
and were not touched, since the endpoint list may be fixed by the assignment:
`POST /users` and `POST /clients` are the same operation (both call
`_create_account(payload, "client", ...)`, and `ClientCreate` is an empty
subclass of `UserCreate`), differing only in authorization; and the collection
written to is not the one read from — clients are created at `/clients` and
administrators at `/administrators`, but listed, read, updated and deleted under
`/users`, with both those collections carrying only a POST.

**Not covered.** Nothing asserts the 422 shape through the gateway, so the
contract is pinned only in-process; `proxy_intercept_errors off` should pass the
body verbatim, but that is reasoned rather than tested. Sorting the catalogs
also moved `registration_not_found` above `session_revocation_unconfirmed`,
where the file had previously been out of order — a formatting change beyond the
fix, kept because the rewrite emits sorted JSON.

### Warning an administrator who over-subscribes an event (2026-12-13)

Lowering an event's capacity below the number already registered is accepted,
evicts nobody, and resolves by attrition — the deliberate contract left after
the unsound `event_capacity_below_registrations` guard was removed. Measured
against the running services, the gap was that **nothing said so**:

```
1. capacity 2, two clients register   -> 201, 201   (available_seats=0, FULL)
2. a third client tries               -> 409 "Event capacity is full"
3. ADMIN LOWERS capacity 2 -> 1       -> HTTP 200, available_seats=0
4. registrations database: capacity=1, registrations=2   -> OVER BY 1
5. both existing registrations still readable (200)      -> nobody evicted
6. third client tries again           -> 409
7. one client cancels (count 1, capacity 1) -> still 409, still full
```

Step 3 returned a plain 200 and step 4 was invisible: `available_seats` floors
at 0, so the *size* of the overshoot could not be read from the response at all.

**`EventRead.over_subscribed_by`** now carries it — `max(registered - capacity, 0)`,
derived in `_read_event` beside `available_seats` from the same two numbers, so
there is one place that turns the replicated counter into seat arithmetic. It is
always present (0 on a healthy event, so no client copes with an absent field)
and at most one of the two is ever non-zero.

It is **advisory, exactly like `available_seats`**, and deliberately so: both read
`event_registration_counts`, which lags by a publish-and-consume hop. It warns
and never gates — a gate on this number is precisely what was removed from
`update_event`, because `events` cannot see a registration still in flight.

In the interface, `_warn_if_over_subscribed` flashes on the PATCH that causes it,
so the administrator is told at that moment rather than on a later read, and the
detail grid hides the row when it is 0 rather than printing a meaningless zero.
That needed a `warning` flash category, which did not exist — only `success` and
`error` were styled, so a `warning` would have rendered as unstyled plain text.
New `--warning` / `--warning-bg` tokens follow the existing `--danger` pair;
contrast was measured rather than eyeballed, as in `usability-evaluation.md`:

| Pair | Ratio | WCAG AA (4.5:1) |
| --- | --- | --- |
| `#ffc861` on `--warning-bg` `#3a2f1a` | 8.55:1 | pass |
| `#ffc861` on `--bg` `#1a1a1a` | 11.34:1 | pass |
| existing `--danger` on `--danger-bg` | 5.42:1 | pass |

**Tests, each proven by mutation rather than assumed.**

| Test | Mutation | Result |
| --- | --- | --- |
| `test_events_api.py::test_over_subscription_is_reported_so_an_administrator_is_not_left_guessing` | `over_subscribed_by=0` hard-coded in `_read_event` | fails |
| `test_web_app.py::test_lowering_capacity_below_the_registered_count_warns_the_administrator` | the `_warn_if_over_subscribed` call removed | fails |

The API test walks capacity 2 → 1 → 0 → 5, asserting the PATCH response itself
carries the warning, that a later `GET` and the list endpoint agree (it is a
property of the event, not of one response), that the existing registrations
survive each lowering, and that raising capacity past the count swaps the two
fields back. `test_an_event_within_its_capacity_is_not_warned_about` pins the
silent case, including that the detail grid prints no zero row.

**Results.** `pytest` → **144 passed, 3 skipped**, from 141 before (three tests
added). `ruff check .` and `compileall` clean. The E2E suite needed no change:
the field is additive and nothing there reads it.

**Not covered.** The warning is driven by the replicated counter, so an
administrator who lowers capacity in the window before a just-committed
registration has been consumed is told about an overshoot one smaller than the
real one — the same lag that made the old guard unsound, now merely
under-reporting a warning instead of wrongly allowing a write. Reproducing it
needs `DeferredBroker` and is not tested. Nothing asserts the CSS contrast
figures; they were computed once, here.

### Message type names moved into `common/` (2026-12-13)

An independence audit established that a service can be **built and deployed**
alone — verified by deleting two of the three service folders from a clean
checkout, building the events image from what remained, and running it with no
broker and no siblings:

```
openapi.json       -> 200
GET /api/v1/events -> 200
log: "consumer events lost the broker; reconnecting in 5.0s"
```

Reads never touch the broker and a missing broker makes the consumer retry
rather than exit, so that is the design working as written.

**What was not independent was the message contract.** A type name is the only
thing crossing a service boundary, and the names were bare string literals
retyped at each end — `type="EventChanged"` in `services/events/routes.py`,
`("EventCreated", "EventChanged")` in `services/registrations/consumers.py`,
with nothing but spelling holding them together. Measured by mutation:

| Mutation | events job | registrations job |
| --- | --- | --- |
| events renames its published type | 2 failed | **9 passed** |
| events drops `date` from the payload | 2 failed | — |
| registrations stops subscribing | 2 failed | 1 failed |

Row one is the finding: renaming what `events` publishes passes the consumer's
own suite completely, and the break surfaces in the *producer's* file — only
because the per-service suites drive all three services through one facade.

**All eight names are now constants in `common/messaging.py`**, with
`MESSAGE_TYPES` as the roster: `SESSION_ISSUED`, `SESSION_REVOKED`,
`USER_DELETED`, `EVENT_CREATED`, `EVENT_CHANGED`, `EVENT_DELETED`,
`REGISTRATION_CREATED`, `REGISTRATION_DELETED`. They live beside the transport
rather than in a module of their own, since `messaging.py` already owns
`OUTBOX_SCHEMA`, the envelope and the broker. This is vocabulary, not a schema:
the payload a type carries is still each service's own business, as is which
types it publishes or consumes. No import cycle — `messaging` imports only
`common.database`, so `replication.py` can take its two names from it.

Eighteen call sites were rewritten across six files. A typo is now an
`ImportError` at startup instead of a message nobody consumes.

**The guard**,
`test_messaging.py::test_message_types_are_named_once_and_every_one_has_both_ends`,
is in `shared.yml` so it runs on every push rather than behind a path filter —
it is precisely a cross-service assertion and belongs to no one service. It
parses each publisher and consumer with `ast` for `type=` keywords and
`subscribe()` first arguments, and *also* registers each service's consumers
against a recording broker, because `registrations` subscribes inside a `for`
loop whose variable no static read can resolve. Proven by mutation:

| Mutation | Reported |
| --- | --- |
| a literal reintroduced at a publish site | `bare string ... routes.py:196 type='EventDeleted'` |
| `registrations` stops subscribing to `EventChanged` | `sent and dropped: ['EventChanged']` |
| a name added to the roster, wired to nothing | `neither published nor consumed: ['EventArchived']` |

Mutation two is the one that previously passed the consumer's own suite.

**Results.** `pytest` → **145 passed, 3 skipped**, from 144 (one test added).
`ruff check .` and `compileall` clean, and the registrations image still builds,
which is what confirms the new `common.messaging` import resolves inside the
container and not only in the venv.

**Deliberately unchanged.** Seven string literals remain in `tests/`: they forge
wire messages, where the literal value — not the constant — is the thing under
test, so they would catch a constant's *value* being changed under them.

**Not covered.** Payload *keys* are still matched by spelling across the
boundary; only the type names are named once. Nothing enforces deploy ordering
either — adding a replicated field still requires the consumer deployed first,
and no message carries a schema version (`version` is a per-aggregate sequence).
The isolation experiment also showed `pytest tests/unit/test_events_api.py`
cannot run with a sibling service's source removed, since `conftest.py` imports
all three; that coupling was left alone deliberately, because it is what makes
the producer's suite catch a contract break at all.

### A lagging replica is retryable; a deleted event is not (2026-12-13)

An audit of which service interactions are tested found the message layer
thoroughly covered — both session replicas, the `UserDeleted` cascade and the
`RegistrationDeleted` it publishes, out-of-order and redelivered messages, the
version guard, both tombstones, broker outage on a read path, and consumer-death
semantics. Two properties checked expecting gaps and found sound: the 503-logout
test asserts the token still *works* afterwards rather than only its status
code, and `basic_ack` plus the RPC reply are sent only after the handler
returns, so a replica that fails to apply cannot acknowledge a revocation.

**The gap was `_await_event_replica` giving up.** It retries 5 × 50 ms = 250 ms
and then raised `404 event_not_found`. Only the success path was tested
(`test_registering_for_a_just_created_event_succeeds_via_retry`, a 100 ms delay
— inside the budget). Reproduced with a 5 s consumer lag:

```
1. events accepted it:        HTTP 201, id=1
   GET /api/v1/events/1:      HTTP 200   <- the event EXISTS
   it is in the catalogue:    True
2. client registers for it:   HTTP 404 {'detail': 'Event not found'}
3. a truly absent event:      HTTP 404 {'detail': 'Event not found'}
   -> identical: True
4. same request once the replica lands: HTTP 201
```

The API denied an event it was serving in its own catalogue at that moment,
byte-identically to a wrong id, with a status code that tells a client **not** to
retry. The window opens whenever the consumer is slower than 250 ms: a broker
backlog, a restarting container, a cold start. Nothing caught it because
`conftest.py` sets `drain_on_signal=True`, so the replica is always already
there — the same structural blind spot as the `:ro` legacy-mount defect.

**The fix answers from what this service knows.** A tombstoned row (`deleted = 1`)
is knowledge: the event existed and was deleted, so it stays a non-retryable
`404`. No row at all is *not* knowledge — `registrations` may not ask `events`,
so it cannot distinguish an id that never existed from one whose `EventCreated`
has not arrived — and it now answers `503 event_not_yet_replicated` with
`Retry-After: 1`. Both `create_registration` and `update_registration` route
through the same helper.

**This is a deliberate contract change with a real cost**, chosen over the
alternatives (keep the 404 and only document it; lengthen the budget): a
genuinely wrong event id now also returns 503, because from inside
`registrations` the two cases are the same observation. A 404 that contradicts
the catalogue was judged worse than an unhelpful 503 on a typo.
`test_registration_rejects_missing_event` asserted the old 404 and was rewritten
as `test_an_unknown_event_id_is_answered_as_not_yet_answerable`, which states why.

**Proven by mutation in both directions:**

| Mutation | Result |
| --- | --- |
| revert to the unconditional 404 | fails |
| make a tombstoned event retryable too (over-correction) | fails |

The regression test asserts the advice is *true*, not merely present: the
identical request succeeds once `deferred.settle()` lets the replica land.

**Results.** `pytest` → **146 passed, 3 skipped**, from 145 (one test added, one
rewritten). `ruff check .` and `compileall` clean. The catalogs hold 16 keys;
the new one has a raise site, so
`test_every_message_key_is_both_raised_and_translated` stays green. The E2E
suite needed no change — its 404 assertions are `GET /api/v1/events/{id}` (the
events service, untouched), registration *ownership* 404s and `GET /users/{id}`;
none POSTs a registration with an unknown event id.

**Not covered.** No E2E test exercises the lag through the gateway, so the 503
is pinned only in-process. `Retry-After: 1` is a fixed guess rather than
anything derived from observed consumer lag, and no client acts on it
automatically — the UI and CLI only display the sentence.

### A trace that says why, not only where (2026-12-13)

Asked whether a request failing across several services can be traced, the
answer was mostly yes, and the gap was specific.

**What already works**, confirmed by reading the wiring rather than the prose:
`build_app` installs the FastAPI and sqlite3 instrumentation; `web/tracing.py`
installs **`URLLibInstrumentor`** as well as Flask, so the interface's outbound
`urllib` call injects `traceparent` and the browser → web → gateway → service
chain stays one trace; nginx passes the header through untouched; and the
asynchronous half is linked by the outbox's own `traceparent` column, pinned by
`test_a_consumer_applies_its_message_in_the_publishing_trace`.

**What was missing.** Driving the three services with a real provider and an
`InMemorySpanExporter`, a failing cross-service request recorded this:

```
POST /api/v1/registrations             ERROR  503   451728ebf2dd
POST /api/v1/registrations http send   ERROR  503   451728ebf2dd
```

The span says a request failed and with what status — but not **which** failure.
Four keys answer 404 (`event_not_found`, `registration_not_found`,
`user_not_found`, `account_not_found`), and the reason lives in the response
body, which is never exported. After the fact it is simply gone.

Both handlers in `build_app` now call `record_api_error`, which sets
**`app.error.key`** on the current span. The same request afterwards:

```
POST /api/v1/registrations
  attrs={'app.error.key': 'event_not_yet_replicated', 'http.status_code': 503}
```

Two deliberate restraints: it checks `_PROVIDER` rather than asking the API for
the current span, so the default untraced path — every default run — imports
nothing and costs one comparison; and a 4xx is **not** marked a span error,
since it is the client's problem rather than a fault of the service.

**Tests**, both proven by mutation:

| Mutation | Result |
| --- | --- |
| the key removed from the deliberate-error handler | fails |
| the key removed from the 422 handler | fails |

`test_a_failed_request_records_why_it_failed_not_only_that_it_did` drives the
real apps and watches the call rather than the global tracer provider, which
OpenTelemetry permits to be set only once per interpreter.
`test_recording_an_error_key_is_free_when_tracing_is_off` pins the no-provider
path.

**One observation that is not a defect.** In the probe every span was labelled
`service.name = accounts`, including the events and registrations spans. That is
the documented unit-suite artifact of `configure_tracing`: one provider per
process, named by the first service to ask. In production each container runs
one service, so the name is correct there. It is recorded here only because it
looks alarming in a span dump and is not worth re-investigating.

**Results.** `pytest` → **148 passed, 3 skipped**, from 146 (two tests added).
`ruff check .` and `compileall` clean.

**Not covered.** Still true, and deliberate: **nginx emits no span of its own**,
so a gateway-level failure — `@api_unreachable` (502) or `@api_timeout` (504) —
appears as a hole in the trace with the client span failing and no server span,
and nginx's reason is only in its own log. Tracing also remains **off by
default**, and there is no request-id in the access logs to correlate across
services without it, so a failure that already happened in a default stack
cannot be traced after the fact.

### A request id the gateway owns (2026-12-13)

Tracing answers "where and why did this fail", but it is **off by default** and
there was no way to correlate a failure across services without it. The gateway
now mints and carries a request id, which is the correlation that works in the
default stack.

**The design decision that matters is keeping an inbound id.** A page request
passes through this gateway *twice* — `browser → gateway → web → gateway →
service` — because the interface calls the API back through it. Minting a fresh
id on the inner hop would split one user-visible request into two unrelated ids,
exactly where correlation is wanted. `map $http_x_request_id $request_identifier`
keeps a well-formed inbound value and otherwise falls back to nginx's own
`$request_id`.

Trusting a client-supplied value is safe only because the id is a **log key and
nothing else**: it grants no authority, and the map's regex bounds it so it
cannot forge a field in the log line.

Verified against a real nginx with a stub upstream:

| Case | Result |
| --- | --- |
| no inbound id | gateway mints one; a second request gets a different one |
| inbound `my-trace-0001` | returned **and** forwarded to the upstream unchanged |
| `bad id with spaces" and quotes` | ignored, replaced with a minted id |
| `/health`, and the gateway's own 404 | both carry one |
| unreachable upstream (502) | `X-Request-ID: report-me-0001`, and the access log reads `report-me-0001 GET /api/v1/events -> 502 - in 0.411 s` |

The 502 case is why `add_header` carries `always`: a gateway error page is
precisely the response whose id someone needs in order to report it.

**Each service writes it beside its own answer**, via a middleware in
`build_app` — uvicorn's access log cannot carry a header, so the line is ours.
One reported id then selects every hop:

```
request=abc123def456 POST /api/v1/events        -> 201
request=abc123def456 POST /api/v1/registrations -> 201
request=abc123def456 POST /api/v1/registrations -> 409
request=-            GET  /api/v1/events        -> 200
```

A request arriving without an id is logged as `-` rather than treated as an
error: a direct call is a normal thing. `record_request_id` also tags the span
with `app.request.id` when tracing is on, so an id a user quotes finds the
trace — otherwise there would be two correlation schemes that cannot be joined.

**Tests, each proven by mutation:**

| Mutation | Caught by |
| --- | --- |
| a service stops reading the header | `test_every_service_logs_the_request_id_it_was_given` |
| the UI mints its own instead of forwarding | `test_the_interface_forwards_the_request_id_instead_of_minting_one` |
| the gateway stops forwarding it | **nothing in unit CI — `nginx -t` still passes** |

That last row is why the gateway half went into `tests/e2e/test_gateway_forwarding.py`
instead: it asserts the header is returned, differs per request, survives an
inbound value, and that a hostile value is replaced. A config that forwards
nothing is syntactically perfect, so only a running stack can see it.

**Results.** `pytest` → **150 passed, 3 skipped**, from 148 (two unit tests
added; the E2E additions are inside an existing test and still report as
skipped locally). `ruff check .` clean, and `nginx -t` passes on the rendered
config with the CI environment.

**Not covered.** `service-gateway.yml` gained no check, since the gap it would
need to close is behavioural rather than syntactic and the E2E job covers it.
The id is not persisted anywhere or surfaced in the UI's error pages, so a user
reporting a failed page still has to read it from the response headers rather
than being shown it.

### The request id shown where someone can quote it (2026-12-13)

The id correlates every hop's log line, but it lived only in a response header,
which nobody reads. An error page is where a user is actually standing when they
need it.

**The interface's error page.** `error.html` is rendered from eleven call sites,
so the value is supplied by `create_app`'s existing `inject_template_defaults`
context processor rather than threaded through each of them — guarded with
`has_request_context`, since a context processor also runs for a template
rendered outside a request, where touching `request` raises. The page prints a
reference line only when the id is present.

**The interface never mints one.** It reads the header the gateway set. An
invented id would be worse than none: it would not be the id in anyone's log. So
reaching the interface without the gateway shows no reference at all rather than
a value nobody can look up.

**The gateway's fallback page too.** `@web_unavailable` is the one error page the
interface cannot render for itself — it *is* the thing that is down — so that
`return 503` now prints `$request_identifier` as well. Verified by running the
gateway with no `web` upstream:

```
HTTP/1.1 503 Service Temporarily Unavailable
X-Request-ID: user-reported-99
... <p>Reference <code>user-reported-99</code> &mdash; quote this ...
```

and, with no inbound id, printing the minted one
(`e6379a06f6a2dc44e6f5d6364d3b9926`).

One mistake worth recording: the em dash was first written as a Python escape
(`\\u2014`) inside the generating script, which put a literal `—` into the
nginx config. `nginx -t` passed — it is a valid string — and the page would have
served the characters `—` to users. Caught by reading the rendered line
rather than trusting the syntax check; now `&mdash;`.

**Tests, both proven by mutation:**

| Mutation | Result |
| --- | --- |
| the template stops showing it | fails |
| the interface invents an id instead of reading the header | fails |

`test_an_error_page_shows_the_request_id_so_it_can_be_reported` asserts the id
appears behind a gateway, that no reference appears without one, and that the
message itself survives in both cases.

**Results.** `pytest` → **151 passed, 3 skipped**, from 150 (one test added).
`ruff check .` and `compileall` clean; `nginx -t` passes on the rendered config
with the CI environment.

**Not covered.** The gateway page's id is verified by hand here, not by a test:
`service-gateway.yml` runs no pytest by design, and the E2E suite has a healthy
`web`, so nothing automated reaches `@web_unavailable`. The reference is also
not shown on a successful page or in a flash message, only on the error page —
a deliberate limit, since it is for reporting a failure.

### The migrate profile actually works now (2026-12-13)

**This section supersedes the earlier claim that the WAL read was fixed. It was
not.** Reproduced before changing anything, opening the legacy file exactly as
`split_database.py` did, from a read-only mount:

```
OperationalError: unable to open database file
```

The legacy file's persistent `journal_mode` is `wal`; to open such a database
SQLite must create `-wal`/`-shm` beside it, which the `:ro` mount forbids.

**The surprise was which case fails.** The assumption — recorded in the old test
name and docstring — was that a crashed deployment was the dangerous one. It is
the opposite:

| Legacy file state | `mode=ro` off the `:ro` mount |
| --- | --- |
| **Clean** stop — no sidecars, `journal_mode` still `wal` | **fails** |
| **Unclean** stop — `-wal`/`-shm` present | **works**: SQLite reuses the existing `-shm` |

So the ordinary tidy shutdown was broken and the crash was fine.
`test_split_reads_a_database_left_in_wal_by_an_unclean_stop` is named for the
case that was never broken; its docstring claimed otherwise and is corrected.

**The fix** is `_readable_copy`: copy the file and any sidecars into a
`TemporaryDirectory` and open the copy **read-write**, since letting SQLite
recover the WAL is the whole point. The `:ro` mount is kept — it is what stops a
failed migration damaging the original. The trade is disk space the size of the
source.

**`immutable=1` was rejected on evidence**, not taste. It opens a WAL database
from a read-only mount without a copy, and on a crashed deployment it discards
everything committed only to the WAL — including the schema:

```
--- A: immutable=1 (ignores the WAL) ---
sqlite3.OperationalError: no such table: users
--- B: copy file + sidecars, then read ---
   rows: [(1, 'committed-but-only-in-wal')]
```

In a slightly different shape — table checkpointed, recent rows not — it would
not error at all: it would report a **successful migration** with rows silently
missing. A loud failure traded for silent data loss.

**A second defect surfaced on the same path.** With the read fixed, the real
container got all the way to writing and then failed:

```
sqlite3.OperationalError: unable to open database file
  at initialize_database(accounts, ...)
```

`scripts/Dockerfile` set `USER appuser` but, unlike every service Dockerfile,
never created and chowned its mount points. Docker initialises an empty named
volume from the image's content at that path, ownership included, so the three
destinations arrived root-owned and `appuser` could not write. It bit only when
migrating into volumes no service had created yet — which is the documented
order ("run it with the services stopped"). The image now mirrors the service
images' `mkdir -p` + `chown`.

**End-to-end proof, which is what the unit suite structurally cannot give.** The
real image, a read-only volume holding a cleanly stopped WAL database, and three
fresh volumes:

```
wrote 1 row(s) to accounts
wrote 1 row(s) to events
wrote 1 row(s) to registrations
```

The split databases hold the expected tables and rows, a second run reports the
same (idempotent), and the legacy volume still contains exactly
`['event_registration.sqlite3']` — no sidecar was created beside it.

**Tests, each proven by mutation:**

| Mutation | Caught by |
| --- | --- |
| revert to the in-place read | new test: `attempt to write a readonly database` |
| use `immutable=1` instead | existing unclean-stop test: `no such table: users` |

The new `test_split_reads_a_cleanly_stopped_wal_database_from_a_read_only_directory`
cannot reproduce a read-only *mount*, but it reproduces its consequence: a
directory the process may not write into. It skips if the process can write
regardless of mode, so it does not silently pass as root.

**Results.** `pytest` → **152 passed, 3 skipped**, from 151 (one test added).
`ruff check .` and `compileall` clean.

**Not covered.** Nothing in CI runs the migrate image at all — no workflow names
`scripts/`, so both defects here were invisible to every gate and the ownership
half still is. The one-line `docker run` above is the only thing that exercises
it, and it is manual.

### Replay: rebuilding a replica the messaging can no longer repair (2026-12-13)

An audit confirmed the application has **no runtime initial-sync or
state-backfill protocol**. All eight message types are change notifications; the
outbox selects `WHERE sent_at IS NULL` and stamps `sent_at`, so a message
publishes once and is never replayed; `basic_publish` passes no `mandatory` flag
and the exchange has no alternate, so a topic exchange silently discards
anything no queue is bound to; and `queue_declare`/`queue_bind` happen inside
`run_consumers`, so nothing exists before a service's first ever start.

Initial synchronisation therefore rested on three scenarios:

1. **Fresh deployment** — safe by construction: every replica starts empty and
   correct, and `web`/`gateway` both `depend_on` the three services
   `service_healthy` while the gateway is the only published port, so no request
   arrives before the consumers are bound. (Narrow caveat: the healthcheck is
   deliberately not tied to consumer liveness, and `queue_declare` runs inside
   the consumer thread, so health can go green a moment before the binding.)
2. **Migrating an existing deployment** — `split_database.py` seeds all three
   replica tables directly, with the services stopped. A one-shot batch, not a
   protocol.
3. **Catch-up ≠ re-sync** — durable queues cover a *stopped* service and nothing
   else.

Measured, before changing anything:

```
1. event 1 created; replica: [(1, 9, '2026-12-01')]   register -> 201
2. registrations' database wiped; replica: []
3. after a full restart, replica: []
   events' outbox rows still unsent: 0   <- nothing to replay
   the event is still served by events: 200
   a client registering now: 503 "...please retry in a moment"
4. after ANY edit to the event, replica: [(1, 10, '2026-12-01')]   register -> 201
```

Step 3 is the hole and step 4 the only repair: an event nobody edits again stays
permanently unbookable. The same shape bites the *documented* procedure for
adding a token-resolving service — named in `SESSION_REPLICA_SERVICES` "and
nowhere else", it starts with an empty `session_replica` and rejects every token
issued before it existed, for up to the 24-hour session lifetime. It also makes
the 503 added earlier today misleading here: "please retry in a moment" is true
for a lagging replica and false for a lost one.

**The fix is a replay path, not a new protocol.** `scripts/replay_state.py`
re-publishes each owner's present state — `SessionIssued` per live session,
`EventCreated` per event — into **its own outbox**. No new message type, no
request/response channel, nothing on a read path, and no service touching
another's database: it writes outbox rows only, and each service's own drainer
publishes them. Safety comes from the consumers' existing idempotency, which was
already there for at-least-once delivery.

It ships in the **existing** ops-script image with a different entrypoint, under
a `replay` profile, mounting only the two volumes whose services own replayable
state. Unlike `migrate` it is meant to run with the services **up**.

Exercised in the real container:

```
=== --dry-run ===            === real run ===
would replay 1 sessions      replayed 1 sessions
would replay 1 events        replayed 1 events

outbox after:  accounts [('SessionIssued', 't1', None)]
               events   [('EventCreated', '1', None)]
```

`--dry-run` wrote nothing, `--only events` replayed just that one, and the rows
sit unsent for each drainer to pick up.

**Scope deliberately excludes the seat counter.** `event_registration_counts` is
built from deltas deduplicated by `applied_messages` on message id — that guard
catches the same message arriving twice, not a fresh message restating a counted
fact, so replaying registrations would add every seat a second time. The counter
is advisory, nothing enforces on it, and its repair is recomputation.
Making it replayable needs a message carrying a total rather than a delta, which
is a schema decision rather than a script. This is stated in the module
docstring, the compose comment and a test, because the next reader will
otherwise remove the omission as an oversight.

**Tests, each proven by mutation:**

| Mutation | Result |
| --- | --- |
| `replay_events` publishes a partial payload (no `date`) | fails |
| a `replay_registrations` function is added | fails: `the seat counter will double-count` |
| `replay_sessions` stops filtering expired sessions | **passed at first** — gap closed with a dedicated test |

That third row is worth recording: the first two tests did not cover the expiry
filter at all. `test_replay_skips_sessions_that_have_already_expired` now builds
one live and one expired session and asserts only the live one reaches the
outbox.

One assertion had to be corrected rather than satisfied: a repeat replay leaves
the replicated *state* identical but advances `event_replica.version`, because
each replay publishes a new message in the aggregate's sequence. That is correct
— monotonic, so it can never make a later genuine change look stale — and the
test now asserts the data columns and the version separately.

**Results.** `pytest` → **155 passed, 3 skipped**, from 152 (three tests added).
`ruff check .` and `compileall` clean; `docker compose --profile replay config`
resolves.

**Not covered.** No CI workflow runs this image, exactly as with `migrate` —
nothing names `scripts/`, so the container path is proven only by the manual run
above. Replay does not help a *consumer* that has never started at all (its
queue does not exist yet, so the republished messages are discarded too): it has
to be running first, which the `--dry-run` step does not check. And nothing
distinguishes a lost replica from a lagging one, so the 503's "retry in a
moment" is still misleading in the lost case.
