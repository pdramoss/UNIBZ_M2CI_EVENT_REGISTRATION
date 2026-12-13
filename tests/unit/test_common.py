"""The foundation all three services share: schema, catalogs, connections.

These behaviours live in common/, so they are asserted once rather than in each
service's file.
"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common.database import initialize_database
from services.accounts.schema import SCHEMA as ACCOUNTS_SCHEMA
from services.accounts.schema import migrate as accounts_migrate
from tests.unit.conftest import ServiceRouter, bearer_headers, login


def test_api_errors_use_accept_language_and_fallback_to_english(api: ServiceRouter):
    # An event read needs no token, so this asserts translation rather than auth;
    # the same handler localizes every APIMessageError.
    english = api.get("/api/v1/events/404")
    assert english.status_code == 404
    assert english.json() == {"detail": "Event not found"}

    spanish = api.get(
        "/api/v1/events/404", headers={"Accept-Language": "es-MX"}
    )
    assert spanish.status_code == 404
    assert spanish.json() == {"detail": "No se encontró el evento"}

    negotiated = api.get(
        "/api/v1/events/404",
        headers={"Accept-Language": "fr-CA, es-ES;q=0.8"},
    )
    assert negotiated.json() == {"detail": "No se encontró el evento"}

    unsupported = api.get(
        "/api/v1/events/404", headers={"Accept-Language": "fr-CA"}
    )
    assert unsupported.json() == {"detail": "Event not found"}


def test_localized_catalogs_define_the_same_messages():
    catalog_directory = Path(__file__).parents[2] / "common" / "locales"
    english = json.loads((catalog_directory / "en.json").read_text(encoding="utf-8"))
    spanish = json.loads((catalog_directory / "es.json").read_text(encoding="utf-8"))

    assert english.keys() == spanish.keys()


def test_existing_users_migrate_to_client_role(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                age INTEGER NOT NULL,
                username TEXT NOT NULL UNIQUE
            )
            """
        )
        connection.execute(
            """
            INSERT INTO users (name, password_hash, email, age, username)
            VALUES ('Legacy Client', 'legacy-hash', 'legacy@example.com', 30, 'legacy')
            """
        )

    monkeypatch.setenv("DATABASE_PATH", str(database_path))
    initialize_database(schema=ACCOUNTS_SCHEMA, migrate=accounts_migrate)

    with sqlite3.connect(database_path) as connection:
        role = connection.execute(
            "SELECT role FROM users WHERE username = 'legacy'"
        ).fetchone()[0]
    assert role == "client"


def test_concurrent_reads_do_not_fail(api: ServiceRouter):
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    api.post(
        "/api/v1/events",
        json={
            "name": "Concurrent",
            "date": "2026-12-01",
            "description": "Read by many threads at once",
            "capacity": 5,
            "place": "Bolzano",
        },
        headers=admin_headers,
    )

    def read() -> int:
        return api.get("/api/v1/events").status_code

    with ThreadPoolExecutor(max_workers=24) as pool:
        statuses = list(pool.map(lambda _: read(), range(120)))

    # A per-request connection opened on one threadpool worker and closed on
    # another used to raise sqlite3.ProgrammingError, surfacing as a 500.
    assert set(statuses) == {200}, sorted(set(statuses))


def _user_count(database_path) -> int:
    """How many users that file holds; -1 when it has no users table at all."""
    with sqlite3.connect(database_path) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone():
            return -1
        return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def _tables(database_path) -> set[str]:
    """Every table that file actually holds."""
    with sqlite3.connect(database_path) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
            if not row[0].startswith("sqlite_")
        }


