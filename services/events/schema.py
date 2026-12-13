"""The events service's own tables.

It owns the catalogue. The two replicas are written only by this service's
consumer, never by a route: ``session_replica`` so a token can be resolved
without reading another service's database, and ``event_registration_counts``
so ``available_seats`` can be answered without counting another service's rows.
"""

import sqlite3

from common.messaging import OUTBOX_SCHEMA, migrate_outbox
from common.replication import SESSION_REPLICA_SCHEMA

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity >= 0),
    place TEXT NOT NULL
);

{SESSION_REPLICA_SCHEMA}

CREATE TABLE IF NOT EXISTS event_registration_counts (
    event_id INTEGER PRIMARY KEY,
    registered INTEGER NOT NULL DEFAULT 0
);

-- A seat count is a delta, and a delta is not idempotent, so the one consumer
-- that applies deltas has to remember what it has already seen. At-least-once
-- delivery makes that the difference between a correct count and a drifting one.
CREATE TABLE IF NOT EXISTS applied_messages (
    message_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

{OUTBOX_SCHEMA}
"""


def migrate(connection: sqlite3.Connection) -> None:
    """Bring an existing database up to the current shape.

    This service's own tables have never changed shape, so the only step is
    the outbox one every service shares. Idempotent: a database already
    carrying the column is left alone.
    """
    migrate_outbox(connection)
