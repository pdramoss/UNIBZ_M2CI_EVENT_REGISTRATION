"""The foundation all three services share: schema, catalogs, connections.

These behaviours live in common/, so they are asserted once rather than in each
service's file.
"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common.database import initialize_database
from services.accounts.schema import SCHEMA as ACCOUNTS_SCHEMA
from services.accounts.schema import migrate as accounts_migrate
from tests.unit.conftest import ServiceRouter, bearer_headers, login


def test_api_errors_use_accept_language_and_fallback_to_english(api: ServiceRouter):
    # An event read needs no token, so this asserts translation rather than auth;
    # the same handler localizes every APIMessageError.
    english = api.get("/api/v1/events/404")
    assert english.status_code == 404
    assert english.json() == {"detail": "Event not found"}

    spanish = api.get(
        "/api/v1/events/404", headers={"Accept-Language": "es-MX"}
    )
    assert spanish.status_code == 404
    assert spanish.json() == {"detail": "No se encontró el evento"}

    negotiated = api.get(
        "/api/v1/events/404",
        headers={"Accept-Language": "fr-CA, es-ES;q=0.8"},
    )
    assert negotiated.json() == {"detail": "No se encontró el evento"}

    unsupported = api.get(
        "/api/v1/events/404", headers={"Accept-Language": "fr-CA"}
    )
    assert unsupported.json() == {"detail": "Event not found"}


def test_localized_catalogs_define_the_same_messages():
    catalog_directory = Path(__file__).parents[2] / "common" / "locales"
    english = json.loads((catalog_directory / "en.json").read_text(encoding="utf-8"))
    spanish = json.loads((catalog_directory / "es.json").read_text(encoding="utf-8"))

    assert english.keys() == spanish.keys()


def test_existing_users_migrate_to_client_role(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                age INTEGER NOT NULL,
                username TEXT NOT NULL UNIQUE
            )
            """
        )
        connection.execute(
            """
            INSERT INTO users (name, password_hash, email, age, username)
            VALUES ('Legacy Client', 'legacy-hash', 'legacy@example.com', 30, 'legacy')
            """
        )

    monkeypatch.setenv("DATABASE_PATH", str(database_path))
    initialize_database(schema=ACCOUNTS_SCHEMA, migrate=accounts_migrate)

    with sqlite3.connect(database_path) as connection:
        role = connection.execute(
            "SELECT role FROM users WHERE username = 'legacy'"
        ).fetchone()[0]
    assert role == "client"


def test_concurrent_reads_do_not_fail(api: ServiceRouter):
    admin_headers = bearer_headers(login(api, "test-admin", "test-admin-password"))
    api.post(
        "/api/v1/events",
        json={
            "name": "Concurrent",
            "date": "2026-12-01",
            "description": "Read by many threads at once",
            "capacity": 5,
            "place": "Bolzano",
        },
        headers=admin_headers,
    )

    def read() -> int:
        return api.get("/api/v1/events").status_code

    with ThreadPoolExecutor(max_workers=24) as pool:
        statuses = list(pool.map(lambda _: read(), range(120)))

    # A per-request connection opened on one threadpool worker and closed on
    # another used to raise sqlite3.ProgrammingError, surfacing as a 500.
    assert set(statuses) == {200}, sorted(set(statuses))


def _user_count(database_path) -> int:
    """How many users that file holds; -1 when it has no users table at all."""
    with sqlite3.connect(database_path) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone():
            return -1
        return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def test_each_service_writes_only_its_own_database(tmp_path, monkeypatch):
    """Two services in one interpreter must not share a database file.

    ``connect()`` used to read DATABASE_PATH from the environment on every call,
    so every app in a process got the same file no matter what it was built with.
    """
    # Imported here so the rest of this module stays collectible while the
    # factories do not exist yet.
    from fastapi.testclient import TestClient

    from common.service import build_service
    from services.accounts.routes import make_routers as accounts_routers
    from services.accounts.schema import SCHEMA as accounts_schema
    from services.events.routes import make_routers as events_routers
    from services.events.schema import SCHEMA as events_schema

    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    # Deliberately pointed somewhere neither service may use.
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "environment-trap.sqlite3"))

    accounts_path = tmp_path / "accounts.sqlite3"
    events_path = tmp_path / "events.sqlite3"

    accounts_app = build_service(
        name="accounts",
        description="Accounts",
        make_routers=accounts_routers,
        database_path=str(accounts_path),
        schema=accounts_schema,
    )
    events_app = build_service(
        name="events",
        description="Events",
        make_routers=events_routers,
        database_path=str(events_path),
        schema=events_schema,
    )

    with TestClient(accounts_app) as accounts_client, TestClient(events_app):
        created = accounts_client.post(
            "/api/v1/users",
            json={
                "name": "Alex",
                "password": "test-password",
                "email": "alex@example.com",
                "age": 30,
                "username": "alex",
            },
        )
        assert created.status_code == 201, created.text

    assert _user_count(accounts_path) == 1
    # events owns no users table, so there is nowhere for the row to land.
    assert _user_count(events_path) == -1
    assert not (tmp_path / "environment-trap.sqlite3").exists()
