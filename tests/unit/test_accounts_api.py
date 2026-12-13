"""The accounts service: authentication, sessions and account records."""

import sqlite3

from contextlib import ExitStack

from fastapi.testclient import TestClient

from common.messaging import InProcessBroker
from common.replication import SESSION_REPLICA_SERVICES
from common.security import hash_session_token
from tests.unit.conftest import (
    build_service_app,
    ServiceRouter,
    bearer_headers,
    create_user,
    login,
)


def test_user_crud_hides_password(api: ServiceRouter, service_databases):
    user = create_user(api)
    user_id = user["id"]
    # Reading or changing a user record needs the owner or an administrator.
    admin = bearer_headers(login(api, "test-admin", "test-admin-password"))

    assert "password" not in user
    with sqlite3.connect(service_databases["accounts"]) as connection:
        password_hash = connection.execute(
            "SELECT password_hash FROM users WHERE id = ?", (user_id,)
        ).fetchone()[0]
    assert password_hash.startswith("pbkdf2_sha256$")
    assert password_hash != "test-password"
    assert api.get(f"/api/v1/users/{user_id}", headers=admin).json() == user
    assert api.get("/api/v1/users", headers=admin).json() == [user]

    updated = api.patch(
        f"/api/v1/users/{user_id}", json={"age": 31}, headers=admin
    )
    assert updated.status_code == 200
    assert updated.json()["age"] == 31

    duplicate = api.post(
        "/api/v1/users",
        json={
            "name": "Another Alex",
            "password": "test-password",
            "email": "alex@example.com",
            "age": 25,
            "username": "another",
        },
    )
    assert duplicate.status_code == 409

    assert api.delete(f"/api/v1/users/{user_id}", headers=admin).status_code == 204
    assert api.get(f"/api/v1/users/{user_id}", headers=admin).status_code == 404


def test_login_persists_only_token_hash_and_logout_revokes_session(
    api: ServiceRouter, service_databases
):
    create_user(api)
    response = api.post(
        "/api/v1/auth/login",
        json={"username": "alex", "password": "test-password"},
    )

    assert response.status_code == 200
    login_result = response.json()
    token = login_result["access_token"]
    assert login_result["token_type"] == "bearer"
    assert login_result["expires_in"] == 24 * 60 * 60
    assert login_result["role"] == "client"
    assert api.get(
        "/api/v1/registrations", headers=bearer_headers(token)
    ).status_code == 200

    with sqlite3.connect(service_databases["accounts"]) as connection:
        stored_token_hash = connection.execute(
            "SELECT token_hash FROM auth_sessions"
        ).fetchone()[0]
    assert stored_token_hash == hash_session_token(token)
    assert stored_token_hash != token

    logout_response = api.post(
        "/api/v1/auth/logout", headers=bearer_headers(token)
    )
    assert logout_response.status_code == 204
    assert api.get(
        "/api/v1/registrations", headers=bearer_headers(token)
    ).status_code == 401


def test_expired_session_is_rejected(api: ServiceRouter, service_databases):
    create_user(api)
    token = login(api, "alex", "test-password")
    # expires_at is replicated once, when the session is issued, and never
    # changed afterwards -- so in production both copies pass the same instant
    # together. Winding the clock forward means winding it forward for both.
    for service, table in (
        ("accounts", "auth_sessions"),
        ("events", "session_replica"),
        ("registrations", "session_replica"),
    ):
        with sqlite3.connect(service_databases[service]) as connection:
            connection.execute(
                f"UPDATE {table} SET expires_at = ?",
                ("2000-01-01T00:00:00+00:00",),
            )

    assert (
        api.get("/api/v1/registrations", headers=bearer_headers(token)).status_code
        == 401
    )
    assert (
        api.get("/api/v1/users/me", headers=bearer_headers(token)).status_code == 401
    )


