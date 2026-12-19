#!/usr/bin/env python3
"""Judge run.py's results: every build against one, per case and measure.

    python tests/perf/report.py DIR --base old

Builds are compared within a round, so a slow hour on the host moves both. The
change is the mean of the paired differences with its 95% range:
  worse    the range excludes no change and the mean is past the limit
  pass     the whole range is inside the limit
  unclear  anything else: run more rounds (run.py --rounds), then decide
Limits are in cases.toml: points for lost_pct, percent for the rest, and a
latency change under 1 ms never counts. Exit status: 1 if anything is worse or
a run failed, 2 if something is unclear, else 0; cases with `gate = false`
are listed but don't count.
"""
import argparse
import json
import math
import statistics
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
MEASURES = {"mbps": "throughput, Mb/s",
            "on_time_mbps": "throughput within 500 ms, Mb/s",
            "p50_ms": "latency p50, ms",
            "p99_ms": "latency p99, ms", "jitter_ms": "jitter, ms",
            "ttfb_ms": "first byte, ms", "lost_pct": "lost, %",
            "cpu_us": "relay CPU, us/object", "peak_mb": "relay memory, MB"}
MIN_MS = 1.0
# Two-sided 95% Student t by degrees of freedom.
_T = (12.71, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
      2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086)


def interval(values):
    """(mean, low, high) at 95%."""
    mean = statistics.fmean(values)
    if len(values) < 2:
        return mean, -math.inf, math.inf
    df = len(values) - 1
    half = (_T[df - 1] if df <= len(_T) else 1.96 + 2.5 / df) * (
        statistics.stdev(values) / math.sqrt(len(values)))
    return mean, mean - half, mean + half


def judge(measure, pairs, limit):
    """(change, low, high, verdict) of (base, new) pairs. The change is a
    difference for lost_pct, else a percentage, taken on logarithms so that
    halving and doubling weigh the same."""
    diffs = [new - base for base, new in pairs]
    if measure == "lost_pct":
        change = interval(diffs)
    else:
        floor = 1e-3
        logs = [math.log(max(new, floor) / max(base, floor))
                for base, new in pairs]
        change = tuple(100 * (math.exp(min(x, 50)) - 1) for x in interval(logs))
    mean, low, high = change
    if measure.endswith("mbps"):        # less is worse
        mean, low, high = -mean, -high, -low
    small = False
    if measure.endswith("_ms"):
        mean_ms, _, high_ms = interval(diffs)
        small = mean_ms < MIN_MS
        if high_ms < MIN_MS:
            return *change, "pass"
    if low > 0 and mean > limit and not small:
        return *change, "worse"
    return *change, "pass" if high <= limit else "unclear"


def load(path):
    """{(case, viewer set): {measure: {build: {round: value}}}}, errors"""
    figures = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    errors = {}
    for line in (path / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        key = row["case"], row["cc"], row["build"], row["round"]
        if "error" in row:
            errors[key] = row["error"]
            continue
        errors.pop(key, None)
        for viewers, found in row["figures"].items():
            name = f"{row['case']} {row['cc']}" + (f", {viewers}" if viewers else "")
            for measure, value in found.items():
                if value is not None:
                    figures[name][measure][row["build"]][row["round"]] = value
    return figures, errors


def number(x):
    return f"{x:.0f}" if abs(x) >= 100 else f"{x:.3g}"


def report(path, base, limits, everything, stress=()):
    info = json.loads((path / "run.json").read_text())
    figures, errors = load(path)
    print(f"{info['system']} {info['machine']}. " + "; ".join(
        f"{n}: aiomoqt {v[0]}, aiopquic {v[1]}, Python {v[2]}"
        for n, v in info["builds"].items()))
    verdicts = defaultdict(int)
    for new in info["builds"]:
        if new == base:
            continue
        rows = []
        for case in sorted(figures):
            for measure, label in MEASURES.items():
                by_build = figures[case].get(measure, {})
                old, cur = by_build.get(base, {}), by_build.get(new, {})
                rounds = sorted(old.keys() & cur.keys())
                if not rounds:
                    continue
                pairs = [(old[r], cur[r]) for r in rounds]
                change, low, high, verdict = judge(measure, pairs, limits[measure])
                if case.split(" ", 1)[0] in stress:
                    verdict = f"{verdict}, not gating"
                verdicts[verdict] += 1
                unit = " pt" if measure == "lost_pct" else "%"
                if everything or not verdict.startswith("pass"):
                    rows.append((verdict, case, label, len(rounds),
                                 number(statistics.median(a for a, _ in pairs)),
                                 number(statistics.median(b for _, b in pairs)),
                                 f"{change:+.1f}{unit}" + (
                                     f" ({low:+.1f} to {high:+.1f})"
                                     if len(rounds) > 1 else "")))
        print(f"\n### {new} against {base}\n")
        if not rows:
            print("Every measure passes.")
            continue
        print(f"| | Case | Measure | Pairs | {base} | {new} | Change (95%) |")
        print("|---|---|---|---|---|---|---|")
        order = {"worse": 0, "unclear": 1, "pass": 2}
        for row in sorted(rows, key=lambda r: (r[0] not in order,
                                               order[r[0].split(",")[0]], r[1])):
            print("| " + " | ".join(map(str, row)) + " |")
    print("\n" + ", ".join(f"{n} {v}" for v, n in sorted(verdicts.items())))
    for key, error in errors.items():
        print("failed:", *key, error)
    return 1 if verdicts["worse"] or errors else 2 if verdicts["unclear"] else 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--base", required=True, metavar="BUILD")
    ap.add_argument("--all", action="store_true", help="also list what passes")
    ap.add_argument("--cases", type=Path, default=HERE / "cases.toml")
    args = ap.parse_args()
    cases = tomllib.loads(args.cases.read_text())
    stress = {name for name, case in cases["case"].items()
              if not case.get("gate", True)}
    return report(args.dir, args.base, cases["limits"], args.all, stress)


if __name__ == "__main__":
    sys.exit(main())
