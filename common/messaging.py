"""The transactional outbox, its drainer, and the brokers that carry messages.

With the database split, a service learns about another service's data from
messages rather than a join. Two properties make that safe, and both live here:

*   **A message is written in the same transaction as the state change it
    describes.** ``publish`` only inserts; the caller commits. A crash between
    the change and the publish is therefore impossible, and a rolled-back change
    publishes nothing.
*   **Delivery is at least once, so every consumer must be idempotent.** Each
    message carries a ``version`` that counts up per aggregate, which is what
    lets a consumer recognise a replay or an out-of-order arrival and ignore it.

The broker is never on a read path: replicas are local tables, so a service
answers a GET with the broker down. Logout is the one deliberate exception, and
it uses ``publish_and_await``.
"""

import json
import logging
import os
import queue
import sqlite3
import threading
import time
import uuid
from concurrent.futures import Future
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Protocol, TypeVar

from common.database import connect
from common.tracing import (
    continue_trace,
    inject_trace_context,
    producer_span,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: How a service waits for a replica row that a message has not delivered yet.
#: Five attempts 50ms apart: long enough to cover an ordinary broker round trip,
#: short enough that a genuinely missing row still fails the request promptly.
RETRY_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 0.05

#: How long a write that must be confirmed everywhere waits for acknowledgement
#: before giving up. Only logout uses it.
ACK_TIMEOUT_SECONDS = 5.0

# Each publisher worker owns its own Pika connection and channel. Logout can
# wait for acknowledgements concurrently without sharing a non-thread-safe
# BlockingConnection.
PUBLISHER_WORKER_COUNT = 8

#: How long the drainer sleeps when no commit has signalled it. A missed signal
#: costs a second of latency, not a stuck message.
DRAIN_BACKSTOP_SECONDS = 1.0


class _PublisherWorker:
    """Run broker operations on one thread that owns its Pika connection."""

    def __init__(self, close_connection: Callable[[], None], name: str) -> None:
        self._close_connection = close_connection
        self._tasks: queue.Queue[
            tuple[Callable[[], None | bool], Future[None | bool]] | None
        ] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(self, operation: Callable[[], None | bool]) -> Future[None | bool]:
        future: Future[None | bool] = Future()
        self._tasks.put((operation, future))
        return future

    def stop(self) -> None:
        self._tasks.put(None)

    def join(self) -> None:
        self._thread.join()

    def _run(self) -> None:
        while True:
            task = self._tasks.get()
            if task is None:
                self._close_connection()
                return

            operation, future = task
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(operation())
            except BaseException as error:
                future.set_exception(error)


class BrokerUnavailable(Exception):
    """The transport could not be reached.

    Distinct from a handler failing. An unreachable broker is a transient
    condition the outbox is built to ride out; a handler that raises is a bug
    whose exception must reach the consumer process and stop it.
    """


#: The outbox table, identical in every service: one table definition, because
#: every service publishes the same way and ``migrate_outbox`` below already
#: assumes the shape is the same everywhere. Each service's ``schema.py``
#: interpolates this into its own SCHEMA, so it still chooses to have an outbox
#: -- database-per-service is about separate files, not about retyping the DDL.
#:
#: Adding a column here means adding an idempotent step to ``migrate_outbox``
#: too, or an existing database will not gain it.
OUTBOX_SCHEMA = """CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    sent_at TEXT,
    -- The trace the change was made in, as a W3C traceparent, so the consumer
    -- that eventually applies this message can continue that trace instead of
    -- starting one of its own. It has to live in the row rather than in a
    -- message header: the drainer publishes long after the request's span
    -- ended. NULL whenever tracing is off, which is the default.
    traceparent TEXT
);

CREATE INDEX IF NOT EXISTS outbox_unsent ON outbox (sent_at, id);

-- Numbering reads MAX(version) for one aggregate on every publish, so without
-- this it full-scans a table that only ever grows. UNIQUE is the guard: a
-- duplicate (aggregate_id, version) means two writers numbered outside the
-- write lock, and failing the request is far better than a replica that
-- silently disagrees with its owner.
CREATE UNIQUE INDEX IF NOT EXISTS outbox_aggregate
    ON outbox (aggregate_id, version);
"""


#: What counts as "the broker is down" rather than "this message is broken".
#: Only these are absorbed by the drainer; anything else propagates.
TRANSPORT_ERRORS = (BrokerUnavailable, ConnectionError, OSError, TimeoutError)


# --- The message vocabulary -------------------------------------------------
#
# A message type is the only thing binding a publisher to a consumer in another
# service: nothing else crosses the boundary, since no service may read another's
# database or call it over HTTP. Those names used to be bare string literals
# retyped at each end -- `type="EventChanged"` in services/events/routes.py and
# ("EventCreated", "EventChanged") in services/registrations/consumers.py, with
# only spelling holding them together.
#
# Renaming one end then failed nothing structural: the break showed up in the
# *producer's* test file, and only because the per-service suites drive all three
# services through one facade. Naming them here makes the link an import, so a
# typo is an ImportError at startup rather than a message nobody consumes.
#
# This is vocabulary, not a schema: the payload a type carries is still each
# service's own business, as is which types it publishes or subscribes to.
SESSION_ISSUED = "SessionIssued"
SESSION_REVOKED = "SessionRevoked"
USER_DELETED = "UserDeleted"
EVENT_CREATED = "EventCreated"
EVENT_CHANGED = "EventChanged"
EVENT_DELETED = "EventDeleted"
REGISTRATION_CREATED = "RegistrationCreated"
REGISTRATION_DELETED = "RegistrationDeleted"

#: Every type the application publishes, for the test that holds the two ends
#: together. A type here with no publisher, or none with no consumer, is a
#: message that either never arrives or never leaves.
MESSAGE_TYPES = (
    SESSION_ISSUED,
    SESSION_REVOKED,
    USER_DELETED,
    EVENT_CREATED,
    EVENT_CHANGED,
    EVENT_DELETED,
    REGISTRATION_CREATED,
    REGISTRATION_DELETED,
)


class Broker(Protocol):
    """What a publisher and a consumer need from a transport."""

    def publish(self, envelope: dict) -> None: ...

    def subscribe(
        self, event_type: str, handler: Callable[[dict], None]
    ) -> None: ...

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        """Publish and wait for ``consumer_count`` consumers to have applied it.

        Returns False on timeout, which the caller must treat as "not done".
        """
        ...


def publish(
    connection: sqlite3.Connection,
    *,
    type: str,
    aggregate_id: str,
    payload: dict,
) -> dict:
    """Write one message to the outbox, inside the caller's transaction.

    Deliberately does not commit: the caller's commit is what makes both the
    state change and its message durable, together or not at all.

    Returns the envelope, so a caller that must wait for delivery -- logout --
    can hand exactly this message to the broker before deciding to commit.
    """
    envelope = make_envelope(
        connection, type=type, aggregate_id=aggregate_id, payload=payload
    )
    write_envelope(connection, envelope)
    return envelope


def make_envelope(
    connection: sqlite3.Connection,
    *,
    type: str,
    aggregate_id: str,
    payload: dict,
) -> dict:
    """Number a message without writing anything.

    Split out from ``publish`` for the one caller -- logout -- that has to hand
    the message to the broker *before* it opens a write transaction. Awaiting
    delivery while holding one would block the consumer that has to acknowledge
    it, which in a deployment sharing a file is a deadlock and in any deployment
    is a lock held across a network round trip.
    """
    version = connection.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM outbox WHERE aggregate_id = ?",
        (aggregate_id,),
    ).fetchone()[0]
    return {
        "message_id": uuid.uuid4().hex,
        "type": type,
        "aggregate_id": aggregate_id,
        "version": version,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
        # Captured here, while the request that caused the change is still the
        # current span. By the time the drainer publishes this message that
        # span has ended, so this is the only chance to record it.
        "traceparent": inject_trace_context(),
    }


