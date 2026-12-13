"""The registrations service: the ASGI app its container runs."""

from common.messaging import RabbitMQBroker
from common.service import build_service
from services.registrations.consumers import register as register_consumers
from services.registrations.routes import make_routers
from services.registrations.schema import SCHEMA, migrate

# One broker per process: this service publishes its own outbox, and the two
# that keep replicas also consume from it.
app = build_service(
    broker=RabbitMQBroker(),
    name="registrations",
    description=(
        "Client registrations for events, including the capacity check that "
        "admits or rejects one."
    ),
    make_routers=make_routers,
    schema=SCHEMA,
    migrate=migrate,
    session_table="session_replica",
    register_consumers=register_consumers,
)
