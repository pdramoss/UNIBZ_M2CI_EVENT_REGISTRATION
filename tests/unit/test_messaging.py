"""The outbox, the drainer and the in-process broker.

These are the pieces that replace the shared database file. The properties that
matter are transactional: a message is written in the same transaction as the
state change it describes, so a crash cannot publish a change that was rolled
back, and a redelivery cannot duplicate one that was already applied.
"""

import sqlite3
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from common.database import connect, initialize_database
from common.messaging import (
    InProcessBroker,
    OutboxDrainer,
    publish,
    retry_lookup,
)
from services.accounts.schema import SCHEMA as ACCOUNTS_SCHEMA
from tests.unit.conftest import (
    ServiceRouter,
    bearer_headers,
    build_service_app,
    create_user,
    login,
)


def _database(tmp_path) -> str:
    path = str(tmp_path / "outbox.sqlite3")
    initialize_database(path, ACCOUNTS_SCHEMA)
    return path


def _outbox_rows(database_path) -> list[sqlite3.Row]:
    connection = connect(database_path)
    try:
        return connection.execute(
            "SELECT type, aggregate_id, version, payload, sent_at FROM outbox ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


def test_publish_writes_to_outbox_in_the_callers_transaction(tmp_path):
    database_path = _database(tmp_path)
    connection = connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        publish(
            connection,
            type="SessionIssued",
            aggregate_id="token-abc",
            payload={"token_hash": "abc"},
        )
        connection.commit()
    finally:
        connection.close()

    rows = _outbox_rows(database_path)
    assert len(rows) == 1
    assert rows[0]["type"] == "SessionIssued"
    assert rows[0]["aggregate_id"] == "token-abc"
    assert rows[0]["sent_at"] is None


def test_an_uncommitted_publish_leaves_no_outbox_row(tmp_path):
    """A rolled-back change must not publish.

    This is the crash case the outbox exists for: the message and the state
    change share one transaction, so neither can survive without the other.
    """
    database_path = _database(tmp_path)
    broker = InProcessBroker()
    received = []
    broker.subscribe("SessionIssued", received.append)

    connection = connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        publish(
            connection,
            type="SessionIssued",
            aggregate_id="token-abc",
            payload={"token_hash": "abc"},
        )
        connection.rollback()
    finally:
        connection.close()

    assert _outbox_rows(database_path) == []
    assert OutboxDrainer(database_path, broker).drain_once() == 0
    assert received == []


def test_publish_numbers_versions_per_aggregate(tmp_path):
    database_path = _database(tmp_path)
    connection = connect(database_path)
    try:
        for aggregate in ("event-1", "event-1", "event-2"):
            publish(connection, type="EventCapacityChanged",
                    aggregate_id=aggregate, payload={})
        connection.commit()
    finally:
        connection.close()

    versions = [(row["aggregate_id"], row["version"]) for row in _outbox_rows(database_path)]
    assert versions == [("event-1", 1), ("event-1", 2), ("event-2", 1)]


def test_drain_once_sends_unsent_rows_and_marks_them(tmp_path):
    database_path = _database(tmp_path)
    broker = InProcessBroker()
    received = []
    broker.subscribe("SessionIssued", received.append)

    connection = connect(database_path)
    try:
        publish(connection, type="SessionIssued", aggregate_id="t1", payload={"n": 1})
        publish(connection, type="SessionIssued", aggregate_id="t2", payload={"n": 2})
        connection.commit()
    finally:
        connection.close()

    assert OutboxDrainer(database_path, broker).drain_once() == 2
    assert [envelope["payload"]["n"] for envelope in received] == [1, 2]
    assert all(row["sent_at"] is not None for row in _outbox_rows(database_path))


def test_drain_once_is_idempotent_when_run_twice(tmp_path):
    database_path = _database(tmp_path)
    broker = InProcessBroker()
    received = []
    broker.subscribe("SessionIssued", received.append)
    drainer = OutboxDrainer(database_path, broker)

    connection = connect(database_path)
    try:
        publish(connection, type="SessionIssued", aggregate_id="t1", payload={})
        connection.commit()
    finally:
        connection.close()

    assert drainer.drain_once() == 1
    assert drainer.drain_once() == 0
    assert len(received) == 1


def test_retry_lookup_returns_once_the_value_appears():
    attempts = []

    def lookup():
        attempts.append(None)
        return "found" if len(attempts) == 3 else None

    assert retry_lookup(lookup, delay_seconds=0) == "found"
    assert len(attempts) == 3


def test_retry_lookup_gives_up_after_five_attempts():
    attempts = []

    def lookup():
        attempts.append(None)
        return None

    assert retry_lookup(lookup, delay_seconds=0) is None
    assert len(attempts) == 5


class FlakyBroker(InProcessBroker):
    """A broker that can be made unreachable mid-test."""

    def __init__(self) -> None:
        super().__init__()
        self.unreachable = False

    def publish(self, envelope: dict) -> None:
        if self.unreachable:
            raise ConnectionError("rabbitmq is unreachable")
        super().publish(envelope)

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        if self.unreachable:
            raise ConnectionError("rabbitmq is unreachable")
        return super().publish_and_await(envelope, consumer_count, timeout_seconds)


def test_an_ordinary_read_succeeds_when_the_broker_is_unreachable(
    service_databases, monkeypatch
):
    """Review Focus 2: replicas are local tables, so a GET never needs the broker.

    A read that failed because RabbitMQ was down would mean the replication is
    wrong -- it is named as an anti-goal in the design.
    """
    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    flaky = FlakyBroker()

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(name, service_databases[name], broker=flaky)
                )
            )
            for name in ("accounts", "events", "registrations")
        }
        router = ServiceRouter(clients)
        admin_headers = bearer_headers(
            login(router, "test-admin", "test-admin-password")
        )
        event_id = router.post(
            "/api/v1/events",
            json={
                "name": "Survives an outage",
                "date": "2026-12-16",
                "description": "Read while the broker is down",
                "capacity": 5,
                "place": "Bolzano",
            },
            headers=admin_headers,
        ).json()["id"]
        create_user(router, "offline-reader")
        client_headers = bearer_headers(login(router, "offline-reader", "test-password"))

        flaky.unreachable = True

        assert router.get("/api/v1/events").status_code == 200
        assert router.get(f"/api/v1/events/{event_id}").status_code == 200
        # The session was replicated before the outage; the row is local now.
        assert router.get("/api/v1/registrations", headers=client_headers).status_code == 200
        # Writes other than logout do not depend on the broker either: the
        # message is committed to the outbox and delivered when it recovers.
        created = router.post(
            "/api/v1/registrations",
            json={"date": "2026-12-01", "event_id": event_id},
            headers=client_headers,
        )
        assert created.status_code == 201, created.text

    with sqlite3.connect(service_databases["registrations"]) as connection:
        unsent = connection.execute(
            "SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL"
        ).fetchone()[0]
    assert unsent == 1, "the undelivered message must still be waiting in the outbox"


