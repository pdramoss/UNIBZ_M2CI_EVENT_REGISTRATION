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
# The three mount points are created and chowned here for the same reason the
# service images do it: Docker initialises an empty named volume from the image's
# content at that path, ownership included. Without this they arrive root-owned,
# and appuser cannot write -- so migrating into volumes no service has created
# yet failed with "unable to open database file" after reading the legacy rows
# perfectly well.
RUN pip install --no-cache-dir -r common/requirements.txt \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data/accounts /data/events /data/registrations \
    && chown -R appuser:appuser /data

COPY common/ ./common/
COPY scripts/split_database.py ./scripts/split_database.py
COPY scripts/replay_state.py ./scripts/replay_state.py

# Only the schemas, not the routes: this container creates tables, it does not
# serve requests. Taking the real modules rather than a copy of the SQL is what
# keeps the migration from drifting away from what the services expect.
COPY services/accounts/schema.py ./services/accounts/schema.py
COPY services/events/schema.py ./services/events/schema.py
COPY services/registrations/schema.py ./services/registrations/schema.py

# The same uid the services run as, so the files it creates on the three volumes
# are writable by the containers that will own them.
USER appuser

# The split is the default; the replay service overrides this entrypoint, since
# one image carries both one-shots and neither needs anything the other lacks.
ENTRYPOINT ["python", "-m", "scripts.split_database"]
