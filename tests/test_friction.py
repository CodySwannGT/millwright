"""Only actual scheduler observations produce queue measurements."""

import json
import sys
import unittest
from types import SimpleNamespace

from helper import Factory, ROOT

sys.path.insert(0, str(ROOT / "engine"))
try:
    import friction
    from core import Error
finally:
    sys.path.pop(0)


class Episodes(unittest.TestCase):
    def test_category_privacy(self):
        reasons = [
            "question:some-private-name", "decision:other", "conflict:identifier",
            "some-ticket:unknown dependency", "capacity", "worker_busy", "new private reason",
        ]
        self.assertEqual({friction.category(r) for r in reasons},
                         {"decision", "conflict", "dependency", "capacity", "other"})
        with self.assertRaisesRegex(Error, "denied"):
            friction.handle(SimpleNamespace(role="inspector"), "friction.review", {})

    def test_distinct_transitions(self):
        row = dict(open={}, history=[], counts={}, sequence=0)
        self.assertTrue(friction.advance(row, {"decision", "capacity"}, 1, 2, 100, "cleared"))
        self.assertFalse(friction.advance(row, {"decision", "capacity"}, 1, 2, 105, "cleared"))
        friction.advance(row, {"decision"}, 2, 2, 115, "cleared")
        friction.advance(row, {"capacity", "decision"}, 3, 2, 122, "cleared")
        friction.advance(row, set(), 4, 2, 130, "cancelled")
        capacity = row["counts"]["capacity"]
        self.assertEqual(capacity["episodes"], 2)
        self.assertEqual(capacity["cleared"], 1)
        self.assertEqual(capacity["cancelled"], 1)
        self.assertEqual(capacity["delay_seconds"], 23)
        self.assertEqual(row["counts"]["decision"]["episodes"], 1)
        self.assertEqual(row["counts"]["decision"]["delay_seconds"], 30)

    def test_unknown_duration_and_bounded_history(self):
        row = dict(open={}, history=[], counts={}, sequence=0)
        friction.advance(row, {"hold"}, 1, 1, 100, "cleared")
        friction.advance(row, set(), 1, 1, 99, "cleared")
        friction.advance(row, {"hold"}, 1, 1, 125, "cleared")
        friction.advance(row, set(), 1, 3, 130, "cleared")
        self.assertEqual([x["seconds"] for x in row["history"]], [None, None])
        for i in range(30):
            friction.advance(row, {"hold"}, 1, 3, 200 + 2 * i, "cleared")
            friction.advance(row, set(), 1, 3, 201 + 2 * i, "cleared")
        self.assertEqual(len(row["history"]), friction.HISTORY)
        self.assertEqual(row["counts"]["hold"]["episodes"], 32)
        self.assertEqual(row["counts"]["hold"]["unmeasured"], 2)
        self.assertEqual(row["counts"]["hold"]["delay_seconds"], 30)


class QueueFriction(unittest.TestCase):
    def test_tick_review_and_cancellation(self):
        f = Factory()
        self.addCleanup(f.close)
        project = f("project.create", id="garden")
        f("project.create", id="sibling")
        ticket = f("ticket.submit", project="garden", id="private-ticket", title="Private request",
                   scope=["app/**"], acceptance=["Private criterion"], authorized=False,
                   verification={"Private criterion": ["product"]},
                   dependencies=["sibling-identifier"], rules=["private-obligation"])

        def audit(project="garden"):
            return f("guidance.audit", project=project)["friction"]

        f("tick")
        self.assertEqual(audit()["coverage"], "unobserved")
        self.assertEqual(audit()["sampled_tickets"], 0)
        self.assertTrue(f("commission")["qualified"])
        f("configure", autonomous=True, expected=f("status")["instance"]["rev"])
        f("tick")
        first = audit()
        self.assertEqual(first["affected_tickets"], 1)
        self.assertEqual(first["current_tickets"], 1)
        self.assertEqual(first["historical_tickets"], 0)
        self.assertEqual(set(first["by_category"]), {"authorization", "dependency", "decision"})
        self.assertEqual(audit("sibling")["affected_tickets"], 0)
        episode = next(x for x in first["episodes"] if x["category"] == "authorization")
        for _ in range(3):
            f("status")
            f("explain", ticket=ticket["id"])
            audit()
        f("tick")
        self.assertEqual(f("record", kind="friction", id=episode["id"])["rev"], episode["rev"])
        self.assertEqual(audit()["by_category"]["authorization"]["episodes"], 1)
        args = dict(project="garden", id=episode["id"], episode=episode["episode"],
                    expected=episode["rev"], classification="necessary", evidence="Private supporting facts")
        for changes, error in [
            (dict(project="sibling"), "scope"), (dict(episode=99999), "unknown_episode"),
            (dict(evidence="  "), "invalid_review"), (dict(classification="remove"), "invalid_review"),
        ]:
            self.assertEqual(f.fail("friction.review", **dict(args, **changes)), error)
        review = f("friction.review", **args)
        self.assertEqual(review["classification"], "necessary")
        self.assertEqual(f.fail("friction.review", **args), "stale_revision")
        self.assertEqual(f("record", kind="project", id="garden"), project)
        self.assertEqual(f("status", ticket=ticket["id"]), ticket)
        self.assertIn("authorization", f("explain", ticket=ticket["id"])["reasons"])
        ticket = f("ticket.revise", ticket=ticket["id"], expected=ticket["rev"], changes={"authorized": True})
        # The prior observation becomes stale. Reading a report never clears it.
        self.assertEqual(audit()["unconfirmed_tickets"], 1)
        f("tick")
        closed = audit()
        auth = closed["by_category"]["authorization"]
        self.assertEqual(auth["cleared"], 1)
        self.assertGreater(auth["delay_seconds"], 0)
        self.assertEqual(auth["necessary"], 1)
        self.assertEqual(auth["current_tickets"], 0)
        resolved = next(x for x in closed["episodes"] if x["episode"] == episode["episode"])
        f("friction.review", **dict(args, expected=resolved["rev"], classification="avoidable"))
        ticket = f("ticket.revise", ticket=ticket["id"], expected=ticket["rev"], changes={"authorized": False})
        f("tick")
        repeated = audit()
        self.assertEqual(repeated["repeated_tickets"], 1)
        self.assertEqual(repeated["by_category"]["authorization"]["repeat_episodes"], 1)
        self.assertEqual(repeated["by_category"]["dependency"]["episodes"], 1)
        f("ticket.cancel", ticket=ticket["id"], expected=ticket["rev"], reason="Private cancellation")
        f("tick")
        final = audit()
        self.assertEqual(final["current_tickets"], 0)
        self.assertEqual(final["historical_tickets"], 1)
        self.assertEqual(final["by_category"]["authorization"]["necessary"], 0)
        self.assertEqual(final["by_category"]["authorization"]["avoidable"], 1)
        self.assertEqual(final["by_category"]["authorization"]["cancelled"], 1)
        self.assertEqual(final["by_category"]["authorization"]["unreviewed"], 1)
        self.assertEqual(final["by_category"]["decision"]["cancelled"], 1)
        for secret in ("private", "sibling", "unknown dependency"):
            self.assertNotIn(secret, json.dumps(final).lower())
        self.assertNotIn(args["evidence"], json.dumps(f("history")))
        self.assertTrue(f("audit.verify")["head"])
