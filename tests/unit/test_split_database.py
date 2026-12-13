"""Splitting one existing database into three.

An existing deployment has a single file on the old shared volume. This is the
one-shot that turns it into the three the services now expect, and it has to
leave them mutually consistent: every replica seeded from the same source, so no
service starts out believing something the others do not.
"""

import sqlite3
from pathlib import Path

import pytest

from common.replication import SESSION_REPLICA_SERVICES
from scripts.split_database import split_database

LEGACY_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    age INTEGER NOT NULL,
    username TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'client'
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    capacity INTEGER NOT NULL,
    place TEXT NOT NULL
);
CREATE TABLE registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL
);
CREATE TABLE auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER,
    role TEXT NOT NULL,
    username TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""


@pytest.fixture
def legacy(tmp_path):
    """One shared database holding two events, two clients and three bookings."""
    path = tmp_path / "event_registration.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.executemany(
            "INSERT INTO users (name, password_hash, email, age, username, role)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Alex", "pbkdf2_sha256$1$a$b", "alex@example.com", 30, "alex", "client"),
                ("Sam", "pbkdf2_sha256$1$c$d", "sam@example.com", 41, "sam", "client"),
                ("Root", "pbkdf2_sha256$1$e$f", "root@example.com", 50, "root", "administrator"),
            ],
        )
        connection.executemany(
            "INSERT INTO events (name, date, description, capacity, place)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                ("Opening", "2026-12-01", "First", 10, "Bolzano"),
                ("Closing", "2026-12-20", "Last", 2, "Bolzano"),
            ],
        )
        connection.executemany(
            "INSERT INTO registrations (date, user_id, event_id) VALUES (?, ?, ?)",
            [("2026-11-01", 1, 1), ("2026-11-02", 2, 1), ("2026-11-03", 1, 2)],
        )
        connection.executemany(
            "INSERT INTO auth_sessions (token_hash, user_id, role, username, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                ("hash-one", 1, "client", "alex", "2030-01-01T00:00:00+00:00"),
                ("hash-admin", None, "administrator", "event-admin", "2030-01-01T00:00:00+00:00"),
            ],
        )
    return path


def _destinations(tmp_path) -> dict[str, str]:
    return {
        name: str(tmp_path / f"{name}.sqlite3")
        for name in ("accounts", "events", "registrations")
    }


def _tables(path) -> set[str]:
    with sqlite3.connect(path) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }


def _rows(path, query, parameters=()) -> list[tuple]:
    with sqlite3.connect(path) as connection:
        return connection.execute(query, parameters).fetchall()


def test_split_moves_each_table_to_its_owner(legacy, tmp_path):
    destinations = _destinations(tmp_path)
    split_database(str(legacy), **destinations)

    assert _rows(destinations["accounts"], "SELECT COUNT(*) FROM users")[0][0] == 3
    assert _rows(destinations["accounts"], "SELECT COUNT(*) FROM auth_sessions")[0][0] == 2
    assert _rows(destinations["events"], "SELECT COUNT(*) FROM events")[0][0] == 2
    assert _rows(destinations["registrations"], "SELECT COUNT(*) FROM registrations")[0][0] == 3

    # And no service gains a table it does not own.
    assert "events" not in _tables(destinations["accounts"])
    assert "users" not in _tables(destinations["events"])
    assert "users" not in _tables(destinations["registrations"])


def test_split_seeds_the_replicas_consistently(legacy, tmp_path):
    destinations = _destinations(tmp_path)
    split_database(str(legacy), **destinations)

    # Every session replica carries every live session, including the bootstrap
    # administrator's, whose user_id is NULL.
    for service in SESSION_REPLICA_SERVICES:
        sessions = _rows(
            destinations[service],
            "SELECT token_hash, user_id, revoked FROM session_replica ORDER BY token_hash",
        )
        assert sessions == [
            ("hash-admin", None, 0),
            ("hash-one", 1, 0),
        ], service

    # registrations learns every event's capacity, or its first capacity check
    # would 404 on an event that exists.
    assert _rows(
        destinations["registrations"],
        "SELECT id, capacity, deleted FROM event_replica ORDER BY id",
    ) == [(1, 10, 0), (2, 2, 0)]

    # events starts with the counts that match the rows registrations holds.
    assert _rows(
        destinations["events"],
        "SELECT event_id, registered FROM event_registration_counts ORDER BY event_id",
    ) == [(1, 2), (2, 1)]


def test_running_split_twice_changes_nothing(legacy, tmp_path):
    destinations = _destinations(tmp_path)
    first = split_database(str(legacy), **destinations)
    snapshot = {
        service: sorted(_tables(path)) for service, path in destinations.items()
    }
    counts = _rows(
        destinations["events"],
        "SELECT event_id, registered FROM event_registration_counts ORDER BY event_id",
    )

    second = split_database(str(legacy), **destinations)

    assert second == first
    assert {s: sorted(_tables(p)) for s, p in destinations.items()} == snapshot
    assert (
        _rows(
            destinations["events"],
            "SELECT event_id, registered FROM event_registration_counts ORDER BY event_id",
        )
        == counts
    ), "a second run must not double the seat counts"


