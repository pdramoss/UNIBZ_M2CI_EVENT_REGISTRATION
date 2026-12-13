"""The registrations service's replica writers.

Registered from the lifespan, never reached from a route.
"""

from common.database import connect
from common.messaging import (
    EVENT_CHANGED,
    EVENT_CREATED,
    EVENT_DELETED,
    REGISTRATION_DELETED,
    USER_DELETED,
    Broker,
    publish,
)
from common.replication import register_session_consumers


def apply_user_deleted(database_path: str, envelope: dict, outbox=None) -> None:
    """Delete the registrations of a user who no longer exists, and say so.

    This is what the users-to-registrations foreign key cascade used to do, in
    the days when both tables lived in one file. Idempotent: a redelivery finds
    nothing left to delete and publishes nothing.

    Deleting the rows is only half of it. The events service keeps the seat
    count, and it has no other way to learn these seats were freed, so one
    RegistrationDeleted goes out per removed row -- written to this service's own
    outbox inside the same transaction as the delete, so the rows cannot vanish
    without the messages. Without this the seats stayed occupied in the
    catalogue forever while being free in the service that enforces capacity.
    """
    connection = connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        removed = connection.execute(
            "SELECT id, event_id FROM registrations WHERE user_id = ?",
            (envelope["payload"]["id"],),
        ).fetchall()
        connection.execute(
            "DELETE FROM registrations WHERE user_id = ?",
            (envelope["payload"]["id"],),
        )
        for row in removed:
            publish(
                connection,
                type=REGISTRATION_DELETED,
                aggregate_id=str(row["id"]),
                payload={"id": row["id"], "event_id": row["event_id"]},
            )
        connection.commit()
    finally:
        connection.close()
    if outbox is not None and removed:
        outbox.flush()


def apply_event_upsert(database_path: str, envelope: dict) -> None:
    """Record an event's capacity and date, whichever message brought them.

    EventCreated and EventChanged are handled by the same writer, and it upserts
    the whole row, so a change that overtakes its creation leaves a usable
    replica rather than a half-written one -- which is also why the publisher
    sends the whole projection every time rather than only the fields its PATCH
    touched. The version guard makes a replay or a late message a no-op --
    including a stale one arriving after a delete, which must not bring the
    event back.

    The date matters as much as the capacity here: a registration's own date is
    projected from this column, so an event whose replica row carries no date
    cannot be registered for yet.
    """
    payload = envelope["payload"]
    connection = connect(database_path)
    try:
        connection.execute(
            """
            INSERT INTO event_replica (id, capacity, date, version, deleted)
            VALUES (?, ?, ?, ?, 0)
            ON CONFLICT(id) DO UPDATE SET
                capacity = excluded.capacity,
                date = excluded.date,
                version = excluded.version,
                deleted = 0
            WHERE excluded.version > event_replica.version
            """,
            (
                payload["id"],
                payload["capacity"],
                payload.get("date"),
                envelope["version"],
            ),
        )
        connection.commit()
    finally:
        connection.close()


def apply_event_deleted(database_path: str, envelope: dict, outbox=None) -> None:
    """Tombstone the event and delete the registrations that pointed at it.

    A tombstone rather than a delete, for the same reason sessions use one: a
    redelivered EventChanged must not recreate a replica row for an event that
    no longer exists.

    No RegistrationDeleted is published here, unlike the user-deleted path: the
    event row is gone from the events service, so its count row is unreachable
    and correcting it would change nothing a client can observe.
    """
    event_id = envelope["payload"]["id"]
    connection = connect(database_path)
    try:
        connection.execute(
            """
            INSERT INTO event_replica (id, capacity, version, deleted)
            VALUES (?, 0, ?, 1)
            ON CONFLICT(id) DO UPDATE SET
                version = excluded.version,
                deleted = 1
            WHERE excluded.version > event_replica.version
            """,
            (event_id, envelope["version"]),
        )
        connection.execute(
            "DELETE FROM registrations WHERE event_id = ?", (event_id,)
        )
        connection.commit()
    finally:
        connection.close()


def register(broker: Broker, database_path: str, outbox=None) -> None:
    register_session_consumers(broker, database_path)
    broker.subscribe(
        USER_DELETED,
        lambda envelope: apply_user_deleted(database_path, envelope, outbox),
    )
    for event_type in (EVENT_CREATED, EVENT_CHANGED):
        broker.subscribe(
            event_type, lambda envelope: apply_event_upsert(database_path, envelope)
        )
    broker.subscribe(
        EVENT_DELETED, lambda envelope: apply_event_deleted(database_path, envelope)
    )
