"""Turn one shared database into the three the services now own.

An existing deployment has a single SQLite file holding every table. This is the
one-shot that splits it, and the property that matters is that the three results
are mutually consistent: every replica is seeded from the same source, so no
service starts out believing something the others do not.

It is idempotent. Every insert replaces by primary key and the seat counts are
computed from the source rather than accumulated, so a second run leaves the
three databases exactly as the first one did.

Run it through the `migrate` Compose profile, which is the only place all four
volumes are mounted at once:

    docker compose --profile migrate run --rm migrate
"""

import argparse
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from common.database import initialize_database
from services.accounts.schema import SCHEMA as ACCOUNTS_SCHEMA
from services.accounts.schema import migrate as accounts_migrate
from services.events.schema import SCHEMA as EVENTS_SCHEMA
from services.registrations.schema import SCHEMA as REGISTRATIONS_SCHEMA


@contextmanager
def _readable_copy(source: str) -> Iterator[Path]:
    """Hand back a writable copy of the legacy database.

    The legacy volume is mounted read-only, deliberately: a failed migration
    must not be able to damage the original. But the legacy file's persistent
    ``journal_mode`` is ``wal``, and to open such a database SQLite has to create
    ``-wal`` and ``-shm`` beside it -- which a read-only mount forbids. Opening
    it in place therefore died with ``unable to open database file`` before
    reading a row, on the *ordinary* case: a cleanly stopped deployment, whose
    sidecars no longer exist. (Paradoxically, a crashed one worked, because its
    ``-shm`` was still lying there for SQLite to reuse.)

    So the file is copied somewhere writable and the copy is read. Its sidecars
    come along when they exist, since on an unclean stop they hold committed
    rows -- and the copy is opened **read-write**, because letting SQLite
    recover that WAL is the entire point.

    ``immutable=1`` is the other way to open a WAL database from a read-only
    mount and is the wrong one: it tells SQLite the file cannot change, so the
    WAL is ignored. On a crashed deployment that silently drops everything
    committed only there -- including, as it happens, the schema -- and reports a
    successful migration over the remainder. A copy costs disk space the size of
    the source; that is the trade, and it is worth it.
    """
    with tempfile.TemporaryDirectory(prefix="split-legacy-") as scratch:
        copy = Path(scratch) / Path(source).name
        shutil.copy2(source, copy)
        for sidecar in ("-wal", "-shm"):
            beside = Path(f"{source}{sidecar}")
            if beside.exists():
                shutil.copy2(beside, Path(f"{copy}{sidecar}"))
        yield copy


def _read_source(source: str) -> dict[str, list[sqlite3.Row]]:
    with _readable_copy(source) as readable:
        return _read_tables(readable)


def _read_tables(database: Path) -> dict[str, list[sqlite3.Row]]:
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        return {
            "users": connection.execute("SELECT * FROM users").fetchall(),
            "events": connection.execute("SELECT * FROM events").fetchall(),
            "registrations": connection.execute(
                "SELECT * FROM registrations"
            ).fetchall(),
            "auth_sessions": connection.execute(
                "SELECT * FROM auth_sessions"
            ).fetchall(),
        }
    finally:
        connection.close()


def _session_replica_rows(sessions: list[sqlite3.Row]) -> list[tuple]:
    # revoked = 0 for all of them: a session in the source is a live session, and
    # the bootstrap administrator's NULL user_id is carried through as-is.
    return [
        (
            row["token_hash"],
            row["user_id"],
            row["role"],
            row["username"],
            row["expires_at"],
            0,
        )
        for row in sessions
    ]