def write_envelope(connection: sqlite3.Connection, envelope: dict) -> None:
    """Put an already-numbered message in the outbox, in the caller's transaction."""
    connection.execute(
        """
        INSERT INTO outbox
            (message_id, type, aggregate_id, version, payload, occurred_at,
             traceparent)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            envelope["message_id"],
            envelope["type"],
            envelope["aggregate_id"],
            envelope["version"],
            json.dumps(envelope["payload"]),
            envelope["occurred_at"],
            envelope.get("traceparent"),
        ),
    )


def _envelope(row: sqlite3.Row) -> dict:
    return {
        "message_id": row["message_id"],
        "type": row["type"],
        "aggregate_id": row["aggregate_id"],
        "version": row["version"],
        "occurred_at": row["occurred_at"],
        "payload": json.loads(row["payload"]),
        "traceparent": row["traceparent"],
    }


def migrate_outbox(connection: sqlite3.Connection) -> None:
    """Add the traceparent column to an outbox table that predates tracing.

    Every service's outbox is the same table, and all of its SQL lives in this
    module -- ``OUTBOX_SCHEMA`` creates it, this upgrades it -- so the two
    cannot drift apart. Each service's own ``migrate`` calls this. Idempotent,
    like every migration here: a database already carrying the column is left
    alone.
    """
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(outbox)")}
    if columns and "traceparent" not in columns:
        connection.execute("ALTER TABLE outbox ADD COLUMN traceparent TEXT")


class InProcessBroker:
    """A broker that delivers synchronously, for the unit suite.

    Handlers run inside ``publish``, so a test never has to wait. That makes it
    a stricter transport than RabbitMQ, not a looser one: anything that depends
    on ordering or on a handler having finished already holds here.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[[dict], None]]] = {}

    def subscribe(self, event_type: str, handler: Callable[[dict], None]) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    def publish(self, envelope: dict) -> None:
        for handler in list(self._handlers.get(envelope["type"], ())):
            with continue_trace(
                envelope.get("traceparent"), f"apply {envelope['type']}"
            ):
                handler(envelope)

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        handlers = self._handlers.get(envelope["type"], ())
        self.publish(envelope)
        return len(handlers) >= consumer_count


