"""Read directly protected outcomes without granting an investigation or trial."""

import sys
import unittest
from unittest import mock

from helper import ROOT
import test_standing_outcomes

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import economy_learn
    import readiness_outcomes
finally:
    sys.path.pop(0)


class ProtectedDiscovery(unittest.TestCase):
    def setUp(self):
        s = self.shop = test_standing_outcomes.Standing()
        self.addCleanup(s.doCleanups)
        s.setUp()
        self.f = s.f
        self.people = ["visitor-" + str(i) for i in range(10)]

    def pair(self):
        self.shop.define(baseline=.8, target=.4, window=0)
        self.shop.define("speed", **dict(self.shop.duration,
                         standing=dict(statistic="mean", seconds=86400, protect=["visits"])))

    def read(self):
        report = self.f("product.discover", project="shop")
        self.assertFalse(report["grants_execution"])
        self.assertNotIn("visitor-", str(report))
        review, = report["protected_comparisons"]
        self.assertEqual((review["id"], review["outcome"]), ("speed", "visits"))
        return review

    def measured(self, people=None):
        s = self.shop
        s.send([s.event(i, "duration", amount=2) for i in people or self.people], "speed")
        s.send(s.batch(self.people) + [s.event(i, "paid") for i in self.people[:6]])

    def test_decline_above_target_without_proxy_mission(self):
        self.pair()
        self.measured()
        self.assertFalse(self.f("product.discover", project="shop")["comparisons"])
        self.assertEqual(self.f("objective.result", id="visits")["standing"]["condition"], "holding")
        for _ in range(2):
            x = self.read()
            self.assertFalse(x["declared"])
            self.assertEqual(x["state"], "measured")
            self.assertEqual(x["relative_to_baseline"], "opposing")
            self.assertEqual(x["revisions"], [1, 1])
            self.assertEqual(x["overlap"], 10)
            self.assertEqual(x["statistics"], ["mean", "rate"])
            self.assertEqual(x["estimates"], [2, .6])
            self.assertEqual(x["gains"][0], 2)
            self.assertAlmostEqual(x["gains"][1], -.2)
            self.assertAlmostEqual(x["shortfall"], 2)
            self.assertFalse(x["different_sources"])
        for kind in ("ticket", "experiment", "reservation"):
            self.assertFalse(self.f("list", kind=kind))

    def test_declared_proxy_retains_its_own_policy(self):
        self.pair()
        self.measured()
        for name in ("first", "second"):
            self.f("mission.set", id=name, project="shop", title="Monitor completion",
                   needs=[dict(kind="proxy", id="speed", outcome="visits")])
        self.assertTrue(self.read()["declared"])
        self.assertEqual(self.f("product.discover", project="shop")["comparisons"][0]["reason"],
                         "proxy_divergence")
        self.shop.send([self.shop.event(i, "paid") for i in self.people[6:8]])
        x = self.read()
        self.assertEqual((x["relative_to_baseline"], x["shortfall"]), ("no_decline", 0))
        self.assertEqual(self.f("product.discover", project="shop")["comparisons"][0]["reason"],
                         "proxy_divergence")

    def test_incomplete_and_harm_have_no_estimated_effect(self):
        self.pair()
        s = self.shop
        s.send(s.batch(self.people[:-1]))
        self.assertEqual(self.read()["state"], "incomplete")
        s.send([s.event("unseen", "complaint", age=0)])
        x = self.read()
        self.assertEqual(x["state"], "guardrail")
        self.assertNotIn("gains", x)
        self.assertNotIn("shortfall", x)
        self.assertNotIn("unseen", str(x))

    def test_equal_sizes_can_cover_different_subjects_or_releases(self):
        self.pair()
        s = self.shop
        s.send(s.batch(self.people))
        s.send([s.event(i, "duration", amount=1) for i in self.people[:-2]]
               + [s.event("different", "duration", amount=1),
                  s.event(self.people[-1], "duration", release="v2", amount=1)], "speed")
        x = self.read()
        self.assertEqual(x["state"], "population_gap")
        self.assertEqual((x["only_id"], x["only_outcome"], x["overlap"]), (2, 2, 8))
        self.assertNotIn("relative_to_baseline", x)
        self.assertNotIn("gains", x)

    def test_numeric_measure_is_not_an_event_count(self):
        s = self.shop
        s.define(metric="missing", direction="minimize", baseline=.25, target=.9, window=0,
                 standing=dict(statistic="mean", seconds=86400))
        s.define("speed", **dict(s.duration, source="kiosk",
                 standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        s.send([s.event(i, "missing", amount=int(j < 5)) for j,i in enumerate(self.people)])
        s.send([dict(s.event(i, "duration", amount=2), source="kiosk") for i in self.people], "speed")
        x = self.read()
        self.assertEqual(x["relative_to_baseline"], "opposing")
        self.assertEqual(x["gains"], [2, -.25])
        self.assertTrue(x["different_sources"])
        self.assertNotIn("shortfall", x)
        self.assertNotIn("visitor-", str(x))

    def test_revision_must_earn_fresh_measurements(self):
        self.pair()
        self.measured()
        self.shop.define(expected=1, baseline=.8, target=.4, window=0)
        x = self.read()
        self.assertEqual(x["state"], "incomplete")
        self.assertEqual(x["revisions"], [1, 2])
        self.assertNotIn("gains", x)
        self.f("project.create", id="other")
        self.assertFalse(self.f("product.discover", project="other")["protected_comparisons"])
        self.assertEqual(self.f.fail("product.discover", project="other", id="speed"), "invalid_scope")

    def test_different_windows_do_not_justify_a_comparison(self):
        self.shop.define()
        self.shop.define("speed", **dict(self.shop.duration,
                         standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        self.measured()
        x = self.read()
        self.assertEqual(x["state"], "incomparable")
        self.assertNotIn("gains", x)

    def test_protected_does_not_infer_transitive_relationships(self):
        self.pair()
        self.shop.define("delay", **dict(self.shop.duration, metric="delay",
                         standing=dict(statistic="mean", seconds=86400, protect=["speed"])))
        self.measured()
        report = self.f("product.discover", project="shop")
        self.assertEqual([(r["id"], r["outcome"]) for r in report["protected_comparisons"]],
                         [("delay", "speed"), ("speed", "visits")])

    def test_weighted_quantities_do_not_become_subject_counts(self):
        self.shop.define(weighted=True, window=0)
        self.shop.define("speed", **dict(self.shop.duration,
                         standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        events = [dict(e, amount=3) for e in self.shop.batch(self.people, paid=True)]
        self.shop.send(events)
        self.shop.send([self.shop.event(i, "duration", amount=1) for i in self.people], "speed")
        x = self.read()
        self.assertEqual(x["state"], "incomparable")
        self.assertNotIn("shortfall", x)

    def test_flat_leading_measure_keeps_decline_visible(self):
        self.pair()
        s = self.shop
        s.send([s.event(i, "duration", amount=4) for i in self.people], "speed")
        s.send(s.batch(self.people))
        x = self.read()
        self.assertEqual(x["relative_to_baseline"], "decline")
        self.assertEqual(x["shortfall"], 8)
        self.assertEqual(x["end_inclusive"] - x["start_exclusive"], 86400)

    def test_rate_to_minimize_and_late_return(self):
        s = self.shop
        s.define(metric="failed", direction="minimize", baseline=.2, target=.5, window=0)
        s.define("speed", **dict(s.duration, standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        s.send([s.event(i, "duration", amount=1) for i in self.people], "speed")
        s.send(s.batch(self.people) + [s.event(i, "failed") for i in self.people[:3]])
        x = self.read()
        self.assertEqual(x["relative_to_baseline"], "opposing")
        self.assertAlmostEqual(x["shortfall"], 1)
        s.send([s.event(self.people[0], "refund", age=0)])
        x = self.read()
        self.assertEqual(x["relative_to_baseline"], "no_decline")
        self.assertEqual(x["shortfall"], 0)

    def test_mismatched_denominator_is_not_a_count(self):
        s = self.shop
        s.define(window=0)
        s.define("speed", **dict(s.duration, denominator="other",
                 standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        self.measured()
        self.assertEqual(self.read()["state"], "incomparable")
        self.assertNotIn("gains", self.read())

    def test_maturing_measure_cannot_borrow_an_earlier_exposure(self):
        self.pair()
        s = self.shop
        old = self.people[-1]
        s.send(s.batch([old], age=90000))
        s.send(s.batch(self.people[:-1]) + [s.event(old, "paid", age=10)])
        s.send([s.event(i, "duration", amount=1) for i in self.people], "speed")
        self.assertEqual(self.read()["state"], "incomplete")
        self.assertNotIn("shortfall", self.read())

    def context(self):
        self.enterContext(mock.patch.object(sys, "path", [str(ROOT / "engine"), *sys.path]))
        c = core.Context(self.f.home, "rolling-observation")
        self.addCleanup(c.close)
        return c

    def boundary(self, minimum=10):
        s = self.shop
        s.define(window=0, min_sample=minimum, baseline=.8, target=.4)
        s.define("speed", **dict(s.duration, min_sample=minimum,
                 standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        # Both measures will lose the same subject one second after the first observation.
        s.send(s.batch(self.people, paid=True) + s.batch(["old"], paid=True, age=86339))
        s.send([s.event(i, "duration", amount=2) for i in self.people]
               + [s.event("old", "duration", amount=2, age=86339)], "speed")
        self.f("mission.set", id="wait", project="shop", title="Check visits",
               needs=[dict(kind="proxy", id="speed", outcome="visits")])
        return self.context(), s.at + 60

    def test_record_and_reconciliation_share_the_measurement(self):
        s = self.shop
        s.define(**s.duration)
        self.f("mission.set", project="shop", id="wait", title="Check duration",
               needs=[dict(kind="objective", id="visits")])
        c = self.context()
        event = s.event("new", "duration", age=3600, amount=2)
        clock = mock.Mock(side_effect=[s.at, s.at, s.at + 1])
        with mock.patch.object(economy_learn, "now", clock), mock.patch.object(readiness_outcomes, "now", clock):
            result = c.call("objective.record", dict(id="visits", revision=1, events=[event]))
        self.assertEqual(result["state"], "measured")
        self.assertFalse(c.all("ticket"))
        with mock.patch.object(readiness_outcomes, "now", return_value=s.at + 1):
            result = c.call("mission.scan", dict(project="shop"))
        check, = result["missions"][0]["checks"]
        self.assertEqual(check["reason"], "measurements_stale")
        ticket, = c.all("ticket")
        self.assertEqual(check["ticket"], ticket["id"])
        self.assertFalse(ticket["authorized"])

    def test_history_and_rolling_use_the_same_as_of_time(self):
        s = self.shop
        s.define(**s.duration)
        s.send([s.event("new", "duration", age=3600, amount=2)])
        c = self.context()
        for offset, fresh in [(0, True), (1, False)]:
            with mock.patch.object(economy_learn, "now", side_effect=[s.at + offset, s.at + offset + 1]):
                result = c.call("objective.result", dict(id="visits", history=True))
            self.assertIs(result["fresh"], fresh)
            self.assertIs(result["history"]["fresh"], fresh)

    def test_one_mission_scan_cannot_cross_the_population_boundary(self):
        c, start = self.boundary()
        for offset, size in [(0, 11), (1, 10)]:
            clock = mock.Mock(side_effect=[start + offset, start + offset + 1])
            with mock.patch.object(readiness_outcomes, "now", clock), mock.patch.object(economy_learn, "now", clock):
                result = c.call("mission.scan", dict(project="shop"))
            check = next(row for m in result["missions"] for row in m["checks"] if row["kind"] == "proxy")
            self.assertEqual(check["reason"], "proxy_observed")
            self.assertEqual(check["evidence"]["overlap"], size)
            self.assertFalse(c.all("ticket"))

    def test_one_coverage_report_uses_one_sample_cutoff(self):
        c, start = self.boundary(minimum=11)
        for offset, measured in [(0, 2), (1, 0)]:
            with mock.patch.object(economy_learn, "now", side_effect=[start + offset, start + offset + 1]):
                result = economy_learn.objective_coverage(c, "shop")
            self.assertEqual(result["measured"], measured)

    def test_declared_proxy_keeps_counts_without_unmatched_gains(self):
        self.pair()
        self.measured(self.people[:-1] + ["another"])
        self.f("mission.set", id="wait", project="shop", title="Check visits",
               needs=[dict(kind="proxy", id="speed", outcome="visits")])
        for op in ("mission.status", "mission.scan"):
            result = self.f(op, project="shop")
            check = next(row for m in result["missions"] for row in m["checks"] if row["kind"] == "proxy")
            self.assertEqual(check["reason"], "proxy_population_gap")
            self.assertEqual(check["evidence"]["overlap"], 9)
            self.assertNotIn("gains", check["evidence"])
        result = self.f("product.discover", project="shop")
        self.assertNotIn("gains", result["comparisons"][0]["evidence"])

    def test_guardrail_takes_precedence_over_incompatible_cohorts(self):
        s = self.shop
        s.define()
        s.define("speed", **dict(s.duration, cohort="other",
                 standing=dict(statistic="mean", seconds=86400, protect=["visits"])))
        self.f("mission.set", id="wait", project="shop", title="Check visits",
               needs=[dict(kind="proxy", id="speed", outcome="visits")])
        self.assertEqual(self.f("product.discover", project="shop")["comparisons"][0]["reason"],
                         "proxy_incomparable")
        s.send([s.event("pending", "complaint", age=1)])
        comparison, = self.f("product.discover", project="shop")["comparisons"]
        self.assertEqual((comparison["state"], comparison["reason"]), ("blocked", "proxy_harm"))
        self.assertNotIn("gains", comparison["evidence"])
        self.assertEqual(self.read()["state"], "guardrail")
