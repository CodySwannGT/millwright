"""Numeric outcomes for one prefiltered observation window."""

import math
from statistics import mean

from core import digest


def _estimate(statistic, values):
    if statistic == "mean":
        return mean(values)
    if statistic == "sum":
        # Individually finite samples can still overflow the aggregate.
        try:
            total = sum(values) if all(isinstance(v, int) for v in values) else math.fsum(values)
            return total if math.isfinite(total) else None
        except OverflowError:
            return None
    if statistic == "min":
        return min(values)
    if statistic == "max":
        return max(values)
    percentile = {"p50": 50, "p95": 95, "p99": 99}[statistic]
    return sorted(values)[(percentile * len(values) - 1) // 100]  # nearest rank


def summarize(o, rows, at):
    statistic = o["standing"]["statistic"]
    samples = {}
    conflicts = set()
    votes = {k: set() for k in o["guardrails"]}
    latest = None
    for row in rows:
        key = row["release"], row["subject"]
        if row["kind"] == o["metric"]:
            if key in samples:
                conflicts.add(key)
            samples[key] = row["amount"]
            latest = row["at"] if latest is None else max(latest, row["at"])
        else:
            votes[row["kind"]].add(key)

    # Guard events need no ordering or matching sample to stop exposure.
    guards = {k: len(keys) for k, keys in votes.items()}
    danger = any(n > o["guardrails"][k] for k, n in guards.items())
    orphan = set().union(*votes.values()) - samples.keys()
    count = len(samples)
    estimate = _estimate(statistic, samples.values()) if samples and not conflicts else None
    fresh = latest is not None and at - latest <= o.get("freshness", 86400)
    adequate = estimate is not None and fresh and count >= o["min_sample"] and not orphan
    times = [row["at"] for row in rows]
    return dict(
        revision=o["rev"], source=o["source"], cohort=o["cohort"], events=len(rows),
        direction=o.get("direction", "maximize"), statistic=statistic,
        eligible=count, exposure=count, orphan_exposures=0, missing_exposure=0,
        missing_denominator=len(orphan), orphan_guards=len(orphan), conflicts=len(conflicts),
        period=[min(times), max(times)] if times else None, complete_after=latest,
        population_digest=digest(sorted(row["hash"] for row in rows)),
        guards=guards, denominator=count, numerator=None, estimate=estimate, fresh=fresh,
        state="guardrail" if danger else ("measured" if adequate else "insufficient"),
    )
