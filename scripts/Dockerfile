# The one-shot migration image: splits an existing shared database into the
# three the services now own.
#
# It needs something no service image has: all three schemas at once. That is
# why this is its own image rather than a command run inside the accounts
# container, which carries only its own folder. It is also the only image that
# ever mounts more than one service's volume, and it runs under a Compose
# profile so an ordinary `docker compose up` never starts it.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /workspace

COPY common/requirements.txt ./common/requirements.txt
RUN pip install --no-cache-dir -r common/requirements.txt \
    && useradd --create-home --uid 10001 appuser

COPY common/ ./common/
COPY scripts/split_database.py ./scripts/split_database.py

# Only the schemas, not the routes: this container creates tables, it does not
# serve requests. Taking the real modules rather than a copy of the SQL is what
# keeps the migration from drifting away from what the services expect.
COPY services/accounts/schema.py ./services/accounts/schema.py
COPY services/events/schema.py ./services/events/schema.py
COPY services/registrations/schema.py ./services/registrations/schema.py

# The same uid the services run as, so the files it creates on the three volumes
# are writable by the containers that will own them.
USER appuser

ENTRYPOINT ["python", "-m", "scripts.split_database"]
