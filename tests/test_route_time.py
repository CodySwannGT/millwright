"""Measured slot time may only penalize a supported, dominated option."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    from economy_routes import time_floors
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