class OutboxDrainer:
    """Forwards committed outbox rows to the broker, oldest first.

    ``signal()`` is called right after a commit, so a message normally reaches
    the broker in milliseconds. The backstop timer covers a signal that was
    missed because the drainer was mid-pass.
    """

    def __init__(
        self,
        database_path: str,
        broker: Broker,
        drain_on_signal: bool = False,
    ) -> None:
        self._database_path = database_path
        self._broker = broker
        self._drain_on_signal = drain_on_signal
        self._wake = threading.Event()
        self._stop = threading.Event()

    @property
    def drains_on_signal(self) -> bool:
        return self._drain_on_signal

    def signal(self) -> None:
        # drain_on_signal is for the unit suite: it makes a commit's messages
        # arrive before the request returns, so no test has to sleep or poll.
        if self._drain_on_signal:
            self.drain_once()
            return
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def drain_once(self) -> int:
        """Send every unsent row. Returns how many were sent."""
        connection = connect(self._database_path)
        try:
            rows = connection.execute(
                """
                SELECT id, message_id, type, aggregate_id, version, payload,
                       occurred_at, traceparent
                FROM outbox
                WHERE sent_at IS NULL
                ORDER BY id
                """
            ).fetchall()
            sent = 0
            for row in rows:
                try:
                    # Published before it is marked: a crash in between
                    # redelivers, which at-least-once delivery already requires
                    # consumers to tolerate. Marking first could lose the
                    # message entirely.
                    self._broker.publish(_envelope(row))
                except TRANSPORT_ERRORS:
                    # The broker is down. The row stays unsent and the next pass
                    # picks it up, which is the whole reason the request did not
                    # have to wait for delivery. Nothing is lost and nothing
                    # fails: only logout treats delivery as part of its answer.
                    logger.warning(
                        "outbox: broker unreachable, %d message(s) still waiting",
                        len(rows) - sent,
                    )
                    break
                connection.execute(
                    "UPDATE outbox SET sent_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), row["id"]),
                )
                connection.commit()
                sent += 1
            return sent
        finally:
            connection.close()

    def run_forever(self) -> None:
        while not self._stop.is_set():
            self.drain_once()
            self._wake.wait(DRAIN_BACKSTOP_SECONDS)
            self._wake.clear()


