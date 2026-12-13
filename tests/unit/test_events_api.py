"""The events service: the catalogue, its authorization and its seat counts."""

from datetime import date

from tests.unit.conftest import ServiceRouter, bearer_headers, create_user, login


def test_event_writes_require_administrator(api: ServiceRouter, monkeypatch):
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_payload = {
        "name": "Private meetup",
        "date": "2026-12-01",
        "description": "Admin-only creation",
        "capacity": 10,
        "place": "Bolzano",
    }

    unauthorized = api.post("/api/v1/events", json=event_payload)
    assert unauthorized.status_code == 401
    assert unauthorized.headers["www-authenticate"] == "Bearer"

    invalid_credentials = api.post(
        "/api/v1/auth/login",
        json={"username": "wrong-admin", "password": "wrong-password"},
    )
    assert invalid_credentials.status_code == 401

    created = api.post(
        "/api/v1/events",
        json=event_payload,
        headers=admin_headers,
    )
    assert created.status_code == 201
    event_id = created.json()["id"]

    unauthorized_update = api.patch(
        f"/api/v1/events/{event_id}", json={"name": "Changed"}
    )
    assert unauthorized_update.status_code == 401
    unauthorized_delete = api.delete(f"/api/v1/events/{event_id}")
    assert unauthorized_delete.status_code == 401

    monkeypatch.delenv("ADMIN_USERNAME")
    monkeypatch.delenv("ADMIN_PASSWORD")
    unavailable_admin = api.post("/api/v1/events", json=event_payload)
    assert unavailable_admin.status_code == 401
    bootstrap_session_still_valid = api.post(
        "/api/v1/events", json=event_payload, headers=admin_headers
    )
    assert bootstrap_session_still_valid.status_code == 201


def test_event_and_registration_crud_enforces_capacity(api: ServiceRouter):
    user = create_user(api)
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    client_headers = bearer_headers(login(api, "alex", "test-password"))
    event_response = api.post(
        "/api/v1/events",
        json={
            "name": "Meetup",
            "date": "2026-12-01",
            "description": "Community meetup",
            "capacity": 1,
            "place": "Bolzano",
        },
        headers=admin_headers,
    )
    assert event_response.status_code == 201
    event = event_response.json()
    event_id = event["id"]
    assert event["date"] == date(2026, 12, 1).isoformat()
    assert api.get(f"/api/v1/events/{event_id}").json() == event
    assert api.get("/api/v1/events").json() == [event]

    updated_event = api.patch(
        f"/api/v1/events/{event_id}",
        json={"place": "Merano"},
        headers=admin_headers,
    )
    assert updated_event.status_code == 200
    assert updated_event.json()["place"] == "Merano"

    registration_response = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=client_headers,
    )
    assert registration_response.status_code == 201
    registration = registration_response.json()
    assert registration["user_id"] == user["id"]
    assert registration["event_id"] == event_id
    assert (
        api.get(
            f"/api/v1/registrations/{registration['id']}",
            headers=client_headers,
        ).json()
        == registration
    )
    assert api.get(
        "/api/v1/registrations", headers=client_headers
    ).json() == [registration]

    create_user(api, "sam")
    second_client_headers = bearer_headers(login(api, "sam", "test-password"))
    full_event = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=second_client_headers,
    )
    assert full_event.status_code == 409

    # A registration's date is its event's, so a client cannot set one. The
    # models forbid unknown fields, which is what makes this a 422 rather than
    # a silently ignored key.
    forged_date = api.patch(
        f"/api/v1/registrations/{registration['id']}",
        json={"date": "2026-11-13"},
        headers=client_headers,
    )
    assert forged_date.status_code == 422

    # The event's own date is still the administrator's to change, and the
    # registration follows it rather than keeping the date it was made on.
    assert api.patch(
        f"/api/v1/events/{event_id}",
        json={"date": "2026-11-13"},
        headers=admin_headers,
    ).status_code == 200
    assert api.get(
        f"/api/v1/registrations/{registration['id']}", headers=client_headers
    ).json()["date"] == "2026-11-13"

    # Lowering capacity below the current registration count is accepted: this
    # service holds only the lagging replicated count, so it is in no position
    # to judge. registrations is the sole gate.
    reduce_capacity = api.patch(
        f"/api/v1/events/{event_id}",
        json={"capacity": 0},
        headers=admin_headers,
    )
    assert reduce_capacity.status_code == 200, reduce_capacity.text
    assert reduce_capacity.json()["capacity"] == 0

    assert (
        api.delete(
            f"/api/v1/registrations/{registration['id']}",
            headers=client_headers,
        ).status_code
        == 204
    )
    assert (
        api.get(
            f"/api/v1/registrations/{registration['id']}",
            headers=client_headers,
        ).status_code
        == 404
    )


