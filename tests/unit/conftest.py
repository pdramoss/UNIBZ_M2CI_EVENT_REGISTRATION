"""Shared fixtures for the unit suite.

There is no all-in-one application any more: each service is built, imaged and
deployed on its own. The suite therefore runs the three of them side by side in
one interpreter, each built with its database path injected rather than read from
the environment.

``service_databases`` gives each service its own file, which is the whole point
of the change: a test that passes here cannot be passing because two services
happened to share a table.

Most tests do not care which service answers; they care that the API behaves.
For those, ``api`` dispatches each request to the service that owns its path,
using the same prefix table the gateway routes by. A test that wants a specific
service still gets the clients themselves through ``services``.
"""

import threading
from contextlib import ExitStack

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.messaging import InProcessBroker
from common.service import build_service
from services.events import consumers as events_consumers
from services.registrations import consumers as registrations_consumers
from services.accounts.routes import make_routers as accounts_routers
from services.accounts.schema import SCHEMA as ACCOUNTS_SCHEMA
from services.accounts.schema import migrate as accounts_migrate
from services.events.routes import make_routers as events_routers
from services.events.schema import SCHEMA as EVENTS_SCHEMA
from services.registrations.routes import make_routers as registrations_routers
from services.registrations.schema import SCHEMA as REGISTRATIONS_SCHEMA

# Each service's routers, its own schema, and its own migration step.
SERVICE_ROUTERS = {
    "accounts": accounts_routers,
    "events": events_routers,
    "registrations": registrations_routers,
}

SERVICE_SCHEMAS = {
    "accounts": ACCOUNTS_SCHEMA,
    "events": EVENTS_SCHEMA,
    "registrations": REGISTRATIONS_SCHEMA,
}

SERVICE_MIGRATIONS = {"accounts": accounts_migrate}

# accounts replicates nothing: everything it reads, it owns.
# accounts owns auth_sessions; the others only ever see a replica of it.
SERVICE_SESSION_TABLES = {
    "accounts": "auth_sessions",
    "events": "session_replica",
    "registrations": "session_replica",
}

# register(broker, database_path, outbox): the outbox is there because a
# consumer that deletes rows another service counts has to publish that fact.
SERVICE_CONSUMERS = {
    "events": events_consumers.register,
    "registrations": registrations_consumers.register,
}

# The same ownership the gateway encodes in its location blocks. Longest match
# is unnecessary here because no prefix is a prefix of another.
SERVICE_FOR_PREFIX = (
    ("/api/v1/auth", "accounts"),
    ("/api/v1/users", "accounts"),
    ("/api/v1/clients", "accounts"),
    ("/api/v1/administrators", "accounts"),
    ("/api/v1/events", "events"),
    ("/api/v1/registrations", "registrations"),
)


class ServiceRouter:
    """Sends each request to the service that owns the path, like the gateway.

    Using this instead of one combined app means a test that expects a 404 gets
    it from the owning service, not from a service that simply never had the
    route -- so the suite keeps testing behaviour rather than composition.
    """

    def __init__(self, clients: dict[str, TestClient]) -> None:
        self._clients = clients

    def client_for(self, path: str) -> TestClient:
        for prefix, name in SERVICE_FOR_PREFIX:
            if path == prefix or path.startswith(f"{prefix}/"):
                return self._clients[name]
        raise AssertionError(
            f"No service owns {path!r}; the gateway would answer its own 404."
        )

    def get(self, path: str, **kwargs):
        return self.client_for(path).get(path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.client_for(path).post(path, **kwargs)

    def patch(self, path: str, **kwargs):
        return self.client_for(path).patch(path, **kwargs)

    def put(self, path: str, **kwargs):
        return self.client_for(path).put(path, **kwargs)

    def delete(self, path: str, **kwargs):
        return self.client_for(path).delete(path, **kwargs)


class DeferredBroker(InProcessBroker):
    """Delivers each message from a timer instead of inside publish().

    Synchronous delivery hides the window every consumer actually has, so the
    retry in the auth dependency would never be exercised. This broker reopens
    that window on purpose.
    """

    def __init__(self, delay_seconds: float = 0.1) -> None:
        super().__init__()
        self.delay_seconds = delay_seconds
        self._timers: list[threading.Timer] = []

    def publish(self, envelope: dict) -> None:
        timer = threading.Timer(
            self.delay_seconds, lambda: InProcessBroker.publish(self, envelope)
        )
        self._timers.append(timer)
        timer.start()

    def settle(self) -> None:
        for timer in self._timers:
            timer.join()


def build_service_app(name: str, database_path, broker=None) -> FastAPI:
    """One service's app, bound to the given database file.

    Route-shape tests can call this without entering a TestClient: the lifespan
    is what touches the file, so nothing is created until the client starts.

    With a broker, the outbox drains synchronously on signal rather than from a
    background thread, so a test never waits and never races.
    """
    return build_service(
        name=name,
        description=f"The {name} service, under test.",
        make_routers=SERVICE_ROUTERS[name],
        database_path=str(database_path),
        session_table=SERVICE_SESSION_TABLES[name],
        schema=SERVICE_SCHEMAS[name],
        migrate=SERVICE_MIGRATIONS.get(name),
        broker=broker,
        register_consumers=SERVICE_CONSUMERS.get(name),
        drain_on_signal=True,
    )


@pytest.fixture
def service_environment(tmp_path, monkeypatch):
    """A known bootstrap administrator, and a database no service may fall back to.

    DATABASE_PATH is set to an unused file on purpose: a service that still read
    it instead of its injected path would write there, and the assertion in
    test_common.py would catch it.
    """
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "unused-by-every-service.sqlite3"))
    return tmp_path / "test.sqlite3"


@pytest.fixture
def service_databases(service_environment):
    """One database file per service, as in Compose.

    Nothing joins across these files. A test that needs to see another service's
    data reads it through the API, or inspects that service's own file.
    """
    directory = service_environment.parent
    return {
        name: directory / f"{name}.sqlite3" for name in SERVICE_ROUTERS
    }


@pytest.fixture
def broker():
    """One broker for all three services, as RabbitMQ is in Compose."""
    return InProcessBroker()


@pytest.fixture
def services(service_databases, broker):
    """A live TestClient per service, each built with its own injected path."""
    with ExitStack() as stack:
        yield {
            name: stack.enter_context(
                TestClient(
                    build_service_app(name, service_databases[name], broker=broker)
                )
            )
            for name in SERVICE_ROUTERS
        }


@pytest.fixture
def api(services):
    """The whole API, routed to the owning service per request."""
    return ServiceRouter(services)


def create_user(api: ServiceRouter, username: str = "alex") -> dict:
    response = api.post(
        "/api/v1/users",
        json={
            "name": "Alex",
            "password": "test-password",
            "email": f"{username}@example.com",
            "age": 30,
            "username": username,
        },
    )
    assert response.status_code == 201
    return response.json()


def login(api: ServiceRouter, username: str, password: str) -> str:
    response = api.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
