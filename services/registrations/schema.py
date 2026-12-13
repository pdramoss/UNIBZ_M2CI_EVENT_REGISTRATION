"""The registrations service's own tables.

It owns the registration rows. ``event_replica`` carries each event's capacity,
which is what keeps the capacity check a single transaction on a single file:
both halves of the rule -- the limit and the count -- are in this database. It
also carries the event's ``date``, because a registration's date *is* its
event's date: ``registrations`` stores no date of its own and projects this one
on read, so the value cannot drift from the event it describes.

``registrations`` deliberately declares no foreign key to ``event_replica``. A
client may register for an event whose EventCreated message has not arrived yet,
and a foreign key would turn that ordinary race into a failed request; the
capacity check guards the row instead.
"""

import sqlite3

from common.messaging import OUTBOX_SCHEMA, migrate_outbox
from common.replication import SESSION_REPLICA_SCHEMA

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS registrations_event_id
    ON registrations (event_id);

CREATE INDEX IF NOT EXISTS registrations_user_id
    ON registrations (user_id);

{SESSION_REPLICA_SCHEMA}

CREATE TABLE IF NOT EXISTS event_replica (
    id INTEGER PRIMARY KEY,
    capacity INTEGER NOT NULL CHECK (capacity >= 0),
    date TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
);

{OUTBOX_SCHEMA}
"""


def migrate(connection: sqlite3.Connection) -> None:
    """Bring an existing database up to the current shape.

    Besides the outbox step every service shares, this moves the registration
    date off the registration row and onto the event replica it belongs to.

    The backfill works because the column being removed holds exactly the data
    the replica needs: a registration's date was a copy of its event's date, so
    each event's own registrations seed it. An event with no registrations gets
    no date, which is why ``_await_event_replica`` treats a dateless replica row
    as one that has not fully arrived -- it cannot describe the event yet.

    Idempotent throughout: each step checks the current shape first.
    """
    migrate_outbox(connection)

    replica_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(event_replica)")
    }
    if "date" not in replica_columns:
        connection.execute("ALTER TABLE event_replica ADD COLUMN date TEXT")

    registration_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(registrations)")
    }
    if "date" in registration_columns:
        connection.execute(
            """
            UPDATE event_replica
            SET date = (
                SELECT registrations.date FROM registrations
                WHERE registrations.event_id = event_replica.id
                LIMIT 1
            )
            WHERE date IS NULL
            """
        )
        connection.execute("ALTER TABLE registrations DROP COLUMN date")
