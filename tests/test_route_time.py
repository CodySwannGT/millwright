"""Measured slot time may only penalize a supported, dominated option."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    from economy_routes import compare, time_floors
finally:
    sys.path.pop(0)


class RouteTime(unittest.TestCase):
    def setUp(self):
        self.profiles = {k: dict(rev=1, expected_seconds=12) for k in ("slow", "fast")}
        self.rows = [
            dict(started=i, ticket=str(i), profile=name, peers=dict(slow=1, fast=1), known=True,
                 accepted=True, confirmed=True, attempts=1, cash=0, cost=.0042, quota=1, slot=duration)
            for i, (name, duration) in enumerate([("slow", 20), ("fast", 2)] * 5)
        ]

    def test_time_split_and_order(self):
        floors = time_floors(self.rows, self.profiles)
        self.assertEqual(floors, time_floors(self.rows[::-1], self.profiles))
        self.assertEqual(list(floors), ["slow"])
        entry = floors["slow"]
        self.assertEqual(entry["floor"], 30)
        self.assertEqual(entry["reference"], "fast")
        self.assertEqual(entry["observed"]["training"], 4)
        self.assertEqual(entry["observed"]["held_out"], 1)
        self.assertEqual(entry["observed"]["error"], 0)
        # Last task is still slower, but the prior predicts it better.
        self.rows[-2]["slot"] = 13
        self.assertEqual(time_floors(self.rows, self.profiles), {})

    def test_quality_cost_and_uncertainty(self):
        for change in (dict(known=False), dict(accepted=False), dict(confirmed=False),
                       dict(attempts=2), dict(cash=1), dict(cost=.005), dict(quota=2),
                       dict(slot=21), dict(slot=None)):
            with self.subTest(change=change):
                rows = self.rows[:-1] + [dict(self.rows[-1], **change)]
                self.assertEqual(time_floors(rows, self.profiles), {})
        self.profiles["fast"]["quality"] = .8
        self.assertEqual(time_floors(self.rows, self.profiles), {})

    def test_changed_arms_or_nonconcurrent_history(self):
        self.assertEqual(time_floors(self.rows[:7], self.profiles), {})
        self.profiles["fast"]["rev"] += 1
        self.assertEqual(time_floors(self.rows, self.profiles), {})
        self.profiles["fast"]["rev"] -= 1
        for row in self.rows:
            if row["profile"] == "slow":
                row["started"] += 15
        self.assertEqual(time_floors(self.rows, self.profiles), {})


class ReservationWindows(unittest.TestCase):
    def population(self, *groups):
        rows = []
        for i, (left, right) in enumerate(groups):
            for name, starts in (("slow", left), ("fast", right)):
                for at in starts:
                    cost = 1 if name == "fast" else 2
                    rows.append(dict(profile=name, ticket=str(len(rows)), started=at, stratum=str(i),
                                     attempts=1, known=True, accepted=True, first_cost=cost, cost=cost,
                                     pending=False, corrected=False, inherited=False, seconds=1, cash=0, quota=1))
        return rows

    def describe(self, rows):
        before = compare(rows, "slow", "fast")
        result = compare(rows[::-1], "slow", "fast", windows=True)
        windows = result.pop("reservation_windows")
        self.assertEqual(before, result)
        self.assertEqual(sum(g["strata"] for g in windows.values()), before["overlap"])
        self.assertEqual(sum(g["matched_per_arm"] for g in windows.values()), before["matched_per_arm"])
        return windows

    def test_global_ranges_can_hide_separate_work_periods(self):
        rows = self.population(([4, 5], [8, 9, 10]), ([20, 22, 24], [15, 16, 17]))
        windows = self.describe(rows)
        self.assertEqual(windows["disjoint"], {"strata": 2, "matched_per_arm": 5})
        self.assertEqual(windows["overlapping"]["strata"], 0)

    def test_measure_only_supported_work_with_original_weights(self):
        rows = self.population(([1, 3, 6], [2, 9]), ([10], []), ([], [2, 3]),
                               ([8, 9], [9, 11]), ([12], [11, 13]), ([20], [20]))
        windows = self.describe(rows)
        self.assertEqual(windows["overlapping"], {"strata": 1, "matched_per_arm": 2})
        self.assertEqual(windows["single_time"], {"strata": 3, "matched_per_arm": 4})
        self.assertEqual(windows["unknown"]["strata"], 0)

    def test_incomplete_receipts_and_corrections_do_not_disappear(self):
        rows = self.population(([10, 11], [1, 2]), ([3, 7], [4, 6]))
        rows[0].update(accepted=False, corrected=True, attempts=2, inherited=True)
        rows[-1].update(accepted=False, pending=True, known=False)
        windows = self.describe(rows)
        self.assertEqual(windows["overlapping"]["strata"], 1)
        self.assertEqual(windows["disjoint"]["strata"], 1)
        self.assertEqual(compare(rows, "slow", "fast", windows=True)["status"], "uncertain")

    def test_bad_time_is_unknown_for_the_whole_group(self):
        for stamp in (None, True, -1, "14", 1.25):
            with self.subTest(stamp=stamp):
                rows = self.population(([1, 10, stamp], [4, 6]))
                self.assertEqual(self.describe(rows)["unknown"], {"strata": 1, "matched_per_arm": 2})
        self.assertTrue(all(r["strata"] == 0 for r in self.describe([]).values()))

    def test_cost_routes_uses_the_first_reservation_of_each_ticket(self):
        import time
        from helper import Factory
        from test_runtime import IMAGE

        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="ledger")
        for name in ("first", "other"):
            f("profile.put", id=name, provider="external", image=IMAGE, authorized=True,
              argv=["python3", "-V"], expires=int(time.time()) + 600)
        for order in (["first", "other"], ["other", "first"]):
            ticket = f("ticket.submit", project="ledger", profiles=order, authorized=True, title="Review",
                       scope=["app/**"], acceptance=["checked"], verification={"checked": ["product"]})
            route = f("claim", ticket=ticket["id"])["route"]
            self.assertEqual(route["profile"], order[0])
            f("ticket.cancel", ticket=ticket["id"], expected=2, reason="inspect reservation only")
        args = dict(project="ledger", baseline="first", candidate="other")
        before = f("list", kind="reservation")
        observed = f("cost.routes", **args)
        self.assertEqual(observed, f("cost.routes", **args))
        self.assertEqual(f("list", kind="reservation"), before)
        self.assertFalse(f("list", kind="choice"))
        self.assertEqual(observed["matched_per_arm"], 1)
        label = "single_time" if before[0]["at"] == before[1]["at"] else "disjoint"
        self.assertEqual(observed["reservation_windows"][label]["matched_per_arm"], 1)
