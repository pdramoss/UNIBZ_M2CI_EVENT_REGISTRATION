"""Load profiles for the event registration stack.

Two user classes, run separately, because one of them would otherwise hide the
other:

    locust -f tests/performance/locustfile.py ServiceWorkUser ...
    locust -f tests/performance/locustfile.py AuthChurnUser ...

``ServiceWorkUser`` logs in once and then exercises each service's own work,
never logging out. ``AuthChurnUser`` does nothing but log in and out. Logout
waits for both session replicas to acknowledge the revocation before it answers
204 -- about half a second, two orders of magnitude above any read here -- so
mixing the two means every percentile reports logout and the per-service
comparison disappears into it.

Every request passes an explicit ``name`` beginning with the service that owns
the path, so Locust's statistics group by service. The gateway is the only way
in, so nothing here knows the back end is split.
"""

from __future__ import annotations

import json
import pathlib
import random

from locust import HttpUser, between, events, task

SEED_FILE = pathlib.Path(__file__).parent / "seed.json"
_seed: dict | None = None


@events.init.add_listener
def _load_seed(environment, **_kwargs):
    """Read the seed once per process, and fail loudly rather than at task time."""
    global _seed
    if not SEED_FILE.exists():
        raise RuntimeError(
            f"{SEED_FILE} is missing -- run `python tests/performance/seed.py` "
            "against the stack you are about to test"
        )
    _seed = json.loads(SEED_FILE.read_text(encoding="utf-8"))


class _Authenticated(HttpUser):
    """Shared login, so the two profiles cannot drift on how they authenticate."""

    abstract = True

    def login(self) -> str | None:
        username = random.choice(_seed["clients"])
        with self.client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": _seed["password"]},
            name="accounts: POST /auth/login",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"login returned {response.status_code}")
                return None
            response.success()
            return response.json()["access_token"]


class ServiceWorkUser(_Authenticated):
    """Each service's own work, with no logout anywhere in the profile."""

    wait_time = between(0.1, 0.5)

    def on_start(self):
        self.token = self.login()
        self.headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        self.event_id = _seed["event_id"]

    @task(5)
    def browse_catalogue(self):
        # Public: no token. The cheapest read in the stack and the control
        # against which the others are read.
        self.client.get("/api/v1/events", name="events: GET /events")

    @task(3)
    def own_registrations(self):
        self.client.get(
            "/api/v1/registrations",
            headers=self.headers,
            name="registrations: GET /registrations",
        )

    @task(3)
    def own_account(self):
        self.client.get(
            "/api/v1/users/me",
            headers=self.headers,
            name="accounts: GET /users/me",
        )

    @task(2)
    def book_and_release(self):
        """The write path: one BEGIN IMMEDIATE capacity check, then give the seat back.

        Booking and releasing in the same task keeps seat demand at roughly the
        number of concurrent users instead of growing without bound, so a long
        run cannot drift into 409s that would read as failures rather than as
        latency.
        """
        with self.client.post(
            "/api/v1/registrations",
            headers=self.headers,
            json={"event_id": self.event_id},
            name="registrations: POST /registrations",
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"create returned {response.status_code}")
                return
            response.success()
            registration_id = response.json()["id"]

        self.client.delete(
            f"/api/v1/registrations/{registration_id}",
            headers=self.headers,
            name="registrations: DELETE /registrations/{id}",
        )


class AuthChurnUser(_Authenticated):
    """Login and logout only, to find where the replica-await ceiling is.

    Logout is the one deliberate place the broker sits on a request path: it
    numbers its message, waits for every replica to acknowledge, and only then
    deletes the row. Each one therefore holds a thread for the whole round trip,
    and the services run a single uvicorn worker apiece, so this profile is
    expected to queue long before CPU is the limit.
    """

    wait_time = between(0.1, 0.5)

    @task
    def login_then_logout(self):
        token = self.login()
        if not token:
            return
        self.client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {token}"},
            name="accounts: POST /auth/logout",
        )
