"""Turn one profile's CSVs and snapshots into the comparison that answers the question.

Reads what run.sh produced and prints, per user level, each service's p95 and
the failure rate, then the server-side and CPU view beside it.
"""

from __future__ import annotations

import csv
import json
import os
import pathlib
import sys

OUT = pathlib.Path(os.environ.get("PERF_REPORT_DIR", "reports/perf"))


def read_stats(profile: str, level: str) -> list[dict]:
    path = OUT / f"{profile}-{level}_stats.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as handle:
        return [row for row in csv.DictReader(handle) if row.get("Name") != "Aggregated"]


def read_snapshot(profile: str, level: str) -> dict:
    path = OUT / f"snapshot-{profile}-{level}.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _series(values, scale=1.0, nd=0):
    return "[" + ", ".join(f"{v * scale:.{nd}f}" for v in values) + "]"


def _axis_max(values, headroom=1.15, floor=1.0):
    top = max(values) * headroom if values else floor
    return max(top, floor)


def markdown(profiles: list[str], levels: list[str]) -> None:
    """Emit the four charts as Mermaid plus the table that names each series.

    xychart-beta draws no legend, so the table under each chart is what tells
    the reader which line is which -- and is also what survives if GitHub's
    Mermaid predates xychart-beta.
    """
    data = {p: {lv: read_stats(p, lv) for lv in levels} for p in profiles}
    snaps = {p: {lv: read_snapshot(p, lv) for lv in levels} for p in profiles}
    axis = "[" + ", ".join(levels) + "]"

    # ---- 1. maximum response vs load -------------------------------------
    print("### 1. Maximum response time vs load\n")
    print("The worst single request at each level, per profile.\n")
    maxima = {}
    for profile in profiles:
        maxima[profile] = [
            max((float(r["Max Response Time"]) for r in data[profile][lv]), default=0)
            for lv in levels
        ]
    allmax = [v for vals in maxima.values() for v in vals]
    print("```mermaid")
    print("xychart-beta")
    print('    title "Maximum response time vs concurrent users (ms)"')
    print(f'    x-axis "concurrent users" {axis}')
    print(f'    y-axis "milliseconds" 0 --> {_axis_max(allmax):.0f}')
    for profile in profiles:
        print(f"    line {_series(maxima[profile])}")
    print("```\n")
    print("| profile | " + " | ".join(f"{lv}u" for lv in levels) + " |")
    print("| --- |" + " --- |" * len(levels))
    for profile in profiles:
        print(f"| {profile} (max ms) | " + " | ".join(f"{v:,.0f}" for v in maxima[profile]) + " |")
    print()

    # ---- 2. throughput and errors ----------------------------------------
    print("### 2. Throughput and errors vs load\n")
    rps, failpct = {}, {}
    for profile in profiles:
        rps[profile] = [sum(float(r["Requests/s"]) for r in data[profile][lv]) for lv in levels]
        failpct[profile] = []
        for lv in levels:
            rows = data[profile][lv]
            total = sum(int(r["Request Count"]) for r in rows)
            failed = sum(int(r["Failure Count"]) for r in rows)
            failpct[profile].append((failed / total * 100) if total else 0.0)
    print("```mermaid")
    print("xychart-beta")
    print('    title "Throughput vs concurrent users (requests/second)"')
    print(f'    x-axis "concurrent users" {axis}')
    print(f'    y-axis "requests/second" 0 --> {_axis_max([v for s in rps.values() for v in s]):.0f}')
    for profile in profiles:
        print(f"    line {_series(rps[profile], nd=1)}")
    print("```\n")
    print("```mermaid")
    print("xychart-beta")
    print('    title "Failed requests vs concurrent users (%)"')
    print(f'    x-axis "concurrent users" {axis}')
    print('    y-axis "percent failed" 0 --> 100')
    for profile in profiles:
        print(f"    line {_series(failpct[profile], nd=1)}")
    print("```\n")
    print("| profile | metric | " + " | ".join(f"{lv}u" for lv in levels) + " |")
    print("| --- | --- |" + " --- |" * len(levels))
    for profile in profiles:
        print(f"| {profile} | requests/s | " + " | ".join(f"{v:,.1f}" for v in rps[profile]) + " |")
        print(f"| {profile} | failed % | " + " | ".join(f"{v:.1f}" for v in failpct[profile]) + " |")
    print()

    # ---- 3. where service time goes --------------------------------------
    print("### 3. Where service time goes under load\n")
    print(
        "Server-side span time from Jaeger: how long each service spent on the work,\n"
        "excluding any wait ahead of it. Compare with chart 1 -- a client number that\n"
        "climbs while this stays flat is queueing, not slowness.\n"
    )
    endpoints: dict[str, list[float]] = {}
    for profile in profiles:
        for lv in levels:
            for key, value in (snaps[profile][lv].get("server_side") or {}).items():
                endpoints.setdefault(key, [0.0] * len(levels))
    for profile in profiles:
        for index, lv in enumerate(levels):
            for key, value in (snaps[profile][lv].get("server_side") or {}).items():
                if value["n"] >= 10:
                    endpoints[key][index] = value["p95_ms"]
    ranked = sorted(endpoints.items(), key=lambda kv: -max(kv[1]))[:6]
    if ranked:
        print("```mermaid")
        print("xychart-beta")
        print('    title "Server-side p95 by endpoint vs concurrent users (ms)"')
        print(f'    x-axis "concurrent users" {axis}')
        print(f'    y-axis "milliseconds" 0 --> {_axis_max([v for _, s in ranked for v in s]):.0f}')
        for _key, values in ranked:
            print(f"    line {_series(values)}")
        print("```\n")
        print("| endpoint (server-side p95 ms) | " + " | ".join(f"{lv}u" for lv in levels) + " |")
        print("| --- |" + " --- |" * len(levels))
        for key, values in ranked:
            print(f"| `{key}` | " + " | ".join(f"{v:,.0f}" for v in values) + " |")
    print()

    # ---- 4. CPU and memory -----------------------------------------------
    print("### 4. CPU and memory vs load\n")
    containers: dict[str, list[float]] = {}
    memory: dict[str, list[float]] = {}
    for profile in profiles:
        for index, lv in enumerate(levels):
            snap = snaps[profile][lv]
            for name, seconds in (snap.get("cpu_seconds_during_run") or {}).items():
                short = name.replace("event-registration-", "")
                # Keyed by profile as well as container: the two profiles load
                # entirely different services, so merging them would let
                # whichever ran last silently overwrite the other.
                containers.setdefault((profile, short), [0.0] * len(levels))[index] = seconds
            for name, value in (snap.get("memory_bytes_end") or {}).items():
                short = name.replace("event-registration-", "")
                memory.setdefault((profile, short), [0.0] * len(levels))[index] = value / 1_048_576

    for profile in profiles:
        rows = sorted(
            ((k[1], v) for k, v in containers.items() if k[0] == profile),
            key=lambda kv: -max(kv[1]),
        )[:4]
        if not rows:
            continue
        print(f"**{profile} profile**\n")
        print("```mermaid")
        print("xychart-beta")
        print(f'    title "{profile}: CPU seconds burned during each level, by container"')
        print(f'    x-axis "concurrent users" {axis}')
        print(f'    y-axis "CPU seconds" 0 --> {_axis_max([v for _, s in rows for v in s]):.0f}')
        for _name, values in rows:
            print(f"    line {_series(values, nd=1)}")
        print("```\n")
        mem_rows = [(n, memory[(profile, n)]) for n, _ in rows if (profile, n) in memory]
        if mem_rows:
            print("```mermaid")
            print("xychart-beta")
            print(f'    title "{profile}: container memory at end of each level (MiB)"')
            print(f'    x-axis "concurrent users" {axis}')
            print(f'    y-axis "MiB" 0 --> {_axis_max([v for _, s in mem_rows for v in s]):.0f}')
            for _name, values in mem_rows:
                print(f"    line {_series(values, nd=1)}")
            print("```\n")
        print("| container | metric | " + " | ".join(f"{lv}u" for lv in levels) + " |")
        print("| --- | --- |" + " --- |" * len(levels))
        for name, values in rows:
            print(f"| `{name}` | CPU s | " + " | ".join(f"{v:,.1f}" for v in values) + " |")
            if (profile, name) in memory:
                mem = memory[(profile, name)]
                print(f"| `{name}` | memory MiB | " + " | ".join(f"{v:,.0f}" for v in mem) + " |")
        print()


