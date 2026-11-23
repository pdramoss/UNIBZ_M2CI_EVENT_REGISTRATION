"""The registrations service: ownership, capacity and client-only access."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from fastapi.testclient import TestClient

from tests.unit.conftest import (
    DeferredBroker,
    ServiceRouter,
    bearer_headers,
    build_service_app,
    create_user,
    login,
)


def test_localized_authentication_error_preserves_status_and_headers(
    api: ServiceRouter,
):
    response = api.get(
        "/api/v1/registrations", headers={"Accept-Language": "es"}
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "detail": "Se requiere autenticación con un token Bearer"
    }


def test_registration_rejects_missing_event(api: ServiceRouter):
    create_user(api)
    client_headers = bearer_headers(login(api, "alex", "test-password"))
    response = api.post(
        "/api/v1/registrations",
        json={"date": "2026-11-11", "event_id": 404},
        headers=client_headers,
    )
    assert response.status_code == 404


def test_registration_crud_requires_client_and_enforces_ownership(api: ServiceRouter):
    first_user = create_user(api, "alex")
    second_user = create_user(api, "sam")
    first_client_headers = bearer_headers(login(api, "alex", "test-password"))
    second_client_headers = bearer_headers(login(api, "sam", "test-password"))
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event = api.post(
        "/api/v1/events",
        json={
            "name": "Meetup",
            "date": "2026-12-01",
            "description": "Community meetup",
            "capacity": 10,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()

    unauthenticated = api.get("/api/v1/registrations")
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["www-authenticate"] == "Bearer"
    invalid_password = api.get(
        "/api/v1/registrations", headers=bearer_headers("invalid-token")
    )
    assert invalid_password.status_code == 401

    registration_response = api.post(
        "/api/v1/registrations",
        json={"date": "2026-11-11", "event_id": event["id"]},
        headers=first_client_headers,
    )
    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["user_id"] == first_user["id"]

    for method, url, kwargs in (
        ("get", "/api/v1/registrations", {}),
        ("get", f"/api/v1/registrations/{registration['id']}", {}),
        (
            "patch",
            f"/api/v1/registrations/{registration['id']}",
            {"json": {"date": "2026-11-12"}},
        ),
        ("delete", f"/api/v1/registrations/{registration['id']}", {}),
    ):
        response = getattr(api, method)(
            url, headers=second_client_headers, **kwargs
        )
        if method == "get" and url.endswith("/registrations"):
            assert response.status_code == 200
            assert response.json() == []
        else:
            assert response.status_code == 404

    assert api.get(
        "/api/v1/registrations", headers=first_client_headers
    ).json() == [registration]
    changed_owner = api.patch(
        f"/api/v1/registrations/{registration['id']}",
        json={"user_id": second_user["id"]},
        headers=first_client_headers,
    )
    assert changed_owner.status_code == 422
    assert api.get(
        f"/api/v1/registrations/{registration['id']}",
        headers=first_client_headers,
    ).json() == registration


def test_deleting_a_user_deletes_their_registrations(
    api: ServiceRouter, service_databases
):
    """The users-to-registrations cascade is now a message.

    The two tables are in different databases, so nothing deletes these rows
    unless the UserDeleted consumer does.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = api.post(
        "/api/v1/events",
        json={
            "name": "Outlives its client",
            "date": "2026-12-11",
            "description": "The client is deleted while registered",
            "capacity": 4,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]

    user = create_user(api, "deleted-client")
    client_headers = bearer_headers(login(api, "deleted-client", "test-password"))
    created = api.post(
        "/api/v1/registrations",
        json={"date": "2026-12-01", "event_id": event_id},
        headers=client_headers,
    )
    assert created.status_code == 201, created.text

    assert (
        api.delete(f"/api/v1/users/{user['id']}", headers=admin_headers).status_code
        == 204
    )

    with sqlite3.connect(service_databases["registrations"]) as connection:
        remaining = connection.execute(
            "SELECT COUNT(*) FROM registrations WHERE user_id = ?", (user["id"],)
        ).fetchone()[0]
    assert remaining == 0


def test_registration_is_rejected_when_the_event_is_full(api: ServiceRouter):
    """Review Focus 4: the invariant this whole design is shaped around.

    Capacity and the registration rows are both in the registrations database,
    so the check is still one BEGIN IMMEDIATE transaction over one file and the
    event cannot be oversold.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = api.post(
        "/api/v1/events",
        json={
            "name": "One seat",
            "date": "2026-12-12",
            "description": "Exactly one client fits",
            "capacity": 1,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]

    create_user(api, "first-in")
    create_user(api, "second-in")
    first = api.post(
        "/api/v1/registrations",
        json={"date": "2026-12-01", "event_id": event_id},
        headers=bearer_headers(login(api, "first-in", "test-password")),
    )
    assert first.status_code == 201, first.text

    second = api.post(
        "/api/v1/registrations",
        json={"date": "2026-12-01", "event_id": event_id},
        headers=bearer_headers(login(api, "second-in", "test-password")),
    )
    assert second.status_code == 409, second.text


def test_registering_for_a_just_created_event_succeeds_via_retry(
    service_databases, monkeypatch
):
    """The create-path race: the event exists before its replica does."""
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
        admin_headers = bearer_headers(
            login(router, "test-admin", "test-admin-password")
        )
        event_id = router.post(
            "/api/v1/events",
            json={
                "name": "Just created",
                "date": "2026-12-13",
                "description": "Registered for before its replica arrives",
                "capacity": 2,
                "place": "Bolzano",
            },
            headers=admin_headers,
        ).json()["id"]

        create_user(router, "eager")
        response = router.post(
            "/api/v1/registrations",
            json={"date": "2026-12-01", "event_id": event_id},
            headers=bearer_headers(login(router, "eager", "test-password")),
        )
        assert response.status_code == 201, response.text
        deferred.settle()


def test_capacity_change_before_event_created_upserts_the_whole_row(
    services, broker, service_databases
):
    """Review Focus 3: a message for an aggregate the consumer has never seen.

    At-least-once delivery does not promise order. An EventCapacityChanged that
    overtakes its EventCreated must leave a usable row, not a half-written one
    that then fails every capacity check.
    """
    broker.publish(
        {
            "message_id": "m1",
            "type": "EventCapacityChanged",
            "aggregate_id": "4242",
            "version": 2,
            "occurred_at": "2026-11-28T00:00:00+00:00",
            "payload": {"id": 4242, "capacity": 7},
        }
    )

    with sqlite3.connect(service_databases["registrations"]) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM event_replica WHERE id = 4242"
        ).fetchone()
    assert row is not None, "the capacity change left no row at all"
    assert row["capacity"] == 7
    assert row["version"] == 2


def test_two_clients_racing_for_the_last_seat_produce_one_registration(
    api: ServiceRouter,
):
    """Review Focus 4, concurrently: the event still cannot be oversold.

    This is the property Approach B was chosen to keep. Both halves of the rule
    -- the capacity and the count -- are in this one database, so BEGIN IMMEDIATE
    serialises the two attempts and exactly one of them wins.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = api.post(
        "/api/v1/events",
        json={
            "name": "Last seat",
            "date": "2026-12-14",
            "description": "Two clients want the only remaining place",
            "capacity": 1,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]

    headers = []
    for username in ("racer-one", "racer-two"):
        create_user(api, username)
        headers.append(bearer_headers(login(api, username, "test-password")))

    def register(client_headers) -> int:
        return api.post(
            "/api/v1/registrations",
            json={"date": "2026-12-01", "event_id": event_id},
            headers=client_headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(register, headers))

    assert statuses == [201, 409], statuses
