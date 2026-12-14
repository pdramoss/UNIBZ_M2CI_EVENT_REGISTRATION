"""The shared FastAPI assembly every backend service uses.

Each service lives in its own folder under ``services/`` and is built, imaged and
deployed on its own. What they still share is this: the same localized error
shape and the same startup. ``build_app`` is that shared part, so a service
module only has to name its own title, routers and documentation paths.

Nothing here is read from a module-level global. A service's database path, its
session table and its schema are injected when the app is built and travel to
the routes inside a ``ServiceContext``, which is what lets the unit suite run all
three services in one interpreter over three separate database files.
"""

import logging
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from common.database import initialize_database
from common.dependencies import ServiceContext, make_service_context
from common.messages import APIMessageError, translate_message
from common.messaging import TRANSPORT_ERRORS, Broker, Outbox, OutboxDrainer
from common.tracing import (
    configure_tracing,
    record_api_error,
    record_request_id,
    shutdown_tracing,
)

logger = logging.getLogger(__name__)

#: How long a consumer waits before reconnecting to a broker that went away.
CONSUMER_RECONNECT_SECONDS = 5.0


def make_lifespan(
    database_path: str | None = None,
    schema: str | None = None,
    migrate: Callable[[sqlite3.Connection], None] | None = None,
    broker: Broker | None = None,
    register_consumers: Callable[..., None] | None = None,
    drainer: OutboxDrainer | None = None,
    consumer_queue: str | None = None,
    outbox: Outbox | None = None,
) -> Callable[[FastAPI], AsyncIterator[None]]:
    """Bind startup to one database file and one broker.

    Every statement in a schema is CREATE TABLE IF NOT EXISTS, so several
    containers starting at once converge; the connection's busy timeout absorbs
    the contention on a first cold start.

    The schema is created before the consumers are registered, because a message
    can arrive as soon as they are.
    """

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        initialize_database(database_path, schema, migrate)

        if broker is not None and register_consumers is not None:
            # The outbox goes in too: a consumer that deletes rows another
            # service is counting has to publish that fact, or the two diverge
            # with no later message able to correct them.
            register_consumers(broker, database_path, outbox)
            _start_consumer_thread(broker, consumer_queue)

        thread = None
        if drainer is not None and not drainer.drains_on_signal:
            thread = threading.Thread(target=drainer.run_forever, daemon=True)
            thread.start()

        try:
            yield
        finally:
            if drainer is not None:
                drainer.stop()
            if thread is not None:
                thread.join(timeout=5)
            close_broker = getattr(broker, "close", None)
            try:
                if callable(close_broker):
                    close_broker()
            finally:
                shutdown_tracing()

    return lifespan


def _start_consumer_thread(broker: Broker, queue_name: str | None) -> None:
    """Run this service's consumer loop beside its request handlers.

    A transport with no loop of its own -- the in-process broker the tests use
    delivers inside publish -- has nothing to start.

    If the loop ends, for any reason, the process ends with it. A service whose
    consumer has died keeps answering requests from replicas that quietly stop
    advancing, and the design names that outcome worse than a crash: Compose
    restarts a dead container, and nothing restarts a silent one.
    """
    if queue_name is None or not hasattr(broker, "run_consumers"):
        return

    def run() -> None:
        try:
            _consume_with_reconnect(broker, queue_name)
        except BaseException:
            logger.exception("consumer %s stopped; ending the process", queue_name)
        finally:
            # os._exit, not sys.exit: this is not the main thread, and a
            # SystemExit raised here would only end the thread.
            os._exit(1)

    threading.Thread(target=run, name=f"{queue_name}-consumer", daemon=True).start()


def _consume_with_reconnect(
    broker: Broker,
    queue_name: str,
    delay_seconds: float = CONSUMER_RECONNECT_SECONDS,
    attempts: int | None = None,
) -> None:
    """Consume until the loop ends for a reason retrying cannot fix.

    A broker that went away is not a reason to end the process. Reads do not
    touch the broker, so a service whose consumer is waiting for RabbitMQ still
    answers every GET from its local replicas -- it is only falling behind, and
    it catches up when the broker returns, because the queues are durable and
    nothing acknowledged what it did not apply. Ending the process here would
    turn a broker restart into an outage of both consuming services.

    A handler that raises is the opposite case, and it propagates: the message
    is already discarded, this service's replicas will never advance past it,
    and the caller turns that into process exit.
    """
    tries = 0
    while attempts is None or tries < attempts:
        tries += 1
        try:
            broker.run_consumers(queue_name)
            return
        except TRANSPORT_ERRORS:
            logger.warning(
                "consumer %s lost the broker; reconnecting in %ss",
                queue_name,
                delay_seconds,
            )
            time.sleep(delay_seconds)


def _instrument(app: FastAPI, service_name: str) -> None:
    """Install tracing on one service's app, if tracing is switched on.

    A no-op when OTEL_EXPORTER_OTLP_ENDPOINT is unset, which is every default
    run and the whole unit suite: ``configure_tracing`` returns None and
    nothing here is reached.
    """
    if configure_tracing(service_name) is None:
        return

    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.sqlite3 import SQLite3Instrumentor

    FastAPIInstrumentor.instrument_app(app)

    # sqlite3 is patched at module level rather than per app, so this has to be
    # guarded: the unit suite builds all three services in one interpreter, and
    # instrumenting a second time raises.
    if not SQLite3Instrumentor().is_instrumented_by_opentelemetry:
        SQLite3Instrumentor().instrument()