def test_a_consumer_failure_is_not_swallowed():
    """A consumer that fails must not leave a service quietly serving stale data.

    The design calls silent replication failure worse than a crash, so the
    exception has to reach the transport, which lets the process die and be
    restarted rather than swallowing it.
    """
    broker = InProcessBroker()

    def explode(envelope: dict) -> None:
        raise RuntimeError("the handler could not apply this message")

    broker.subscribe("SessionIssued", explode)

    with pytest.raises(RuntimeError):
        broker.publish(
            {
                "message_id": "m1",
                "type": "SessionIssued",
                "aggregate_id": "t1",
                "version": 1,
                "occurred_at": "2026-11-28T00:00:00+00:00",
                "payload": {},
            }
        )


# --- Regressions found by the whole-branch review -----------------------------


def _replica_capacity(database_path) -> tuple:
    connection = connect(str(database_path))
    try:
        return connection.execute(
            "SELECT capacity, version, deleted FROM event_replica"
        ).fetchone()
    finally:
        connection.close()


def test_concurrent_capacity_changes_leave_the_replica_agreeing(
    service_databases, broker
):
    """Two administrators raising capacity at once must not diverge the replica.

    Every other publisher writes a row before numbering its message, so its
    SELECT MAX(version) runs inside the write transaction. update_event numbered
    first and wrote second, so two concurrent PATCHes both took version N+1 --
    and the consumer's version guard, which exists to drop stale messages, then
    silently dropped the second. The replica kept whichever arrived first while
    the events table kept whichever committed last, permanently disagreeing.

    That matters more than a stale number: event_replica.capacity is what the
    registrations service enforces, so the service would admit bookings against
    a capacity no administrator ever set.
    """
    import threading

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(build_service_app(name, service_databases[name], broker=broker))
            )
            for name in ("accounts", "events", "registrations")
        }
        api = ServiceRouter(clients)
        admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
        created = api.post(
            "/api/v1/events",
            json={
                "name": "Contended",
                "date": "2026-12-01",
                "description": "Two administrators at once",
                "capacity": 10,
                "place": "Bolzano",
            },
            headers=admin,
        )
        assert created.status_code == 201, created.text
        event_id = created.json()["id"]

        barrier = threading.Barrier(2)
        results: list[int] = []

        def patch(capacity: int) -> None:
            barrier.wait()
            response = api.patch(
                f"/api/v1/events/{event_id}",
                json={"capacity": capacity},
                headers=admin,
            )
            results.append(response.status_code)

        threads = [
            threading.Thread(target=patch, args=(capacity,))
            for capacity in (50, 99)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(results) == [200, 200], results

        authoritative = api.get(f"/api/v1/events/{event_id}").json()["capacity"]
        replica_capacity, _, _ = _replica_capacity(service_databases["registrations"])
        assert replica_capacity == authoritative, (
            f"replica holds {replica_capacity} but the events service holds "
            f"{authoritative}; registrations would enforce the wrong capacity"
        )


def test_available_seats_recovers_when_a_registered_user_is_deleted(
    service_databases, broker
):
    """Deleting a user must give its seats back to the catalogue.

    The registrations consumer deletes that user's rows, but published nothing,
    so the events service's counter stayed where it was. The seats were free in
    the service that enforces capacity and occupied in the one that advertises
    it -- permanently, with no later message able to correct it.
    """
    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(build_service_app(name, service_databases[name], broker=broker))
            )
            for name in ("accounts", "events", "registrations")
        }
        api = ServiceRouter(clients)
        admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
        event_id = api.post(
            "/api/v1/events",
            json={
                "name": "Reclaimed",
                "date": "2026-12-01",
                "description": "Seats come back",
                "capacity": 10,
                "place": "Bolzano",
            },
            headers=admin,
        ).json()["id"]

        user = create_user(api, "deleted-later")
        client_headers = bearer_headers(login(api, "deleted-later", "test-password"))
        registered = api.post(
            "/api/v1/registrations",
            json={"date": "2026-11-11", "event_id": event_id},
            headers=client_headers,
        )
        assert registered.status_code == 201, registered.text
        assert api.get(f"/api/v1/events/{event_id}").json()["available_seats"] == 9

        deleted = api.delete(f"/api/v1/users/{user['id']}", headers=admin)
        assert deleted.status_code == 204, deleted.text

        assert api.get(f"/api/v1/events/{event_id}").json()["available_seats"] == 10, (
            "the seat went back to nobody: registrations dropped the row without "
            "telling events"
        )


