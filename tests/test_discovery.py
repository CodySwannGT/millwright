"""Read directly protected outcomes without granting an investigation or trial."""

import unittest

import test_standing_outcomes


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
