"""The event catalogue.

Writes need an administrator; reads are open.

The available-seat count comes from ``event_registration_counts``, a local
counter this service maintains from the registrations service's messages -- it
cannot read that service's rows. The number is therefore advisory, and may trail
reality by a message: the rule that cannot be broken is the capacity check in
registrations, which owns both the limit and the rows.
"""

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, Query, Response, status

from common.api import reject_empty_or_null_patch, update_record
from common.dependencies import ServiceContext
from common.messages import APIMessageError
from common.messaging import EVENT_CHANGED, EVENT_CREATED, EVENT_DELETED
from common.models.Administrator import Administrator
from services.events.schemas import EventCreate, EventPatch, EventRead


def make_routers(context: ServiceContext) -> tuple[APIRouter, ...]:
    """Build this service's routers against one injected context."""
    events_router = APIRouter(prefix="/api/v1", tags=["events"])

    ROUTERS = (events_router,)

    # The seat count comes from the replica the consumer maintains: there is no
    # registrations table here to count. It can lag by a moment, which is why
    # available_seats is advisory and the capacity rule is enforced in the
    # service that owns the rows.
    EVENT_COLUMNS = """
        id, name, date, description, capacity, place,
        COALESCE(
            (
                SELECT registered FROM event_registration_counts
                WHERE event_registration_counts.event_id = events.id
            ),
            0
        ) AS registered
    """


    def _read_event(row: sqlite3.Row) -> EventRead:
        return EventRead(
            id=row["id"],
            name=row["name"],
            date=date.fromisoformat(row["date"]),
            description=row["description"],
            capacity=row["capacity"],
            place=row["place"],
            available_seats=max(row["capacity"] - row["registered"], 0),
            over_subscribed_by=max(row["registered"] - row["capacity"], 0),
        )


    def _get_event(connection: sqlite3.Connection, event_id: int) -> sqlite3.Row:
        row = connection.execute(
            f"SELECT {EVENT_COLUMNS} FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise APIMessageError(status_code=404, key="event_not_found")
        return row


    @events_router.post("/events", response_model=EventRead, status_code=status.HTTP_201_CREATED)
    def create_event(
        payload: EventCreate,
        connection: sqlite3.Connection = Depends(context.get_db),
        administrator: Administrator = Depends(context.require_administrator),
    ):
        cursor = connection.execute(
            """
            INSERT INTO events (name, date, description, capacity, place)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payload.name,
                payload.date.isoformat(),
                payload.description,
                payload.capacity,
                payload.place,
            ),
        )
        # Capacity and date are replicated: capacity because the registrations
        # service enforces it, date because a registration's own date IS this
        # date -- registrations derives it rather than taking it from a client.
        # Name, place and description stay here; nothing else depends on them.
        context.outbox.publish(
            connection,
            type=EVENT_CREATED,
            aggregate_id=str(cursor.lastrowid),
            payload={
                "id": cursor.lastrowid,
                "capacity": payload.capacity,
                "date": payload.date.isoformat(),
            },
        )
        connection.commit()
        context.outbox.flush()
        return _read_event(_get_event(connection, cursor.lastrowid))


    @events_router.get("/events", response_model=list[EventRead])
    def list_events(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        connection: sqlite3.Connection = Depends(context.get_db),
    ):
        rows = connection.execute(
            f"SELECT {EVENT_COLUMNS} FROM events ORDER BY id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [_read_event(row) for row in rows]


    @events_router.get("/events/{event_id}", response_model=EventRead)
    def get_event(event_id: int, connection: sqlite3.Connection = Depends(context.get_db)):
        return _read_event(_get_event(connection, event_id))


    @events_router.patch("/events/{event_id}", response_model=EventRead)
    def update_event(
        event_id: int,
        payload: EventPatch,
        connection: sqlite3.Connection = Depends(context.get_db),
        administrator: Administrator = Depends(context.require_administrator),
    ):
        updates = payload.model_dump(exclude_unset=True)
        reject_empty_or_null_patch(updates)
        # Take the write lock before reading anything. This route is the only
        # one that numbers a message before writing a row, so without this its
        # SELECT MAX(version) runs outside the transaction and two concurrent
        # PATCHes take the same version -- whereupon the consumer's version
        # guard, which exists to drop stale messages, drops a fresh one and the
        # replica disagrees with this service permanently.
        connection.execute("BEGIN IMMEDIATE")
        current = _get_event(connection, event_id)
        if "date" in updates:
            updates["date"] = updates["date"].isoformat()
        if "capacity" in updates or "date" in updates:
            # Lowering capacity is never gated here. This service holds only the
            # replicated, lagging count, so any check against it is unsound: a
            # registration still in flight is invisible, and the counter is only
            # signalled after that registration commits. registrations is the
            # sole judge of capacity -- it keeps the limit and the rows in one
            # file and checks them in one BEGIN IMMEDIATE. Lowering below the
            # current count is accepted and resolves by attrition: nobody is
            # evicted, and new bookings stay refused until COUNT(*) drops under
            # the new limit.
            #
            # The whole replicated projection goes in every message, not just
            # the fields this PATCH touched: the consumer is a single upsert, so
            # a partial payload would blank the field the PATCH left alone.
            #
            # Published before update_record, which is what commits: that way
            # the message and the new values land in one transaction.
            context.outbox.publish(
                connection,
                type=EVENT_CHANGED,
                aggregate_id=str(event_id),
                payload={
                    "id": event_id,
                    "capacity": updates.get("capacity", current["capacity"]),
                    "date": updates.get("date", current["date"]),
                },
            )
        update_record(
            connection,
            "events",
            event_id,
            updates,
            message_key="event_not_found",
        )
        context.outbox.flush()
        return _read_event(_get_event(connection, event_id))


    @events_router.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_event(
        event_id: int,
        connection: sqlite3.Connection = Depends(context.get_db),
        administrator: Administrator = Depends(context.require_administrator),
    ):
        cursor = connection.execute("DELETE FROM events WHERE id = ?", (event_id,))
        if cursor.rowcount == 0:
            raise APIMessageError(status_code=404, key="event_not_found")
        # Replaces the events-to-registrations cascade, which no longer crosses
        # the database boundary.
        context.outbox.publish(
            connection,
            type=EVENT_DELETED,
            aggregate_id=str(event_id),
            payload={"id": event_id},
        )
        connection.commit()
        context.outbox.flush()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return ROUTERS