def test_validation_error_answers_in_the_same_shape_as_every_other_error(
    api: ServiceRouter,
):
    """A schema failure carries a localized sentence, like a 404 or a 409.

    FastAPI's own handler sets ``detail`` to a *list* of error objects, which
    made ``detail`` polymorphic -- a string for every deliberate error, a list
    here -- so a client had to branch on its type, and a Spanish client got
    Spanish 404s but English validation text.

    ``detail`` is now always the localized sentence and the per-field list moved
    to ``errors``. Those entries keep Pydantic's English ``msg``: translating
    them would mean mapping every validation type, which this does not attempt,
    so the English text is asserted deliberately rather than left unexamined.
    """
    default_response = api.post("/api/v1/users", json={})
    spanish_response = api.post(
        "/api/v1/users", json={}, headers={"Accept-Language": "es"}
    )

    assert default_response.status_code == 422
    assert spanish_response.status_code == 422

    # Same shape as a 404: detail is a string, and it is localized.
    assert default_response.json()["detail"] == "Some of the details need correcting"
    assert (
        spanish_response.json()["detail"]
        == "Algunos de los datos necesitan corrección"
    )

    # The per-field list is where a form reads from, and is identical in both:
    # the field-level text is Pydantic's and stays English on purpose.
    errors = default_response.json()["errors"]
    assert isinstance(errors, list) and errors
    assert errors == spanish_response.json()["errors"]
    assert {tuple(item["loc"]) for item in errors} >= {("body", "username")}
    assert all(isinstance(item["msg"], str) for item in errors)

    # A deliberate error carries no "errors" key, so the two are told apart by
    # presence rather than by inspecting the type of "detail".
    not_found = api.get("/api/v1/events/999999")
    assert not_found.status_code == 404
    assert isinstance(not_found.json()["detail"], str)
    assert "errors" not in not_found.json()


def test_administrator_can_create_clients_and_administrators(
    api: ServiceRouter, monkeypatch
):
    bootstrap_headers = bearer_headers(
        login(api, "test-admin", "test-admin-password")
    )
    client_payload = {
        "name": "Client One",
        "password": "client-password",
        "email": "client-one@example.com",
        "age": 28,
        "username": "client-one",
    }
    administrator_payload = {
        "name": "Admin One",
        "password": "administrator-password",
        "email": "admin-one@example.com",
        "age": 35,
        "username": "admin-one",
    }

    assert api.post("/api/v1/clients", json=client_payload).status_code == 401
    assert (
        api.post("/api/v1/administrators", json=administrator_payload).status_code
        == 401
    )

    created_client = api.post(
        "/api/v1/clients",
        json=client_payload,
        headers=bootstrap_headers,
    )
    assert created_client.status_code == 201
    assert created_client.json()["role"] == "client"

    created_administrator = api.post(
        "/api/v1/administrators",
        json=administrator_payload,
        headers=bootstrap_headers,
    )
    assert created_administrator.status_code == 201
    admin = created_administrator.json()
    assert admin["role"] == "administrator"

    forbidden_client = api.post(
        "/api/v1/administrators",
        json={**administrator_payload, "username": "other-admin"},
        headers=bearer_headers(login(api, "client-one", "client-password")),
    )
    assert forbidden_client.status_code == 403
    database_admin_headers = bearer_headers(
        login(api, "admin-one", "administrator-password")
    )

    managed_client_payload = {
        **client_payload,
        "email": "managed-client@example.com",
        "username": "managed-client",
    }
    managed_client = api.post(
        "/api/v1/clients",
        json=managed_client_payload,
        headers=database_admin_headers,
    )
    assert managed_client.status_code == 201

    next_admin_payload = {
        **administrator_payload,
        "email": "admin-two@example.com",
        "username": "admin-two",
    }
    next_admin = api.post(
        "/api/v1/administrators",
        json=next_admin_payload,
        headers=database_admin_headers,
    )
    assert next_admin.status_code == 201

    created_event = api.post(
        "/api/v1/events",
        json={
            "name": "Admin-managed event",
            "date": "2026-12-01",
            "description": "Created by a persisted admin",
            "capacity": 10,
            "place": "Bolzano",
        },
        headers=database_admin_headers,
    )
    assert created_event.status_code == 201

    client_registrations = api.get(
        "/api/v1/registrations",
        headers=bearer_headers(login(api, "managed-client", "client-password")),
    )
    assert client_registrations.status_code == 200
    assert client_registrations.json() == []

    assert api.get(
        f"/api/v1/users/{admin['id']}", headers=database_admin_headers
    ).status_code == 404
    assert api.delete(
        f"/api/v1/users/{admin['id']}", headers=database_admin_headers
    ).status_code == 404
    assert [
        user["role"]
        for user in api.get(
            "/api/v1/users", headers=database_admin_headers
        ).json()
    ] == ["client", "client"]

    monkeypatch.delenv("ADMIN_USERNAME")
    monkeypatch.delenv("ADMIN_PASSWORD")
    database_admin_client = api.post(
        "/api/v1/clients",
        json={
            **client_payload,
            "email": "database-admin-client@example.com",
            "username": "database-admin-client",
        },
        headers=bearer_headers(login(api, "admin-one", "administrator-password")),
    )
    assert database_admin_client.status_code == 201


