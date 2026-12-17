"""Numeric summary over scoped, validated measurement events."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    from core import digest
    from outcome_samples import summarize
finally:
    sys.path.pop(0)


def objective(statistic="mean", **settings):
    return dict(rev=3, source="collector", cohort="stable", standing={"statistic": statistic},
                direction="minimize", metric="latency", min_sample=2, freshness=10,
                guardrails={"timeout": 1, "lost": 0}) | settings


def event(subject, amount=None, *, kind="latency", release="a", at=100):
    row = dict(subject=subject, release=release, kind=kind, at=at)
    if amount is not None:
        row["amount"] = amount
    return dict(row, hash=digest(row))


class OutcomeSamples(unittest.TestCase):
    def test_statistics_and_stable_population(self):
        rows = [event(str(i), i) for i in reversed(range(100))]
        for stat, expected in dict(mean=49.5, sum=4950, p50=49, p95=94, p99=98, min=0, max=99).items():
            with self.subTest(stat=stat):
                o = objective(stat)
                result = summarize(o, rows, 110)
                self.assertEqual(result, summarize(o, rows[::-1], 110))
                self.assertEqual(result["statistic"], stat)
                self.assertEqual(result["state"], "measured")
                self.assertEqual(result["estimate"], expected)
                self.assertEqual(result["direction"], "minimize")
                self.assertIsNone(result["numerator"])
                for field in ("eligible", "exposure", "denominator", "events"):
                    self.assertEqual(result[field], 100)
                self.assertEqual(result["population_digest"], digest(sorted(r["hash"] for r in rows)))
        self.assertEqual(summarize(objective("p95"), rows[:3], 100)["estimate"], 99)

    def test_absence_small_sample_and_zero(self):
        o = objective("sum")
        result = summarize(o, [], 100)
        self.assertEqual(result["state"], "insufficient")
        self.assertFalse(result["fresh"])
        self.assertIsNone(result["period"])
        self.assertIsNone(result["estimate"])
        rows = [event("one", 0)]
        self.assertEqual(summarize(o, rows, 100)["state"], "insufficient")
        rows.append(event("one", 0.0, release="b"))
        result = summarize(o, rows, 100)
        self.assertEqual(result["state"], "measured")
        self.assertEqual(result["estimate"], 0)

    def test_conflict_or_unrepresentable_total_fails_closed(self):
        for value in (1, 2):
            rows = [event("one", 1), event("one", value), event("two", 2)]
            result = summarize(objective(), rows, 100)
            self.assertEqual(result, summarize(objective(), rows[::-1], 100))
            self.assertEqual(result["conflicts"], 1)
            self.assertEqual(result["state"], "insufficient")
            self.assertIsNone(result["estimate"])
        rows = [event("one", 1e308), event("two", 1e308)]
        result = summarize(objective("sum"), rows, 100)
        self.assertEqual(result["state"], "insufficient")
        self.assertIsNone(result["estimate"])
        self.assertEqual(summarize(objective(), rows, 100)["estimate"], 1e308)

    def test_guards_vote_once_per_identity_and_cannot_refresh_samples(self):
        rows = [event("one", kind="timeout", at=98), event("one", 1),
                event("two", 4), event("one", kind="timeout", at=111)]
        result = summarize(objective(), rows[::-1], 111)
        self.assertEqual(result["guards"], {"timeout": 1, "lost": 0})
        self.assertEqual(result["period"], [98, 111])
        self.assertEqual(result["complete_after"], 100)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["state"], "insufficient")
        self.assertEqual(summarize(objective(freshness=11), rows, 111)["state"], "measured")
        rows.append(event("one", kind="timeout", release="b"))
        self.assertEqual(summarize(objective(), rows, 111)["state"], "guardrail")

    def test_missing_guard_sample_blocks_measurement_but_never_hides_harm(self):
        rows = [event("one", 1), event("two", 3), event("one", kind="timeout", release="b")]
        result = summarize(objective(), rows, 100)
        self.assertEqual(result["state"], "insufficient")
        self.assertEqual(result["orphan_guards"], 1)
        self.assertEqual(result["missing_denominator"], 1)
        rows.append(event("one", 5, release="b"))
        self.assertEqual(summarize(objective(), rows, 100)["state"], "measured")
        result = summarize(objective(), [event("missing", kind="lost")], 100)
        self.assertEqual(result["state"], "guardrail")
        self.assertFalse(result["fresh"])
        self.assertEqual(result["denominator"], 0)
        self.assertIsNone(result["estimate"])
