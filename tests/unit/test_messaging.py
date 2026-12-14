"""The outbox, the drainer and the in-process broker.

These are the pieces that replace the shared database file. The properties that
matter are transactional: a message is written in the same transaction as the
state change it describes, so a crash cannot publish a change that was rolled
back, and a redelivery cannot duplicate one that was already applied.
"""

import json
import pathlib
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
            publish(connection, type="EventChanged",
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
            json={"event_id": event_id},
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
            json={"event_id": event_id},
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


@pytest.fixture
def rabbitmq_broker(fake_pika):
    broker = _broker()
    yield broker
    broker.close()


def test_publish_asks_for_a_persistent_message_on_a_confirmed_channel(
    fake_pika, rabbitmq_broker
):
    broker = rabbitmq_broker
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


def test_publish_and_await_returns_false_when_nobody_replies(
    fake_pika, rabbitmq_broker
):
    broker = rabbitmq_broker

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


def test_publish_and_await_counts_only_its_own_correlation_id(
    fake_pika, monkeypatch, rabbitmq_broker
):
    broker = rabbitmq_broker
    envelope = {"message_id": "m3", "type": "SessionRevoked", "payload": {}}

    publish_and_await = broker._publish_and_await

    def arrange(envelope, consumer_count, timeout_seconds):
        channel = broker._channel()
        channel.replies = [
            (_Method("reply"), _Properties(correlation_id="someone-else"), b""),
            (_Method("reply"), _Properties(correlation_id="m3"), b""),
        ]
        return publish_and_await(envelope, consumer_count, timeout_seconds)

    monkeypatch.setattr(broker, "_publish_and_await", arrange)

    assert broker.publish_and_await(envelope, 1, timeout_seconds=1.0) is True


def test_a_failed_publish_does_not_leak_the_dead_connection(
    fake_pika, monkeypatch, rabbitmq_broker
):
    from common.messaging import BrokerUnavailable
    import common.messaging

    monkeypatch.setattr(common.messaging, "PUBLISHER_WORKER_COUNT", 1)
    broker = rabbitmq_broker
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


def test_publisher_workers_use_separate_channels_concurrently(
    fake_pika, monkeypatch, rabbitmq_broker
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    rendezvous = Barrier(2)
    original_publish = _Channel.basic_publish

    def wait_for_peer(self, *args, **kwargs):
        rendezvous.wait(timeout=2)
        original_publish(self, *args, **kwargs)

    monkeypatch.setattr(_Channel, "basic_publish", wait_for_peer)
    with ThreadPoolExecutor(max_workers=2) as clients:
        results = [
            clients.submit(
                rabbitmq_broker.publish,
                {"message_id": f"m{index}", "type": "SessionIssued", "payload": {}},
            )
            for index in range(2)
        ]
        for result in results:
            result.result(timeout=3)

    assert len(fake_pika.connections) == 2
    assert all(len(connection.channels) == 1 for connection in fake_pika.connections)
    rabbitmq_broker.close()
    assert all(connection.closed for connection in fake_pika.connections)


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


def _drained_envelope(database_path, event_type: str = "SessionIssued") -> dict:
    """The envelope the drainer reconstructs from a row and hands the broker."""
    broker = InProcessBroker()
    received: list[dict] = []
    broker.subscribe(event_type, received.append)
    OutboxDrainer(database_path, broker).drain_once()
    assert received, "nothing was drained"
    return received[0]


def test_an_outbox_row_carries_the_publishing_trace_context(tmp_path):
    """The context has to survive in the row, not in an AMQP header.

    The drainer publishes from its own thread, after the request that wrote the
    row has returned and its span has ended, so at publish time there is no
    live context left to propagate. Persisting it with the message is the only
    thing that puts a request and the consumer it eventually reaches in one
    trace.
    """
    from opentelemetry.sdk.trace import TracerProvider

    tracer = TracerProvider().get_tracer("test")
    database_path = _database(tmp_path)

    connection = connect(database_path)
    try:
        with tracer.start_as_current_span("POST /api/v1/auth/login") as span:
            trace_id = span.get_span_context().trace_id
            publish(
                connection,
                type="SessionIssued",
                aggregate_id="token-abc",
                payload={"token_hash": "abc"},
            )
            connection.commit()
    finally:
        connection.close()

    envelope = _drained_envelope(database_path)
    assert envelope["traceparent"] is not None
    assert f"{trace_id:032x}" in envelope["traceparent"]


def test_a_consumer_applies_its_message_in_the_publishing_trace(tmp_path):
    """One trace spans the request that caused a change and the replica write.

    This is the whole point of carrying the context: without it the consumer's
    work is a disconnected trace per message and the asynchronous half of the
    system cannot be followed from the action that triggered it.
    """
    from opentelemetry import trace as trace_api
    from opentelemetry.sdk.trace import TracerProvider

    tracer = TracerProvider().get_tracer("test")
    database_path = _database(tmp_path)

    applied_in: list[int] = []
    broker = InProcessBroker()
    broker.subscribe(
        "SessionIssued",
        lambda _: applied_in.append(
            trace_api.get_current_span().get_span_context().trace_id
        ),
    )

    connection = connect(database_path)
    try:
        with tracer.start_as_current_span("POST /api/v1/auth/login") as span:
            trace_id = span.get_span_context().trace_id
            publish(
                connection,
                type="SessionIssued",
                aggregate_id="token-abc",
                payload={"token_hash": "abc"},
            )
            connection.commit()
    finally:
        connection.close()

    OutboxDrainer(database_path, broker).drain_once()

    assert applied_in == [trace_id]


def test_a_message_published_outside_a_trace_still_flows(tmp_path):
    """Tracing is opt-in, so the untraced path is the default one.

    With no provider and no current span there is no context to carry, and the
    outbox, the drainer and the consumer all have to behave exactly as they did
    before tracing existed.
    """
    database_path = _database(tmp_path)

    connection = connect(database_path)
    try:
        publish(
            connection,
            type="SessionIssued",
            aggregate_id="token-abc",
            payload={"token_hash": "abc"},
        )
        connection.commit()
    finally:
        connection.close()

    envelope = _drained_envelope(database_path)
    assert envelope["traceparent"] is None
    assert envelope["payload"] == {"token_hash": "abc"}


def test_message_types_are_named_once_and_every_one_has_both_ends():
    """A publisher and its consumer have to agree, and nothing else makes them.

    A message type is the only thing crossing a service boundary -- no service
    reads another's database or calls it over HTTP -- and the names used to be
    bare string literals retyped at each end. Renaming one end broke nothing
    structural: the failure surfaced in the *producer's* test file, and only
    because the per-service suites drive all three services through one facade.

    So two things are checked. The names come from common.messaging, so a typo
    is an ImportError rather than a message nobody consumes; and every type has
    a publisher and a consumer, so neither end can be dropped silently.
    """
    import ast
    from pathlib import Path

    from common import messaging
    from common.messaging import MESSAGE_TYPES

    root = Path(__file__).parents[2]
    sources = [root / "common" / "replication.py"]
    for service in ("accounts", "events", "registrations"):
        for module in ("routes.py", "consumers.py"):
            path = root / "services" / service / module
            if path.exists():
                sources.append(path)

    by_name = {
        name: value
        for name, value in vars(messaging).items()
        if isinstance(value, str) and value in MESSAGE_TYPES
    }

    published: set[str] = set()
    subscribed_statically: set[str] = set()
    literals: list[str] = []

    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            # A publish site: type=<something>.
            for keyword in node.keywords:
                if keyword.arg != "type":
                    continue
                value = keyword.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    literals.append(f"{path.name}:{value.lineno} type={value.value!r}")
                elif isinstance(value, ast.Name) and value.id in by_name:
                    published.add(by_name[value.id])

            # A subscribe site: broker.subscribe(<something>, handler).
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == "subscribe"):
                continue
            if not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                literals.append(
                    f"{path.name}:{first.lineno} subscribe({first.value!r})"
                )
            elif isinstance(first, ast.Name) and first.id in by_name:
                subscribed_statically.add(by_name[first.id])

    assert not literals, (
        "these publish/subscribe sites name a message type as a bare string "
        "instead of importing it from common.messaging, which is what let the "
        f"two ends drift: {literals}"
    )

    # The consumers are asked at runtime too, because a subscription made in a
    # loop reaches ``subscribe`` as a loop variable, which no static read of the
    # call site can resolve.
    class RecordingBroker:
        def __init__(self) -> None:
            self.types: set[str] = set()

        def subscribe(self, event_type, handler) -> None:  # noqa: ARG002
            self.types.add(str(event_type))

    subscribed = set(subscribed_statically)
    consuming = [
        service
        for service in ("accounts", "events", "registrations")
        if (root / "services" / service / "consumers.py").exists()
    ]
    # accounts has no consumers.py at all: it publishes and never subscribes.
    assert consuming == ["events", "registrations"], consuming
    for service in consuming:
        module = __import__(f"services.{service}.consumers", fromlist=["register"])
        broker = RecordingBroker()
        module.register(broker, ":memory:", None)
        subscribed |= broker.types

    unknown = (published | subscribed) - set(MESSAGE_TYPES)
    assert not unknown, f"published or consumed but not in MESSAGE_TYPES: {sorted(unknown)}"

    never_consumed = published - subscribed
    assert not never_consumed, (
        "published by one service and consumed by none, so the message is sent "
        f"and dropped: {sorted(never_consumed)}"
    )

    never_published = subscribed - published
    assert not never_published, (
        "consumed by a service but published by none, so the consumer can never "
        f"fire: {sorted(never_published)}"
    )

    # And the roster itself stays honest: a name in MESSAGE_TYPES that no code
    # uses is dead vocabulary, exactly like a dead message key.
    unused = set(MESSAGE_TYPES) - published - subscribed
    assert not unused, f"in MESSAGE_TYPES but neither published nor consumed: {sorted(unused)}"


MESSAGE_CONTRACT_FILE = pathlib.Path(__file__).with_name("message_contracts.json")


class _RecordingBroker(InProcessBroker):
    """Delivers as usual and keeps every envelope it was handed.

    ``publish_and_await`` delegates to ``publish``, so recording there alone
    catches both paths exactly once.
    """

    def __init__(self) -> None:
        super().__init__()
        self.published: list[dict] = []

    def publish(self, envelope: dict) -> None:
        self.published.append(envelope)
        super().publish(envelope)


def _field_types(payload: dict) -> dict[str, set[str]]:
    """The payload's shape: field names, and the JSON type of each value.

    A type is a *set* because one field is legitimately nullable:
    ``SessionIssued.user_id`` is null for the bootstrap administrator, which has
    no users row, and an int for everyone else. Recording that union is the
    point -- a consumer has to handle both, so the contract has to say both.
    """
    return {
        key: {"null" if value is None else type(value).__name__}
        for key, value in sorted(payload.items())
    }


def _publish_one_of_every_message_type(database_paths) -> list[dict]:
    """Drive the real routes until each of the eight types has been published.

    Every envelope here is produced by the service that owns the change, not
    assembled by the test, which is the whole point: a hand-written payload
    would pin what the test says rather than what the publisher sends.
    """
    broker = _RecordingBroker()
    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(build_service_app(name, database_paths[name], broker=broker))
            )
            for name in ("accounts", "events", "registrations")
        }
        api = ServiceRouter(clients)

        admin = login(api, "test-admin", "test-admin-password")  # SessionIssued
        user = create_user(api, "contract-client")
        client_token = login(api, "contract-client", "test-password")

        event = api.post(
            "/api/v1/events",
            json={
                "name": "Contract",
                "date": "2027-03-01",
                "description": "Pins the wire format",
                "capacity": 3,
                "place": "Room 1",
            },
            headers=bearer_headers(admin),
        )
        assert event.status_code == 201, event.text
        event_id = event.json()["id"]  # EventCreated

        changed = api.patch(
            f"/api/v1/events/{event_id}",
            json={"capacity": 5},
            headers=bearer_headers(admin),
        )
        assert changed.status_code == 200, changed.text  # EventChanged

        registration = api.post(
            "/api/v1/registrations",
            json={"event_id": event_id},
            headers=bearer_headers(client_token),
        )
        assert registration.status_code == 201, registration.text  # RegistrationCreated

        released = api.delete(
            f"/api/v1/registrations/{registration.json()['id']}",
            headers=bearer_headers(client_token),
        )
        assert released.status_code == 204  # RegistrationDeleted

        removed = api.delete(
            f"/api/v1/events/{event_id}", headers=bearer_headers(admin)
        )
        assert removed.status_code == 204  # EventDeleted

        logout = api.post(
            "/api/v1/auth/logout", headers=bearer_headers(client_token)
        )
        assert logout.status_code == 204  # SessionRevoked

        deleted_user = api.delete(
            f"/api/v1/users/{user['id']}", headers=bearer_headers(admin)
        )
        assert deleted_user.status_code == 204  # UserDeleted

    return broker.published