def build_app(
    *,
    title: str,
    description: str,
    service_name: str | None = None,
    routers: Iterable[APIRouter],
    docs_url: str,
    openapi_url: str,
    redoc_url: str | None = None,
    swagger_ui_oauth2_redirect_url: str = "/docs/oauth2-redirect",
    database_path: str | None = None,
    schema: str | None = None,
    migrate: Callable[[sqlite3.Connection], None] | None = None,
    broker: Broker | None = None,
    register_consumers: Callable[..., None] | None = None,
    drainer: OutboxDrainer | None = None,
    consumer_queue: str | None = None,
    outbox: Outbox | None = None,
) -> FastAPI:
    app = FastAPI(
        title=title,
        description=description,
        version="1.0.0",
        lifespan=make_lifespan(
            database_path,
            schema,
            migrate,
            broker,
            register_consumers,
            drainer,
            consumer_queue,
            outbox,
        ),
        docs_url=docs_url,
        openapi_url=openapi_url,
        redoc_url=redoc_url,
        swagger_ui_oauth2_redirect_url=swagger_ui_oauth2_redirect_url,
    )

    _instrument(app, service_name or title)

    @app.middleware("http")
    async def log_request_identity(request: Request, call_next):
        """Log every request against the id the gateway gave it.

        This is what makes a failure followable across services with tracing
        off, which is the default. The gateway mints the id, keeps an inbound
        one so a page's two trips through it stay one identifier, and returns it
        to the client; each service writes it beside its own answer, so one
        reported id selects every hop's line.

        uvicorn's access log cannot carry a header, hence a line of our own. A
        request arriving without the id -- a direct call, or the unit suite --
        is logged with "-" rather than treated as an error.
        """
        request_id = request.headers.get("x-request-id") or "-"
        record_request_id(request_id)
        response = await call_next(request)
        logger.info(
            "request=%s %s %s -> %s",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
        )
        return response

    @app.exception_handler(APIMessageError)
    async def localize_api_message(
        request: Request, error: APIMessageError
    ) -> JSONResponse:
        # So a trace says which of the keys sharing this status it was.
        record_api_error(error.message_key)
        return JSONResponse(
            status_code=error.status_code,
            content={
                "detail": translate_message(
                    error.message_key,
                    request.headers.get("accept-language"),
                )
            },
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def localize_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        """Give a schema failure the same body shape as every other error.

        FastAPI's own handler answers with ``detail`` set to a *list* of error
        objects, while every deliberate error answers with ``detail`` set to a
        localized string. That made ``detail`` polymorphic: a client had to
        branch on its type, and a Spanish client received Spanish 404s but
        English validation text.

        So ``detail`` is always the localized sentence, and the per-field list
        moves to ``errors`` -- additive, and still there for a form that wants
        to attach a message to the field it belongs to. The field-level ``msg``
        text comes from Pydantic and stays English; translating it would mean
        mapping every validation type, which is not what this fixes.
        """
        record_api_error("request_validation_failed")
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": translate_message(
                    "request_validation_failed",
                    request.headers.get("accept-language"),
                ),
                "errors": jsonable_encoder(error.errors()),
            },
        )

    for router in routers:
        app.include_router(router)
    return app


def build_service(
    *,
    name: str,
    description: str,
    make_routers: Callable[[ServiceContext], Iterable[APIRouter]],
    database_path: str | None = None,
    session_table: str = "auth_sessions",
    schema: str | None = None,
    migrate: Callable[[sqlite3.Connection], None] | None = None,
    broker: Broker | None = None,
    register_consumers: Callable[..., None] | None = None,
    drain_on_signal: bool = False,
) -> FastAPI:
    """Build one backend service: the app a single container runs.

    ``database_path`` of None means production: the path comes from the
    DATABASE_PATH environment variable, which Compose sets per service.

    The documentation lives under the same path prefix the gateway routes to this
    service, so both the Swagger page and the OpenAPI document it fetches are
    reachable through the one public URL without the gateway rewriting a path.
    The Compose healthchecks poll ``/docs/<name>/openapi.json``, so these paths
    are a contract, not a convenience.
    """
    from common.database import default_database_path

    resolved_path = database_path or default_database_path()
    drainer = (
        OutboxDrainer(resolved_path, broker, drain_on_signal=drain_on_signal)
        if broker is not None
        else None
    )
    outbox = Outbox(drainer, broker)
    context = make_service_context(resolved_path, session_table, outbox)
    return build_app(
        title=f"UNIBZ Event Registration - {name}",
        description=description,
        service_name=name,
        routers=make_routers(context),
        docs_url=f"/docs/{name}",
        openapi_url=f"/docs/{name}/openapi.json",
        swagger_ui_oauth2_redirect_url=f"/docs/{name}/oauth2-redirect",
        database_path=resolved_path,
        schema=schema,
        migrate=migrate,
        broker=broker,
        register_consumers=register_consumers,
        drainer=drainer,
        consumer_queue=name,
        outbox=outbox,
    )