def test_each_service_writes_only_its_own_database(tmp_path, monkeypatch):
    """All three services in one interpreter must not share a database file.

    ``connect()`` used to read DATABASE_PATH from the environment on every call,
    so every app in a process got the same file no matter what it was built with.

    All three are built here, not just two: a regression introduced in the third
    would otherwise pass, and ``registrations`` is the service whose reads lean
    hardest on replicas of data it does not own.
    """
    # Imported here so the rest of this module stays collectible while the
    # factories do not exist yet.
    from fastapi.testclient import TestClient

    from common.service import build_service
    from services.accounts.routes import make_routers as accounts_routers
    from services.accounts.schema import SCHEMA as accounts_schema
    from services.events.routes import make_routers as events_routers
    from services.events.schema import SCHEMA as events_schema
    from services.registrations.routes import make_routers as registrations_routers
    from services.registrations.schema import SCHEMA as registrations_schema

    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    # Deliberately pointed somewhere no service may use.
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "environment-trap.sqlite3"))

    paths = {
        "accounts": tmp_path / "accounts.sqlite3",
        "events": tmp_path / "events.sqlite3",
        "registrations": tmp_path / "registrations.sqlite3",
    }
    built = {
        "accounts": (accounts_routers, accounts_schema, "auth_sessions"),
        "events": (events_routers, events_schema, "session_replica"),
        "registrations": (registrations_routers, registrations_schema, "session_replica"),
    }
    apps = {
        name: build_service(
            name=name,
            description=name.title(),
            make_routers=make_routers,
            database_path=str(paths[name]),
            session_table=session_table,
            schema=schema,
        )
        for name, (make_routers, schema, session_table) in built.items()
    }

    with (
        TestClient(apps["accounts"]) as accounts_client,
        TestClient(apps["events"]) as events_client,
        TestClient(apps["registrations"]) as registrations_client,
    ):
        created = accounts_client.post(
            "/api/v1/users",
            json={
                "name": "Alex",
                "password": "test-password",
                "email": "alex@example.com",
                "age": 30,
                "username": "alex",
            },
        )
        assert created.status_code == 201, created.text

        token = accounts_client.post(
            "/api/v1/auth/login",
            json={"username": "test-admin", "password": "test-admin-password"},
        )
        assert token.status_code == 200, token.text
        admin_headers = {"Authorization": f"Bearer {token.json()['access_token']}"}

        # events writes its own catalogue. Its session_replica is empty -- no
        # broker here -- so this also proves it resolved the token from its own
        # file rather than reaching for accounts' auth_sessions.
        event = events_client.post(
            "/api/v1/events",
            json={
                "name": "Hackathon",
                "date": "2026-12-01",
                "description": "A day of building",
                "capacity": 10,
                "place": "Bolzano",
            },
            headers=admin_headers,
        )
        assert event.status_code == 401, (
            "events accepted a token its own session_replica never received"
        )

        # Same for registrations: it reads its own replicas or it reads nothing.
        registration = registrations_client.post(
            "/api/v1/registrations", json={"event_id": 1}, headers=admin_headers
        )
        assert registration.status_code == 401, (
            "registrations accepted a token its own session_replica never received"
        )

    assert _user_count(paths["accounts"]) == 1
    # Neither other service owns a users table, so there is nowhere for the row
    # to land even if one of them had been handed the wrong path.
    assert _user_count(paths["events"]) == -1
    assert _user_count(paths["registrations"]) == -1

    # Each file holds exactly the tables its own schema declares -- no service
    # created another's, which is what a shared path would have produced.
    assert _tables(paths["accounts"]) == {"users", "auth_sessions", "outbox"}
    assert _tables(paths["events"]) == {
        "events",
        "session_replica",
        "event_registration_counts",
        "applied_messages",
        "outbox",
    }
    assert _tables(paths["registrations"]) == {
        "registrations",
        "session_replica",
        "event_replica",
        "outbox",
    }

    assert not (tmp_path / "environment-trap.sqlite3").exists()


def test_tracing_stays_off_without_an_endpoint(monkeypatch):
    """Unset means no provider at all, not a provider exporting to localhost.

    The SDK's own default endpoint is localhost:4317, so leaving it to the
    default would make every service in the default stack retry an export
    nothing is listening for.
    """
    from common import tracing

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    assert tracing.configure_tracing("accounts") is None


def test_tracing_names_the_service_it_was_built_for(monkeypatch):
    from common import tracing

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    provider = tracing.configure_tracing("registrations")
    try:
        assert provider is not None
        assert provider.resource.attributes["service.name"] == "registrations"
    finally:
        provider.shutdown()


def test_tracing_is_configured_once_per_process(monkeypatch):
    """The unit suite builds all three services in one interpreter.

    A second real provider would make the SDK log "Overriding of current
    TracerProvider is not allowed" and discard it, so the first one wins and
    every later caller gets it back.
    """
    from common import tracing

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    first = tracing.configure_tracing("accounts")
    try:
        assert tracing.configure_tracing("events") is first
    finally:
        first.shutdown()