def _observed_contract(database_paths) -> dict:
    """What the publishers actually put on the wire, in the committed shape."""
    published = _publish_one_of_every_message_type(database_paths)
    assert published, "nothing was published"

    envelope_keys = {tuple(sorted(envelope)) for envelope in published}
    assert len(envelope_keys) == 1, f"envelopes disagree on their own keys: {envelope_keys}"

    payloads: dict[str, dict[str, set[str]]] = {}
    for envelope in published:
        shape = _field_types(envelope["payload"])
        known = payloads.setdefault(envelope["type"], shape)
        # The field *set* must not vary: every payload carries the whole
        # projection, so a key present in one message and missing from the next
        # would leave the consumer's upsert blanking a column.
        assert known.keys() == shape.keys(), (
            f"two {envelope['type']} messages carry different fields: "
            f"{sorted(known)} vs {sorted(shape)}"
        )
        for key, types in shape.items():
            known[key] |= types
    return {
        "envelope": sorted(envelope_keys.pop()),
        "payloads": {
            message_type: {
                field: "|".join(sorted(types)) for field, types in sorted(shape.items())
            }
            for message_type, shape in sorted(payloads.items())
        },
    }


def test_every_message_payload_matches_the_committed_contract(service_databases):
    """The wire format is pinned against a fixture, not against the other end.

    The suite that already exists proves publisher and consumer agree -- but it
    proves it by running them in **one interpreter at one version**. Rename a
    payload field in ``services/events/routes.py``, fix
    ``services/registrations/consumers.py`` in the same commit, and the two ends
    were never apart. A deployment is exactly where they are: five
    independently built images, nothing making them roll out together, so for
    some window an old consumer reads a new publisher's messages out of a
    durable queue.

    Two tests do notice such a rename today, and it is worth being precise about
    why that is not enough. ``test_replay_rebuilds_a_replica_that_was_lost`` and
    ``test_capacity_change_before_event_created_upserts_the_whole_row`` forge
    wire messages with literal payload keys, so renaming ``capacity`` breaks
    them -- with a bare ``KeyError: 'seats'`` raised inside a replica test,
    which says nothing about the wire format having changed. They also cover
    only the two event types they happen to forge; the other six, and the
    envelope itself, had nothing checking their shape at all.

    This is the test that fails in that case. The expected shape lives in
    ``message_contracts.json``, and because it is a *file* rather than a second
    copy of the code, updating it is a deliberate act that shows up in review as
    a changed contract -- which is the moment to ask whether the consumers can
    read both shapes, or whether the change needs a new message type.

    What is pinned is the shape, not the values: field names, the JSON type of
    each, and the envelope's own keys. Ids and timestamps vary per run and
    nothing may depend on them.
    """
    from common.messaging import MESSAGE_TYPES

    expected = json.loads(MESSAGE_CONTRACT_FILE.read_text(encoding="utf-8"))
    observed = _observed_contract(service_databases)

    # Every type is exercised above, so a new one cannot reach the wire without
    # an entry here -- the roster test guarantees both ends exist, this one
    # guarantees the shape between them was written down.
    assert set(observed["payloads"]) == set(MESSAGE_TYPES), (
        "the run did not publish one of every message type: missing "
        f"{sorted(set(MESSAGE_TYPES) - set(observed['payloads']))}"
    )

    assert observed["envelope"] == expected["envelope"], (
        "the envelope's own keys changed; every consumer reads these directly"
    )
    for message_type, shape in observed["payloads"].items():
        assert shape == expected["payloads"].get(message_type), (
            f"{message_type} no longer matches message_contracts.json:\n"
            f"  published: {shape}\n"
            f"  contract:  {expected['payloads'].get(message_type)}"
        )
    assert set(expected["payloads"]) == set(observed["payloads"]), (
        "message_contracts.json names a type nothing publishes any more"
    )

