#!/usr/bin/env bash
# Run one load profile at 10, 20, 50 and 100 users, capturing server-side
# figures around each level.
#
#   ./tests/performance/run.sh work   # ServiceWorkUser  -- each service's own work
#   ./tests/performance/run.sh auth   # AuthChurnUser    -- login/logout only
#   ./tests/performance/run.sh web    # WebPageUser      -- the UI's pages, 3 hops each
#
# Expects a seeded stack:
#   docker compose --profile tracing --profile metrics up -d --build
#   set -a; . ./.env; set +a
#   python tests/performance/seed.py
#
# Afterwards: docker compose --profile tracing --profile metrics down -v
set -euo pipefail

PROFILE="${1:-work}"
case "$PROFILE" in
  work) USER_CLASS=ServiceWorkUser ;;
  auth) USER_CLASS=AuthChurnUser ;;
  web)  USER_CLASS=WebPageUser ;;
  *) echo "usage: $0 [work|auth|web]" >&2; exit 2 ;;
esac

HOST="${API_BASE_URL:-http://127.0.0.1:9000}"
LEVELS="${PERF_LEVELS:-10 20 50 100}"
DURATION="${PERF_DURATION:-60s}"
REPORT_DIR="${PERF_REPORT_DIR:-reports/perf}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ ! -f "$HERE/seed.json" ]; then
  echo "seed.json missing -- run: python tests/performance/seed.py" >&2
  exit 1
fi

mkdir -p "$REPORT_DIR"
export PERF_REPORT_DIR="$REPORT_DIR"

for USERS in $LEVELS; do
  echo
  echo "=== $PROFILE profile, $USERS users, $DURATION ==="
  python "$HERE/snapshot.py" start "$PROFILE" "$USERS"

  # Ramp over roughly ten seconds at every level, so each one is compared after
  # the same settling, not at whatever rate the default would pick.
  SPAWN=$(( (USERS + 9) / 10 ))
  [ "$SPAWN" -lt 1 ] && SPAWN=1

  locust -f "$HERE/locustfile.py" "$USER_CLASS" \
    --headless --host "$HOST" \
    --users "$USERS" --spawn-rate "$SPAWN" --run-time "$DURATION" \
    --csv "$REPORT_DIR/$PROFILE-$USERS" --only-summary \
    || echo "  (locust exited non-zero -- failures are themselves a result)"

  # Spans leave through a batching processor, so give them a moment to arrive
  # before asking Jaeger what the server side looked like.
  sleep 12
  python "$HERE/snapshot.py" stop "$PROFILE" "$USERS"
done

echo
python "$HERE/report.py" "$PROFILE" "$(echo "$LEVELS" | tr ' ' ',')"