def test_an_existing_outbox_gains_the_traceparent_column(tmp_path, monkeypatch):
    """A volume written before tracing existed must not need recreating.

    Every service carries the same outbox table, so each one's own migrate()
    has to apply this; the test runs all three to catch the service that was
    given the column but not the migration.
    """
    from services.events.schema import SCHEMA as EVENTS_SCHEMA
    from services.events.schema import migrate as events_migrate
    from services.registrations.schema import SCHEMA as REGISTRATIONS_SCHEMA
    from services.registrations.schema import migrate as registrations_migrate

    services = {
        "accounts": (ACCOUNTS_SCHEMA, accounts_migrate),
        "events": (EVENTS_SCHEMA, events_migrate),
        "registrations": (REGISTRATIONS_SCHEMA, registrations_migrate),
    }

    for name, (schema, migrate) in services.items():
        database_path = tmp_path / f"{name}-legacy.sqlite3"
        with sqlite3.connect(database_path) as connection:
            # The outbox exactly as it was before tracing: no traceparent.
            connection.execute(
                """
                CREATE TABLE outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL UNIQUE,
                    type TEXT NOT NULL,
                    aggregate_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    sent_at TEXT
                )
                """
            )
            connection.execute(
                """
                INSERT INTO outbox
                    (message_id, type, aggregate_id, version, payload, occurred_at)
                VALUES ('m1', 'SessionIssued', 'token-abc', 1, '{}', '2026-01-01')
                """
            )

        monkeypatch.setenv("DATABASE_PATH", str(database_path))
        initialize_database(schema=schema, migrate=migrate)

        with sqlite3.connect(database_path) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(outbox)")
            }
            surviving = connection.execute(
                "SELECT COUNT(*) FROM outbox WHERE message_id = 'm1'"
            ).fetchone()[0]

        assert "traceparent" in columns, f"{name} did not migrate its outbox"
        assert surviving == 1, f"{name} lost a message in the migration"


def test_a_service_names_itself_in_its_traces(tmp_path, monkeypatch):
    """The resource has to carry the service's own name.

    Jaeger groups spans by service.name, so getting this wrong makes the three
    services indistinguishable in the UI -- which is the one thing the whole
    exercise is for.
    """
    from common import tracing
    from common.service import build_service
    from services.events.routes import make_routers
    from services.events.schema import SCHEMA as EVENTS_SCHEMA

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    build_service(
        name="events",
        description="Events",
        make_routers=make_routers,
        database_path=str(tmp_path / "events.sqlite3"),
        schema=EVENTS_SCHEMA,
    )

    provider = tracing._PROVIDER
    try:
        assert provider is not None, "build_service did not configure tracing"
        assert provider.resource.attributes["service.name"] == "events"
    finally:
        tracing.shutdown_tracing()


def test_a_service_built_without_tracing_installs_nothing(tmp_path, monkeypatch):
    """The default run has to stay exactly as it was.

    Instrumentation that installed a provider regardless would have every
    container in the default stack exporting to an endpoint nothing serves.
    """
    from common import tracing
    from common.service import build_service
    from services.events.routes import make_routers
    from services.events.schema import SCHEMA as EVENTS_SCHEMA

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    build_service(
        name="events",
        description="Events",
        make_routers=make_routers,
        database_path=str(tmp_path / "events.sqlite3"),
        schema=EVENTS_SCHEMA,
    )

    assert tracing._PROVIDER is None