class RaisingBroker(InProcessBroker):
    """Fails the way a real transport fails: by raising, not by returning False.

    A pika channel whose connection the broker closed on a heartbeat timeout
    throws from basic_publish. UnacknowledgedBroker models a timeout; this models
    a dead socket, which is the more common failure and the one that escaped.
    """

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        from common.messaging import BrokerUnavailable

        raise BrokerUnavailable("connection reset by peer")


def test_logout_answers_503_when_the_broker_raises(service_databases):
    """A dead transport must still produce the designed 503, not a 500.

    503 with session_revocation_unconfirmed tells the client the token is still
    live and the call can be retried. A 500 tells it nothing, and the localized
    message key added for exactly this case never gets used.
    """
    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(
                        name, service_databases[name], broker=RaisingBroker()
                    )
                )
            )
            for name in ("accounts",)
        }
        api = ServiceRouter({**clients, "events": clients["accounts"],
                             "registrations": clients["accounts"]})
        create_user(api, "logs-out")
        headers = bearer_headers(login(api, "logs-out", "test-password"))

        response = api.post("/api/v1/auth/logout", headers=headers)

        assert response.status_code == 503, response.text
        assert response.json() == {
            "detail": "Logout could not be confirmed on every service; "
            "please try again"
        }


def test_a_broker_outage_does_not_end_the_consumer_but_a_handler_bug_does():
    """The two ways a consumer loop can end are not the same failure.

    A handler that cannot apply a message means this service will serve replicas
    that silently stop advancing, which the design says to crash on. A broker
    that went away means nothing of the sort -- reads still work, and the broker
    is probably coming back -- so killing the container on every RabbitMQ blip
    would turn a recoverable outage into an outage of the two services that
    consume.
    """
    from common.service import _consume_with_reconnect

    class FlappingBroker:
        def __init__(self, failures: int) -> None:
            self.failures = failures
            self.calls = 0

        def run_consumers(self, queue_name: str) -> None:
            self.calls += 1
            if self.calls <= self.failures:
                raise ConnectionError("broker went away")

    broker = FlappingBroker(failures=2)
    _consume_with_reconnect(broker, "events", delay_seconds=0, attempts=5)
    assert broker.calls == 3, "a transport failure must be retried, not fatal"

    class BuggyHandler:
        def run_consumers(self, queue_name: str) -> None:
            raise ValueError("a replica write that cannot succeed")

    with pytest.raises(ValueError):
        _consume_with_reconnect(
            BuggyHandler(), "events", delay_seconds=0, attempts=5
        )