def test_event_reports_available_seats(api: ServiceRouter):
    create_user(api, "alex")
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    client_headers = bearer_headers(login(api, "alex", "test-password"))
    event = api.post(
        "/api/v1/events",
        json={
            "name": "Workshop",
            "date": "2026-12-01",
            "description": "Two seats only",
            "capacity": 2,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()
    assert event["capacity"] == 2
    assert event["available_seats"] == 2

    registration = api.post(
        "/api/v1/registrations",
        json={"event_id": event["id"]},
        headers=client_headers,
    )
    assert registration.status_code == 201

    detail = api.get(f"/api/v1/events/{event['id']}").json()
    assert detail["capacity"] == 2
    assert detail["available_seats"] == 1
    assert api.get("/api/v1/events").json()[0]["available_seats"] == 1

    assert (
        api.delete(
            f"/api/v1/registrations/{registration.json()['id']}",
            headers=client_headers,
        ).status_code
        == 204
    )
    assert api.get(f"/api/v1/events/{event['id']}").json()["available_seats"] == 2


def test_deleting_an_event_deletes_its_registrations(api: ServiceRouter):
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = api.post(
        "/api/v1/events",
        json={
            "name": "Cascade",
            "date": "2026-12-05",
            "description": "Deleted while a registration still points at it",
            "capacity": 5,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]

    create_user(api, "cascade-client")
    client_headers = bearer_headers(login(api, "cascade-client", "test-password"))
    registration = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=client_headers,
    )
    assert registration.status_code == 201

    assert (
        api.delete(f"/api/v1/events/{event_id}", headers=admin_headers).status_code
        == 204
    )
    assert (
        api.get(
            f"/api/v1/registrations/{registration.json()['id']}",
            headers=client_headers,
        ).status_code
        == 404
    )


def _event(api: ServiceRouter, event_id: int) -> dict:
    response = api.get(f"/api/v1/events/{event_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _new_event(api: ServiceRouter, admin_headers, name: str, capacity: int) -> int:
    return api.post(
        "/api/v1/events",
        json={
            "name": name,
            "date": "2026-12-15",
            "description": f"{name}, for counting",
            "capacity": capacity,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]


def test_available_seats_falls_after_a_registration(api: ServiceRouter):
    """available_seats is now a replicated count, not a subquery.

    events holds no registrations table, so this number can only be right if
    the RegistrationCreated consumer maintained it.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = _new_event(api, admin_headers, "Counted", 3)
    assert _event(api, event_id)["available_seats"] == 3

    create_user(api, "counter")
    client_headers = bearer_headers(login(api, "counter", "test-password"))
    created = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=client_headers,
    )
    assert created.status_code == 201, created.text

    assert _event(api, event_id)["available_seats"] == 2

    assert (
        api.delete(
            f"/api/v1/registrations/{created.json()['id']}", headers=client_headers
        ).status_code
        == 204
    )
    assert _event(api, event_id)["available_seats"] == 3


def test_moving_a_registration_corrects_both_events_counts(api: ServiceRouter):
    """A move is a delete and a create, or one of the two counts drifts forever.

    RegistrationPatch accepts event_id, so a registration can change which event
    it points at. A single "moved" message would leave the old event short a
    seat for good.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    origin = _new_event(api, admin_headers, "Origin", 4)
    destination = _new_event(api, admin_headers, "Destination", 4)

    create_user(api, "mover")
    client_headers = bearer_headers(login(api, "mover", "test-password"))
    registration = api.post(
        "/api/v1/registrations",
        json={"event_id": origin},
        headers=client_headers,
    ).json()

    moved = api.patch(
        f"/api/v1/registrations/{registration['id']}",
        json={"event_id": destination},
        headers=client_headers,
    )
    assert moved.status_code == 200, moved.text

    assert _event(api, origin)["available_seats"] == 4
    assert _event(api, destination)["available_seats"] == 3


def test_a_redelivered_registration_message_does_not_double_count(
    api: ServiceRouter, broker
):
    """At-least-once delivery means this message can arrive twice.

    A counter is not idempotent by nature, so the consumer has to remember which
    messages it has already applied.
    """
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event_id = _new_event(api, admin_headers, "Redelivered", 5)

    envelope = {
        "message_id": "duplicated-once",
        "type": "RegistrationCreated",
        "aggregate_id": "9001",
        "version": 1,
        "occurred_at": "2026-11-28T00:00:00+00:00",
        "payload": {"id": 9001, "event_id": event_id},
    }
    broker.publish(envelope)
    broker.publish(envelope)

    assert _event(api, event_id)["available_seats"] == 4


def test_lowering_capacity_evicts_nobody_and_leaves_registrations_the_only_gate(
    api: ServiceRouter,
):
    """Capacity lowering is accepted here and enforced only by registrations.

    This service keeps a replicated, lagging count, so a check against it is
    unsound: a registration still in flight is invisible to it. The guard that
    used to live here returned 409 on the strength of that number, which made it
    the one path by which registrations could end up holding a capacity below
    its own COUNT(*). It is gone, so lowering always succeeds and the overshoot
    resolves by attrition -- nobody is evicted, and registrations keeps refusing
    new bookings until the count drops under the new limit.
    """
    create_user(api, "alex")
    create_user(api, "sam")
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    client_headers = bearer_headers(login(api, "alex", "test-password"))
    other_headers = bearer_headers(login(api, "sam", "test-password"))

    event_id = api.post(
        "/api/v1/events",
        json={
            "name": "Attrition",
            "date": "2026-12-01",
            "description": "One seat, then none",
            "capacity": 1,
            "place": "Bolzano",
        },
        headers=admin_headers,
    ).json()["id"]

    registration = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=client_headers,
    )
    assert registration.status_code == 201, registration.text
    registration_id = registration.json()["id"]

    lowered = api.patch(
        f"/api/v1/events/{event_id}",
        json={"capacity": 0},
        headers=admin_headers,
    )
    assert lowered.status_code == 200, lowered.text
    assert lowered.json()["capacity"] == 0
    # available_seats clamps rather than going negative.
    assert lowered.json()["available_seats"] == 0

    # Nobody was evicted: the seat that is now over the limit is still held.
    assert api.get(
        f"/api/v1/registrations/{registration_id}", headers=client_headers
    ).status_code == 200
    assert api.get("/api/v1/registrations", headers=client_headers).json() == [
        registration.json()
    ]

    # registrations is the only gate, and it refuses on the replicated capacity.
    refused = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=other_headers,
    )
    assert refused.status_code == 409
    assert refused.json() == {"detail": "Event capacity is full"}

    # The replica followed the lowering rather than keeping the old limit of 1:
    # freeing the seat does not reopen the event.
    assert api.delete(
        f"/api/v1/registrations/{registration_id}", headers=client_headers
    ).status_code == 204
    still_refused = api.post(
        "/api/v1/registrations",
        json={"event_id": event_id},
        headers=other_headers,
    )
    assert still_refused.status_code == 409
    assert still_refused.json() == {"detail": "Event capacity is full"}


def test_over_subscription_is_reported_so_an_administrator_is_not_left_guessing(
    api: ServiceRouter,
):
    """Lowering capacity below the registered count is allowed, and now says so.

    Nobody is evicted and the overshoot resolves by attrition, which is the
    deliberate contract -- but before this an administrator saw only a 200 and
    had no way to tell the event was over its limit. ``available_seats`` floors
    at 0, so the size of the overshoot could not be read from it either.

    Advisory, exactly like ``available_seats``: both come from the replicated
    counter. This warns, it does not gate -- a gate built on this number is
    what was removed from ``update_event``, because events cannot see a
    registration still in flight.
    """
    admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
    event = api.post(
        "/api/v1/events",
        json={
            "name": "Oversubscribed",
            "date": "2026-12-20",
            "description": "Capacity lowered under the registered count",
            "capacity": 2,
            "place": "Bolzano",
        },
        headers=admin,
    ).json()
    event_id = event["id"]

    # A healthy event reports a zero overshoot rather than omitting the field,
    # so a client never has to cope with it being absent.
    assert event["over_subscribed_by"] == 0
    assert event["available_seats"] == 2

    for username in ("over-one", "over-two"):
        create_user(api, username)
        booked = api.post(
            "/api/v1/registrations",
            json={"event_id": event_id},
            headers=bearer_headers(login(api, username, "test-password")),
        )
        assert booked.status_code == 201, booked.text

    full = api.get(f"/api/v1/events/{event_id}").json()
    assert (full["available_seats"], full["over_subscribed_by"]) == (0, 0)

    lowered = api.patch(
        f"/api/v1/events/{event_id}", json={"capacity": 1}, headers=admin
    )
    assert lowered.status_code == 200, lowered.text
    # The PATCH response itself carries the warning, so the administrator is
    # told at the moment they cause it rather than on a later read.
    assert lowered.json()["over_subscribed_by"] == 1
    assert lowered.json()["available_seats"] == 0

    # And it is a property of the event, not of that one response.
    assert api.get(f"/api/v1/events/{event_id}").json()["over_subscribed_by"] == 1
    listed = [e for e in api.get("/api/v1/events").json() if e["id"] == event_id]
    assert listed[0]["over_subscribed_by"] == 1

    # Lowering further widens it; nobody is evicted on the way.
    api.patch(f"/api/v1/events/{event_id}", json={"capacity": 0}, headers=admin)
    assert api.get(f"/api/v1/events/{event_id}").json()["over_subscribed_by"] == 2

    # Raising capacity past the count closes it again, and the two fields swap:
    # at most one of them is ever non-zero.
    raised = api.patch(
        f"/api/v1/events/{event_id}", json={"capacity": 5}, headers=admin
    ).json()
    assert (raised["available_seats"], raised["over_subscribed_by"]) == (3, 0)
