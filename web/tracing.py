"""Tracing for the interface, deliberately separate from the back end's.

This duplicates the shape of ``common/tracing.py`` rather than importing it,
and that is the point: the web image copies only ``web/``, so an import of
``common/`` would break the build. The interface also needs far less of it --
it has no outbox and no broker, so there is nothing here about carrying a
trace across a message.

What it does need is the hop to the gateway. Instrumenting urllib is what
makes ``APIClient`` send a traceparent with every call, which is what ties a
page the user asked for to the API requests behind it.
"""

import logging
import os

logger = logging.getLogger(__name__)

#: The provider this process installed, if any.
_PROVIDER = None

ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_ENDPOINT"

SERVICE_NAME = "web"


def configure_tracing(service_name: str = SERVICE_NAME):
    """Install the interface's tracer provider, or do nothing.

    Returns None when OTEL_EXPORTER_OTLP_ENDPOINT is unset, which is every
    default run: the SDK's own default endpoint is localhost:4317, so leaving
    it to the default would have the interface retrying an export nothing is
    listening for.
    """
    global _PROVIDER

    if _PROVIDER is not None:
        return _PROVIDER

    if not os.environ.get(ENDPOINT_VARIABLE):
        return None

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
    # Batched, so a stopped collector can never make a page wait on it.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    _PROVIDER = provider
    logger.info("tracing enabled for %s", service_name)
    return provider


def instrument(app) -> None:
    """Trace one Flask app and the calls it makes to the gateway."""
    if configure_tracing() is None:
        return

    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor

    FlaskInstrumentor().instrument_app(app)

    # urllib is patched at module level rather than per app, so repeat calls
    # have to be guarded: the unit suite builds several apps in one
    # interpreter.
    if not URLLibInstrumentor().is_instrumented_by_opentelemetry:
        URLLibInstrumentor().instrument()


def shutdown_tracing() -> None:
    """Flush whatever is still queued, then stop exporting."""
    global _PROVIDER

    provider = _PROVIDER
    if provider is None:
        return

    _PROVIDER = None
    try:
        provider.force_flush()
        provider.shutdown()
    except Exception:
        logger.warning("tracing: could not flush the last spans", exc_info=True)