def test_dry_run_writes_no_file(legacy, tmp_path):
    destinations = _destinations(tmp_path)
    written = split_database(str(legacy), **destinations, dry_run=True)

    assert written["accounts"] > 0, "a dry run still reports what it would write"
    for path in destinations.values():
        assert not Path(path).exists()


def test_split_reads_a_database_left_in_wal_by_an_unclean_stop(tmp_path):
    """A crashed deployment is the one that most needs migrating.

    The legacy database runs in WAL mode. A process that was killed rather than
    shut down leaves committed rows in a ``-wal`` file, and reading those
    requires creating a ``-shm`` -- which a read-only open cannot do. Opening it
    ``mode=ro``, or on a read-only mount, therefore failed outright on exactly
    the deployment that could not be migrated any other way.
    """
    import shutil

    source_directory = tmp_path / "legacy"
    source_directory.mkdir()
    original = source_directory / "event_registration.sqlite3"
    connection = sqlite3.connect(original)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.executescript(LEGACY_SCHEMA)
    connection.execute(
        "INSERT INTO users (name, password_hash, email, age, username, role)"
        " VALUES ('Alex', 'h', 'alex@example.com', 30, 'alex', 'client')"
    )
    connection.execute(
        "INSERT INTO events (name, date, description, capacity, place)"
        " VALUES ('Survivor', '2026-12-01', 'd', 5, 'Bolzano')"
    )
    connection.commit()

    # Copy the files out from under the still-open connection, so the copy has a
    # populated -wal and was never checkpointed: an unclean stop, reproduced.
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    for suffix in ("", "-wal"):
        candidate = Path(f"{original}{suffix}")
        if candidate.exists():
            shutil.copy2(candidate, crashed / candidate.name)
    connection.close()

    copied = crashed / "event_registration.sqlite3"
    assert (crashed / "event_registration.sqlite3-wal").exists(), (
        "the fixture did not actually leave a -wal behind"
    )

    destinations = _destinations(tmp_path)
    written = split_database(str(copied), **destinations)

    # The rows that existed only in the WAL have to survive the migration.
    assert written["accounts"] == 1
    assert _rows(destinations["accounts"], "SELECT username FROM users") == [("alex",)]
    assert _rows(destinations["events"], "SELECT name, capacity FROM events") == [
        ("Survivor", 5)
    ]


def test_split_reads_a_cleanly_stopped_wal_database_from_a_read_only_directory(
    tmp_path,
):
    """The case the migrate profile actually died on, and the docs called fixed.

    A cleanly stopped deployment leaves one file whose persistent
    ``journal_mode`` is still ``wal`` and no sidecars. To open it SQLite must
    create ``-wal`` and ``-shm`` beside it, which the read-only legacy mount
    forbids, so the run died with ``unable to open database file`` before
    reading a row.

    The read-only *mount* cannot be reproduced here, but its consequence can: a
    directory the process may not write into. That is the part that broke.

    Note which case this is. The crashed deployment -- see
    ``test_split_reads_a_database_left_in_wal_by_an_unclean_stop`` -- was always
    fine, because its ``-shm`` was still there for SQLite to reuse. The ordinary
    tidy shutdown was the broken one.
    """
    import os
    import stat

    source_directory = tmp_path / "legacy"
    source_directory.mkdir()
    original = source_directory / "event_registration.sqlite3"

    connection = sqlite3.connect(original)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.executescript(LEGACY_SCHEMA)
    connection.execute(
        "INSERT INTO users (name, password_hash, email, age, username, role)"
        " VALUES ('Alex', 'h', 'alex@example.com', 30, 'alex', 'client')"
    )
    connection.execute(
        "INSERT INTO events (name, date, description, capacity, place)"
        " VALUES ('Tidy', '2026-12-01', 'd', 5, 'Bolzano')"
    )
    connection.commit()
    connection.close()  # a clean stop: the sidecars are checkpointed away

    # The mode is persistent, which is the whole premise. Reading it opens the
    # database and so recreates the sidecars -- the probe is closed and they are
    # removed again, or the fixture would not be a cleanly stopped file at all.
    probe = sqlite3.connect(original)
    try:
        assert probe.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        probe.close()
    for sidecar in ("-wal", "-shm"):
        Path(f"{original}{sidecar}").unlink(missing_ok=True)

    source_directory.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(source_directory, os.W_OK):
            pytest.skip("this process can write regardless of mode (root?)")

        destinations = _destinations(tmp_path)
        written = split_database(str(original), **destinations)

        assert written["accounts"] == 1
        assert _rows(destinations["accounts"], "SELECT username FROM users") == [
            ("alex",)
        ]
        assert _rows(destinations["events"], "SELECT name FROM events") == [("Tidy",)]

        # The original is untouched: the copy is what was read, and no sidecar
        # was created beside the source.
        assert not Path(f"{original}-wal").exists()
        assert not Path(f"{original}-shm").exists()
    finally:
        source_directory.chmod(stat.S_IRWXU)