def retry_lookup(
    lookup: Callable[[], T | None],
    attempts: int = RETRY_ATTEMPTS,
    delay_seconds: float = RETRY_DELAY_SECONDS,
) -> T | None:
    """Call ``lookup`` until it returns something, or give up.

    This is how a service absorbs the gap between a message being published and
    its replica row being written -- a login followed immediately by a request,
    for instance.
    """
    for attempt in range(attempts):
        value = lookup()
        if value is not None:
            return value
        if delay_seconds and attempt + 1 < attempts:
            time.sleep(delay_seconds)
    return None


class Outbox:
    """What a route uses to publish: write in my transaction, then flush.

    Holding the drainer here keeps the route code free of "if there is a broker"
    branches -- a service built without one simply has nothing to flush.
    """

    def __init__(
        self,
        drainer: OutboxDrainer | None = None,
        broker: Broker | None = None,
    ) -> None:
        self._drainer = drainer
        self._broker = broker

    def publish(
        self,
        connection: sqlite3.Connection,
        *,
        type: str,
        aggregate_id: str,
        payload: dict,
    ) -> dict:
        return publish(
            connection, type=type, aggregate_id=aggregate_id, payload=payload
        )

    def make_envelope(
        self,
        connection: sqlite3.Connection,
        *,
        type: str,
        aggregate_id: str,
        payload: dict,
    ) -> dict:
        return make_envelope(
            connection, type=type, aggregate_id=aggregate_id, payload=payload
        )

    def write_envelope(
        self, connection: sqlite3.Connection, envelope: dict
    ) -> None:
        write_envelope(connection, envelope)

    def await_delivery(
        self,
        envelope: dict,
        consumer_count: int,
        timeout_seconds: float = ACK_TIMEOUT_SECONDS,
    ) -> bool:
        """Deliver now and report whether every consumer applied it.

        Called before the commit, so a caller that cannot get an acknowledgement
        can abandon the whole change. The message is therefore delivered ahead of
        the commit that makes it durable: if the process dies in between, the
        consumers have revoked something the owner still considers live, which
        fails closed. The outbox row then redelivers after the commit, which is
        harmless because every handler is idempotent.

        Without a broker there is nothing to wait for and nothing to report.
        """
        if self._broker is None:
            return True
        try:
            return self._broker.publish_and_await(
                envelope, consumer_count, timeout_seconds
            )
        except TRANSPORT_ERRORS:
            # A dead socket and an unanswered wait mean the same thing to the
            # caller: the message was not applied. Letting this propagate turned
            # logout's designed 503 into a 500, which tells the client nothing
            # about whether its token is still live.
            logger.warning("await_delivery: transport failed, reporting undelivered")
            return False

    def flush(self) -> None:
        """Call right after the commit that made the message durable."""
        if self._drainer is not None:
            self._drainer.signal()


#: One durable topic exchange for everything. The routing key is the message
#: type, so a service binds only the types it actually consumes.
EXCHANGE = "event_registration"

#: Where the broker lives. Compose sets this; the default matches its service.
DEFAULT_BROKER_URL = "amqp://guest:guest@rabbitmq:5672/"


def default_broker_url() -> str:
    return os.environ.get("BROKER_URL", DEFAULT_BROKER_URL)


