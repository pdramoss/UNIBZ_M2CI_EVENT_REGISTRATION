"""Distributed tracing: the one place on the back end that knows OpenTelemetry.

Tracing is opt-in. With OTEL_EXPORTER_OTLP_ENDPOINT unset -- which is every
default run of the stack and the whole unit suite -- no provider is installed,
every tracer the application asks for is the API's no-op, and nothing is
exported. That is deliberate rather than incidental: the SDK's own default
endpoint is localhost:4317, so leaving it to the default would have each
service retrying an export nothing is listening for.

Spans leave through a BatchSpanProcessor, which queues and drops rather than
blocking. That is what keeps the collector off the request path: a GET has to
succeed with the tracing profile stopped, exactly as it has to succeed with
RabbitMQ stopped. The cost is that a batch still in the queue at shutdown is
lost unless it is flushed, which is why ``shutdown_tracing`` exists and the
service lifespan calls it.
"""

import logging
import os
from collections.abc import Generator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

#: The provider this process installed, if any. One per process: the SDK allows
#: a single global provider and logs a warning if a second is set, and the unit
#: suite builds all three services in one interpreter.
_PROVIDER = None

ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_ENDPOINT"


def configure_tracing(service_name: str):
    """Install this process's tracer provider, or do nothing.

    Returns the provider, or None when tracing is switched off. Calling it
    again returns the provider already installed: the first service to ask
    names the process, which is what the three-services-in-one-interpreter
    unit suite needs.
    """
    global _PROVIDER

    if _PROVIDER is not None:
        return _PROVIDER

    if not os.environ.get(ENDPOINT_VARIABLE):
        return None

    # Imported here, not at module scope: a module that only ever hands back
    # None should not pay to import the SDK, and the API package alone is
    # enough for the propagation helpers below.
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name})
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    _PROVIDER = provider
    logger.info("tracing enabled for %s", service_name)
    return provider


def shutdown_tracing() -> None:
    """Flush whatever is still queued, then stop exporting.

    Called from the service lifespan's teardown. Without it the spans of the
    last few requests before a container stops are dropped with the queue.
    """
    global _PROVIDER

    provider = _PROVIDER
    if provider is None:
        return

    _PROVIDER = None
    try:
        provider.force_flush()
        provider.shutdown()
    except Exception:
        # A collector that went away must not turn a clean shutdown into a
        # traceback: the spans are already lost, and nothing else depends on
        # them.
        logger.warning("tracing: could not flush the last spans", exc_info=True)


# -- carrying a trace across the outbox ------------------------------------
#
# The outbox is a store-and-forward hop, and that is what rules out the usual
# in-band propagation. A request writes its row and returns; the drainer thread
# publishes it later, by which time the request's span has ended and there is
# no live context to inject into an AMQP header. So the context is written into
# the row with the message, and the consumer continues the trace from there.


def record_request_id(request_id: str) -> None:
    """Tag the current span with the gateway's request id.

    The id exists so a failure can be followed through the logs with tracing
    switched off. Putting it on the span as well means the two mechanisms join
    up: the id a user quotes from a failed page finds the trace, instead of
    there being two correlation schemes that cannot be related.

    Guarded on the module global for the same reason as ``record_api_error``:
    the untraced path is the default one and must import nothing.
    """
    if _PROVIDER is None:
        return

    from opentelemetry import trace

    trace.get_current_span().set_attribute("app.request.id", request_id)


def record_api_error(key: str) -> None:
    """Put the reason for a deliberate error on the current span.

    The instrumentation records ``http.status_code``, which says a request
    failed but not why: four different keys answer 404 (event, registration,
    user and account not found) and the span cannot tell them apart. Reading
    the body is not an option after the fact -- it was never exported.

    Checked against the module global rather than asking the API for the
    current span, so the default untraced path imports nothing and costs a
    comparison. A 4xx is deliberately not marked as a span error: it is the
    client's problem, not a fault of this service.
    """
    if _PROVIDER is None:
        return

    from opentelemetry import trace

    trace.get_current_span().set_attribute("app.error.key", key)


def inject_trace_context() -> str | None:
    """The current span as a W3C traceparent, or None outside a trace.

    Returns None rather than raising when tracing is off, because the untraced
    path is the default one and the outbox must behave exactly as it did
    before tracing existed.
    """
    from opentelemetry import trace
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )

    if not trace.get_current_span().get_span_context().is_valid:
        return None

    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


@contextmanager
def continue_trace(traceparent: str | None, span_name: str) -> Generator[None, None, None]:
    """Run the body inside the trace the message was published from.

    Two things happen here, and both are needed. The extracted context is
    attached, which is what makes the publishing trace current even when no
    provider is installed; and a child span is opened only when one is, because
    a no-op tracer's span would replace that attached context with an invalid
    one and lose the trace.
    """
    if traceparent is None:
        yield
        return

    from opentelemetry import context as context_api
    from opentelemetry import trace
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )

    parent = TraceContextTextMapPropagator().extract({"traceparent": traceparent})
    token = context_api.attach(parent)
    try:
        if _PROVIDER is None:
            yield
            return
        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span(span_name, kind=trace.SpanKind.CONSUMER):
            yield
    finally:
        context_api.detach(token)


@contextmanager
def producer_span(traceparent: str | None, span_name: str) -> Generator[None, None, None]:
    """Record a publish as part of the trace that wrote the message.

    Same reasoning as ``continue_trace``: the drainer publishes outside the
    originating request, so the span's parent comes from the row rather than
    from whatever context the drainer thread happens to hold.
    """
    if _PROVIDER is None or traceparent is None:
        yield
        return

    from opentelemetry import trace
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )

    parent = TraceContextTextMapPropagator().extract({"traceparent": traceparent})
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span(
        span_name, context=parent, kind=trace.SpanKind.PRODUCER
    ):
        yield