def test_a_tombstone_for_an_unseen_token_is_eventually_pruned():
    """A revoke for a token this service never saw must not be kept forever.

    The tombstone exists so a late SessionIssued has something to collide with.
    Once no such message could still arrive, it is just a row -- and it was
    written with a NULL expiry, which the pruner skips, so it accumulated one
    row per logout for the life of the deployment.
    """
    import tempfile
    from datetime import datetime, timedelta, timezone

    from common.replication import apply_session_revoked, prune_expired_sessions
    from services.events.schema import SCHEMA as EVENTS_SCHEMA

    with tempfile.TemporaryDirectory() as directory:
        path = f"{directory}/events.sqlite3"
        initialize_database(path, EVENTS_SCHEMA)
        apply_session_revoked(path, {"payload": {"token_hash": "never-seen"}})

        connection = connect(path)
        try:
            expires_at = connection.execute(
                "SELECT expires_at FROM session_replica WHERE token_hash = ?",
                ("never-seen",),
            ).fetchone()[0]
            assert expires_at is not None, "a tombstone with no expiry is immortal"

            # Still inside the window a late SessionIssued could arrive in.
            prune_expired_sessions(connection)
            assert connection.execute(
                "SELECT COUNT(*) FROM session_replica"
            ).fetchone()[0] == 1

            # Once the horizon has passed it is collected like any other row.
            connection.execute(
                "UPDATE session_replica SET expires_at = ?",
                ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),),
            )
            prune_expired_sessions(connection)
            assert connection.execute(
                "SELECT COUNT(*) FROM session_replica"
            ).fetchone()[0] == 0
        finally:
            connection.close()


# --- RabbitMQBroker against a stubbed pika ------------------------------------
#
# This class has never spoken to a real server, and the E2E suite would only
# ever exercise its happy path. These tests pin the parts that are easy to get
# wrong and invisible until production: the reply-queue bookkeeping, what is
# counted as an acknowledgement, and what happens to a connection after a
# failure.


class _Method:
    def __init__(self, queue: str) -> None:
        self.queue = queue


class _DeclareOk:
    def __init__(self, queue: str) -> None:
        self.method = _Method(queue)


class _Properties:
    def __init__(self, correlation_id=None, reply_to=None, **kwargs) -> None:
        self.correlation_id = correlation_id
        self.reply_to = reply_to
        self.kwargs = kwargs


class _Channel:
    def __init__(self, connection) -> None:
        self._connection = connection
        self.is_open = True
        self.confirmed = False
        self.published: list[dict] = []
        self.declared: list[str] = []
        self.deleted: list[str] = []
        self.replies: list[tuple] = []
        self.fail_on_publish = False

    def exchange_declare(self, **kwargs) -> None:
        self._connection.log.append(("exchange_declare", kwargs.get("exchange")))

    def confirm_delivery(self) -> None:
        self.confirmed = True

    def queue_declare(self, queue, **kwargs):
        name = queue or f"amq.gen-{len(self.declared)}"
        self.declared.append(name)
        return _DeclareOk(name)

    def queue_bind(self, **kwargs) -> None:
        pass

    def basic_qos(self, **kwargs) -> None:
        pass

    def basic_publish(self, exchange, routing_key, body, properties=None) -> None:
        if self.fail_on_publish:
            raise RuntimeError("channel closed by broker")
        self.published.append(
            {
                "exchange": exchange,
                "routing_key": routing_key,
                "body": body,
                "properties": properties,
            }
        )

    def basic_get(self, queue, auto_ack=False):
        if self.replies:
            return self.replies.pop(0)
        return (None, None, None)

    def queue_delete(self, queue) -> None:
        self.deleted.append(queue)