def test_shared_tables_are_defined_once_and_reused():
    """The outbox and session_replica DDL has exactly one definition each.

    Both tables used to be retyped in every service's schema.py -- byte for
    byte, with nothing checking the copies still agreed -- while
    ``migrate_outbox`` claimed all the outbox SQL lived in common/messaging.py.
    Database-per-service means separate files, not retyped DDL: a service still
    chooses whether to have an outbox by interpolating the shared block.

    This fails if someone inlines a copy again, which is the way the duplication
    would come back.
    """
    import importlib
    import re
    from pathlib import Path

    from common.messaging import OUTBOX_SCHEMA
    from common.replication import SESSION_REPLICA_SCHEMA, SESSION_REPLICA_SERVICES

    services_directory = Path(__file__).parents[2] / "services"
    sources = {
        path.name: (path / "schema.py").read_text(encoding="utf-8")
        for path in services_directory.iterdir()
        if (path / "schema.py").is_file()
    }
    assert sources, "no service schemas were discovered; the layout must have moved"

    for name, source in sources.items():
        # The shared blocks are referenced, never restated.
        assert "CREATE TABLE IF NOT EXISTS outbox" not in source, (
            f"{name}/schema.py restates the outbox table instead of "
            "interpolating OUTBOX_SCHEMA"
        )
        assert "CREATE TABLE IF NOT EXISTS session_replica" not in source, (
            f"{name}/schema.py restates session_replica instead of "
            "interpolating SESSION_REPLICA_SCHEMA"
        )

    # And what each service renders is the shared text itself.
    for name in sources:
        schema = importlib.import_module(f"services.{name}.schema").SCHEMA
        assert OUTBOX_SCHEMA in schema, f"{name} renders no outbox table"
        assert (SESSION_REPLICA_SCHEMA in schema) == (
            name in SESSION_REPLICA_SERVICES
        ), (
            f"{name} disagrees with SESSION_REPLICA_SERVICES about keeping a "
            "session replica"
        )

    # One definition means one CREATE per table across the whole shared layer.
    shared = OUTBOX_SCHEMA + SESSION_REPLICA_SCHEMA
    for table in ("outbox", "session_replica"):
        occurrences = len(
            re.findall(rf"CREATE TABLE IF NOT EXISTS {table}\b", shared)
        )
        assert occurrences == 1, f"{table} is defined {occurrences} times"


def test_domain_models_expose_getters_and_setters_for_every_field():
    """The course-requirement model classes, which nothing else exercises.

    ``common/models/`` holds plain classes with Java-style accessors. Two of the
    five -- Event and Registration -- are reachable from no service at all:
    Registration is imported by nothing, and Event only by Registration. They
    are kept because they are a deliverable, which means nothing would notice
    them rotting; Registration had already drifted, taking a date of its own
    after the API stopped allowing one.

    So this is the only thing holding them to their shape: every declared field
    gets a getter and a setter, and they round-trip.
    """
    from datetime import date as Date

    from common.models.Administrator import Administrator
    from common.models.Client import Client
    from common.models.Event import Event
    from common.models.Registration import Registration
    from common.models.User import User

    def assert_accessors(instance, expected: dict) -> None:
        for field, value in expected.items():
            getter = f"get_{_snake(field)}"
            setter = f"set_{_snake(field)}"
            assert hasattr(instance, getter), f"{type(instance).__name__}.{getter}"
            assert hasattr(instance, setter), f"{type(instance).__name__}.{setter}"
            assert getattr(instance, getter)() == value, getter
            getattr(instance, setter)(value)
            assert getattr(instance, getter)() == value, f"{setter} did not round-trip"

    account_fields = {
        "id": 1,
        "name": "Alex",
        "password": "pbkdf2_sha256$...",
        "email": "alex@example.com",
        "age": 30,
        "username": "alex",
    }
    for cls in (User, Client, Administrator):
        assert_accessors(cls(**account_fields), account_fields)

    # Client and Administrator differ only in which role the API grants them;
    # both are Users, which is what lets the auth dependencies return either.
    assert issubclass(Client, User) and issubclass(Administrator, User)

    event_fields = {
        "id": 4,
        "name": "Hackathon",
        "date": Date(2026, 12, 1),
        "description": "A day of building",
        "capacity": 10,
        "place": "Bolzano",
    }
    event = Event(**event_fields)
    assert_accessors(event, event_fields)

    # The registration takes no date of its own: it reports its event's.
    registration = Registration(id=8, client=Client(**account_fields), event=event)
    assert registration.get_date() == event.get_date()
    assert registration.get_user_id() == account_fields["id"]
    assert registration.get_event_id() == event_fields["id"]
    assert_accessors(
        registration,
        {
            "id": 8,
            "date": event_fields["date"],
            "userId": account_fields["id"],
            "eventId": event_fields["id"],
        },
    )


def _snake(field: str) -> str:
    """userId -> user_id, so the accessor names follow the field names."""
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in field)


