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


def test_an_unknown_event_id_is_answered_as_not_yet_answerable(api: ServiceRouter):
    """An id with no replica row gets 503, not 404, and this is deliberate.

    This service may not ask ``events`` anything, so a missing ``event_replica``
    row has two possible causes it cannot tell apart: an id that never existed,
    and one whose EventCreated has not arrived. It used to claim the first.

    That was wrong whenever the consumer lagged past the retry budget -- the API
    answered "Event not found" for an event it was serving in the catalogue at
    the same moment, with a status code telling the client not to retry. The
    cost of being honest is this: a genuinely wrong id now also gets 503, since
    from here the two are the same observation.
    """
    create_user(api)
    client_headers = bearer_headers(login(api, "alex", "test-password"))
    response = api.post(
        "/api/v1/registrations",
        json={"event_id": 404},
        headers=client_headers,
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert "retry" in response.json()["detail"].lower()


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
        json={"event_id": event["id"]},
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
            {"json": {"event_id": event["id"]}},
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
        json={"event_id": event_id},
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
        json={"event_id": event_id},
        headers=bearer_headers(login(api, "first-in", "test-password")),
    )
    assert first.status_code == 201, first.text

    second = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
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
            json={"event_id": event_id},
            headers=bearer_headers(login(router, "eager", "test-password")),
        )
        assert response.status_code == 201, response.text
        deferred.settle()


def test_capacity_change_before_event_created_upserts_the_whole_row(
    services, broker, service_databases
):
    """Review Focus 3: a message for an aggregate the consumer has never seen.

    At-least-once delivery does not promise order. An EventChanged that
    overtakes its EventCreated must leave a usable row, not a half-written one
    that then fails every capacity check.
    """
    broker.publish(
        {
            "message_id": "m1",
            "type": "EventChanged",
            "aggregate_id": "4242",
            "version": 2,
            "occurred_at": "2026-11-28T00:00:00+00:00",
            "payload": {"id": 4242, "capacity": 7, "date": "2026-12-01"},
        }
    )

    with sqlite3.connect(service_databases["registrations"]) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM event_replica WHERE id = 4242"
        ).fetchone()
    assert row is not None, "the change left no row at all"
    assert row["capacity"] == 7
    assert row["version"] == 2
    # The date comes over with it: without one the row would be treated as not
    # yet arrived, and every registration for the event would 404.
    assert row["date"] == "2026-12-01"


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
            json={"event_id": event_id},
            headers=client_headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(register, headers))

    assert statuses == [201, 409], statuses


def test_migration_moves_the_date_from_the_registration_to_the_event_replica(
    tmp_path,
):
    """The date moves onto the replica, seeded by the column it replaces.

    A registration used to carry its own copy of its event's date, written by
    the interface. The copy is gone and the date is projected from
    ``event_replica`` instead, so an existing database needs that column filled
    before the old one is dropped -- and the old column is exactly where the
    value comes from, since every registration held its own event's date.
    """
    from common.database import initialize_database
    from services.registrations.schema import SCHEMA, migrate

    database = tmp_path / "legacy-registrations.sqlite3"
    legacy = sqlite3.connect(database)
    try:
        legacy.executescript(
            """
            CREATE TABLE registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                event_id INTEGER NOT NULL
            );
            CREATE TABLE event_replica (
                id INTEGER PRIMARY KEY,
                capacity INTEGER NOT NULL CHECK (capacity >= 0),
                version INTEGER NOT NULL DEFAULT 0,
                deleted INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        legacy.executemany(
            "INSERT INTO registrations (date, user_id, event_id) VALUES (?, ?, ?)",
            [("2026-12-01", 3, 4), ("2026-12-01", 5, 4), ("2027-01-15", 3, 7)],
        )
        legacy.executemany(
            "INSERT INTO event_replica (id, capacity, version) VALUES (?, ?, ?)",
            [(4, 10, 1), (7, 20, 1), (9, 5, 1)],
        )
        legacy.commit()
    finally:
        legacy.close()

    initialize_database(str(database), SCHEMA, migrate)

    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(registrations)")
        }
        assert "date" not in columns, "the registration's own date column survived"

        dates = {
            row["id"]: row["date"]
            for row in connection.execute("SELECT id, date FROM event_replica")
        }
        # Each event took the date its own registrations carried.
        assert dates[4] == "2026-12-01"
        assert dates[7] == "2027-01-15"
        # Event 9 had no registrations, so nothing could seed it. A dateless
        # replica row counts as not yet arrived rather than as a usable event,
        # which is why _event_capacity filters on date IS NOT NULL.
        assert dates[9] is None

        # The rows themselves survived the column drop.
        assert connection.execute("SELECT COUNT(*) FROM registrations").fetchone()[0] == 3
    finally:
        connection.close()

    # Idempotent: running it again over the migrated database changes nothing.
    initialize_database(str(database), SCHEMA, migrate)
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        assert connection.execute("SELECT COUNT(*) FROM registrations").fetchone()[0] == 3
        assert (
            connection.execute(
                "SELECT date FROM event_replica WHERE id = 4"
            ).fetchone()["date"]
            == "2026-12-01"
        )
    finally:
        connection.close()


def test_a_lagging_replica_is_retryable_while_a_deleted_event_is_not(
    service_databases, monkeypatch
):
    """The failure the 404 used to hide, and the one case it was right about.

    When the consumer runs slower than the retry budget (5 x 50ms), the API was
    answering "Event not found" for an event it was serving in its own catalogue
    at that moment -- indistinguishable from a wrong id, and with a status that
    tells the client not to retry. ``DeferredBroker`` reopens that window; the
    unit suite's synchronous drain closes it, which is why nothing caught this.

    A tombstoned replica row is the opposite case: that *is* knowledge this
    service holds, so it stays a 404 and must not become retryable.
    """
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    deferred = DeferredBroker(delay_seconds=0.01)

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(name, service_databases[name], broker=deferred)
                )
            )
            for name in ("accounts", "events", "registrations")
        }
        api = ServiceRouter(clients)
        admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
        create_user(api, "patient")
        client = bearer_headers(login(api, "patient", "test-password"))
        deferred.settle()

        # The consumer now falls behind: a broker backlog, a restarting
        # container, a cold start -- anything slower than 250ms.
        deferred.delay_seconds = 5.0
        event_id = api.post(
            "/api/v1/events",
            json={
                "name": "Faster than its replica",
                "date": "2026-12-01",
                "description": "Created, catalogued, not yet replicated",
                "capacity": 50,
                "place": "Bolzano",
            },
            headers=admin,
        ).json()["id"]

        # The event provably exists: the same API is serving it.
        assert api.get(f"/api/v1/events/{event_id}").status_code == 200
        assert event_id in [e["id"] for e in api.get("/api/v1/events").json()]

        lagging = api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        )
        assert lagging.status_code == 503, lagging.text
        assert lagging.headers["retry-after"] == "1"

        # And the advice is true: the identical request succeeds once it lands.
        deferred.settle()
        accepted = api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        )
        assert accepted.status_code == 201, accepted.text

        # A deleted event is knowledge, so it stays a non-retryable 404.
        deferred.delay_seconds = 0.01
        assert (
            api.delete(f"/api/v1/events/{event_id}", headers=admin).status_code == 204
        )
        deferred.settle()
        gone = api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        )
        assert gone.status_code == 404, gone.text
        assert "retry-after" not in gone.headers