def main() -> int:
    argv = sys.argv[1:]
    if "--markdown" in argv:
        argv.remove("--markdown")
        profiles = (argv[0].split(",") if argv else "work,auth".split(","))
        levels = argv[1].split(",") if len(argv) > 1 else ["10", "20", "50", "100"]
        markdown(profiles, levels)
        return 0

    profile = argv[0] if argv else "work"
    levels = argv[1].split(",") if len(argv) > 1 else ["10", "20", "50", "100"]

    per_level: dict[str, list[dict]] = {lv: read_stats(profile, lv) for lv in levels}
    if not any(per_level.values()):
        print(f"no CSVs found in {OUT} for profile '{profile}'", file=sys.stderr)
        return 1

    names = sorted({row["Name"] for rows in per_level.values() for row in rows})
    present = [lv for lv in levels if per_level[lv]]

    print(f"\n=== {profile}: client-observed p95 (ms), by request ===\n")
    header = f"{'request':44}" + "".join(f"{lv + 'u':>12}" for lv in present)
    print(header)
    print("-" * len(header))
    for name in names:
        cells = ""
        for lv in present:
            row = next((r for r in per_level[lv] if r["Name"] == name), None)
            cells += f"{row['95%'] if row else '-':>12}"
        print(f"{name[:44]:44}{cells}")

    print(f"\n=== {profile}: requests/s and failures ===\n")
    print(f"{'level':>7} {'req/s':>9} {'fail %':>8} {'median ms':>11} {'p95 ms':>9}")
    print("-" * 48)
    for lv in present:
        rows = per_level[lv]
        total = sum(int(r["Request Count"]) for r in rows)
        failed = sum(int(r["Failure Count"]) for r in rows)
        rps = sum(float(r["Requests/s"]) for r in rows)
        worst_p95 = max(float(r["95%"]) for r in rows) if rows else 0
        median = max(float(r["Median Response Time"]) for r in rows) if rows else 0
        pct = (failed / total * 100) if total else 0
        print(f"{lv:>7} {rps:9.1f} {pct:8.2f} {median:11.0f} {worst_p95:9.0f}")

    print("\n=== server-side (Jaeger) and CPU (cAdvisor) ===")
    for lv in present:
        marker = OUT / f"snapshot-{profile}-{lv}.json"
        if not marker.exists():
            continue
        data = json.loads(marker.read_text(encoding="utf-8"))
        print(f"\n-- {lv} users --")
        cpu = data.get("cpu_seconds_during_run", {})
        if cpu:
            top = ", ".join(f"{k.replace('event-registration-', '')}={v}s" for k, v in list(cpu.items())[:5])
            print(f"  CPU seconds burned: {top}")
        server = data.get("server_side", {})
        for key, value in sorted(server.items(), key=lambda kv: -kv[1]["p95_ms"])[:5]:
            print(f"  {key[:52]:52} n={value['n']:5d}  p50 {value['p50_ms']:8.2f}ms  p95 {value['p95_ms']:8.2f}ms")

    print(
        "\nReading it: a client p95 that climbs while the server-side p95 stays flat\n"
        "is queueing ahead of the service, not the service being slow.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