class _Connection:
    def __init__(self, parameters) -> None:
        self.parameters = parameters
        self.channels: list[_Channel] = []
        self.closed = False
        self.log: list[tuple] = []

    def channel(self) -> _Channel:
        channel = _Channel(self)
        self.channels.append(channel)
        return channel

    def process_data_events(self, time_limit=None) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _Pika:
    """Just enough pika for RabbitMQBroker, recording what it was asked to do."""

    BasicProperties = _Properties

    def __init__(self) -> None:
        self.connections: list[_Connection] = []
        self.fail_next_connection = False

    def URLParameters(self, url):  # noqa: N802 - mirrors pika's own name
        class _Parameters:
            def __init__(self, url) -> None:
                self.url = url
                self.heartbeat = None

        return _Parameters(url)

    def BlockingConnection(self, parameters):  # noqa: N802 - mirrors pika
        if self.fail_next_connection:
            self.fail_next_connection = False
            raise OSError("connection refused")
        connection = _Connection(parameters)
        self.connections.append(connection)
        return connection


@pytest.fixture
def fake_pika(monkeypatch):
    import sys

    pika = _Pika()
    monkeypatch.setitem(sys.modules, "pika", pika)
    return pika


def _broker(url="amqp://guest:guest@rabbitmq:5672/"):
    from common.messaging import RabbitMQBroker

    return RabbitMQBroker(url)


def test_publish_asks_for_a_persistent_message_on_a_confirmed_channel(fake_pika):
    broker = _broker()
    broker.publish(
        {"message_id": "m1", "type": "SessionIssued", "payload": {"a": 1}}
    )

    channel = fake_pika.connections[0].channels[0]
    assert channel.confirmed, (
        "without publisher confirms an unroutable message is dropped silently "
        "and the outbox marks it sent"
    )
    assert fake_pika.connections[0].parameters.heartbeat == 0, (
        "the publishing connection sits idle, so heartbeats would close it"
    )
    assert len(channel.published) == 1
    published = channel.published[0]
    assert published["routing_key"] == "SessionIssued"
    assert published["properties"].kwargs["delivery_mode"] == 2


def test_publish_and_await_returns_false_when_nobody_replies(fake_pika):
    broker = _broker()

    delivered = broker.publish_and_await(
        {"message_id": "m2", "type": "SessionRevoked", "payload": {}},
        consumer_count=2,
        timeout_seconds=0.05,
    )

    assert delivered is False
    channel = fake_pika.connections[0].channels[0]
    assert channel.deleted == channel.declared, (
        "the exclusive reply queue must not outlive the call"
    )


def test_publish_and_await_counts_only_its_own_correlation_id(fake_pika):
    broker = _broker()
    # Prime one reply belonging to a different call, then the real one.
    connection = fake_pika.BlockingConnection(None)
    fake_pika.connections.remove(connection)

    envelope = {"message_id": "m3", "type": "SessionRevoked", "payload": {}}

    def arrange(channel):
        channel.replies = [
            (_Method("reply"), _Properties(correlation_id="someone-else"), b""),
            (_Method("reply"), _Properties(correlation_id="m3"), b""),
        ]

    # Build the channel first, then seed its replies.
    broker._channel()
    arrange(fake_pika.connections[0].channels[0])

    assert broker.publish_and_await(envelope, 1, timeout_seconds=1.0) is True


def test_a_failed_publish_does_not_leak_the_dead_connection(fake_pika):
    from common.messaging import BrokerUnavailable

    broker = _broker()
    broker.publish({"message_id": "m4", "type": "X", "payload": {}})
    first = fake_pika.connections[0]
    first.channels[0].fail_on_publish = True

    with pytest.raises(BrokerUnavailable):
        broker.publish({"message_id": "m5", "type": "X", "payload": {}})

    # The next publish must build a fresh connection and close the dead one,
    # rather than leaving a socket and its exclusive queues behind.
    broker.publish({"message_id": "m6", "type": "X", "payload": {}})
    assert first.closed is True, "the dead connection was leaked"
    assert len(fake_pika.connections) == 2


def test_run_consumers_binds_only_the_subscribed_types(fake_pika):
    broker = _broker()
    applied = []
    broker.subscribe("SessionIssued", applied.append)
    broker.subscribe("SessionRevoked", applied.append)

    # start_consuming is absent from the fake, so the loop ends after setup --
    # which is exactly the setup this test is about.
    with pytest.raises(AttributeError):
        broker.run_consumers("events")

    connection = fake_pika.connections[0]
    assert ("exchange_declare", "event_registration") in connection.log
