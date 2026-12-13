"""Re-publish a service's current state so a lost replica can rebuild itself.

The messaging between services carries *changes*, never state. That is correct
while every replica has seen every change, and it leaves one hole: a replica that
was wiped, restored from a backup, or belongs to a service that did not exist
when the changes happened has no way to catch up. Durable queues cover a service
that was *stopped*; they do nothing for one that lost what it had, because the
outbox publishes each row once (``WHERE sent_at IS NULL``) and a topic exchange
discards anything no queue is bound to.

So this is the replay path: the owning service re-publishes its present state as
ordinary messages. There is no new message type, no request/response channel and
nothing added to a read path -- consumers cannot tell a replayed message from an
original one, and do not need to.

**It is safe to run at any time**, because the two consumers it feeds are
idempotent upserts rather than accumulators:

* ``apply_session_issued`` returns early when a row for the token already
  exists, so a replay cannot overwrite a live row and -- more importantly --
  cannot resurrect a revoked one through its tombstone.
* ``apply_event_upsert`` applies only ``WHERE excluded.version > version``, and a
  replayed message is numbered after everything already published for that
  aggregate, so it wins over a stale row and is a no-op against a current one.

Only live state is replayed. A revoked session is gone from ``auth_sessions``
and a deleted event is gone from ``events``, so neither can be reintroduced.
Expired sessions are skipped for the same reason the replica prunes them.

Run it with the services up: each service's drainer publishes unsent outbox rows
from its own background thread, so the rows written here go out within a
tick. Run with them stopped, and they go out on the next start. Both work --
nothing here talks to the broker.

    docker compose --profile replay run --rm replay --dry-run
    docker compose --profile replay run --rm replay

**What this deliberately does not replay: the seat counter.**
``event_registration_counts`` in the events database is built from
``RegistrationCreated``/``RegistrationDeleted`` *deltas*, guarded for redelivery
by ``applied_messages`` keyed on message id. That guard dedups the same message
arriving twice; it cannot recognise a fresh message restating a fact already
counted, so replaying registrations would add every seat a second time. The
counter is advisory -- it feeds ``available_seats`` and nothing enforces on it --
and the correct repair for it is recomputation from the registrations database,
which is what ``split_database.py`` does offline. Making it replayable needs a
message carrying a total rather than a delta, which is a schema decision, not a
script.
"""

import argparse
import sqlite3
import sys
from datetime import datetime, timezone

from common.database import connect
from common.messaging import EVENT_CREATED, SESSION_ISSUED, publish


def replay_sessions(database_path: str, dry_run: bool = False) -> int:
    """Re-publish SessionIssued for every session that is still live.

    Rebuilds ``session_replica`` in each service that resolves a token without
    owning ``auth_sessions``. Until it runs, such a service answers 401 to every
    token issued before it had its replica -- for up to the 24-hour session
    lifetime, while the other services honour them.
    """
    now = datetime.now(timezone.utc).isoformat()
    connection = connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        sessions = connection.execute(
            """
            SELECT token_hash, user_id, role, username, expires_at
            FROM auth_sessions
            WHERE expires_at > ?
            ORDER BY expires_at
            """,
            (now,),
        ).fetchall()

        if dry_run:
            return len(sessions)

        connection.execute("BEGIN IMMEDIATE")
        for row in sessions:
            publish(
                connection,
                type=SESSION_ISSUED,
                aggregate_id=row["token_hash"],
                payload={
                    "token_hash": row["token_hash"],
                    "user_id": row["user_id"],
                    "role": row["role"],
                    "username": row["username"],
                    "expires_at": row["expires_at"],
                },
            )
        connection.commit()
        return len(sessions)
    finally:
        connection.close()


def replay_events(database_path: str, dry_run: bool = False) -> int:
    """Re-publish EventCreated for every event that exists.

    Rebuilds ``event_replica`` in the registrations service. Until it runs, an
    event the catalogue serves cannot be registered for at all, and only a
    further edit to that event would ever repair it -- so an event nobody
    touches again stays permanently unbookable.

    The payload is the whole replicated projection, as both event messages
    carry: the consumer is a single upsert, and a partial payload would blank
    the field it left out.
    """
    connection = connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        events = connection.execute(
            "SELECT id, capacity, date FROM events ORDER BY id"
        ).fetchall()

        if dry_run:
            return len(events)

        connection.execute("BEGIN IMMEDIATE")
        for row in events:
            publish(
                connection,
                type=EVENT_CREATED,
                aggregate_id=str(row["id"]),
                payload={
                    "id": row["id"],
                    "capacity": row["capacity"],
                    "date": row["date"],
                },
            )
        connection.commit()
        return len(events)
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Re-publish each owning service's current state so a lost or new "
            "replica can rebuild. Idempotent; safe with the services running."
        )
    )
    parser.add_argument("--accounts", default="/data/accounts/accounts.sqlite3")
    parser.add_argument("--events", default="/data/events/events.sqlite3")
    parser.add_argument(
        "--only",
        choices=("sessions", "events"),
        help="replay just one of the two, rather than both",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be published without writing an outbox row",
    )
    arguments = parser.parse_args(argv)

    work = {
        "sessions": (replay_sessions, arguments.accounts),
        "events": (replay_events, arguments.events),
    }
    if arguments.only:
        work = {arguments.only: work[arguments.only]}

    verb = "would replay" if arguments.dry_run else "replayed"
    for name, (function, path) in work.items():
        try:
            count = function(path, dry_run=arguments.dry_run)
        except sqlite3.OperationalError as error:
            print(f"{name}: could not read {path}: {error}", file=sys.stderr)
            return 1
        print(f"{verb} {count} {name}")

    if not arguments.dry_run:
        print(
            "Rows are in each service's outbox; its drainer publishes them. "
            "The seat counter is not replayed -- see this script's docstring."
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
