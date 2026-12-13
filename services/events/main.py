"""The events service: the ASGI app its container runs."""

from common.messaging import RabbitMQBroker
from common.service import build_service
from services.events.consumers import register as register_consumers
from services.events.routes import make_routers
from services.events.schema import SCHEMA, migrate

# One broker per process: this service publishes its own outbox, and the two
# that keep replicas also consume from it.
app = build_service(
    broker=RabbitMQBroker(),
    name="events",
    description="The event catalogue, including each event's available seats.",
    make_routers=make_routers,
    schema=SCHEMA,
    migrate=migrate,
    session_table="session_replica",
    register_consumers=register_consumers,
)