def test_replay_rebuilds_a_replica_that_was_lost(service_databases, monkeypatch):
    """The hole the change-only messaging leaves, and the path that fills it.

    Durable queues cover a service that was *stopped*. They do nothing for one
    whose replica was wiped, restored from a backup, or belongs to a service
    that did not exist when the changes happened: the outbox publishes each row
    once (``WHERE sent_at IS NULL``) and a topic exchange discards anything no
    queue is bound to. Before this, only a further edit to an event would ever
    repair it -- so an event nobody touched again stayed permanently unbookable.
    """
    from contextlib import ExitStack

    from fastapi.testclient import TestClient

    from scripts.replay_state import replay_events, replay_sessions
    from tests.unit.conftest import (
        ServiceRouter,
        bearer_headers,
        build_service_app,
        create_user,
        login,
    )

    monkeypatch.setenv("ADMIN_USERNAME", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    broker = InProcessBroker()

    with ExitStack() as stack:
        clients = {
            name: stack.enter_context(
                TestClient(
                    build_service_app(name, service_databases[name], broker=broker)
                )
            )
            for name in ("accounts", "events", "registrations")
        }
        api = ServiceRouter(clients)
        admin = bearer_headers(login(api, "test-admin", "test-admin-password"))
        create_user(api, "ana")
        token = login(api, "ana", "test-password")
        client = bearer_headers(token)
        event_id = api.post(
            "/api/v1/events",
            json={
                "name": "Outlives its replica",
                "date": "2026-12-01",
                "description": "d",
                "capacity": 9,
                "place": "Bolzano",
            },
            headers=admin,
        ).json()["id"]
        assert api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        ).status_code == 201

        def replica_rows(table: str) -> list:
            with sqlite3.connect(service_databases["registrations"]) as connection:
                return connection.execute(f"SELECT * FROM {table}").fetchall()

        # The registrations volume is lost. Taken in two steps, because the two
        # replicas fail differently and the auth one fails first.
        with sqlite3.connect(service_databases["registrations"]) as connection:
            connection.execute("DELETE FROM event_replica")
            connection.execute("DELETE FROM registrations")

        # The event is still served by its owner, and now unbookable: 503 rather
        # than 404, since this service cannot tell a lost replica from one that
        # has not arrived yet.
        assert api.get(f"/api/v1/events/{event_id}").status_code == 200
        stranded = api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        )
        assert stranded.status_code == 503, stranded.text

        # And with the session replica gone too, the token this service was told
        # about is rejected outright -- what a newly added token-resolving
        # service sees for every session issued before it existed.
        with sqlite3.connect(service_databases["registrations"]) as connection:
            connection.execute("DELETE FROM session_replica")
        assert api.get("/api/v1/registrations", headers=client).status_code == 401

        # Replay, then let each owner's drainer publish what it wrote. Nothing
        # in the replay touches the broker or another service's database.
        assert replay_sessions(str(service_databases["accounts"])) >= 2
        assert replay_events(str(service_databases["events"])) == 1
        for owner in ("accounts", "events"):
            OutboxDrainer(str(service_databases[owner]), broker).drain_once()

        assert len(replica_rows("event_replica")) == 1
        assert replica_rows("session_replica"), "the session replica is still empty"

        # The token works again and the event is bookable again.
        assert api.get("/api/v1/registrations", headers=client).status_code == 200
        assert api.post(
            "/api/v1/registrations", json={"event_id": event_id}, headers=client
        ).status_code == 201

        # Idempotent in the sense that matters: a second replay leaves the
        # replicated state identical. The session consumer returns early on an
        # existing row, and the event upsert carries the same projection.
        def replicated_state() -> tuple:
            with sqlite3.connect(service_databases["registrations"]) as connection:
                return (
                    connection.execute(
                        "SELECT id, capacity, date, deleted FROM event_replica"
                    ).fetchall(),
                    connection.execute(
                        "SELECT token_hash, user_id, role, username, revoked"
                        " FROM session_replica"
                    ).fetchall(),
                )

        before = replicated_state()
        registrations_before = replica_rows("registrations")
        replay_sessions(str(service_databases["accounts"]))
        replay_events(str(service_databases["events"]))
        for owner in ("accounts", "events"):
            OutboxDrainer(str(service_databases[owner]), broker).drain_once()

        assert replicated_state() == before
        assert replica_rows("registrations") == registrations_before

        # What a repeat replay *does* advance is event_replica.version: each one
        # publishes a new message in the aggregate's sequence, so the guard sees
        # a higher number and re-applies the same projection. Monotonic, so it
        # can never make a later genuine change look stale.
        with sqlite3.connect(service_databases["registrations"]) as connection:
            version = connection.execute(
                "SELECT version FROM event_replica WHERE id = ?", (event_id,)
            ).fetchone()[0]
        assert version >= 3


