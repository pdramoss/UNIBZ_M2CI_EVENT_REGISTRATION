"""Distil the raw measurement output into a small committed dataset.

The raw sources are gitignored -- `reports/perf/` is 200KB of Locust CSVs and
snapshots, `Monitoring/traces/` is a 4MB span dump -- so a notebook that read
them directly would error on every cell in a fresh clone. This writes a few KB
of JSON to `Monitoring/data/`, which *is* committed, so the notebook runs
anywhere and every figure in it stays traceable to a measurement.

  python Monitoring/build_dataset.py
"""

from __future__ import annotations

import collections
import csv
import glob
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PERF = ROOT / "reports" / "perf"
TRACES = pathlib.Path(__file__).parent / "traces"
OUT = pathlib.Path(__file__).parent / "data"

PROFILES = ("work", "auth")
LEVELS = ("10", "20", "50", "100")
# Containers the application itself runs; jaeger and cadvisor are the observers.
APP_CONTAINERS = ("accounts", "events", "registrations", "rabbitmq", "gateway", "web")


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(int(len(ordered) * fraction), len(ordered) - 1)]


def client_side() -> dict:
    """Per level: aggregate throughput and failures, plus per-request maxima."""
    out: dict[str, dict] = {}
    for profile in PROFILES:
        levels: dict[str, dict] = {}
        for level in LEVELS:
            path = PERF / f"{profile}-{level}_stats.csv"
            if not path.exists():
                continue
            with path.open(encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            aggregate = next((r for r in rows if r["Name"] == "Aggregated"), None)
            requests = {
                r["Name"]: {
                    "n": int(r["Request Count"]),
                    "failures": int(r["Failure Count"]),
                    "p50_ms": float(r["50%"] or 0),
                    "p95_ms": float(r["95%"] or 0),
                    "max_ms": float(r["Max Response Time"] or 0),
                    "rps": float(r["Requests/s"] or 0),
                }
                for r in rows
                if r["Name"] != "Aggregated"
            }
            if aggregate is None:
                continue
            total = int(aggregate["Request Count"]) or 1
            levels[level] = {
                "rps": round(float(aggregate["Requests/s"]), 1),
                "failure_percent": round(int(aggregate["Failure Count"]) / total * 100, 1),
                "p50_ms": float(aggregate["50%"] or 0),
                "p95_ms": float(aggregate["95%"] or 0),
                "max_ms": float(aggregate["Max Response Time"] or 0),
                "requests": requests,
            }
        out[profile] = levels
    return out


def server_side_and_containers() -> tuple[dict, dict]:
    """Per level: Jaeger server-span percentiles and cAdvisor CPU/memory."""
    spans: dict[str, dict] = {}
    containers: dict[str, dict] = {}
    for profile in PROFILES:
        per_level_spans: dict[str, dict] = {}
        per_level_containers: dict[str, dict] = {}
        for level in LEVELS:
            path = PERF / f"snapshot-{profile}-{level}.json"
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            per_level_spans[level] = {
                name: {"n": v["n"], "p50_ms": v["p50_ms"], "p95_ms": v["p95_ms"]}
                for name, v in (data.get("server_side") or {}).items()
            }
            cpu = data.get("cpu_seconds_during_run") or {}
            memory = data.get("memory_bytes_end") or {}
            per_level_containers[level] = {
                short: {
                    "cpu_seconds": cpu.get(f"event-registration-{short}", 0.0),
                    "memory_mib": round(memory.get(f"event-registration-{short}", 0) / 1048576, 1),
                }
                for short in APP_CONTAINERS
            }
        spans[profile] = per_level_spans
        containers[profile] = per_level_containers
    return spans, containers


def logout_breakdown() -> dict:
    """Where a logout's time goes, from the exported span tree.

    The publish span opens *inside* the broker's publish lock, so the wait to
    acquire that lock is charged to no span at all. Measuring when the publish
    *starts*, relative to the request, is what makes that invisible wait
    visible.
    """
    exports = sorted(glob.glob(str(TRACES / "*.jsonl")))
    if not exports:
        return {}
    newest = max(exports, key=lambda p: pathlib.Path(p).stat().st_mtime)
    by_trace: dict[str, list[dict]] = collections.defaultdict(list)
    with open(newest, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                span = json.loads(line)
                by_trace[span["traceId"]].append(span)

    phases = collections.defaultdict(list)
    shares = collections.defaultdict(list)
    endpoint_time: dict[str, float] = collections.defaultdict(float)
    endpoint_count: dict[str, int] = collections.defaultdict(int)
    for spans in by_trace.values():
        for span in spans:
            if span["kind"] == 2:
                key = f"{span['service']} {span['name']}"
                endpoint_time[key] += span["durationMs"]
                endpoint_count[key] += 1
        root = next(
            (s for s in spans if s["kind"] == 2 and "logout" in s["name"]), None
        )
        if root is None:
            continue
        publishes = [
            s
            for s in spans
            if s["kind"] == 4 and root["startUnixNano"] <= s["startUnixNano"] < root["endUnixNano"]
        ]
        if not publishes:
            continue
        first = min(publishes, key=lambda s: s["startUnixNano"])
        applies = [s["durationMs"] for s in spans if s["kind"] == 5]
        duration = root["durationMs"]
        lock_wait = (first["startUnixNano"] - root["startUnixNano"]) / 1e6
        phases["total"].append(duration)
        phases["lock_wait"].append(lock_wait)
        phases["publish"].append(first["durationMs"])
        if applies:
            phases["replica_apply"].append(max(applies))
        # Share is computed per request and then averaged, not as a ratio of two
        # medians -- those are different numbers (97.7% vs 92.7% here), and the
        # per-request one is what the written analysis quotes.
        if duration > 0:
            shares["lock_wait"].append(lock_wait / duration * 100)
            shares["publish"].append(first["durationMs"] / duration * 100)
            if applies:
                shares["replica_apply"].append(max(applies) / duration * 100)

    total_time = sum(endpoint_time.values()) or 1
    return {
        "source": pathlib.Path(newest).name,
        "requests": len(phases["total"]),
        "phases": {
            name: {
                "p50_ms": round(percentile(values, 0.5), 1),
                "p95_ms": round(percentile(values, 0.95), 1),
                "max_ms": round(max(values), 1),
            }
            for name, values in phases.items()
        },
        "share_percent": {
            name: round(percentile(values, 0.5), 1) for name, values in shares.items()
        },
        "endpoint_share": {
            name: {
                "percent_of_server_time": round(endpoint_time[name] / total_time * 100, 1),
                "n": endpoint_count[name],
            }
            for name in sorted(endpoint_time, key=lambda k: -endpoint_time[k])
        },
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    spans, containers = server_side_and_containers()
    datasets = {
        "client_side.json": client_side(),
        "server_side.json": spans,
        "containers.json": containers,
        "logout_breakdown.json": logout_breakdown(),
    }
    for name, payload in datasets.items():
        if not payload:
            print(f"  {name}: no source data, skipped", file=sys.stderr)
            continue
        target = OUT / name
        target.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
        print(f"  {name:24} {target.stat().st_size / 1024:6.1f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
