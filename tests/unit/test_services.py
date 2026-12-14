"""The backend is three independently deployed services, each with its own database.

These tests pin the properties that split depends on: each service serves only
the routes it owns, each database holds only the tables its service owns, and a
session issued by accounts is honoured by the others -- which now happens through
a replica rather than a shared table.

Since each service is now built and imaged on its own, nothing composes them
together any more -- so the coverage check below compares the union of what the
three actually serve against the API the gateway expects to be able to route.
"""

import sqlite3
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from common.messaging import InProcessBroker
from common.security import hash_session_token
from tests.unit.conftest import (
    DeferredBroker,
    ServiceRouter,
    bearer_headers,
    build_service_app,
    create_user,
    login,
)

EXPECTED_ROUTES = {
    "accounts": {
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
        "/api/v1/users",
        "/api/v1/users/me",
        "/api/v1/users/{user_id}",
        "/api/v1/clients",
        "/api/v1/administrators",
    },
    "events": {
        "/api/v1/events",
        "/api/v1/events/{event_id}",
    },
    "registrations": {
        "/api/v1/registrations",
        "/api/v1/registrations/{registration_id}",
    },
}


def api_paths(app) -> set[str]:
    # Read the app's own OpenAPI document rather than walking app.routes: FastAPI
    # keeps an included router nested instead of flattening its routes, and this
    # is the surface a client actually sees.
    return set(app.openapi()["paths"])


@pytest.mark.parametrize("name", sorted(EXPECTED_ROUTES))
def test_each_service_serves_only_its_own_routes(name):
    assert api_paths(build_service_app(name, "unused.sqlite3")) == EXPECTED_ROUTES[name]


def test_the_services_together_cover_the_whole_api():
    # No service may be left holding a route no other serves, and no route may
    # be served twice: the gateway routes each path to exactly one upstream.
    served = [
        api_paths(build_service_app(name, "unused.sqlite3"))
        for name in EXPECTED_ROUTES
    ]
    union = set().union(*served)

    assert union == set().union(*EXPECTED_ROUTES.values())
    assert sum(len(paths) for paths in served) == len(union), "a path is served twice"


def test_service_closes_a_broker_that_has_a_close_method(tmp_path):
    class CloseTrackingBroker(InProcessBroker):
        closed = False

        def close(self):
            self.closed = True

    broker = CloseTrackingBroker()
    with TestClient(build_service_app("events", tmp_path / "events.sqlite3", broker)):
        pass

    assert broker.closed


@pytest.mark.parametrize("name", sorted(EXPECTED_ROUTES))
def test_a_service_does_not_answer_another_services_paths(services, name):
    foreign = set().union(*EXPECTED_ROUTES.values()) - EXPECTED_ROUTES[name]
    for path in sorted(foreign):
        if "{" in path:
            continue
        response = services[name].get(path)
        assert response.status_code == 404, f"{name} answered {path}"


@pytest.mark.parametrize("name", sorted(EXPECTED_ROUTES))
def test_each_service_documents_itself_under_its_own_path(services, name):
    # The gateway routes /docs/<name> to this service, so the Swagger page and
    # the document it fetches have to live under that prefix. The Compose
    # healthcheck polls the document, so this is a contract.
    assert services[name].get(f"/docs/{name}").status_code == 200
    document = services[name].get(f"/docs/{name}/openapi.json")
    assert document.status_code == 200
    assert set(document.json()["paths"]) == EXPECTED_ROUTES[name]
    # No service serves a combined documentation path; there is no combined app.
    assert services[name].get("/openapi.json").status_code == 404
    assert services[name].get("/docs").status_code == 404


def test_a_session_from_accounts_is_honoured_by_the_other_services(services):
    accounts, events, registrations = (
        services["accounts"],
        services["events"],
        services["registrations"],
    )

    admin_login = accounts.post(
        "/api/v1/auth/login",
        json={"username": "test-admin", "password": "test-admin-password"},
    )
    assert admin_login.status_code == 200, admin_login.text
    admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

    # The administrator session was issued by accounts and is spent on events.
    created = events.post(
        "/api/v1/events",
        json={
            "name": "Split backend",
            "date": "2026-12-01",
            "description": "One database, three services",
            "capacity": 1,
            "place": "Bolzano",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    event_id = created.json()["id"]

    signup = accounts.post(
        "/api/v1/users",
        json={
            "name": "Alex",
            "password": "test-password",
            "email": "alex@example.com",
            "age": 30,
            "username": "alex",
        },
    )
    assert signup.status_code == 201, signup.text
    client_login = accounts.post(
        "/api/v1/auth/login",
        json={"username": "alex", "password": "test-password"},
    )
    client_headers = {"Authorization": f"Bearer {client_login.json()['access_token']}"}

    # registrations validates the client's session, and resolves the event and
    # its capacity, entirely through the shared database.
    booked = registrations.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=client_headers,
    )
    assert booked.status_code == 201, booked.text

    # The capacity check still sees the event it does not own.
    assert events.get(f"/api/v1/events/{event_id}").json()["available_seats"] == 0

    # Logging out through accounts revokes the session the other services accept.
    assert accounts.post("/api/v1/auth/logout", headers=client_headers).status_code == 204
    rejected = registrations.get("/api/v1/registrations", headers=client_headers)
    assert rejected.status_code == 401


OWNED_TABLES = {
    "accounts": {"users", "auth_sessions"},
    "events": {"events", "session_replica", "event_registration_counts"},
    "registrations": {"registrations", "session_replica", "event_replica"},
}


def _tables_of(database_path) -> set[str]:
    with sqlite3.connect(database_path) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }


