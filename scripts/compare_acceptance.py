#!/usr/bin/env python3
"""Compare two local acceptance traces. Diagnostic only, never a test verdict."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
from statistics import median


def seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Expected a finite nonnegative duration")
    return value


def read(directory):
    meta = json.loads((directory / "run.json").read_bytes())
    if meta["exit_code"] != 0:
        raise ValueError("Compare successful runs only")
    fingerprint = hashlib.sha256()
    cases = defaultdict(Counter)
    elapsed = defaultdict(list)
    with (directory / "trace.jsonl").open("rb") as trace:
        for line in trace:
            fingerprint.update(line)
            r = json.loads(line)
            name = r["test"]
            if type(r["ok"]) is not bool or not all(isinstance(s, str) and s for s in (name, r["op"], r["reason"])):
                raise ValueError("Incomplete call record")
            cases[name][r["op"], r["ok"], r["reason"]] += 1
            elapsed[name].append(seconds(r["elapsed"]))
    if not cases or fingerprint.hexdigest() != meta["trace_sha256"]:
        raise ValueError("Missing or changed trace")
    return meta, cases, elapsed


def compare(before, after):
    left = read(before)
    right = read(after)
    scope = {key: left[0][key] for key in ("mode", "host", "arch")}
    if any(right[0][k] != v for k, v in scope.items()):
        raise ValueError("Acceptance modes or platforms differ")
    # Keep the whole case or none of it. Losing a slow failure, adding a retry
    # or replacing a denial with success must never earn a matched speedup.
    common = left[1].keys() & right[1].keys()
    matched = {k for k in common if left[1][k] == right[1][k]}

    def describe(run):
        meta, cases, times = run
        calls = sorted(t for k in matched for t in times[k])
        return dict(revision=meta["package"]["revision"], trace_sha256=meta["trace_sha256"],
                    wall_seconds=seconds(meta["elapsed"]), child_cpu_seconds=seconds(meta["child_cpu"]),
                    traced_cases=len(cases), traced_calls=sum(map(len, times.values())),
                    unmatched_calls=sum(len(times[k]) for k in cases.keys() - matched),
                    matched_calls=len(calls), median_seconds=median(calls) if calls else None,
                    p95_seconds=calls[math.ceil(.95 * len(calls))-1] if calls else None,
                    sum_call_seconds=math.fsum(calls) if calls else None)

    a, b = describe(left), describe(right)
    return dict(schema=1, scope=scope, baseline=a, candidate=b, matched_cases=len(matched),
                removed_cases=len(left[1].keys()-common), added_cases=len(right[1].keys()-common),
                changed_cases=len(common-matched),
                delta_sum_call_seconds=b["sum_call_seconds"]-a["sum_call_seconds"] if matched else None,
                diagnostic_only=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.baseline, args.candidate), indent=2, allow_nan=False))
