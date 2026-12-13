"""Client registrations for events.

Every operation needs a client, and a registration is owned: ``user_id`` comes
from the token, never from the payload, and every read and write filters on it.

The capacity check reads the limit from ``event_replica`` -- a local copy kept
from the events service's messages -- and counts rows in its own
``registrations`` table, both inside one ``BEGIN IMMEDIATE`` so two concurrent
bookings cannot pass it together. Keeping the limit and the rows in one database
is what lets the oversell rule stay a single transaction after the split, with
no call to another service.
"""

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, Query, Response, status

from common.api import reject_empty_or_null_patch, update_record
from common.dependencies import ServiceContext
from common.messages import APIMessageError
from common.messaging import (
    REGISTRATION_CREATED,
    REGISTRATION_DELETED,
    retry_lookup,
)
from common.models.Client import Client
from services.registrations.schemas import (
    RegistrationCreate,
    RegistrationPatch,
    RegistrationRead,
)


def make_routers(context: ServiceContext) -> tuple[APIRouter, ...]:
    """Build this service's routers against one injected context."""
    registrations_router = APIRouter(prefix="/api/v1", tags=["registrations"])

    ROUTERS = (registrations_router,)


    # A registration has no date column: the date it reports is its event's,
    # read through the replica. Every read path shares this projection so none
    # of them can answer with a date the event does not have.
    REGISTRATION_PROJECTION = """
        SELECT registrations.id AS id,
               event_replica.date AS date,
               registrations.user_id AS user_id,
               registrations.event_id AS event_id
        FROM registrations
        JOIN event_replica ON event_replica.id = registrations.event_id
    """


    def _read_registration(row: sqlite3.Row) -> RegistrationRead:
        return RegistrationRead(
            id=row["id"],
            date=date.fromisoformat(row["date"]),
            user_id=row["user_id"],
            event_id=row["event_id"],
        )


    def _get_registration(
        connection: sqlite3.Connection, registration_id: int
    ) -> sqlite3.Row:
        row = connection.execute(
            f"{REGISTRATION_PROJECTION} WHERE registrations.id = ?",
            (registration_id,),
        ).fetchone()
        if row is None:
            raise APIMessageError(status_code=404, key="registration_not_found")
        return row


    def _get_client_registration(
        connection: sqlite3.Connection, registration_id: int, client_id: int
    ) -> sqlite3.Row:
        row = connection.execute(
            f"""{REGISTRATION_PROJECTION}
            WHERE registrations.id = ? AND registrations.user_id = ?
            """,
            (registration_id, client_id),
        ).fetchone()
        if row is None:
            raise APIMessageError(status_code=404, key="registration_not_found")
        return row


    def _event_capacity(
        connection: sqlite3.Connection, event_id: int
    ) -> sqlite3.Row | None:
        """The replicated event, or None until it is usable.

        ``date IS NOT NULL`` is part of being usable, not a detail: a
        registration projects its date from this row, so a replica that has a
        capacity but no date yet cannot describe a registration. Treating it as
        absent lets _await_event_replica retry for it, the same as for a row
        that has not arrived at all.
        """
        return connection.execute(
            """
            SELECT capacity, date FROM event_replica
            WHERE id = ? AND deleted = 0 AND date IS NOT NULL
            """,
            (event_id,),
        ).fetchone()

    def _await_event_replica(connection: sqlite3.Connection, event_id: int) -> None:
        """Wait for an event this service has not been told about yet.

        Deliberately called before BEGIN IMMEDIATE. Retrying inside the write
        transaction would hold the write lock against the very consumer that has
        to deliver the row, and under WAL the transaction's read snapshot would
        never see it anyway.

        Giving up is answered by *what this service knows*, which is the whole
        point of the split. A tombstoned row is knowledge: the event existed and
        was deleted, so 404 is the truth and retrying is pointless. **No row at
        all is not knowledge** -- this service may not ask ``events``, so it
        cannot tell an id that never existed from one whose EventCreated has not
        arrived. Answering 404 there claimed the first and was wrong whenever the
        consumer ran slower than the retry budget (5 x 50ms): the API denied an
        event it was simultaneously serving in the catalogue, with a status that
        tells the client not to retry. 503 says what is actually true -- not
        answerable yet -- and Retry-After makes it actionable.
        """
        if _event_capacity(connection, event_id) is not None:
            return
        if retry_lookup(lambda: _event_capacity(connection, event_id)) is not None:
            return

        deleted = connection.execute(
            "SELECT 1 FROM event_replica WHERE id = ? AND deleted = 1",
            (event_id,),
        ).fetchone()
        if deleted is not None:
            raise APIMessageError(status_code=404, key="event_not_found")
        raise APIMessageError(
            status_code=503,
            key="event_not_yet_replicated",
            headers={"Retry-After": "1"},
        )

    def _validate_registration(
        connection: sqlite3.Connection,
        user_id: int,
        event_id: int,
        registration_id: int | None = None,
    ) -> None:
        # No check that the user exists: user_id comes from the authenticated
        # session, not from the payload, and this service holds no copy of the
        # user records to check it against.
        event = _event_capacity(connection, event_id)
        if event is None:
            raise APIMessageError(status_code=404, key="event_not_found")

        if registration_id is None:
            count_query = "SELECT COUNT(*) FROM registrations WHERE event_id = ?"
            count_parameters = (event_id,)
        else:
            count_query = (
                "SELECT COUNT(*) FROM registrations WHERE event_id = ? AND id != ?"
            )
            count_parameters = (event_id, registration_id)

        registration_count = connection.execute(
            count_query, count_parameters
        ).fetchone()[0]
        if registration_count >= event["capacity"]:
            raise APIMessageError(status_code=409, key="event_capacity_full")


    @registrations_router.post(
        "/registrations",
        response_model=RegistrationRead,
        status_code=status.HTTP_201_CREATED,
    )
    def create_registration(
        payload: RegistrationCreate,
        connection: sqlite3.Connection = Depends(context.get_db),
        client: Client = Depends(context.require_client),
    ):
        _await_event_replica(connection, payload.event_id)
        connection.execute("BEGIN IMMEDIATE")
        try:
            _validate_registration(connection, client.id, payload.event_id)
            cursor = connection.execute(
                "INSERT INTO registrations (user_id, event_id) VALUES (?, ?)",
                (client.id, payload.event_id),
            )
            context.outbox.publish(
                connection,
                type=REGISTRATION_CREATED,
                aggregate_id=str(cursor.lastrowid),
                payload={"id": cursor.lastrowid, "event_id": payload.event_id},
            )
            connection.commit()
        except APIMessageError:
            connection.rollback()
            raise
        except sqlite3.IntegrityError as error:
            connection.rollback()
            raise APIMessageError(
                status_code=409, key="invalid_registration_reference"
            ) from error
        context.outbox.flush()
        return _read_registration(_get_registration(connection, cursor.lastrowid))


    @registrations_router.get("/registrations", response_model=list[RegistrationRead])
    def list_registrations(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        connection: sqlite3.Connection = Depends(context.get_db),
        client: Client = Depends(context.require_client),
    ):
        rows = connection.execute(
            f"""{REGISTRATION_PROJECTION}
            WHERE registrations.user_id = ?
            ORDER BY registrations.id LIMIT ? OFFSET ?
            """,
            (client.id, limit, offset),
        ).fetchall()
        return [_read_registration(row) for row in rows]


    @registrations_router.get("/registrations/{registration_id}", response_model=RegistrationRead)
    def get_registration(
        registration_id: int,
        connection: sqlite3.Connection = Depends(context.get_db),
        client: Client = Depends(context.require_client),
    ):
        return _read_registration(
            _get_client_registration(connection, registration_id, client.id)
        )


    @registrations_router.patch("/registrations/{registration_id}", response_model=RegistrationRead)
    def update_registration(
        registration_id: int,
        payload: RegistrationPatch,
        connection: sqlite3.Connection = Depends(context.get_db),
        client: Client = Depends(context.require_client),
    ):
        updates = payload.model_dump(exclude_unset=True)
        reject_empty_or_null_patch(updates)
        if "event_id" in updates:
            # A move names its destination up front, so the wait for that event's
            # replica row happens here rather than under the write lock.
            _await_event_replica(connection, updates["event_id"])
        connection.execute("BEGIN IMMEDIATE")
        try:
            current = _get_client_registration(connection, registration_id, client.id)
            event_id = updates.get("event_id", current["event_id"])
            _validate_registration(connection, client.id, event_id, registration_id)
            if event_id != current["event_id"]:
                # Two messages, not one "moved": events keeps a count per event,
                # and a single message would leave the old event permanently
                # short a seat.
                context.outbox.publish(
                    connection,
                    type=REGISTRATION_DELETED,
                    aggregate_id=str(registration_id),
                    payload={"id": registration_id, "event_id": current["event_id"]},
                )
                context.outbox.publish(
                    connection,
                    type=REGISTRATION_CREATED,
                    aggregate_id=str(registration_id),
                    payload={"id": registration_id, "event_id": event_id},
                )
            update_record(
                connection,
                "registrations",
                registration_id,
                updates,
                message_key="registration_not_found",
            )
        except APIMessageError:
            connection.rollback()
            raise
        except sqlite3.IntegrityError as error:
            connection.rollback()
            raise APIMessageError(
                status_code=409, key="invalid_registration_reference"
            ) from error
        context.outbox.flush()
        return _read_registration(_get_registration(connection, registration_id))


    @registrations_router.delete(
        "/registrations/{registration_id}", status_code=status.HTTP_204_NO_CONTENT
    )
    def delete_registration(
        registration_id: int,
        connection: sqlite3.Connection = Depends(context.get_db),
        client: Client = Depends(context.require_client),
    ):
        # Read before the delete: the message needs the event id, and the row is
        # about to be gone.
        current = connection.execute(
            "SELECT event_id FROM registrations WHERE id = ? AND user_id = ?",
            (registration_id, client.id),
        ).fetchone()
        if current is None:
            raise APIMessageError(status_code=404, key="registration_not_found")

        connection.execute(
            "DELETE FROM registrations WHERE id = ? AND user_id = ?",
            (registration_id, client.id),
        )
        context.outbox.publish(
            connection,
            type=REGISTRATION_DELETED,
            aggregate_id=str(registration_id),
            payload={"id": registration_id, "event_id": current["event_id"]},
        )
        connection.commit()
        context.outbox.flush()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return ROUTERS
