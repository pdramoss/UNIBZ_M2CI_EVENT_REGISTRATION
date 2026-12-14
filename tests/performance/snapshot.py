"""Capture server-side truth for one load level.

Locust measures what the client saw. That number includes any time a request
spent queued before a service ever touched it, so on its own it cannot say
whether a service is slow or merely oversubscribed. This reads the other two
sources through the same gateway:

  * Jaeger   -- how long each service actually spent on the work (SERVER spans)
  * cAdvisor -- how much CPU each container burned over the window

A client p95 that climbs while the server-side p95 stays flat is queueing, not
slowness; the CPU delta then says which container did the work.

The profile is part of the filename. It has to be: without it a second profile
overwrites the first one's series silently, which is exactly what an earlier
`auth` run did to every `work` snapshot.

Usage: snapshot.py start <profile> <level>   (before the run)
       snapshot.py stop  <profile> <level>   (after it)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import statistics
import sys
import urllib.request

BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:9000")
OUT = pathlib.Path(os.environ.get("PERF_REPORT_DIR", "reports/perf"))
# ``web`` is queried too, not only the three services: a page that renders
# without calling the API -- the login form, for one -- appears in no trace
# that involves a service, so without it those spans are simply missing.
SERVICES = ("accounts", "events", "registrations", "web")


def _get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=30) as response:
        return json.loads(response.read())


def container_cpu() -> dict[str, dict]:
    """Cumulative CPU nanoseconds and current memory, per container."""
    try:
        raw = _get("/cadvisor/api/v1.3/docker")
    except Exception as error:  # cAdvisor is optional; the run is still valid
        print(f"  cadvisor unavailable ({error}); skipping CPU", file=sys.stderr)
        return {}
    out = {}
    for entry in raw.values():
        names = [a for a in entry.get("aliases", []) if a.startswith("event-registration")]
        stats = entry.get("stats") or []
        if not names or not stats:
            continue
        last = stats[-1]
        out[names[0]] = {
            "cpu_total_ns": last.get("cpu", {}).get("usage", {}).get("total", 0),
            "memory_bytes": last.get("memory", {}).get("usage", 0),
        }
    return out


def _service_of(resource_spans) -> str:
    for attribute in resource_spans.get("resource", {}).get("attributes", []):
        if attribute.get("key") == "service.name":
            return attribute["value"]["stringValue"]
    return "?"


def server_side_latency(since: str, until: str) -> dict[str, dict]:
    """p50/p95 of SERVER spans, attributed to the service that emitted each one.

    Jaeger's query returns whole traces that *involve* the named service, so a
    login trace comes back under events and registrations too -- session
    replication touches all three. Grouping by each span's own service.name
    resource attribute, and de-duplicating by span id across the queries, is
    what keeps one service's work from being charged to another.
    """
    seen: set[str] = set()
    buckets: dict[tuple[str, str], list[float]] = {}
    for service in SERVICES:
        path = (
            f"/jaeger/api/v3/traces?query.service_name={service}"
            f"&query.start_time_min={since}&query.start_time_max={until}"
            "&query.num_traces=1500"
        )
        try:
            with urllib.request.urlopen(BASE + path, timeout=60) as response:
                raw = response.read().decode()
        except Exception as error:
            print(f"  jaeger: no traces for {service} ({error})", file=sys.stderr)
            continue
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                document = json.loads(line)
            except ValueError:
                continue
            for resource_spans in document.get("result", {}).get("resourceSpans", []):
                owner = _service_of(resource_spans)
                for scope in resource_spans.get("scopeSpans", []):
                    for span in scope.get("spans", []):
                        span_id = span.get("spanId")
                        if span_id in seen:
                            continue
                        seen.add(span_id)
                        if span.get("kind") not in (2, "SPAN_KIND_SERVER"):
                            continue
                        name = span.get("name", "")
                        if "openapi.json" in name:  # healthcheck noise
                            continue
                        start, end = span.get("startTimeUnixNano"), span.get("endTimeUnixNano")
                        if start is None or end is None:
                            continue
                        buckets.setdefault((owner, name), []).append(
                            (int(end) - int(start)) / 1e6
                        )
    result = {}
    for (owner, name), values in buckets.items():
        values.sort()
        result[f"{owner} {name}"] = {
            "n": len(values),
            "p50_ms": round(statistics.median(values), 2),
            "p95_ms": round(values[int(len(values) * 0.95) - 1], 2),
            "max_ms": round(values[-1], 2),
        }
    return result


def main() -> int:
    if len(sys.argv) != 4 or sys.argv[1] not in {"start", "stop"}:
        print(__doc__)
        return 2
    phase, profile, level = sys.argv[1], sys.argv[2], sys.argv[3]
    OUT.mkdir(parents=True, exist_ok=True)
    marker = OUT / f"snapshot-{profile}-{level}.json"

    now = dt.datetime.now(dt.UTC)
    if phase == "start":
        sample = container_cpu()
        marker.write_text(
            json.dumps(
                {
                    "profile": profile,
                    "users": int(level),
                    "started": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cpu_start": sample,
                    # Keep the opening memory too, so the end reading has a
                    # baseline rather than being a number with no scale.
                    "memory_bytes_start": {k: v["memory_bytes"] for k, v in sample.items()},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"  snapshot start recorded for {profile} / {level} users")
        return 0

    data = json.loads(marker.read_text(encoding="utf-8"))
    until = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cpu_end = container_cpu()
    burned = {}
    for container, end in cpu_end.items():
        start = data["cpu_start"].get(container)
        if not start:
            continue
        burned[container] = round(
            (end["cpu_total_ns"] - start["cpu_total_ns"]) / 1e9, 2
        )
    data.update(
        {
            "ended": until,
            "cpu_seconds_during_run": dict(sorted(burned.items(), key=lambda kv: -kv[1])),
            "memory_bytes_end": {k: v["memory_bytes"] for k, v in cpu_end.items()},
            "server_side": server_side_latency(data["started"], until),
        }
    )
    marker.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"  snapshot stop recorded for {profile} / {level} users -> {marker}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
