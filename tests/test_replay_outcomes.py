"""Check final checkout effects, even when aggregate counts and return values look right."""
import json
import sys
import unittest
from unittest.mock import Mock

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import economy_replay as replay


class Settlement(unittest.TestCase):
    def setUp(self):
        winner = "2"
        self.payment = dict(inventory_ok=True, reservations=1, orders=[[winner, 101, "[1]"]],
                            effects=[[winner, 101]], paid=1, tries=2, callbacks=[[winner, 2, "paid"]],
                            attempts=[[winner, "timeout"], [winner, "timeout"]],
                            samples=[dict(key="1", actual="sold out"), dict(key=winner, actual=101)])

    def test_losing_buyer_cannot_pay_or_receive_confirmation(self):
        self.assertTrue(replay.last_item_settled(self.payment))
        for field, value in {
            "orders": [["1", 101, "[1]"]],
            "effects": [["2", 102]],
            "attempts": [["1", "timeout"], ["2", "timeout"]],
            "callbacks": [["1", 2, "paid"]],
            "reservations": 2,
            "inventory_ok": False,
            "samples": [dict(key="1", actual=101), dict(key="2", actual="sold out")],
        }.items():
            with self.subTest(field=field):
                self.assertFalse(replay.last_item_settled({**self.payment, field: value}))

    def test_counting_the_right_number_of_retries_is_insufficient(self):
        row = dict(self.payment, attempts=[*self.payment["attempts"], ["decline", "decline"]], tries=3)
        self.assertTrue(replay.settled(row, ["2"], [1], "timeout", declined=True))
        row["attempts"][-1] = ["2", "timeout"]
        self.assertFalse(replay.settled(row, ["2"], [1], "timeout", declined=True))


class Checkout(unittest.TestCase):
    """Run the example only in the isolated application container of the actual replay."""

    def collect(self, before, after):
        app = (ROOT / "examples/product/checkout.py").read_text()
        self.assertIn(before, app)
        ctx = Mock()
        ctx.read.side_effect = {"app": app.replace(before, after).encode(),
                                "probe": (ROOT / "engine/economy_probe.py").read_bytes(),
                                "peer": (ROOT / "engine/economy_peer.py").read_bytes()}.__getitem__
        ctx.blob.side_effect = replay.digest
        recipe = dict(sizes=[1, 7, 11], latencies=[0, 0.5], runs=3, seed=321)
        result = replay.collect(ctx, "app", "probe", "peer", recipe)
        self.assertNotIn("error", result)
        self.assertEqual(result["interfaces"], ["lo"])
        self.assertTrue(result["per_item"])
        self.assertFalse(result["valid"])
        raw = json.loads(ctx.blob.call_args.args[0])
        self.assertEqual(len(raw["cases"]), 72)
        self.assertEqual(raw["overlap"], ["101", "sold out"])
        self.assertEqual(raw["charged"], 1)
        last = raw["last_item"]
        self.assertCountEqual([s["actual"] for s in last["samples"]], [101, "sold out"])
        self.assertEqual(len(last["effects"]), 1)
        return result["errors"], last

    def test_reject_negative_inventory_when_only_one_unit_remains(self):
        errors, last = self.collect("n=n-1 WHERE", "n=n-CASE WHEN n=1 THEN 2 ELSE 1 END WHERE")
        self.assertEqual(last["reservations"], 2)
        self.assertEqual(errors, 1)

    def test_reject_charging_the_winner_an_extra_cent(self):
        errors, last = self.collect("payment(path, key, total, fault)",
                                    "payment(path, key, total + int(rows[0][0]==1), fault)")
        self.assertEqual(last["effects"][0][1], 102)
        self.assertEqual(errors, 1)

    def test_reject_paid_callback_for_an_unrelated_order(self):
        errors, last = self.collect("notify(pay, key, 2, 'paid')", "notify(pay, 'other-' + key, 2, 'paid')")
        self.assertEqual(last["paid"], 1)
        self.assertEqual(errors, 73)
