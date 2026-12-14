from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from web.app import APIClient, APIClientError, create_app


@pytest.fixture
def web_client(tmp_path):
    app = create_app(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SESSION_FILE_DIR": str(tmp_path / "sessions"),
            "GATEWAY_URL": "http://gateway.test",
        }
    )
    return app.test_client()


def test_login_keeps_bearer_token_out_of_browser_cookie(web_client):
    token = "server-side-access-token"
    initial_cookie = web_client.get("/login").headers["Set-Cookie"].split(";", 1)[0]
    with patch(
        "web.app.APIClient.request",
        return_value={
            "access_token": token,
            "token_type": "bearer",
            "role": "client",
        },
    ):
        response = web_client.post(
            "/login",
            data={"username": "alex", "password": "client-password"},
        )

    assert response.status_code == 302
    cookie = response.headers["Set-Cookie"]
    assert cookie.split(";", 1)[0] != initial_cookie
    assert token not in cookie
    with web_client.session_transaction() as browser_session:
        assert browser_session["access_token"] == token
        assert browser_session["role"] == "client"
        assert browser_session["username"] == "alex"


def test_client_can_create_registration_with_server_side_token(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"
        browser_session["username"] = "alex"

    with patch(
        "web.app.APIClient.request",
        autospec=True,
        return_value={"id": 8, "date": "2026-12-01", "user_id": 3, "event_id": 4},
    ) as api_request:
        response = web_client.post(
            "/registrations/new",
            data={"date": "2026-12-01", "event_id": "4"},
        )

    assert response.status_code == 302
    api_client = api_request.call_args.args[0]
    assert api_request.call_args.args[1:] == (
        "POST",
        "/api/v1/registrations",
        {"event_id": "4"},
    )
    assert api_client.token == "client-token"


def test_registration_form_offers_events_as_a_dropdown(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"
        browser_session["username"] = "alex"

    events = [
        {"id": 4, "name": "Hackathon", "date": "2026-12-01"},
        {"id": 7, "name": "Workshop", "date": "2027-01-15"},
    ]
    with patch("web.app.APIClient.request", return_value=events):
        page = web_client.get("/registrations/new").get_data(as_text=True)

    assert '<select id="event_id" name="event_id"' in page
    assert '<option value="4" data-date="2026-12-01" >Hackathon' in page
    assert '<option value="7" data-date="2027-01-15" >Workshop' in page
    assert 'name="event_id" type="number"' not in page


def test_registration_form_shows_event_date_as_a_read_only_label(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"
        browser_session["username"] = "alex"

    events = [{"id": 4, "name": "Hackathon", "date": "2026-12-01"}]
    with patch("web.app.APIClient.request", return_value=events):
        page = web_client.get("/registrations/new").get_data(as_text=True)

    assert '<p class="field-value" id="date"' in page
    assert 'name="date"' not in page
    assert "registration_form.js" in page


def test_registration_date_is_never_sent_to_the_api(web_client):
    """The date belongs to the event, so the interface does not submit one.

    It used to: the form posted no date (the field is a read-only label), so the
    UI re-fetched the event and copied its date into the payload. That made the
    interface the only place enforcing "a registration's date is its event's
    date" -- a rule the API itself did not check. The API now derives the date
    from the event, so the UI sends nothing, and a forged date in the form body
    is dropped rather than forwarded.
    """
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"
        browser_session["username"] = "alex"

    def api_response(_self, method, path, payload=None):
        if method == "GET" and path.startswith("/api/v1/events/"):
            raise AssertionError(
                "the interface re-fetched the event to derive a date"
            )
        return {"id": 8, "date": "2026-12-01", "user_id": 3, "event_id": 4}

    with patch(
        "web.app.APIClient.request", autospec=True, side_effect=api_response
    ) as api_request:
        response = web_client.post(
            "/registrations/new",
            data={"event_id": "4", "date": "1999-01-01"},
        )

    assert response.status_code == 302
    assert api_request.call_args.args[1:] == (
        "POST",
        "/api/v1/registrations",
        {"event_id": "4"},
    )


def test_administrator_can_create_another_administrator(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"

    with patch(
        "web.app.APIClient.request",
        autospec=True,
        return_value={
            "id": 8,
            "name": "New Admin",
            "email": "new-admin@example.com",
            "age": 35,
            "username": "new-admin",
            "role": "administrator",
        },
    ) as api_request:
        response = web_client.post(
            "/accounts/new",
            data={
                "role": "administrator",
                "name": "New Admin",
                "email": "new-admin@example.com",
                "age": "35",
                "username": "new-admin",
                "password": "new-admin-password",
            },
        )

    assert response.status_code == 302
    api_client, method, path, payload = api_request.call_args.args
    assert api_client.token == "admin-token"
    assert method == "POST"
    assert path == "/api/v1/administrators"
    assert payload == {
        "name": "New Admin",
        "email": "new-admin@example.com",
        "age": "35",
        "username": "new-admin",
        "password": "new-admin-password",
    }


def test_role_gating_prevents_client_from_creating_events(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"

    with patch("web.app.APIClient.request", autospec=True) as api_request:
        response = web_client.post(
            "/events/new",
            data={
                "name": "Meetup",
                "date": "2026-12-01",
                "description": "A meetup",
                "capacity": "12",
                "place": "Bolzano",
            },
        )

    assert response.status_code == 403
    assert b"requires the administrator role" in response.data
    api_request.assert_not_called()


def test_administrator_event_delete_uses_bearer_token(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"

    with patch("web.app.APIClient.request", autospec=True) as api_request:
        response = web_client.post("/events/7/delete")

    assert response.status_code == 302
    api_client, method, path, payload = api_request.call_args.args
    assert api_client.token == "admin-token"
    assert method == "DELETE"
    assert path == "/api/v1/events/7"
    assert payload is None


def test_event_list_renders_records_and_pagination(web_client):
    with patch(
        "web.app.APIClient.request",
        return_value=[
            {
                "id": 5,
                "name": "Meetup",
                "date": "2026-12-01",
                "description": "Community event",
                "capacity": 20,
                "place": "Bolzano",
            }
        ],
    ):
        response = web_client.get("/events?limit=1&offset=2")

    assert response.status_code == 200
    assert b"Meetup" in response.data
    assert b"Previous" in response.data
    assert b"Next" in response.data


def test_event_detail_shows_capacity_and_available_seats(web_client):
    with patch(
        "web.app.APIClient.request",
        return_value={
            "id": 5,
            "name": "Meetup",
            "date": "2026-12-01",
            "description": "Community event",
            "capacity": 20,
            "place": "Bolzano",
            "available_seats": 17,
        },
    ):
        page = web_client.get("/events/5").get_data(as_text=True)

    assert "<dt>Maximum capacity</dt><dd>20</dd>" in page
    assert "<dt>Available seats</dt><dd>17</dd>" in page


def test_api_validation_error_is_shown_without_echoing_password(web_client):
    with patch(
        "web.app.APIClient.request",
        side_effect=APIClientError(
            "Invalid account.", 422, field_errors={"email": "Not a valid email."}
        ),
    ):
        response = web_client.post(
            "/users/new",
            data={
                "name": "Alex",
                "email": "nope",
                "age": "30",
                "username": "alex",
                "password": "do-not-echo-this",
            },
        )

    page = response.get_data(as_text=True)
    assert response.status_code == 422
    assert "Invalid account." in page
    assert "HTTP 422" not in page
    assert "do-not-echo-this" not in page
    # The summary links to the field, and the field carries the message itself.
    assert '<a href="#email">Not a valid email.</a>' in page
    assert 'aria-describedby="email-error"' in page
    assert '<p class="field-error" id="email-error">' in page


def test_api_error_text_is_human_and_keeps_the_localized_detail():
    """A 422 payload is unpacked per field; a localized detail is kept verbatim."""

    def fail(status, body):
        error = HTTPError("http://api.test", status, "err", {}, None)
        error.read = lambda: body
        with patch("web.app.urlopen", side_effect=error):
            with pytest.raises(APIClientError) as raised:
                APIClient("http://api.test").request("GET", "/api/v1/events")
        return raised.value

    unprocessable = fail(
        422,
        b'{"detail": [{"type": "missing", "loc": ["body", "email"],'
        b' "msg": "field required"}]}',
    )
    assert unprocessable.status_code == 422
    assert unprocessable.field_errors == {"email": "Field required."}
    assert "loc" not in str(unprocessable)
    assert str(unprocessable) == "Some of the details need correcting."

    # common/messages.py already translated this one for the Accept-Language.
    localized = fail(409, b'{"detail": "Email or username already exists"}')
    assert str(localized) == "Email or username already exists."
    assert localized.field_errors == {}

    opaque = fail(503, b"")
    assert str(opaque) == "The service is unavailable right now. Try again in a moment."


def test_delete_asks_for_confirmation_before_calling_the_api(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"

    with patch(
        "web.app.APIClient.request",
        return_value={"id": 7, "name": "Jazz Night", "capacity": 20},
    ) as api_request:
        page = web_client.get("/events/7/delete").get_data(as_text=True)

    # Nothing was deleted: the only call made was the read that names the record.
    assert [call.args[0] for call in api_request.call_args_list] == ["GET"]
    assert "Delete Jazz Night?" in page
    assert "cannot be undone" in page
    assert "Keep event" in page
    assert 'action="/events/7/delete"' in page


def test_unknown_resource_renders_the_styled_error_page(web_client):
    response = web_client.get("/nonsense")

    page = response.get_data(as_text=True)
    assert response.status_code == 404
    assert "Main navigation" in page
    assert "That page does not exist." in page


def test_navigation_marks_the_current_section(web_client):
    with patch("web.app.APIClient.request", return_value=[]):
        page = web_client.get("/events").get_data(as_text=True)

    assert '<a href="/events" aria-current="page">Events</a>' in page
    assert '<a href="/users" aria-current="page">' not in page


def test_login_fields_keep_visible_labels(web_client):
    page = web_client.get("/login").get_data(as_text=True)

    assert '<label for="username">Username</label>' in page
    assert '<label for="password">Password</label>' in page


def test_client_and_user_are_one_name(web_client):
    """The navigation says Clients, so the page it opens must not say Users."""
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"

    with patch("web.app.APIClient.request", return_value=[]):
        page = web_client.get("/users").get_data(as_text=True)

    assert "<h1>Clients</h1>" in page
    assert "<h1>Users</h1>" not in page


def test_csrf_protects_browser_post_requests(tmp_path):
    app = create_app(
        {"TESTING": False, "SESSION_FILE_DIR": str(tmp_path / "sessions")}
    )

    response = app.test_client().post("/logout")

    assert response.status_code == 400


def test_logout_revokes_token_and_clears_server_side_session(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "client-token"
        browser_session["role"] = "client"

    with patch("web.app.APIClient.request", autospec=True) as api_request:
        response = web_client.post("/logout")

    assert response.status_code == 302
    assert api_request.call_args.args[0].token == "client-token"
    assert api_request.call_args.args[1:] == ("POST", "/api/v1/auth/logout")
    with web_client.session_transaction() as browser_session:
        assert "access_token" not in browser_session


def test_api_client_includes_bearer_header():
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"ok": true}'

    with patch("web.app.urlopen", return_value=FakeResponse()) as urlopen:
        result = APIClient("http://api.test", token="opaque-token").request(
            "GET", "/api/v1/events"
        )

    api_request = urlopen.call_args.args[0]
    assert api_request.get_header("Authorization") == "Bearer opaque-token"
    assert result == {"ok": True}


def _signed_in_client(web_client, token: str = "client-token"):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = token
        browser_session["role"] = "client"
        browser_session["username"] = "alex"


ACCOUNT = {
    "id": 4,
    "name": "Alex",
    "email": "alex@example.com",
    "age": 30,
    "username": "alex",
    "role": "client",
}


def test_profile_reads_the_account_from_the_token(web_client):
    _signed_in_client(web_client)

    with patch(
        "web.app.APIClient.request", autospec=True, return_value=ACCOUNT
    ) as api_request:
        page = web_client.get("/profile").get_data(as_text=True)

    api_client, method, path = api_request.call_args.args[:3]
    # No id anywhere: the UI never learns one, it asks for "me".
    assert (method, path) == ("GET", "/api/v1/users/me")
    assert api_client.token == "client-token"
    assert 'value="alex@example.com"' in page
    assert "Change password" in page


def test_profile_requires_a_login(web_client):
    assert web_client.get("/profile").status_code == 302
    assert web_client.post("/profile").status_code == 302
    assert web_client.post("/profile/password").status_code == 302


def test_profile_details_patch_users_me_and_follow_a_rename(web_client):
    _signed_in_client(web_client)

    with patch(
        "web.app.APIClient.request",
        return_value={**ACCOUNT, "username": "alexandra"},
    ) as api_request:
        response = web_client.post(
            "/profile",
            data={
                "name": "Alex",
                "email": "alex@example.com",
                "age": "31",
                "username": "alexandra",
            },
        )

    assert response.status_code == 302
    method, path, payload = api_request.call_args.args
    assert (method, path) == ("PATCH", "/api/v1/users/me")
    assert payload == {
        "name": "Alex",
        "email": "alex@example.com",
        "age": "31",
        "username": "alexandra",
    }
    assert "password" not in payload
    with web_client.session_transaction() as browser_session:
        assert browser_session["username"] == "alexandra"


def test_password_form_sends_only_the_password(web_client):
    _signed_in_client(web_client)

    with patch("web.app.APIClient.request", return_value=ACCOUNT) as api_request:
        response = web_client.post(
            "/profile/password",
            data={"password": "a-new-password", "password_confirmation": "a-new-password"},
        )

    assert response.status_code == 302
    patch_calls = [
        call.args for call in api_request.call_args_list if call.args[0] == "PATCH"
    ]
    assert patch_calls == [("PATCH", "/api/v1/users/me", {"password": "a-new-password"})]


def test_password_mismatch_is_caught_before_the_api(web_client):
    _signed_in_client(web_client)

    with patch("web.app.APIClient.request", return_value=ACCOUNT) as api_request:
        response = web_client.post(
            "/profile/password",
            data={"password": "one-value", "password_confirmation": "another-value"},
        )

    page = response.get_data(as_text=True)
    assert response.status_code == 400
    # Only the read that rebuilds the page; nothing was sent as a new password.
    assert [call.args[0] for call in api_request.call_args_list] == ["GET"]
    assert "The two passwords do not match." in page
    assert 'aria-describedby="password_confirmation-error"' in page
    assert "one-value" not in page


def test_the_bootstrap_administrator_profile_explains_itself(web_client):
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"

    with patch(
        "web.app.APIClient.request",
        side_effect=APIClientError("Account not found.", 404),
    ):
        page = web_client.get("/profile").get_data(as_text=True)

    assert "no stored account" in page
    assert "<form" not in page.split("<main")[1].split("</main")[0]


def test_the_client_directory_is_administrator_only(web_client):
    _signed_in_client(web_client)

    for path in ("/users", "/users/4", "/users/4/edit", "/users/4/delete"):
        response = web_client.get(path)
        assert response.status_code == 403, path
        assert b"requires the administrator role" in response.data

    # Signing up is still open to anyone.
    assert web_client.get("/users/new").status_code == 200


def test_navigation_offers_the_profile_and_hides_the_directory(web_client):
    _signed_in_client(web_client)
    with patch("web.app.APIClient.request", return_value=[]):
        page = web_client.get("/events").get_data(as_text=True)

    assert ">My profile</a>" in page
    assert ">Clients</a>" not in page


def test_the_interface_names_itself_in_its_traces(tmp_path, monkeypatch):
    """The UI traces under its own name, with its own copy of the setup.

    The web image must never gain a dependency on common/, so the interface
    cannot share the back end's tracing module; this is what keeps the
    duplication honest.
    """
    from web import tracing

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    monkeypatch.setattr(tracing, "_PROVIDER", None)

    create_app(
        {
            "TESTING": True,
            "SESSION_FILE_DIR": str(tmp_path / "sessions"),
            "GATEWAY_URL": "http://gateway.test",
        }
    )

    provider = tracing._PROVIDER
    try:
        assert provider is not None, "create_app did not configure tracing"
        assert provider.resource.attributes["service.name"] == "web"
    finally:
        tracing.shutdown_tracing()


def test_the_interface_puts_the_gateway_request_id_on_its_own_span(
    web_client, monkeypatch
):
    """The id a user is shown has to be searchable in the traces too.

    Every service records it as ``app.request.id``; the interface did not, so a
    quoted id found the service span of a page request but never the UI span
    that started it. Since a page passes through the gateway twice, both belong
    to one trace, and tagging only one end made the trace reachable by luck.

    Watches the call rather than the tracer provider, which OpenTelemetry allows
    to be set only once per interpreter -- the same approach the back end's
    equivalent test takes.
    """
    from web import app as web_app

    recorded: list[str] = []
    monkeypatch.setattr(web_app, "record_request_id", recorded.append)

    with patch("web.app.APIClient.request", return_value=[]):
        web_client.get("/events", headers={"X-Request-ID": "gateway-minted-id"})

    assert recorded == ["gateway-minted-id"]

    # A redirect is what every successful form post answers with, and is the
    # request someone is most likely to come back asking about. A context
    # processor would never run for it.
    recorded.clear()
    response = web_client.post(
        "/logout",
        data={},
        headers={"X-Request-ID": "redirect-id"},
        follow_redirects=False,
    )
    assert response.status_code in (302, 303)
    assert recorded == ["redirect-id"]

    # Reached without the gateway there is no id, and none is invented.
    recorded.clear()
    with patch("web.app.APIClient.request", return_value=[]):
        web_client.get("/events")
    assert recorded == [""]


def test_recording_a_request_id_is_free_when_tracing_is_off(monkeypatch):
    """The default path installs no provider, so this must do nothing at all."""
    from web import tracing

    monkeypatch.setattr(tracing, "_PROVIDER", None)
    tracing.record_request_id("some-id")  # must not raise, and must not import


def test_the_interface_does_not_import_the_backend_foundation():
    """web/ must stay independent of common/.

    Its image copies only web/, so an import added here would break the build
    rather than fail a test -- which is why this is asserted on the source.
    """
    from pathlib import Path

    web_directory = Path(__file__).parents[2] / "web"
    offenders = [
        path.name
        for path in web_directory.glob("*.py")
        if "common" in path.read_text(encoding="utf-8")
        and "import common" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_resource_role_policy_is_the_single_source_for_both_questions():
    """One table answers both "may this proceed" and "draw the button".

    These were two helpers restating the same policy in different shapes, and
    they had already drifted over users/create -- open in one, administrator in
    the other. The drift was invisible because the users list is itself
    administrator-only, so a client never reached the second question. One table
    makes that class of disagreement unrepresentable.

    The policy itself is only the interface's shape; the API enforces all of it
    again, which is why "users"/"create" being open here is correct rather than
    a hole: POST /api/v1/users is the public signup that creates a client, while
    /clients and /administrators both require an administrator.
    """
    from web.app import RESOURCE_FIELDS, RESOURCE_ROLES, _required_role

    assert set(RESOURCE_ROLES) == set(RESOURCE_FIELDS), (
        "every generic CRUD resource needs a policy entry, even an empty one"
    )
    for resource, operations in RESOURCE_ROLES.items():
        assert set(operations) <= {"list", "get", "create", "update", "delete"}, (
            f"{resource} names an operation no route performs"
        )
        assert set(operations.values()) <= {"client", "administrator"}, resource

    # Reading the catalogue is open; changing it is not.
    assert _required_role("events", "list") is None
    assert _required_role("events", "get") is None
    for operation in ("create", "update", "delete"):
        assert _required_role("events", operation) == "administrator"

    # Signup is open; the client directory is not.
    assert _required_role("users", "create") is None
    for operation in ("list", "get", "update", "delete"):
        assert _required_role("users", operation) == "administrator"

    # Registrations belong to clients, every operation of them.
    for operation in ("list", "get", "create", "update", "delete"):
        assert _required_role("registrations", operation) == "client"


def test_button_visibility_follows_the_operation_each_button_performs(web_client):
    """can_create and can_modify ask about create and update, not about "write".

    Both used to call one _can_write_resource(resource), so they could never
    disagree even where the policy did.
    """
    from flask import session as flask_session

    from web.app import _may

    with web_client.application.test_request_context("/"):
        for role, expected in (
            ("administrator", {"events": True, "users": True, "registrations": False}),
            ("client", {"events": False, "users": False, "registrations": True}),
        ):
            flask_session["role"] = role
            for resource, allowed in expected.items():
                assert _may(resource, "update") is allowed, (role, resource)

        # users/create is open to anyone, which is what the signup form needs,
        # and is exactly where the two old helpers disagreed.
        flask_session["role"] = "client"
        assert _may("users", "create") is True
        assert _may("users", "update") is False


def test_a_read_timeout_renders_the_timeout_page_not_a_crash(web_client):
    """A stalled API must reach the page as 504, not escape as a crash.

    urlopen raises a bare TimeoutError when the server accepts the connection
    and then stalls -- and TimeoutError is not a URLError, so the handler that
    catches URLError never saw it. It escaped APIClient.request and left the
    route to raise, so a slow back end produced a 500 traceback instead of the
    interface's own "took too long" page.

    A connect timeout arrives differently, wrapped in URLError, and must also be
    reported as a timeout rather than as an unreachable service.
    """
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"
        browser_session["username"] = "root"

    # The server accepted and then stalled: a bare TimeoutError.
    with patch("web.app.urlopen", side_effect=TimeoutError("timed out")):
        response = web_client.get("/users")
    assert response.status_code == 504, response.status_code
    assert "took too long" in response.get_data(as_text=True)

    # The connection itself timed out: URLError wrapping a TimeoutError.
    with patch("web.app.urlopen", side_effect=URLError(TimeoutError("timed out"))):
        response = web_client.get("/users")
    assert response.status_code == 504, response.status_code
    assert "took too long" in response.get_data(as_text=True)

    # An ordinary refusal is still reported as unavailable, not as a timeout.
    with patch("web.app.urlopen", side_effect=URLError("Connection refused")):
        response = web_client.get("/users")
    assert response.status_code == 502, response.status_code
    assert "unavailable" in response.get_data(as_text=True)


def test_the_interface_gives_up_before_the_gateway_wrapping_it_does():
    """The nested timeout budgets have to be ordered, not equal.

    A browser request for a page that needs data takes three hops on two
    different gateway rules:

        browser -> gateway -> web:5000 -> gateway -> service

    The interface calls back through the same gateway that is proxying to it, so
    one GATEWAY_TIMEOUT governs both gateway hops. All three budgets used to be
    15s, which meant they expired together and the winner was a race -- usually
    the outer hop, answering with the generic "the web interface is unavailable"
    page even though the interface was fine and only the back end was slow.

    So the interface must give up first, leaving its caller still waiting to
    receive the page it renders.
    """
    import re
    from pathlib import Path

    from web.app import API_TIMEOUT_SECONDS

    template = (
        Path(__file__).parents[2] / "gateway" / "gateway.conf.template"
    ).read_text(encoding="utf-8")
    compose = (Path(__file__).parents[2] / "compose.yaml").read_text(encoding="utf-8")

    # The gateway's read budget is one variable, defaulted in compose.yaml.
    assert "proxy_read_timeout ${GATEWAY_TIMEOUT};" in template
    default = re.search(r"GATEWAY_TIMEOUT:\s*\$\{GATEWAY_TIMEOUT:-(\d+)s\}", compose)
    assert default, "compose.yaml no longer defaults GATEWAY_TIMEOUT in seconds"
    gateway_timeout = int(default.group(1))

    assert API_TIMEOUT_SECONDS < gateway_timeout, (
        f"the interface waits {API_TIMEOUT_SECONDS}s but the gateway wrapping it "
        f"waits {gateway_timeout}s: it must give up first to render its own page"
    )


def test_lowering_capacity_below_the_registered_count_warns_the_administrator(
    web_client,
):
    """A 200 with no sign the event is now over its limit was the whole problem.

    Lowering capacity below the number already registered is accepted and
    evicts nobody. Without this the administrator saw only "Event updated." and
    nothing about the event now holding more registrations than seats.
    """
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"
        browser_session["username"] = "event-admin"

    def api_response(_self, method, path, payload=None):
        # The PATCH, then the GET the redirect to the detail page makes.
        assert path == "/api/v1/events/4", path
        return {
            "id": 4, "name": "Workshop", "date": "2026-12-01",
            "description": "d", "capacity": 1, "place": "Bolzano",
            "available_seats": 0, "over_subscribed_by": 2,
        }

    with patch("web.app.APIClient.request", autospec=True, side_effect=api_response):
        response = web_client.post(
            "/events/4/edit",
            data={
                "name": "Workshop", "date": "2026-12-01", "description": "d",
                "capacity": "1", "place": "Bolzano",
            },
            follow_redirects=True,
        )

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "2 registrations more than its capacity" in page
    # Said as a warning, not as a failure: the change did succeed.
    assert 'class="message warning"' in page
    assert "Event updated." in page
    assert "Nobody was removed" in page


def test_an_event_within_its_capacity_is_not_warned_about(web_client):
    """The zero case is the normal one and must stay silent."""
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"
        browser_session["username"] = "event-admin"

    def api_response(_self, method, path, payload=None):
        return {
            "id": 4, "name": "Workshop", "date": "2026-12-01",
            "description": "d", "capacity": 9, "place": "Bolzano",
            "available_seats": 7, "over_subscribed_by": 0,
        }

    with patch("web.app.APIClient.request", autospec=True, side_effect=api_response):
        response = web_client.post(
            "/events/4/edit",
            data={
                "name": "Workshop", "date": "2026-12-01", "description": "d",
                "capacity": "9", "place": "Bolzano",
            },
            follow_redirects=True,
        )

    page = response.get_data(as_text=True)
    assert "more than its capacity" not in page
    assert 'class="message warning"' not in page
    # And the detail grid does not print a meaningless "0" row for it either.
    assert "Registrations over capacity" not in page


def test_the_interface_forwards_the_request_id_instead_of_minting_one(web_client):
    """The second gateway hop has to stay the same request.

    A page needing data goes browser -> gateway -> web -> gateway -> service,
    so the interface calls the API back through the same gateway. If it did not
    pass the inbound id on, that one user-visible request would appear in the
    logs as two unrelated ids -- precisely where correlation is wanted.
    """
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"
        browser_session["username"] = "event-admin"

    seen: list[object] = []

    def record(api_client, method, path, payload=None):
        seen.append(api_client.request_id)
        return []

    with patch("web.app.APIClient.request", autospec=True, side_effect=record):
        web_client.get("/events", headers={"X-Request-ID": "page-load-0001"})
        web_client.get("/events")

    # Forwarded when present, and absent rather than invented when it is not --
    # minting one here would compete with the gateway's.
    assert seen == ["page-load-0001", ""]


def test_an_error_page_shows_the_request_id_so_it_can_be_reported(web_client):
    """The id is only useful if the person hitting the error can see it.

    It selects every hop's log line, but until now it lived in a response header
    nobody reads. The error page is where a user is actually standing when they
    need it.
    """
    with web_client.session_transaction() as browser_session:
        browser_session["access_token"] = "admin-token"
        browser_session["role"] = "administrator"
        browser_session["username"] = "event-admin"

    failure = APIClientError("The API did not respond in time.", 504)

    with patch("web.app.APIClient.request", autospec=True, side_effect=failure):
        behind_gateway = web_client.get(
            "/events", headers={"X-Request-ID": "gw-abc123def456"}
        )
    page = behind_gateway.get_data(as_text=True)
    assert "The API did not respond in time." in page
    assert "gw-abc123def456" in page
    assert "quote this if you report the problem" in page

    # Reached without the gateway there is no id, and the page says nothing
    # rather than offering a reference nobody can look up.
    with patch("web.app.APIClient.request", autospec=True, side_effect=failure):
        standalone = web_client.get("/events")
    bare = standalone.get_data(as_text=True)
    assert "The API did not respond in time." in bare
    assert "Reference" not in bare

    # The interface must never mint one: the id on the page has to be the id in
    # the log, so an invented value would be worse than none.
    assert "request_id" not in bare