def split_database(
    source: str,
    accounts: str,
    events: str,
    registrations: str,
    dry_run: bool = False,
) -> dict[str, int]:
    """Copy each table to its owner and seed every replica from the same source.

    Returns how many rows each destination received. A dry run reports the same
    numbers and writes nothing.
    """
    data = _read_source(source)

    sessions = _session_replica_rows(data["auth_sessions"])
    seat_counts: dict[int, int] = {}
    for row in data["registrations"]:
        seat_counts[row["event_id"]] = seat_counts.get(row["event_id"], 0) + 1

    written = {
        "accounts": len(data["users"]) + len(data["auth_sessions"]),
        "events": len(data["events"]) + len(sessions) + len(seat_counts),
        "registrations": len(data["registrations"])
        + len(sessions)
        + len(data["events"]),
    }
    if dry_run:
        return written

    initialize_database(accounts, ACCOUNTS_SCHEMA, accounts_migrate)
    connection = sqlite3.connect(accounts)
    try:
        connection.executemany(
            """
            INSERT OR REPLACE INTO users
                (id, name, password_hash, email, age, username, role)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row["id"],
                    row["name"],
                    row["password_hash"],
                    row["email"],
                    row["age"],
                    row["username"],
                    row["role"],
                )
                for row in data["users"]
            ],
        )
        connection.executemany(
            """
            INSERT OR REPLACE INTO auth_sessions
                (token_hash, user_id, role, username, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    row["token_hash"],
                    row["user_id"],
                    row["role"],
                    row["username"],
                    row["expires_at"],
                )
                for row in data["auth_sessions"]
            ],
        )
        connection.commit()
    finally:
        connection.close()

    initialize_database(events, EVENTS_SCHEMA)
    connection = sqlite3.connect(events)
    try:
        connection.executemany(
            """
            INSERT OR REPLACE INTO events
                (id, name, date, description, capacity, place)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    row["id"],
                    row["name"],
                    row["date"],
                    row["description"],
                    row["capacity"],
                    row["place"],
                )
                for row in data["events"]
            ],
        )
        connection.executemany(
            """
            INSERT OR REPLACE INTO session_replica
                (token_hash, user_id, role, username, expires_at, revoked)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            sessions,
        )
        connection.executemany(
            """
            INSERT OR REPLACE INTO event_registration_counts (event_id, registered)
            VALUES (?, ?)
            """,
            sorted(seat_counts.items()),
        )
        connection.commit()
    finally:
        connection.close()

    initialize_database(registrations, REGISTRATIONS_SCHEMA)
    connection = sqlite3.connect(registrations)
    try:
        # The legacy row's date is dropped on purpose: a registration's date is
        # its event's, and it is projected from event_replica below rather than
        # copied onto the registration. The legacy copy carried the same value.
        connection.executemany(
            """
            INSERT OR REPLACE INTO registrations (id, user_id, event_id)
            VALUES (?, ?, ?)
            """,
            [
                (row["id"], row["user_id"], row["event_id"])
                for row in data["registrations"]
            ],
        )
        connection.executemany(
            """
            INSERT OR REPLACE INTO session_replica
                (token_hash, user_id, role, username, expires_at, revoked)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            sessions,
        )
        # Capacity and date, not the rows: capacity is the half of the capacity
        # rule that lives here -- without it the first registration after the
        # migration would be rejected for an event that plainly exists -- and
        # date is what every registration of that event reports as its own.
        connection.executemany(
            """
            INSERT OR REPLACE INTO event_replica
                (id, capacity, date, version, deleted)
            VALUES (?, ?, ?, 0, 0)
            """,
            [
                (row["id"], row["capacity"], row["date"])
                for row in data["events"]
            ],
        )
        connection.commit()
    finally:
        connection.close()

    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        default="/legacy/event_registration.sqlite3",
        help="the existing shared database (read-only)",
    )
    parser.add_argument("--accounts", default="/data/accounts/accounts.sqlite3")
    parser.add_argument("--events", default="/data/events/events.sqlite3")
    parser.add_argument(
        "--registrations", default="/data/registrations/registrations.sqlite3"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be written without creating anything",
    )
    arguments = parser.parse_args(argv)

    if not Path(arguments.source).exists():
        print(f"no database at {arguments.source}; nothing to split", file=sys.stderr)
        return 1

    written = split_database(
        arguments.source,
        arguments.accounts,
        arguments.events,
        arguments.registrations,
        dry_run=arguments.dry_run,
    )
    prefix = "would write" if arguments.dry_run else "wrote"
    for service in ("accounts", "events", "registrations"):
        print(f"{prefix} {written[service]} row(s) to {service}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