def test_a_service_database_holds_only_its_own_tables(tmp_path, monkeypatch):
    """A service may not see a table another service owns.

    Reading another service's table is the shortcut the split exists to remove:
    if the table is not there, the only way to that data is a replica the
    service's own consumer wrote.
    """
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")

    tables = {}
    for name in OWNED_TABLES:
        path = tmp_path / f"{name}.sqlite3"
        # Entering the client runs the lifespan, which is what creates the schema.
        with TestClient(build_service_app(name, path)):
            pass
        tables[name] = _tables_of(path)

    for name, owned in OWNED_TABLES.items():
        foreign = set().union(*OWNED_TABLES.values()) - owned - {"outbox"}
        assert owned <= tables[name], f"{name} is missing {owned - tables[name]}"
        assert "outbox" in tables[name], f"{name} has no outbox"
        assert not (foreign & tables[name]), (
            f"{name} can read {sorted(foreign & tables[name])}"
        )


def _session_rows(database_path, token_hash: str) -> list[sqlite3.Row]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            "SELECT * FROM session_replica WHERE token_hash = ?", (token_hash,)
        ).fetchall()


def test_a_session_from_accounts_authenticates_in_the_other_services(api: ServiceRouter):
    """accounts issues the token; events and registrations honour it.

    They no longer read auth_sessions -- there is no such table in their
    databases -- so this passes only if the replica was written.
    """
    create_user(api, "replicated")
    headers = bearer_headers(login(api, "replicated", "test-password"))

    assert api.get("/api/v1/registrations", headers=headers).status_code == 200

    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    created = api.post(
        "/api/v1/events",
        json={
            "name": "Replicated session",
            "date": "2026-12-09",
            "description": "Created with a token accounts issued",
            "capacity": 3,
            "place": "Bolzano",
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text


def test_the_bootstrap_administrator_authenticates_in_events(api: ServiceRouter):
    """Review Focus 1: a session with user_id IS NULL and no users row anywhere."""
    headers = bearer_headers(login(api, "test-admin", "test-admin-password"))

    created = api.post(
        "/api/v1/events",
        json={
            "name": "Bootstrap",
            "date": "2026-12-10",
            "description": "Created by the account that has no users row",
            "capacity": 2,
            "place": "Bolzano",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text


def test_a_request_before_the_session_is_replicated_succeeds_via_retry(
    service_databases, monkeypatch
):
    deferred = DeferredBroker(delay_seconds=0.1)
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(name, service_databases[name], broker=deferred)
                )
            )
            for name in ("accounts", "events", "registrations")
        }
        router = ServiceRouter(clients)
        create_user(router, "racer")
        token = login(router, "racer", "test-password")

        # The replica row does not exist yet; the dependency has to wait for it.
        response = router.get(
            "/api/v1/registrations", headers=bearer_headers(token)
        )
        assert response.status_code == 200, response.text
        deferred.settle()


def test_a_revoked_session_is_rejected_in_every_service(api: ServiceRouter):
    create_user(api, "revoked-user")
    token = login(api, "revoked-user", "test-password")
    headers = bearer_headers(token)
    assert api.get("/api/v1/registrations", headers=headers).status_code == 200

    assert api.post("/api/v1/auth/logout", headers=headers).status_code == 204

    assert api.get("/api/v1/registrations", headers=headers).status_code == 401
    assert api.get("/api/v1/users/me", headers=headers).status_code == 401


def test_a_reordered_revoke_then_issue_does_not_resurrect_a_session(
    services, broker, service_databases
):
    """A tombstone outranks a late SessionIssued.

    At-least-once delivery means the two messages can arrive in either order. If
    the issue were applied after the revoke, a logged-out token would start
    working again.
    """
    token_hash = "a" * 64
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    broker.publish(
        {
            "message_id": "m1",
            "type": "SessionRevoked",
            "aggregate_id": token_hash,
            "version": 2,
            "occurred_at": expires_at,
            "payload": {"token_hash": token_hash},
        }
    )
    broker.publish(
        {
            "message_id": "m2",
            "type": "SessionIssued",
            "aggregate_id": token_hash,
            "version": 1,
            "occurred_at": expires_at,
            "payload": {
                "token_hash": token_hash,
                "user_id": 1,
                "role": "client",
                "username": "ghost",
                "expires_at": expires_at,
            },
        }
    )

    rows = _session_rows(service_databases["registrations"], token_hash)
    assert len(rows) == 1
    assert rows[0]["revoked"] == 1


def test_an_expired_replica_row_does_not_authenticate(services, service_databases):
    """Review Focus 5: an expired replica row is not a valid session."""
    token = "expired-token"
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with sqlite3.connect(service_databases["registrations"]) as connection:
        connection.execute(
            """
            INSERT INTO session_replica
                (token_hash, user_id, role, username, expires_at, revoked)
            VALUES (?, 1, 'client', 'stale', ?, 0)
            """,
            (hash_session_token(token), expired),
        )

    response = services["registrations"].get(
        "/api/v1/registrations", headers=bearer_headers(token)
    )
    assert response.status_code == 401