def test_user_persists_across_api_restart(service_environment):
    # The record has to outlive the process that wrote it: the database is a
    # volume, not the container's filesystem.
    payload = {
        "name": "Alex",
        "password": "test-password",
        "email": "persistent@example.com",
        "age": 30,
        "username": "persistent",
    }

    with TestClient(build_service_app("accounts", service_environment)) as initial_client:
        created = initial_client.post("/api/v1/users", json=payload)
        assert created.status_code == 201
        user = created.json()

    with TestClient(build_service_app("accounts", service_environment)) as restarted_client:
        # The account can still authenticate after the restart, and reads itself
        # through the token rather than a remembered id.
        restarted = ServiceRouter({"accounts": restarted_client})
        token = login(restarted, "persistent", "test-password")
        response = restarted_client.get(
            "/api/v1/users/me", headers=bearer_headers(token)
        )

    assert response.status_code == 200
    assert response.json() == user


def test_users_me_reads_the_account_behind_the_token(api: ServiceRouter):
    user = create_user(api)
    headers = bearer_headers(login(api, "alex", "test-password"))

    response = api.get("/api/v1/users/me", headers=headers)

    assert response.status_code == 200
    assert response.json() == user
    assert "password" not in response.json()
    # "me" must not be swallowed by /users/{user_id}, which cannot parse it.
    assert api.get("/api/v1/users/me").status_code == 401


def test_users_me_updates_without_knowing_the_id(api: ServiceRouter):
    create_user(api)
    headers = bearer_headers(login(api, "alex", "test-password"))

    renamed = api.patch(
        "/api/v1/users/me", json={"name": "Alexandra"}, headers=headers
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Alexandra"

    changed = api.patch(
        "/api/v1/users/me", json={"password": "a-new-password"}, headers=headers
    )
    assert changed.status_code == 200
    assert login(api, "alex", "a-new-password")

    # UserPatch has no role field and APIModel forbids extras, so a client
    # cannot promote itself through its own profile.
    escalation = api.patch(
        "/api/v1/users/me", json={"role": "administrator"}, headers=headers
    )
    assert escalation.status_code == 422
    assert api.get("/api/v1/users/me", headers=headers).json()["role"] == "client"


def test_a_client_reaches_only_its_own_record(api: ServiceRouter):
    mine = create_user(api, "mine")
    theirs = create_user(api, "theirs")
    headers = bearer_headers(login(api, "mine", "test-password"))

    assert api.get(f"/api/v1/users/{mine['id']}", headers=headers).status_code == 200
    assert api.get(f"/api/v1/users/{theirs['id']}", headers=headers).status_code == 403
    assert (
        api.patch(
            f"/api/v1/users/{theirs['id']}", json={"age": 1}, headers=headers
        ).status_code
        == 403
    )
    assert (
        api.delete(f"/api/v1/users/{theirs['id']}", headers=headers).status_code == 403
    )
    assert api.get(f"/api/v1/users/{theirs['id']}", headers=headers).status_code == 403

    # An administrator may reach any of them.
    admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
    assert api.get(f"/api/v1/users/{theirs['id']}", headers=admin).status_code == 200


def test_the_client_directory_is_not_public(api: ServiceRouter):
    create_user(api)

    assert api.get("/api/v1/users").status_code == 401
    assert (
        api.get(
            "/api/v1/users",
            headers=bearer_headers(login(api, "alex", "test-password")),
        ).status_code
        == 403
    )
    assert (
        api.get(
            "/api/v1/users",
            headers=bearer_headers(login(api, "test-admin", "test-admin-password")),
        ).status_code
        == 200
    )
    # Signing up stays open; it is how a client gets an account at all.
    assert api.post(
        "/api/v1/users",
        json={
            "name": "Walk In",
            "password": "test-password",
            "email": "walkin@example.com",
            "age": 22,
            "username": "walkin",
        },
    ).status_code == 201


def test_the_bootstrap_administrator_has_no_profile(api: ServiceRouter):
    # It authenticates from environment variables and has no users row, so there
    # is nothing for users/me to return.
    headers = bearer_headers(login(api, "test-admin", "test-admin-password"))

    response = api.get("/api/v1/users/me", headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Account not found"}
    assert api.patch(
        "/api/v1/users/me", json={"name": "Nope"}, headers=headers
    ).status_code == 404


class UnacknowledgedBroker(InProcessBroker):
    """A broker that accepts nothing: stands in for RabbitMQ being unreachable."""

    def publish(self, envelope: dict) -> None:
        return None

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        return False


def test_logout_returns_204_only_after_both_consumers_applied(
    api: ServiceRouter, service_databases
):
    create_user(api, "logout-user")
    token = login(api, "logout-user", "test-password")
    token_hash = hash_session_token(token)

    assert api.post("/api/v1/auth/logout", headers=bearer_headers(token)).status_code == 204

    # 204 is a promise that the revocation has landed everywhere, not that it
    # was queued: every replica must already carry the tombstone. Driven by the
    # same constant logout waits on, so a new session-replica service is covered
    # here the moment it is named there.
    for service in SESSION_REPLICA_SERVICES:
        with sqlite3.connect(service_databases[service]) as connection:
            revoked = connection.execute(
                "SELECT revoked FROM session_replica WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        assert revoked is not None and revoked[0] == 1, service


def test_logout_returns_503_when_the_broker_does_not_acknowledge(
    service_databases, monkeypatch
):
    """A logout it cannot confirm must not be reported as done.

    The session has to survive, so the client can retry; reporting 204 here
    would be the security regression the design exists to avoid.
    """
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(
                        name, service_databases[name], broker=UnacknowledgedBroker()
                    )
                )
            )
            for name in ("accounts", "events", "registrations")
        }
        router = ServiceRouter(clients)
        create_user(router, "stranded")
        token = login(router, "stranded", "test-password")

        response = clients["accounts"].post(
            "/api/v1/auth/logout", headers=bearer_headers(token)
        )
        assert response.status_code == 503, response.text

        # Still logged in: nothing was deleted and nothing was published.
        assert (
            clients["accounts"]
            .get("/api/v1/users/me", headers=bearer_headers(token))
            .status_code
            == 200
        )
        with sqlite3.connect(service_databases["accounts"]) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM outbox WHERE type = 'SessionRevoked'"
            ).fetchone()[0] == 0


