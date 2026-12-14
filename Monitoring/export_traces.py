"""Export spans from Jaeger's in-memory store to a file that outlives it.

Jaeger here keeps traces in memory, so `docker compose down` or an eviction
destroys the evidence. This flattens the spans to JSONL -- one span per line,
each already carrying the service that emitted it -- so an analysis can be
re-run later without the stack.

Healthcheck spans are dropped: Compose polls /docs/<service>/openapi.json every
30s, and at any realistic age they outnumber the real traffic.

  python Monitoring/export_traces.py [--hours 3] [--max-traces 2000]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import urllib.request

BASE = "http://127.0.0.1:9000"
SERVICES = ("accounts", "events", "registrations", "web")
OUT = pathlib.Path(__file__).parent / "traces"
HEALTHCHECK = "openapi.json"


def _service_of(resource_spans: dict) -> str:
    """The service that emitted these spans, from its own resource attributes.

    Jaeger answers a query with whole traces that *involve* the named service,
    so a logout trace comes back under all three. Reading each span's own
    service.name is what keeps one service's work from being charged to
    another.
    """
    for attribute in resource_spans.get("resource", {}).get("attributes", []):
        if attribute.get("key") == "service.name":
            return attribute["value"]["stringValue"]
    return "?"


def fetch(service: str, since: str, until: str, limit: int) -> list[dict]:
    path = (
        f"/jaeger/api/v3/traces?query.service_name={service}"
        f"&query.start_time_min={since}&query.start_time_max={until}"
        f"&query.num_traces={limit}"
    )
    try:
        with urllib.request.urlopen(BASE + path, timeout=120) as response:
            raw = response.read().decode()
    except Exception as error:
        print(f"  {service}: no traces ({error})", file=sys.stderr)
        return []

    spans = []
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
                    if HEALTHCHECK in span.get("name", ""):
                        continue
                    start, end = span.get("startTimeUnixNano"), span.get("endTimeUnixNano")
                    if start is None or end is None:
                        continue
                    spans.append(
                        {
                            "service": owner,
                            "traceId": span.get("traceId"),
                            "spanId": span.get("spanId"),
                            "parentSpanId": span.get("parentSpanId") or None,
                            "name": span.get("name", ""),
                            "kind": span.get("kind"),
                            "startUnixNano": int(start),
                            "endUnixNano": int(end),
                            "durationMs": (int(end) - int(start)) / 1e6,
                        }
                    )
    return spans


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=3.0)
    parser.add_argument("--max-traces", type=int, default=2000)
    parser.add_argument("--label", default="")
    arguments = parser.parse_args()

    now = dt.datetime.now(dt.UTC)
    since = now - dt.timedelta(hours=arguments.hours)
    fmt = "%Y-%m-%dT%H:%M:%SZ"

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    suffix = f"-{arguments.label}" if arguments.label else ""
    target = OUT / f"spans-{stamp}{suffix}.jsonl"

    # One span may be returned by several services' queries; keep the first.
    seen: set[str] = set()
    written = 0
    with target.open("w", encoding="utf-8") as handle:
        for service in SERVICES:
            spans = fetch(service, since.strftime(fmt), now.strftime(fmt), arguments.max_traces)
            kept = 0
            for span in spans:
                if span["spanId"] in seen:
                    continue
                seen.add(span["spanId"])
                handle.write(json.dumps(span) + "\n")
                kept += 1
            written += kept
            print(f"  {service:14} {len(spans):6d} spans fetched, {kept:6d} new")

    print(f"\nwrote {written} spans to {target}")
    return 0 if written else 1


if __name__ == "__main__":
    raise SystemExit(main())
