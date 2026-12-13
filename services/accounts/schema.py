"""The accounts service's own tables.

This service owns the user records and the sessions issued against them. It is
the only one that needs no replica: nothing it reads belongs to another service.
"""

import sqlite3

from common.messaging import OUTBOX_SCHEMA, migrate_outbox


SCHEMA = f"""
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

{OUTBOX_SCHEMA}
"""


def migrate(connection: sqlite3.Connection) -> None:
    """Bring an existing database up to the current shape.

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

    migrate_outbox(connection)