def test_no_container_can_reach_another_services_database_or_code():
    """The deployment boundary, which no Python test otherwise touches.

    ``test_each_service_writes_only_its_own_database`` proves the code honours
    an injected path, but what actually keeps the files apart in production is
    one volume per service and one service folder per image. Both were only ever
    checked by reading compose.yaml and the Dockerfiles by eye.

    Parsed as text rather than with a YAML library on purpose: PyYAML is present
    in this environment only transitively and is declared in no requirements
    file, so a test that imported it could pass here and fail in CI.
    """
    import re
    from pathlib import Path

    root = Path(__file__).parents[2]
    services = sorted(
        path.name for path in (root / "services").iterdir() if (path / "main.py").is_file()
    )
    assert services, "no services were discovered; the layout must have moved"

    compose = (root / "compose.yaml").read_text(encoding="utf-8")

    # Each service is pointed at its own file, under the mount it alone holds.
    for service in services:
        assert f"DATABASE_PATH: /data/{service}.sqlite3" in compose, (
            f"{service} is not given its own database file"
        )

    # Exactly one container mounts each data volume at /data -- the migrate
    # profile mounts all three, but at /data/<service>, which is a read-only
    # scratch view for the one-shot split and not a service's working path.
    service_mounts = re.findall(r"^\s+- (\w+)_data:/data$", compose, re.MULTILINE)
    assert sorted(service_mounts) == services, (
        f"the volumes mounted at /data are {sorted(service_mounts)}, "
        f"expected one per service: {services}"
    )
    assert len(service_mounts) == len(set(service_mounts)), (
        "two containers share a data volume at /data"
    )

    # And each of those volumes is actually declared.
    declared = set(re.findall(r"^  (\w+_data):$", compose, re.MULTILINE))
    for service in services:
        assert f"{service}_data" in declared, f"{service}_data is never declared"

    # No image carries a sibling service's code, so one cannot import another
    # even by accident. Only COPY sources count: these Dockerfiles explain in
    # comments what they deliberately do not copy, and a comment is not a build
    # instruction.
    def copied_paths(dockerfile: Path) -> list[str]:
        copied = []
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("COPY "):
                arguments = [
                    argument
                    for argument in line.split()[1:]
                    if not argument.startswith("--")
                ]
                copied.extend(arguments[:-1])  # the last argument is the target
        return copied

    for service in services:
        copied = copied_paths(root / "services" / service / "Dockerfile")
        for sibling in services:
            if sibling == service:
                continue
            assert not any(f"services/{sibling}" in path for path in copied), (
                f"{service}'s image copies {sibling}'s code: {copied}"
            )

    web_copied = copied_paths(root / "web" / "Dockerfile")
    assert not any("services/" in path for path in web_copied), (
        f"the web image copies service code: {web_copied}"
    )
    assert not any(path.startswith("common/") for path in web_copied), (
        f"the web image copies common/, which it must never depend on: {web_copied}"
    )


def test_every_message_key_is_both_raised_and_translated():
    """No key may sit in the catalogs without a line that raises it.

    Five of nineteen keys were dead -- administrator_authentication_required,
    administrator_credentials_invalid, administrator_credentials_not_configured,
    client_authentication_required and client_credentials_invalid -- left behind
    when the auth dependencies consolidated onto insufficient_permissions and
    bearer_token_*. Nothing noticed, because the only catalog test compared
    en.json with es.json and both copies carried the same dead entries.

    So this closes the loop the other way: the Literal, the two catalogs and the
    code that raises them all have to name the same set.
    """
    import json
    import re
    from pathlib import Path
    from typing import get_args

    from common.messages import MessageKey

    root = Path(__file__).parents[2]
    declared = set(get_args(MessageKey))
    english = set(json.loads((root / "common" / "locales" / "en.json").read_text(encoding="utf-8")))
    spanish = set(json.loads((root / "common" / "locales" / "es.json").read_text(encoding="utf-8")))

    assert declared == english, (
        f"the Literal and en.json disagree: "
        f"only in Literal {sorted(declared - english)}, "
        f"only in en.json {sorted(english - declared)}"
    )
    assert english == spanish, (
        f"the catalogs disagree: only in en {sorted(english - spanish)}, "
        f"only in es {sorted(spanish - english)}"
    )

    # Where a key may be named: as key="...", as message_key="...", or passed to
    # translate_message. Searching the quoted key covers all three without
    # guessing at the call shape.
    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for directory in ("common", "services")
        for path in (root / directory).rglob("*.py")
        if path.name != "messages.py"
    )
    raised = {key for key in declared if f'"{key}"' in sources}

    assert raised == declared, (
        "these keys are translated but never raised, so no request can produce "
        f"them: {sorted(declared - raised)}"
    )

    # And the 422 sentence is reachable only through the handler, not a route.
    assert "request_validation_failed" in raised
    assert re.search(
        r'translate_message\(\s*"request_validation_failed"', sources
    ), "the validation handler no longer names its own message key"


