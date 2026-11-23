"""The events service's own tables.

It owns the catalogue. The two replicas are written only by this service's
consumer, never by a route: ``session_replica`` so a token can be resolved
without reading another service's database, and ``event_registration_counts``
so ``available_seats`` can be answered without counting another service's rows.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity >= 0),
    place TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_replica (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER,
    role TEXT,
    username TEXT,
    expires_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS session_replica_expires_at
    ON session_replica (expires_at);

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

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS outbox_unsent ON outbox (sent_at, id);

-- Numbering reads MAX(version) for one aggregate on every publish, so without
-- this it full-scans a table that only ever grows. UNIQUE is the guard: a
-- duplicate (aggregate_id, version) means two writers numbered outside the
-- write lock, and failing the request is far better than a replica that
-- silently disagrees with its owner.
CREATE UNIQUE INDEX IF NOT EXISTS outbox_aggregate
    ON outbox (aggregate_id, version);
"""
