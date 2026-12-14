"""Where does the time actually go?

`tests/performance/snapshot.py` answers "which endpoint is slow" -- it keeps
SERVER spans and discards their children. That cannot say which *part* of a
slow request consumed the time, so this reads the whole span tree instead.

Two views:

  endpoints  -- p50/p95/max per SERVER span, the familiar ranking
  breakdown  -- for one endpoint, how its duration divides between the work it
                does itself and the children it waits on, using each child's
                offset from the parent's start

Self time is parent duration minus the union of its children's intervals, so
overlapping children are not double-counted.

  python Monitoring/analyze_traces.py [file.jsonl] [--endpoint logout]
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import pathlib
import statistics
import sys

HERE = pathlib.Path(__file__).parent
KIND = {1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}


def load(path: pathlib.Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(int(len(ordered) * fraction), len(ordered) - 1)]


def union_ms(intervals: list[tuple[int, int]]) -> float:
    """Total nanoseconds covered by these intervals, counting overlap once."""
    if not intervals:
        return 0.0
    covered, (low, high) = 0, intervals[0]
    for start, end in sorted(intervals)[1:]:
        if start > high:
            covered += high - low
            low, high = start, end
        else:
            high = max(high, end)
    return (covered + high - low) / 1e6


def endpoints(spans: list[dict]) -> None:
    buckets: dict[tuple[str, str], list[float]] = collections.defaultdict(list)
    for span in spans:
        if span["kind"] == 2:
            buckets[(span["service"], span["name"])].append(span["durationMs"])
    print(f"\n{'endpoint':64}{'n':>7}{'p50':>10}{'p95':>10}{'max':>10}")
    print("-" * 101)
    ranked = sorted(buckets.items(), key=lambda kv: -percentile(kv[1], 0.95))
    for (service, name), values in ranked:
        print(
            f"{service + ' ' + name:64}{len(values):7d}"
            f"{percentile(values, 0.5):10.1f}{percentile(values, 0.95):10.1f}{max(values):10.1f}"
        )
    total = sum(sum(v) for v in buckets.values())
    print("\nshare of all server-span time, by endpoint:")
    for (service, name), values in ranked[:6]:
        print(f"  {sum(values) / total * 100:5.1f}%  {service} {name}  ({len(values)} requests)")


def breakdown(spans: list[dict], needle: str) -> None:
    by_trace: dict[str, list[dict]] = collections.defaultdict(list)
    for span in spans:
        by_trace[span["traceId"]].append(span)

    roots = [
        (span, by_trace[span["traceId"]])
        for span in spans
        if span["kind"] == 2 and needle in span["name"]
    ]
    if not roots:
        print(f"\nno server span matching {needle!r}")
        return

    print(f"\n=== {needle}: {len(roots)} requests ===")
    totals, selves, phases = [], [], collections.defaultdict(list)
    for root, siblings in roots:
        start, end = root["startUnixNano"], root["endUnixNano"]
        children = [
            s
            for s in siblings
            if s["spanId"] != root["spanId"] and start <= s["startUnixNano"] < end
        ]
        child_time = union_ms([(s["startUnixNano"], s["endUnixNano"]) for s in children])
        totals.append(root["durationMs"])
        selves.append(root["durationMs"] - child_time)
        for child in children:
            label = f"{KIND.get(child['kind'], child['kind'])}: {child['service']} {child['name']}"
            phases[label].append(child["durationMs"])
            if child["kind"] == 4:
                # When the publish *begins* matters more than how long it takes:
                # a large offset means the request was blocked before reaching it.
                phases["└ delay before the publish starts"].append(
                    (child["startUnixNano"] - start) / 1e6
                )

    print(f"{'phase':58}{'n':>6}{'p50':>10}{'p95':>10}{'max':>10}")
    print("-" * 94)
    print(
        f"{'TOTAL (server span)':58}{len(totals):6d}"
        f"{percentile(totals, .5):10.1f}{percentile(totals, .95):10.1f}{max(totals):10.1f}"
    )
    print(
        f"{'self time (not inside any child)':58}{len(selves):6d}"
        f"{percentile(selves, .5):10.1f}{percentile(selves, .95):10.1f}{max(selves):10.1f}"
    )
    for label, values in sorted(phases.items(), key=lambda kv: -percentile(kv[1], 0.5)):
        print(
            f"{label:58}{len(values):6d}"
            f"{percentile(values, .5):10.1f}{percentile(values, .95):10.1f}{max(values):10.1f}"
        )
    median_self = statistics.median(selves)
    median_total = statistics.median(totals)
    if median_total:
        print(
            f"\nself time is {median_self / median_total * 100:.1f}% of the median request"
            " -- time spent in this service, not waiting on a child span."
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?")
    parser.add_argument("--endpoint", action="append", default=[])
    arguments = parser.parse_args()

    path = (
        pathlib.Path(arguments.file)
        if arguments.file
        else max(
            (pathlib.Path(p) for p in glob.glob(str(HERE / "traces" / "*.jsonl"))),
            key=lambda p: p.stat().st_mtime,
            default=None,
        )
    )
    if path is None or not path.exists():
        print("no export found -- run Monitoring/export_traces.py first", file=sys.stderr)
        return 1

    spans = load(path)
    print(f"{path.name}: {len(spans)} spans, {len({s['traceId'] for s in spans})} traces")
    endpoints(spans)
    for needle in arguments.endpoint or ["logout", "login"]:
        breakdown(spans, needle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
