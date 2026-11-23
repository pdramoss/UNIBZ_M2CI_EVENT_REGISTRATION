import os
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path


def default_database_path() -> str:
    """The path a service uses when it was built without an explicit one.

    Production reads it from the environment; every service in Compose sets
    ``DATABASE_PATH`` to its own file.
    """
    return os.environ.get("DATABASE_PATH", "data/event_registration.sqlite3")


def connect(database_path: str | None = None) -> sqlite3.Connection:
    database_path = database_path or default_database_path()
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)

    # get_db() is a sync generator dependency, so FastAPI may run its teardown on a
    # different threadpool worker than its setup; without this, that close() raises
    # sqlite3.ProgrammingError. Each connection still serves exactly one request.
    connection = sqlite3.connect(
        database_path, timeout=30, check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database(
    database_path: str | None = None,
    schema: str | None = None,
    migrate: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Create one service's own tables, then run its own migrations.

    There is no shared schema any more: the caller passes the schema of the
    service being started. ``migrate`` is that service's idempotent upgrade step
    for a table it already carried in production.
    """
    if schema is None:
        return

    connection = connect(database_path)
    try:
        # Write-ahead logging, because a service's request path and its consumer
        # are separate writers on this one file: under the default rollback
        # journal a writer blocks every reader for the length of its
        # transaction, and the capacity check holds a write transaction. WAL
        # lets readers run throughout. The setting is persistent, so repeating
        # it on each startup is a no-op.
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(schema)
        if migrate is not None:
            migrate(connection)
        connection.commit()
    finally:
        connection.close()


def make_get_db(
    database_path: str,
) -> Callable[[], Iterator[sqlite3.Connection]]:
    """Bind a request-scoped connection factory to one database file.

    The path is captured here rather than read from the environment per call,
    which is what lets three services run in one interpreter — the unit suite —
    while each owns its own file.
    """

    def get_db() -> Iterator[sqlite3.Connection]:
        connection = connect(database_path)
        try:
            yield connection
        finally:
            connection.close()

    return get_db