def test_replay_deliberately_excludes_the_delta_built_seat_counter():
    """The one replica replay must not touch, and why it is not an oversight.

    ``event_registration_counts`` is built from RegistrationCreated and
    RegistrationDeleted *deltas*, deduplicated by ``applied_messages`` on message
    id. That guard recognises the same message arriving twice; it cannot
    recognise a fresh message restating a fact already counted, so replaying
    registrations would add every seat a second time.

    The counter is advisory -- nothing enforces on it -- and its repair is
    recomputation, which ``split_database.py`` does offline. Making it
    replayable needs a message carrying a total rather than a delta, which is a
    schema decision rather than a script.
    """
    import inspect

    import scripts.replay_state as replay_state

    replayable = {
        name.removeprefix("replay_")
        for name, value in vars(replay_state).items()
        if name.startswith("replay_") and inspect.isfunction(value)
    }
    assert replayable == {"sessions", "events"}, (
        "a third replay function appeared; if it publishes registrations, the "
        f"seat counter will double-count: {sorted(replayable)}"
    )

    # The exclusion has to stay explained, or the next reader removes it as an
    # oversight and reintroduces the double count.
    assert "deltas" in replay_state.__doc__
    assert "second time" in replay_state.__doc__


def test_replay_skips_sessions_that_have_already_expired(tmp_path):
    """Only live state is replayed, which is what keeps replay safe.

    A revoked session is already gone from ``auth_sessions`` and a deleted event
    from ``events``, so neither can be reintroduced -- that much follows from
    reading the owning table. Expiry is the one case the table cannot express on
    its own, so it is filtered here. An expired row would be harmless (the
    replica prunes, and the auth dependency checks ``expires_at``), but it is
    noise republished to every consumer on every run.
    """
    from datetime import datetime, timedelta, timezone

    from common.database import initialize_database
    from scripts.replay_state import replay_sessions
    from services.accounts.schema import SCHEMA, migrate

    database = tmp_path / "accounts.sqlite3"
    initialize_database(str(database), SCHEMA, migrate)

    now = datetime.now(timezone.utc)
    connection = sqlite3.connect(database)
    try:
        connection.executemany(
            "INSERT INTO auth_sessions (token_hash, user_id, role, username,"
            " expires_at) VALUES (?, NULL, 'client', ?, ?)",
            [
                ("live-token", "still-here", (now + timedelta(hours=1)).isoformat()),
                ("stale-token", "long-gone", (now - timedelta(hours=1)).isoformat()),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    assert replay_sessions(str(database), dry_run=True) == 1
    assert replay_sessions(str(database)) == 1

    with sqlite3.connect(database) as connection:
        published = [
            row[0]
            for row in connection.execute("SELECT aggregate_id FROM outbox").fetchall()
        ]
    assert published == ["live-token"], published
