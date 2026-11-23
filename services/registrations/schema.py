"""The registrations service's own tables.

It owns the registration rows. ``event_replica`` carries each event's capacity,
which is what keeps the capacity check a single transaction on a single file:
both halves of the rule -- the limit and the count -- are in this database.

``registrations`` deliberately declares no foreign key to ``event_replica``. A
client may register for an event whose EventCreated message has not arrived yet,
and a foreign key would turn that ordinary race into a failed request; the
capacity check guards the row instead.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS registrations_event_id
    ON registrations (event_id);

CREATE INDEX IF NOT EXISTS registrations_user_id
    ON registrations (user_id);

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

CREATE TABLE IF NOT EXISTS event_replica (
    id INTEGER PRIMARY KEY,
    capacity INTEGER NOT NULL CHECK (capacity >= 0),
    version INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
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