def test_a_failed_request_records_why_it_failed_not_only_that_it_did(
    api, monkeypatch
):
    """A span showing 404 does not say which 404 it was.

    The instrumentation records ``http.status_code``, and four keys answer 404
    -- event, registration, user and account not found -- so a trace could say
    where a request failed but not why. The body carries the reason, and the
    body is never exported, so after the fact it is gone.

    Both error handlers now put the message key on the current span. This drives
    the real apps and watches the call rather than the global tracer provider,
    which OpenTelemetry allows to be set only once per interpreter.
    """
    from common import service as service_module

    recorded: list[str] = []
    monkeypatch.setattr(service_module, "record_api_error", recorded.append)

    # A deliberate error: the key, not just the status, reaches the span.
    assert api.get("/api/v1/events/999999").status_code == 404
    assert recorded == ["event_not_found"]

    # A schema failure reports itself too, under its own key.
    recorded.clear()
    assert api.post("/api/v1/users", json={}).status_code == 422
    assert recorded == ["request_validation_failed"]

    # Two 404s that share a status code are told apart by the key.
    recorded.clear()
    assert api.get("/api/v1/users/999999").status_code in (401, 403, 404)
    assert recorded and recorded[0] != "event_not_found"


def test_recording_an_error_key_is_free_when_tracing_is_off(monkeypatch):
    """The untraced path is the default one, so it must import nothing.

    ``record_api_error`` is reached on every deliberate error, including in the
    default stack where no provider exists. It checks the module global rather
    than asking the API for the current span, so that path costs a comparison.
    """
    from common import tracing

    monkeypatch.setattr(tracing, "_PROVIDER", None)
    tracing.record_api_error("event_not_found")  # must not raise

    class RecordingSpan:
        def __init__(self) -> None:
            self.attributes: dict[str, object] = {}

        def set_attribute(self, key, value) -> None:
            self.attributes[key] = value

    span = RecordingSpan()
    monkeypatch.setattr(tracing, "_PROVIDER", object())
    from opentelemetry import trace

    monkeypatch.setattr(trace, "get_current_span", lambda *a, **k: span)
    tracing.record_api_error("registration_not_found")
    assert span.attributes == {"app.error.key": "registration_not_found"}


def test_every_service_logs_the_request_id_it_was_given(api, caplog):
    """One reported id has to select every hop that served the request.

    This is the correlation that works with tracing off, which is the default:
    the gateway mints the id, keeps an inbound one so a page's two trips through
    it stay one identifier, returns it to the client, and each service writes it
    beside its own answer. uvicorn's access log cannot carry a header, so the
    line is ours.
    """
    import logging

    caplog.set_level(logging.INFO, logger="common.service")
    headers = {"X-Request-ID": "abc123def456"}

    assert api.get("/api/v1/events", headers=headers).status_code == 200
    assert api.get("/api/v1/events/999999", headers=headers).status_code == 404

    lines = [
        record.getMessage()
        for record in caplog.records
        if "abc123def456" in record.getMessage()
    ]
    assert lines == [
        "request=abc123def456 GET /api/v1/events -> 200",
        "request=abc123def456 GET /api/v1/events/999999 -> 404",
    ], lines

    # A request arriving without one still appears, rather than vanishing from
    # the log or being treated as an error: a direct call is a normal thing.
    caplog.clear()
    assert api.get("/api/v1/events").status_code == 200
    assert any(
        record.getMessage() == "request=- GET /api/v1/events -> 200"
        for record in caplog.records
    ), [r.getMessage() for r in caplog.records]
