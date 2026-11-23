"""The accounts service's own tables.

This service owns the user records and the sessions issued against them. It is
the only one that needs no replica: nothing it reads belongs to another service.
"""

import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    age INTEGER NOT NULL CHECK (age >= 0),
    username TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'client'
        CHECK (role IN ('client', 'administrator'))
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('client', 'administrator')),
    username TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS auth_sessions_expires_at
    ON auth_sessions (expires_at);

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


def migrate(connection: sqlite3.Connection) -> None:
    """Bring an existing users table up to the current shape.

    Only this service has a users table, so this migration lives here rather
    than in common/. It is idempotent: a database already carrying the column is
    left alone.
    """
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
    if columns and "role" not in columns:
        connection.execute(
            """
            ALTER TABLE users
            ADD COLUMN role TEXT NOT NULL DEFAULT 'client'
                CHECK (role IN ('client', 'administrator'))
            """
        )
