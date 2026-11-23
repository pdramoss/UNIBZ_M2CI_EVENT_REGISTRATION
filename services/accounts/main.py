"""The accounts service: the ASGI app its container runs."""

from common.messaging import RabbitMQBroker
from common.service import build_service
from services.accounts.routes import make_routers
from services.accounts.schema import SCHEMA, migrate

# One broker per process: this service publishes its own outbox, and the two
# that keep replicas also consume from it.
app = build_service(
    broker=RabbitMQBroker(),
    name="accounts",
    description=(
        "Authentication and accounts: login, logout, and the user, client and "
        "administrator records."
    ),
    make_routers=make_routers,
    schema=SCHEMA,
    migrate=migrate,
)
