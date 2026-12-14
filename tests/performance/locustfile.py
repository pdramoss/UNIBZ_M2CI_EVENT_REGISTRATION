"""Load profiles for the event registration stack.

Three user classes, run separately, because any one of them would otherwise hide
the others:

    locust -f tests/performance/locustfile.py ServiceWorkUser ...
    locust -f tests/performance/locustfile.py AuthChurnUser ...
    locust -f tests/performance/locustfile.py WebPageUser ...

``ServiceWorkUser`` logs in once and then exercises each service's own work,
never logging out. ``AuthChurnUser`` does nothing but log in and out. Logout
waits for both session replicas to acknowledge the revocation before it answers
204 -- about half a second, two orders of magnitude above any read here -- so
mixing the two means every percentile reports logout and the per-service
comparison disappears into it.

``WebPageUser`` is the third axis: the same work seen from the interface, where
every request is a page rather than an endpoint. A page costs three gateway
hops to the API's one, so mixing it in would move every percentile for the same
reason logout does.

Every request passes an explicit ``name`` beginning with the component that
serves it -- the owning service for the API profiles, ``web`` for the pages --
so Locust's statistics group by component instead of keying on a URL that
carries a record id. The gateway is the only way in, so nothing here knows the
back end is split.
"""

from __future__ import annotations

import json
import pathlib
import random
import re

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


#: Flask-WTF puts the token in a hidden input, and it is tied to the session
#: cookie, so a form post needs the token from a page fetched by the same user.
#: This mirrors ``_csrf_token`` in ``tests/e2e/`` deliberately rather than
#: importing it: the E2E helpers pull in Playwright, which this suite's own
#: ``requirements.txt`` does not install.
_CSRF_INPUT = re.compile(r'<input[^>]*name="csrf_token"[^>]*value="([^"]+)"')


def _csrf_token(html: str) -> str:
    match = _CSRF_INPUT.search(html)
    return match.group(1) if match else ""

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


class WebPageUser(HttpUser):
    """The interface's own pages, as a browser walks them.

    The other two profiles call the API directly, which is one gateway hop. A
    page that needs data is three -- ``browser -> gateway -> web:5000 ->
    gateway -> service`` -- because the UI holds no back-end address and calls
    back through the same gateway. So this profile measures what a *click*
    costs rather than what an endpoint costs, and it is the only one that
    exercises template rendering, the server-side session and CSRF at all.

    Authentication is the form login, not the API one: the bearer token stays in
    the Flask session and never reaches the client, exactly as for a real
    browser. Locust gives each user its own ``requests.Session``, so the session
    cookie carries between tasks without anything here handling it.

    **Form posts deliberately do not follow their redirect.** A 302 is the whole
    cost of the write; following it would charge the landing page's render to
    the post, and those pages are already measured by their own tasks.
    """

    wait_time = between(0.1, 0.5)

    def on_start(self):
        login_page = self.client.get("/login", name="web: GET /login")
        with self.client.post(
            "/login",
            data={
                "csrf_token": _csrf_token(login_page.text),
                "username": random.choice(_seed["clients"]),
                "password": _seed["password"],
            },
            allow_redirects=False,
            name="web: POST /login",
            catch_response=True,
        ) as response:
            # A good login redirects; a rejected one re-renders the form as 200,
            # which requests would otherwise count as a success.
            if response.status_code != 302:
                response.failure(f"form login returned {response.status_code}")
            else:
                response.success()
        self.event_id = _seed["event_id"]

    @task(5)
    def browse_catalogue(self):
        self.client.get("/events", name="web: GET /events")

    @task(3)
    def own_registrations(self):
        self.client.get("/registrations", name="web: GET /registrations")

    @task(2)
    def own_profile(self):
        # Reaches the API as /users/me, so the UI never learns its own record id.
        self.client.get("/profile", name="web: GET /profile")

    @task(1)
    def home(self):
        self.client.get("/", name="web: GET /")

    @task(2)
    def book_and_release(self):
        """The four requests one booking actually takes through the interface.

        The API profile does this in two. The extra pair is the interface's
        own: a form to fetch a token from, and the confirmation page that
        stands in front of every delete.
        """
        form = self.client.get(
            "/registrations/new", name="web: GET /registrations/new"
        )
        with self.client.post(
            "/registrations/new",
            data={
                "csrf_token": _csrf_token(form.text),
                # No date: the form renders it read-only and submits nothing, and
                # the API derives it from the event.
                "event_id": self.event_id,
            },
            allow_redirects=False,
            name="web: POST /registrations/new",
            catch_response=True,
        ) as response:
            location = response.headers.get("Location", "")
            created = re.search(r"/registrations/(\d+)", location)
            if response.status_code != 302 or not created:
                response.failure(f"create returned {response.status_code}")
                return
            response.success()
            registration_id = created.group(1)

        confirm = self.client.get(
            f"/registrations/{registration_id}/delete",
            name="web: GET /registrations/{id}/delete",
        )
        self.client.post(
            f"/registrations/{registration_id}/delete",
            data={"csrf_token": _csrf_token(confirm.text)},
            allow_redirects=False,
            name="web: POST /registrations/{id}/delete",
        )
