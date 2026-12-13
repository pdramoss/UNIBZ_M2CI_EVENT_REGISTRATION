"""The events service's replica writers.

Registered from the lifespan, never reached from a route.
"""

from datetime import datetime, timezone

from common.database import connect
from common.messaging import (
    REGISTRATION_CREATED,
    REGISTRATION_DELETED,
    Broker,
)
from common.replication import register_session_consumers


def _apply_count_delta(database_path: str, envelope: dict, delta: int) -> None:
    """Move one event's seat count by delta, at most once per message.

    The message id is recorded in the same transaction as the delta, so a
    redelivery finds its own id already there and changes nothing.
    """
    event_id = envelope["payload"]["event_id"]
    connection = connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        applied = connection.execute(
            "INSERT OR IGNORE INTO applied_messages (message_id, applied_at) VALUES (?, ?)",
            (envelope["message_id"], datetime.now(timezone.utc).isoformat()),
        )
        if applied.rowcount == 0:
            connection.rollback()
            return

        connection.execute(
            """
            INSERT INTO event_registration_counts (event_id, registered)
            VALUES (?, MAX(?, 0))
            ON CONFLICT(event_id) DO UPDATE SET
                registered = MAX(event_registration_counts.registered + ?, 0)
            """,
            (event_id, delta, delta),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def register(broker: Broker, database_path: str, outbox=None) -> None:
    # events publishes nothing from a consumer, so it ignores the outbox.
    register_session_consumers(broker, database_path)
    broker.subscribe(
        REGISTRATION_CREATED,
        lambda envelope: _apply_count_delta(database_path, envelope, 1),
    )
    broker.subscribe(
        REGISTRATION_DELETED,
        lambda envelope: _apply_count_delta(database_path, envelope, -1),
    )
