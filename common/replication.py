"""Replica writers: the only code that may write a ``*_replica`` table.

A route never writes a replica. These handlers run from the broker, which is why
a service can answer a read with the broker down -- by then the row is already
local.

Every handler here is idempotent, because delivery is at least once. They are
also order-independent where that matters: ``SessionRevoked`` for a token nobody
has seen yet leaves a tombstone, so a ``SessionIssued`` that arrives afterwards
cannot bring a logged-out token back to life.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

from common.database import connect
from common.messaging import SESSION_ISSUED, SESSION_REVOKED

#: The ``session_replica`` table, identical in every service that keeps one.
#: It lives here because this module is the only code allowed to write it, so
#: the definition and its writers stay together; each service named in
#: SESSION_REPLICA_SERVICES interpolates this into its own SCHEMA.
#:
#: Nullable on purpose: the bootstrap administrator's session has no users row,
#: so ``user_id`` is NULL for it, and a tombstone for a token this service has
#: never seen carries nothing but the hash and ``revoked``.
SESSION_REPLICA_SCHEMA = """CREATE TABLE IF NOT EXISTS session_replica (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER,
    role TEXT,
    username TEXT,
    expires_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS session_replica_expires_at
    ON session_replica (expires_at);
"""


#: The services that keep a ``session_replica`` -- every service that resolves a
#: bearer token without owning ``auth_sessions``. ``accounts`` is absent because
#: it owns that table instead of replicating it.
#:
#: This is the fact; the count below is derived from it. Name a new service here
#: and nowhere else: the count, and the test that pins it, both follow.
SESSION_REPLICA_SERVICES = ("events", "registrations")

#: How many acknowledgements a logout must collect before it may report success.
#:
#: One per *service*, not per container: ``run_consumers`` declares one durable
#: queue per service, so scaling a service to several replicas still produces a
#: single acknowledgement from it.
#:
#: Getting this too low fails **open** -- logout answers 204 while a replica
#: still honours the token, which is the one thing this whole path exists to
#: prevent -- and the in-process broker used by the unit suite cannot catch it,
#: because it answers ``len(handlers) >= consumer_count`` and runs every handler
#: regardless. ``test_session_replica_services_matches_the_awaited_count``
#: guards it instead, by discovering which services actually subscribe.
SESSION_CONSUMER_COUNT = len(SESSION_REPLICA_SERVICES)

#: How long a tombstone for a token this service never saw is kept. A session
#: lives 24 hours, so a revoke arriving for an unknown token can be forgotten
#: safely once that long has passed: there is no longer any SessionIssued it
#: could have to collide with. Without a horizon the row has a NULL expiry,
#: which prune_expired_sessions skips, and it would be kept forever.
TOMBSTONE_HORIZON = timedelta(hours=24)


def apply_session_issued(database_path: str, envelope: dict) -> None:
    payload = envelope["payload"]
    connection = connect(database_path)
    try:
        # A row already here is either this same message replayed or a tombstone
        # from a revoke that overtook it. Neither may be overwritten.
        if connection.execute(
            "SELECT 1 FROM session_replica WHERE token_hash = ?",
            (payload["token_hash"],),
        ).fetchone():
            return

        prune_expired_sessions(connection)
        connection.execute(
            """
            INSERT INTO session_replica
                (token_hash, user_id, role, username, expires_at, revoked)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (
                payload["token_hash"],
                payload["user_id"],
                payload["role"],
                payload["username"],
                payload["expires_at"],
            ),
        )
        connection.commit()
    finally:
        connection.close()


def apply_session_revoked(database_path: str, envelope: dict) -> None:
    token_hash = envelope["payload"]["token_hash"]
    connection = connect(database_path)
    try:
        # Written as a tombstone rather than a delete: the row has to outlive
        # the message, so a late SessionIssued finds something in its way.
        #
        # The horizon is only used when this service has never seen the token.
        # When the row already exists, ON CONFLICT leaves its real expires_at
        # alone and only flips the flag.
        horizon = (datetime.now(timezone.utc) + TOMBSTONE_HORIZON).isoformat()
        connection.execute(
            """
            INSERT INTO session_replica (token_hash, expires_at, revoked)
            VALUES (?, ?, 1)
            ON CONFLICT(token_hash) DO UPDATE SET revoked = 1
            """,
            (token_hash, horizon),
        )
        connection.commit()
    finally:
        connection.close()


def prune_expired_sessions(connection: sqlite3.Connection) -> None:
    """Drop replica rows that can no longer authenticate anything.

    Each service prunes its own copy, on the same occasion accounts prunes the
    originals: a new session arriving. A tombstone carries an expiry too -- its
    own session's, or TOMBSTONE_HORIZON when this service never saw the session
    -- so it survives exactly as long as a late SessionIssued could still turn
    up to collide with it, and is then collected like any other row.
    """
    connection.execute(
        "DELETE FROM session_replica WHERE expires_at IS NOT NULL AND expires_at <= ?",
        (datetime.now(timezone.utc).isoformat(),),
    )


def register_session_consumers(broker, database_path: str) -> None:
    """Subscribe the two session handlers every non-accounts service needs."""
    broker.subscribe(
        SESSION_ISSUED, lambda envelope: apply_session_issued(database_path, envelope)
    )
    broker.subscribe(
        SESSION_REVOKED, lambda envelope: apply_session_revoked(database_path, envelope)
    )
