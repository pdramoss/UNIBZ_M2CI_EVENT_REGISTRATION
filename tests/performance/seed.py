"""Prepare a throwaway stack for a load run.

Creates one very large event and a pool of client accounts, then writes
``seed.json`` for the locustfile to read. Run it once per fresh stack.

Signing up costs a PBKDF2 hash each (600k iterations, ~8ms), so seeding a
hundred accounts is a few seconds of honest work, not a hang.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:9000")
HERE = pathlib.Path(__file__).parent
SEED_FILE = HERE / "seed.json"

# Far above anything a run will book. The gate that matters is COUNT(*) in the
# registrations database against event_replica.capacity, and every simulated
# user deletes what it creates, so steady-state demand is roughly the number of
# concurrent users -- but a cushion keeps a slow delete from turning into a
# 409 that would show up as a failure rather than as latency.
CAPACITY = 1_000_000
PASSWORD = "LoadTest!123"


def call(method, path, token=None, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            return response.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as error:
        return error.code, error.read()[:300].decode("utf8", "replace")


def main() -> int:
    try:
        admin = os.environ["ADMIN_USERNAME"]
        password = os.environ["ADMIN_PASSWORD"]
    except KeyError as missing:
        print(f"set {missing} first: `set -a; . ./.env; set +a`", file=sys.stderr)
        return 1

    count = int(os.environ.get("SEED_CLIENTS", "100"))

    status, body = call(
        "POST", "/api/v1/auth/login", payload={"username": admin, "password": password}
    )
    if status != 200:
        print(f"admin login failed: {status} {body}", file=sys.stderr)
        return 1
    admin_token = body["access_token"]

    status, event = call(
        "POST",
        "/api/v1/events",
        token=admin_token,
        payload={
            "name": f"Load test {uuid.uuid4().hex[:8]}",
            "date": "2027-06-01",
            "description": "Seeded by tests/performance/seed.py",
            "capacity": CAPACITY,
            "place": "Load test hall",
        },
    )
    if status != 201:
        print(f"event creation failed: {status} {event}", file=sys.stderr)
        return 1
    print(f"event {event['id']} created with capacity {CAPACITY}")

    clients = []
    for index in range(count):
        username = f"load-{uuid.uuid4().hex[:12]}"
        status, created = call(
            "POST",
            "/api/v1/users",
            payload={
                "name": f"Load client {index}",
                "username": username,
                "password": PASSWORD,
                "email": f"{username}@example.invalid",
                "age": 30,
            },
        )
        if status != 201:
            print(f"signup {index} failed: {status} {created}", file=sys.stderr)
            return 1
        clients.append(username)
        if (index + 1) % 25 == 0:
            print(f"  {index + 1}/{count} clients")

    SEED_FILE.write_text(
        json.dumps(
            {"event_id": event["id"], "password": PASSWORD, "clients": clients},
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"wrote {SEED_FILE} with {len(clients)} clients")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
