"""An operator may explicitly budget another review attempt on the original ticket."""

import unittest

from helper import Factory
from test_control import git, patch, repo


class AttemptRevision(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        root = self.f.home / "source"
        repo(root, {"readme": "one\n"})
        self.project = self.f("project.adopt", id="docs", branch="main", repos={"site": str(root)},
                              policy=dict(static_only=True))
        self.args = dict(project="docs", title="Revise heading", scope=["site/readme"],
                         verification={"Heading says two": {"path": "site/readme", "equals": "two\n"}},
                         acceptance=["Heading says two"], edits=[{"site": patch("readme", "one\n", "two\n")}])

    def test_review_resumes_from_checkpoint_with_prior_usage(self):
        f = self.f
        t = f("ticket.submit", **self.args, authorized=True, max_attempts=1)
        key = dict(ticket=t["id"])
        first = f("run", **key, until="commit")
        self.assertEqual(first["state"], "verifying")
        self.assertEqual(f.fail("ticket.revise", **key, expected=first["rev"], changes=dict(max_attempts=2)),
                         "active_or_complete")
        f("ticket.hold", **key, expected=first["rev"], hold=True)
        f("recover")
        held = f("status", **key)
        self.assertTrue(held["checkpoint"])
        self.assertIn("attempt_limit", f("explain", **key)["reasons"])
        receipts = f("list", kind="receipt")
        self.assertTrue(receipts)
        revised = f("ticket.revise", **key, expected=held["rev"], changes=dict(max_attempts=2, edits=[]))
        self.assertEqual(revised["tries"], 1)
        for field in ("hold", "checkpoint", "budget", "authorized"):
            self.assertEqual(revised[field], held[field])
        self.assertEqual(f("list", kind="receipt"), receipts)
        self.assertEqual(f.fail("claim", **key), "ineligible")
        f("ticket.hold", **key, expected=revised["rev"], hold=False)
        second = f("run", **key, until="commit")
        self.assertEqual((second["tries"], second["state"]), (2, "verifying"))
        self.assertIn("attempt_limit", f("explain", **key)["reasons"])

    def test_limit_is_an_integer_and_does_not_grant_authority(self):
        f = self.f
        t = f("ticket.submit", **self.args)
        key = dict(ticket=t["id"], expected=t["rev"])
        for n in (0, 13, "2", 1.5, True):
            with self.subTest(n=n):
                self.assertEqual(f.fail("ticket.submit", **self.args, max_attempts=n), "bounds")
                self.assertEqual(f.fail("ticket.revise", **key, changes=dict(max_attempts=n)), "bounds")
        self.assertFalse(f("ticket.revise", **key, changes=dict(max_attempts=12))["authorized"])
        self.assertEqual(f.fail("ticket.revise", **key, changes=dict(max_attempts=3)), "stale_revision")

    def test_release_attempts_remain_pinned(self):
        f = self.f
        release = f("release.request", id="SHIP-1", project="docs", expected=self.project["rev"],
                    pins={"site": git(self.f.home / "source", "rev-parse", "HEAD")}, authorized=True)
        self.assertEqual(f.fail("ticket.revise", ticket=release["id"], expected=release["rev"],
                                changes=dict(max_attempts=2)), "protected")
