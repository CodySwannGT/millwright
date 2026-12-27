"""A delayed status for one deployment cannot undo a later recovery."""
from pathlib import Path
import sys
import tempfile
import unittest

from helper import ROOT
from test_control import patch, repo

sys.path.insert(0, str(ROOT / "engine"))
import core
import signals


class Chronology(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = core.Context(self.base / "home", core.uid(), True)
        self.addCleanup(self.c.close)
        repo(self.base / "app", {"label": "old\n"})
        self.c.call("project.adopt", dict(id="store", repos={"app": str(self.base / "app")}, policy={"static_only": True}))
        self.route = dict(project="store", target="shop/app", provider="github", id="shop",
                          origin="https://example.invalid", actions=["intake"])
        self.serial = 0

    def observe(self, number, state, at, *, deployment=271, created=None, route=None, **extra):
        status = dict(id=number, state=state)
        if created is not None:
            status["created_at"] = created
        route = route or self.route
        self.serial += 1
        payload = dict(repository={"full_name": route["target"]}, deployment={"id": deployment},
                       deployment_status=status, **extra)
        return signals.ingest(self.c, route, str(self.serial), payload, at)

    def test_tied_and_delayed_failure_cannot_trigger_containment(self):
        c = self.c
        ticket = c.call("ticket.submit", dict(project="store", title="Update label", scope=["app/label"],
                        acceptance=["new label"], authorized=True, edits=[dict(app=patch("label", "old\n", "new\n"))],
                        verification={"new label": dict(path="app/label", equals="new\n")}))
        active = c.call("run", {"ticket": ticket["id"]})["release"]
        self.route["actions"].append("contain")
        success = self.observe(89, "success", 30, release=active)
        for stamp in (30, 31):
            delayed = self.observe(88, "failure", stamp, release=active)
            self.assertEqual(success["episode"], delayed["episode"])
            episode = c.need("episode", delayed["episode"])
            self.assertEqual(episode["latest"], success["id"])
            self.assertTrue(episode["recovered"])
            self.assertNotIn("ticket", episode)
            self.assertNotIn("contained", episode)
            self.assertEqual(c.need("deployment", "store")["active"], active)
        self.assertEqual(len(c.all("ticket")), 1)
        self.assertFalse(c.all("incident"))
        # A genuinely newer failure still protects the release even with an earlier relay clock.
        failure = self.observe(90, "failure", 29, release=active)
        episode = c.need("episode", failure["episode"])
        self.assertTrue(episode["contained"])
        self.assertEqual(episode["latest"], failure["id"])
        self.assertEqual(c.need("release", active)["state"], "withdrawn")
        self.assertEqual(len(c.all("incident")), 1)

    def test_stale_success_cannot_mask_the_failure_or_clear_a_hold(self):
        failed = self.observe(89, "failure", 30)
        for stamp in (30, 32):
            self.observe(88, "success", stamp)
            episode = self.c.need("episode", failed["episode"])
            self.assertFalse(episode["recovered"])
            self.assertEqual(episode["latest"], failed["id"])
        good = self.observe(90, "success", 29)
        episode = self.c.need("episode", good["episode"])
        self.assertTrue(episode["recovered"])
        self.assertEqual(episode["latest"], good["id"])
        self.assertEqual(episode["at"], good["at"])
        self.assertEqual(episode["count"], 4)

    def test_creation_time_precedes_numeric_tie_breaker(self):
        prior = "2026-10-01T05:31:38Z"
        later = "2026-10-01T01:31:39-04:00"
        good = self.observe(99, "success", 23, created=later)
        self.observe(100, "failure", 49, created=prior)
        self.assertTrue(self.c.need("episode", good["episode"])["recovered"])
        bad = self.observe(101, "failure", 17, created="2026-10-01T05:31:39Z")
        self.assertEqual(self.c.need("episode", good["episode"])["latest"], bad["id"])

    def test_ids_are_local_to_one_deployment_and_unknown_order_uses_event_time(self):
        one = self.observe(101, "failure", 10, group="one")
        self.observe(2, "success", 11, deployment=272, group="one")
        self.assertTrue(self.c.need("episode", one["episode"])["recovered"])
        self.observe(1, "failure", 14, deployment=272, group="one",
                     route=dict(self.route, id="elsewhere", target="shop/other"))
        self.assertFalse(self.c.need("episode", one["episode"])["recovered"])
        old = self.observe("early", "failure", 20, created="unknown")
        self.observe("late", "success", 21)
        self.assertTrue(self.c.need("episode", old["episode"])["recovered"])
        self.observe("tied", "failure", 21)
        self.assertFalse(self.c.need("episode", old["episode"])["recovered"])
