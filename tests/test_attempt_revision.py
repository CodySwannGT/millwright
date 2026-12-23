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


class InterruptedVerification(unittest.TestCase):
    def setUp(self):
        import sys
        import tempfile
        from pathlib import Path
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.pop, 0)
        from core import Context

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        repo(root / "src", {"readme": "one\n"})
        c.call("project.adopt", dict(id="docs", repos={"site": str(root / "src")}, policy=dict(static_only=True)))
        t = c.call("ticket.submit", dict(id="DOC-1", project="docs", title="Update heading", authorized=True,
                   scope=["site/readme"], acceptance=["Heading"],
                   verification={"Heading": dict(path="site/readme", equals="two\n")},
                   edits=[dict(site=patch("readme", "one\n", "two\n"))]))
        self.key = dict(ticket=t["id"])
        self.ticket = c.call("run", dict(self.key, until="commit"))

    def interrupt(self):
        from unittest.mock import patch as mock
        import delivery_scope

        c, t = self.c, self.ticket
        with mock.object(delivery_scope, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                c.call("check.run", dict(candidate=t["candidate"]))
        proof = c.need("proof", t["candidate"])
        self.assertEqual(proof["state"], "running")
        self.assertFalse(proof["passed"])
        self.assertIsNone(c.get("verification", proof["run"]))
        return proof

    def test_suspended_check_preserves_failed_status_and_can_be_retried(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
        c.call("recover", {})
        suspended = c.need("ticket", t["id"])
        self.assertEqual(suspended["state"], "suspended")
        self.assertTrue(suspended["hold"])
        self.assertEqual(suspended["tries"], 1)
        stopped = c.need("proof", t["candidate"])
        self.assertEqual(stopped["state"], "interrupted")
        self.assertFalse(stopped["passed"])
        self.assertEqual(stopped["run"], proof["run"])
        self.assertNotIn("tests", stopped)
        self.assertNotIn("manifest", stopped)
        failure = c.call("context", self.key)["prior_failure"]
        self.assertEqual(failure["run"], proof["run"])
        self.assertEqual(failure["failures"], [])
        c.call("recover", {})
        self.assertEqual(c.need("proof", t["candidate"]), stopped)
        revised = c.call("ticket.revise", dict(self.key, expected=suspended["rev"], changes=dict(edits=[])))
        self.assertTrue(revised["hold"])
        c.call("ticket.hold", dict(self.key, expected=revised["rev"], hold=False))
        second = c.call("run", dict(self.key, until="commit"))
        self.assertEqual(second["tries"], 2)
        self.assertNotEqual(second["candidate"], t["candidate"])

    def test_live_proof_retains_its_slot(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.call("recover", {})
        self.assertEqual(c.need("proof", t["candidate"]), proof)
        self.assertIsNone(c.call("context", self.key)["prior_failure"])
        self.assertEqual(c.need("ticket", t["id"])["attempt"], t["attempt"])

    def test_late_verifier_cannot_replace_the_interruption(self):
        from unittest.mock import patch as mock
        import delivery_scope
        from core import Context, Error

        c, t = self.c, self.ticket

        def revoke(*args):
            other = Context(c.home, "suspend")
            try:
                other.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
                other.call("recover", {})
                other.unlock()
            finally:
                other.db.close()
                other._writer_lock.close()

        with mock.object(delivery_scope, "execute", side_effect=revoke):
            with self.assertRaisesRegex(Error, "superseded"):
                c.call("check.run", dict(candidate=t["candidate"]))
        current = c.need("proof", t["candidate"])
        self.assertEqual(current["state"], "interrupted")
        self.assertFalse(current["passed"])
        rows = c.call("check.show", dict(candidate=t["candidate"]))
        self.assertEqual([(r["id"], r["state"]) for r in rows], [(current["run"], "interrupted")])

    def test_legacy_interruption_has_no_test_results(self):
        c, t = self.c, self.ticket
        proof = self.interrupt()
        c.put("proof", proof["id"], dict(proof, state="interrupted"))
        failure = c.call("context", self.key)["prior_failure"]
        self.assertEqual(failure, dict(candidate=t["candidate"], run=proof["run"], reason="interrupted", failures=[]))
        self.assertFalse(c.all("verification"))

    def test_stale_tracker_stops_check_without_a_verdict(self):
        from core import now, digest
        c, t = self.c, self.ticket
        project = c.need("project", t["project"])
        # Install a tracker fixture and claim a linked ticket under the current revision.
        c.call("ticket.cancel", dict(self.key, expected=t["rev"], reason="switch fixture"))
        c.put("project", project["id"], dict(project, tracker="source"))
        c.put("route", "source", dict(project=project["id"], enabled=True, actions=["sync"]))
        c.put("sync", "source", dict(complete=True))
        second = c.call("ticket.submit", dict(id="DOC-2", project="docs", title="Update heading", authorized=True,
                        scope=t["scope"], acceptance=t["acceptance"], verification=t["verification"], edits=t["edits"]))
        link = "source/2"
        c.put("ticket", second["id"], dict(second, external=link, tracker_revision="a"))
        c.put("source", digest([project["id"], link]),
              dict(route="source", ticket=second["id"], revision="a"))
        self.key = dict(ticket=second["id"])
        self.ticket = c.call("run", dict(self.key, until="commit"))
        proof = self.interrupt()
        from unittest.mock import patch as mock
        with mock("work.now", return_value=now() + 301):
            self.assertIn("tracker_incomplete", c.call("explain", self.key)["reasons"])
            c.call("recover", {})
        self.assertEqual(c.need("ticket", second["id"])["state"], "suspended")
        self.assertEqual(c.need("proof", proof["id"])["state"], "interrupted")
        self.assertFalse(c.need("verification", proof["run"])["passed"])

    def test_operator_reconciles_only_an_abandoned_local_run(self):
        from unittest.mock import patch as mock
        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        prior = c.need("ticket", t["id"])
        attempt = c.need("attempt", t["attempt"])
        c.call("recover", {})
        self.assertEqual(c.need("proof", proof["id"]), proof)
        with mock("work.alive", side_effect=PermissionError):
            c.call("recover", {})
        self.assertEqual(c.need("proof", proof["id"]), proof)
        with mock("work.alive", return_value=False):
            c.call("recover", {})
            c.call("recover", {})
        after = c.need("proof", proof["id"])
        self.assertEqual(after["state"], "interrupted")
        self.assertFalse(after["passed"])
        self.assertEqual(after["rev"], proof["rev"] + 1)
        self.assertEqual(c.need("ticket", t["id"]), prior)
        self.assertEqual(c.need("attempt", t["attempt"]), attempt)

    def test_legacy_recovery_keeps_ambiguous_owners(self):
        from unittest.mock import patch as mock

        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        slot = c.need("attempt", t["attempt"])
        for change in (dict(driver=None), dict(driver=0), dict(worker="remote"), dict(launching=True)):
            with self.subTest(change=change), mock("work.alive", return_value=False):
                c.put("attempt", slot["id"], dict(slot, **change))
                c.call("recover", {})
                self.assertEqual(c.need("proof", proof["id"]), proof)
                self.assertFalse(c.all("verification"))

    def test_legacy_recovery_after_revision_preserves_new_intent(self):
        from unittest.mock import patch as mock

        c, t = self.c, self.ticket
        proof = self.interrupt()
        with mock("work.interrupt_check"):
            c.call("ticket.hold", dict(self.key, expected=t["rev"], hold=True))
            c.call("recover", {})
        prior = c.need("ticket", t["id"])
        current = c.call("ticket.revise", dict(self.key, expected=prior["rev"], changes=dict(checkpoint=None)))
        self.assertEqual(current["state"], "refined")
        self.assertEqual(current["last_attempt"], t["attempt"])
        with mock("work.alive", return_value=False):
            c.call("recover", {})
        self.assertEqual(c.need("ticket", t["id"]), current)
        self.assertEqual(c.need("proof", proof["id"])["state"], "interrupted")
        self.assertFalse(c.need("verification", proof["run"])["passed"])