class RabbitMQBroker:
    """The real transport.

    Publishing and consuming use separate connections, because a pika
    ``BlockingConnection`` belongs to one thread. A bounded set of publisher
    workers therefore owns separate connections, allowing concurrent confirmed
    publishes without sharing a channel.

    Every connection failure is raised as :class:`BrokerUnavailable`, which is
    what lets the drainer leave a message in the outbox and try again instead of
    failing the request that produced it.
    """

    def __init__(self, url: str | None = None) -> None:
        self._url = url or default_broker_url()
        self._handlers: dict[str, list[Callable[[dict], None]]] = {}
        self._publisher_state = threading.local()
        self._publisher_lock = threading.Lock()
        self._publisher_workers: list[_PublisherWorker] = []
        self._next_publisher = 0
        self._closed = False

    # -- publishing ------------------------------------------------------

    def _submit(self, operation: Callable[[], None | bool]) -> None | bool:
        with self._publisher_lock:
            if self._closed:
                raise BrokerUnavailable("publisher is closed")
            if not self._publisher_workers:
                self._publisher_workers = [
                    _PublisherWorker(
                        self._close_publish_connection,
                        f"rabbitmq-publisher-{index}",
                    )
                    for index in range(PUBLISHER_WORKER_COUNT)
                ]
            worker = self._publisher_workers[
                self._next_publisher % len(self._publisher_workers)
            ]
            self._next_publisher += 1
            future = worker.submit(operation)
        return future.result()

    def close(self) -> None:
        """Stop publisher workers and close their thread-owned connections."""
        with self._publisher_lock:
            if self._closed:
                return
            self._closed = True
            workers = tuple(self._publisher_workers)
            for worker in workers:
                worker.stop()
        for worker in workers:
            worker.join()

    def _channel(self):
        import pika

        channel = getattr(self._publisher_state, "channel", None)
        if channel is not None and channel.is_open:
            return channel
        # A failed channel leaves a dead connection behind; without this each
        # failure leaked a socket and kept its exclusive reply queues alive.
        self._close_publish_connection()
        try:
            parameters = pika.URLParameters(self._url)
            # The publishing connection sits idle whenever the outbox is empty,
            # and a BlockingConnection only services heartbeats from inside
            # process_data_events -- so with heartbeats on, the broker closes it
            # during any quiet spell and the next publish throws.
            parameters.heartbeat = 0
            connection = pika.BlockingConnection(parameters)
            channel = connection.channel()
            channel.exchange_declare(
                exchange=EXCHANGE, exchange_type="topic", durable=True
            )
            # Without confirms, basic_publish is fire-and-forget: a message the
            # exchange cannot route -- no queue bound yet on a cold start -- is
            # dropped, and the outbox would mark it sent. With confirms, pika
            # raises instead, drain_once treats it as a transport failure, and
            # the row stays unsent.
            channel.confirm_delivery()
        except Exception as error:  # pika raises a family of connection errors
            self._publisher_state.connection = None
            self._publisher_state.channel = None
            raise BrokerUnavailable(str(error)) from error
        self._publisher_state.connection = connection
        self._publisher_state.channel = channel
        return channel

    def _close_publish_connection(self) -> None:
        connection = getattr(self._publisher_state, "connection", None)
        self._publisher_state.connection = None
        self._publisher_state.channel = None
        if connection is not None:
            try:
                connection.close()
            except Exception:  # already dead; nothing to salvage
                pass

    def publish(self, envelope: dict) -> None:
        self._submit(lambda: self._publish(envelope))

    def _publish(self, envelope: dict) -> None:
        import pika

        with producer_span(
            envelope.get("traceparent"), f"publish {envelope['type']}"
        ):
            channel = self._channel()
            try:
                channel.basic_publish(
                    exchange=EXCHANGE,
                    routing_key=envelope["type"],
                    body=json.dumps(envelope).encode("utf-8"),
                    properties=pika.BasicProperties(
                        delivery_mode=2,  # persist the message across a restart
                        message_id=envelope["message_id"],
                        content_type="application/json",
                    ),
                )
            except Exception as error:
                self._close_publish_connection()
                raise BrokerUnavailable(str(error)) from error

    def publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        """Publish, then wait for ``consumer_count`` consumers to confirm.

        Each consumer replies on the exclusive queue named in ``reply_to`` once it
        has applied the message, so this returns only when the change is visible
        in every replica -- which is what lets logout promise that a token is
        dead everywhere. Returns False on timeout; the caller must then treat the
        operation as not done.
        """
        delivered = self._submit(
            lambda: self._publish_and_await(
                envelope, consumer_count, timeout_seconds
            )
        )
        if not isinstance(delivered, bool):
            raise RuntimeError("publisher returned no acknowledgement result")
        return delivered

    def _publish_and_await(
        self, envelope: dict, consumer_count: int, timeout_seconds: float
    ) -> bool:
        import pika

        reply_queue = None
        try:
            with producer_span(
                envelope.get("traceparent"), f"publish {envelope['type']}"
            ):
                channel = self._channel()
                reply = channel.queue_declare(queue="", exclusive=True)
                reply_queue = reply.method.queue
                channel.basic_publish(
                    exchange=EXCHANGE,
                    routing_key=envelope["type"],
                    body=json.dumps(envelope).encode("utf-8"),
                    properties=pika.BasicProperties(
                        delivery_mode=2,
                        message_id=envelope["message_id"],
                        content_type="application/json",
                        reply_to=reply_queue,
                        correlation_id=envelope["message_id"],
                    ),
                )

                acknowledged = 0
                deadline = time.monotonic() + timeout_seconds
                while acknowledged < consumer_count:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    # Yields to pika so the replies are actually read.
                    self._publisher_state.connection.process_data_events(
                        time_limit=min(remaining, 0.25)
                    )
                    method, properties, _ = channel.basic_get(
                        queue=reply_queue, auto_ack=True
                    )
                    if method is not None and (
                        properties.correlation_id == envelope["message_id"]
                    ):
                        acknowledged += 1

                return acknowledged >= consumer_count
        except BrokerUnavailable:
            return False
        except Exception as error:
            self._close_publish_connection()
            raise BrokerUnavailable(str(error)) from error
        finally:
            # An exclusive queue lives as long as its connection, so leaving one
            # behind on the error path accumulates them on the broker.
            channel = getattr(self._publisher_state, "channel", None)
            if reply_queue is not None and channel is not None:
                try:
                    channel.queue_delete(queue=reply_queue)
                except Exception:
                    pass

    # -- consuming -------------------------------------------------------

    def subscribe(self, event_type: str, handler: Callable[[dict], None]) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    def run_consumers(self, queue_name: str) -> None:
        """Consume this service's queue until the process ends.

        One durable queue per service, bound to exactly the types it subscribed
        to, and one consumer on it -- which is what keeps ordering per message
        type simple enough to reason about.

        A handler that raises is **not** caught here. The message is nacked
        without requeue -- and since this queue declares no dead-letter exchange,
        that means it is **discarded**, which is deliberate: a requeue would spin
        forever on a message that cannot be applied. The exception then leaves
        this loop and ends the process, because the discarded message is
        permanent divergence and a service quietly serving replicas that stopped
        advancing is worse than one that stops.
        """
        import pika

        connection = pika.BlockingConnection(pika.URLParameters(self._url))
        channel = connection.channel()
        channel.exchange_declare(
            exchange=EXCHANGE, exchange_type="topic", durable=True
        )
        channel.queue_declare(queue=queue_name, durable=True)
        for event_type in self._handlers:
            channel.queue_bind(
                exchange=EXCHANGE, queue=queue_name, routing_key=event_type
            )
        # One message at a time: the handlers write SQLite rows, and ordering per
        # aggregate is easier to keep than to recover.
        channel.basic_qos(prefetch_count=1)

        def on_message(ch, method, properties, body) -> None:
            envelope = json.loads(body.decode("utf-8"))
            try:
                with continue_trace(
                    envelope.get("traceparent"), f"apply {envelope['type']}"
                ):
                    for handler in self._handlers.get(envelope["type"], ()):
                        handler(envelope)
            except Exception:
                logger.exception(
                    "consumer %s failed to apply %s", queue_name, envelope["type"]
                )
                ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
                raise

            ch.basic_ack(delivery_tag=method.delivery_tag)
            if properties.reply_to:
                # Someone is waiting to hear that this has been applied.
                ch.basic_publish(
                    exchange="",
                    routing_key=properties.reply_to,
                    body=b"",
                    properties=pika.BasicProperties(
                        correlation_id=properties.correlation_id
                    ),
                )

        channel.basic_consume(queue=queue_name, on_message_callback=on_message)
        channel.start_consuming()