def test_deleting_a_user_revokes_their_sessions_everywhere(
    api: ServiceRouter, service_databases
):
    """A deleted user's token must not outlive them in the other services.

    Inside accounts the foreign key cascade still takes the session rows, but
    that cascade stops at the database boundary -- so without an explicit
    SessionRevoked per session the token would keep working in events and
    registrations for the rest of its 24 hours.
    """
    user = create_user(api, "doomed")
    token = login(api, "doomed", "test-password")
    headers = bearer_headers(token)
    assert api.get("/api/v1/registrations", headers=headers).status_code == 200

    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    assert (
        api.delete(f"/api/v1/users/{user['id']}", headers=admin_headers).status_code
        == 204
    )

    assert api.get("/api/v1/registrations", headers=headers).status_code == 401
    assert api.get("/api/v1/events", headers=headers).status_code == 200  # public

    for service in SESSION_REPLICA_SERVICES:
        with sqlite3.connect(service_databases[service]) as connection:
            revoked = connection.execute(
                "SELECT revoked FROM session_replica WHERE token_hash = ?",
                (hash_session_token(token),),
            ).fetchone()
        assert revoked is not None and revoked[0] == 1, service


def test_session_replica_services_matches_the_awaited_count(tmp_path):
    """Every service that honours a token must be one logout waits for.

    SESSION_CONSUMER_COUNT is how many acknowledgements logout collects before
    answering 204. Nothing else checks it, and the direction that matters fails
    silently: set it to 1 and the whole suite still passes, because the
    in-process broker answers ``len(handlers) >= consumer_count`` and runs every
    handler regardless of the count. A fourth service resolving tokens would
    then make logout report a revocation that had not reached it.

    So this discovers the services from the source tree rather than from a list
    a new service could be left out of: any ``services/<name>/consumers.py``
    that subscribes to SessionRevoked has to be named in
    SESSION_REPLICA_SERVICES, and naming it there is what raises the count.
    """
    import importlib
    from pathlib import Path

    from common.replication import SESSION_CONSUMER_COUNT, SESSION_REPLICA_SERVICES

    services_directory = Path(__file__).parents[2] / "services"
    discovered = sorted(
        path.name
        for path in services_directory.iterdir()
        if (path / "main.py").is_file()
    )
    assert discovered, "no services were discovered; the layout must have moved"

    registering = set()
    for name in discovered:
        try:
            consumers = importlib.import_module(f"services.{name}.consumers")
        except ModuleNotFoundError:
            # A service with no consumers keeps no replica of anything.
            continue
        broker = InProcessBroker()
        consumers.register(broker, str(tmp_path / f"{name}.sqlite3"))
        if broker._handlers.get("SessionRevoked"):
            registering.add(name)

    assert registering == set(SESSION_REPLICA_SERVICES), (
        "the services subscribing to SessionRevoked are not the ones logout "
        f"waits for: subscribing={sorted(registering)}, "
        f"awaited={sorted(SESSION_REPLICA_SERVICES)}"
    )
    assert SESSION_CONSUMER_COUNT == len(registering)
