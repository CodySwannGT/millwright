"""A release request uses existing heads and consumes a normal verification run."""
import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class PinnedRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "controller")
        self.src = self.root / "site"
        self.api = self.root / "api"
        repo(self.src, {"readme": "one\n", ".env.stage": "private\n"})
        repo(self.api, {"version": "two\n"})
        self.pins = {name: git(path, "rev-parse", "HEAD") for name, path in
                     (("site", self.src), ("api", self.api))}
        self.policy = dict(static_only=True, omit_private={"site/.env.stage": git(
            self.src, "rev-parse", "HEAD:.env.stage")})
        self.p = self.f("project.adopt", id="docs", branch="main",
                        repos={"site": str(self.src), "api": str(self.api)}, policy=self.policy)
        self.args = dict(id="SHIP-1", project="docs", authorized=True, expected=self.p["rev"], pins=self.pins)

    def test_release_with_a_primary_queue(self):
        from test_signals import Routes
        import time

        receiver = Routes()
        self.addCleanup(receiver.doCleanups)
        receiver.setUp()
        f = self.f
        f("credential.grant", ref="reader", file=str(receiver.path), project="docs",
          action="integration:issues", actors=["owner"], expires=int(time.time()) + 600)
        f("integrations.configure", id="issues", provider="github", project="docs",
          origin=receiver.origin, credential="reader", target="team/project",
          actions=["sync"], consent=True, hosted=True)
        p = f("record", kind="project", id="docs")
        t = f("release.request", **dict(self.args, expected=p["rev"]))
        self.assertIn("tracker_incomplete", f("explain", ticket=t["id"])["reasons"])
        self.assertEqual(f.fail("run", ticket=t["id"]), "ineligible")
        receiver.issues = [dict(number=42, title="Fix", state="open", updated_at="2026-02-01T00:00:00Z")]
        self.assertTrue(f("integrations.sync", id="issues")["complete"])
        issue, = [i for i in f("list", kind="ticket") if i.get("external")]
        self.assertNotIn("tracker_incomplete", f("explain", ticket=issue["id"])["reasons"])
        fake = f("ticket.submit", project="docs", title="Publish", authorized=True,
                 scope=t["scope"], acceptance=t["acceptance"], release_request=t["release_request"],
                 external=issue["external"], tracker_revision=issue["tracker_revision"])
        self.assertNotIn("release_request", fake)
        self.assertIn("tracker_incomplete", f("explain", ticket=fake["id"])["reasons"])
        self.assertNotIn("tracker_incomplete", f("explain", ticket=t["id"])["reasons"])
        done = f("run", ticket=t["id"], expected=t["rev"])
        self.assertEqual(done["state"], "completed", done.get("cause"))
        self.assertEqual(len(receiver.issues), 1)
        self.assertEqual(f("record", kind="ticket", id=issue["id"]), issue)
        self.assertFalse(f("list", kind="workspace"))
        self.assertEqual(len(f("release.list", project="docs")), 1)

    def test_signed_readback_without_edits(self):
        f = self.f
        (self.src / "readme").write_text("uncommitted")
        before = [git(path, "show-ref") for path in self.p["mirrors"].values()]
        t = f("release.request", **self.args)
        self.assertEqual(t, f("release.request", **self.args))
        self.assertEqual(t["scope"], ["api/**", "site/**"])
        done = f("run", ticket=t["id"], expected=t["rev"])
        self.assertEqual(done["state"], "completed", done.get("cause"))
        self.assertEqual(f("list", kind="workspace"), [])
        self.assertEqual(before, [git(path, "show-ref") for path in self.p["mirrors"].values()])
        self.assertEqual((self.src / "readme").read_text(), "uncommitted")
        release, = f("release.list", project="docs")
        manifest = release["manifest"]
        self.assertEqual(manifest["pins"], self.pins)
        self.assertEqual(manifest["changes"], [])
        self.assertEqual(manifest["reconciliation"]["material"], [])
        self.assertEqual(manifest["ticket"], t["id"])
        self.assertEqual(done["release"], release["id"])
        self.assertTrue(f("record", kind="verification", id=manifest["run"])["passed"])
        receipt = f("release.readback", release=release["id"])
        target = Path(receipt["path"]) / "application.tar"
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), manifest["artifact"])
        with tarfile.open(target) as archive:
            self.assertEqual(archive.extractfile("site/readme").read(), b"one\n")
            self.assertEqual(archive.extractfile("api/version").read(), b"two\n")
            self.assertNotIn("site/.env.stage", archive.getnames())
            self.assertEqual(json.load(archive.extractfile("MILLWRIGHT-RELEASE.json"))[0]["notes"], [])
        target.write_bytes(b"corrupt")
        self.assertEqual(f.fail("release.readback", release=release["id"]), "target_mismatch")

    def test_explicit_authority_and_complete_current_inputs(self):
        for change, reason in ((dict(authorized=False), "denied"), (dict(authorized=1), "denied"),
                               (dict(expected=True), "stale_revision"), (dict(expected=0), "stale_revision"),
                               (dict(pins={"site": self.pins["site"]}), "stale_base"),
                               (dict(pins=dict(self.pins, api="HEAD")), "stale_base"),
                               (dict(edits=[]), "invalid_release_request")):
            self.assertEqual(self.f.fail("release.request", **dict(self.args, **change)), reason)
        self.assertEqual(self.f("list", kind="ticket"), [])
        self.assertEqual(self.f("release.list", project="docs"), [])

    def test_revision_change_and_no_edit_escape(self):
        f = self.f
        t = f("release.request", **self.args)
        for changes in (dict(edits=[{"site": "x"}]), dict(scope=["site/readme"]), dict(profile="external")):
            self.assertEqual(f.fail("ticket.revise", ticket=t["id"], expected=t["rev"], changes=changes), "protected")
        f("project.policy", project="docs", expected=self.p["rev"], policy=dict(self.policy, source_mib=3))
        self.assertIn("stale_policy", f("explain", ticket=t["id"])["reasons"])
        self.assertEqual(f.fail("run", ticket=t["id"]), "ineligible")
        self.assertFalse(f("release.list", project="docs"))

    def test_verification_cannot_promote_after_head_drift(self):
        f = self.f
        t = f("release.request", **self.args)
        result = f("run", ticket=t["id"], until="verify")
        self.assertEqual(result["state"], "integrating")
        self.assertEqual(f.fail("git.prepare", ticket=t["id"], attempt=result["attempt"]), "pinned_release")
        mirror = self.p["mirrors"]["site"]
        new = git(mirror, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "concurrent change")
        git(mirror, "update-ref", "refs/heads/main", new, self.pins["site"])
        self.assertEqual(f.fail("git.land", candidate=result["candidate"]), "stale_base")
        self.assertEqual(f.fail("release.run", candidate=result["candidate"]), "stale_base")
        self.assertFalse(f("release.list", project="docs"))

    def test_missing_executor_never_releases(self):
        f = self.f
        p = f("project.policy", project="docs", expected=self.p["rev"], policy=dict(self.policy, static_only=False))
        t = f("release.request", **dict(self.args, expected=p["rev"]))
        result = f("run", ticket=t["id"])
        self.assertEqual(result["cause"], "missing_check")
        self.assertFalse(f("release.list", project="docs"))

    def test_hold_prevents_promotion_and_retry_is_idempotent(self):
        f = self.f
        t = f("release.request", **self.args)
        ready = f("run", ticket=t["id"], until="land")
        self.assertEqual(ready["state"], "staging")
        hold = f("ticket.hold", ticket=t["id"], expected=ready["rev"], hold=True)
        self.assertEqual(f.fail("release.run", candidate=ready["candidate"]), "ineligible")
        self.assertFalse(f("release.list", project="docs"))
        f("ticket.hold", ticket=t["id"], expected=hold["rev"], hold=False)
        slot = f("record", kind="attempt", id=ready["attempt"])
        done = f("run", ticket=t["id"], **{"continue": slot["fence"]})
        self.assertEqual(f("release.request", **self.args)["id"], t["id"])
        self.assertEqual(f("release.run", candidate=ready["candidate"])["id"], done["release"])
        self.assertEqual(len(f("release.list", project="docs")), 1)

    def test_ordinary_ticket_cannot_opt_in_via_untrusted_metadata(self):
        f = self.f
        t = f("ticket.submit", id="EDIT-1", project="docs", authorized=True, title="Edit docs",
              acceptance=["Revise text"], scope=["site/readme"],
              verification={"Revise text": {"path": "site/readme", "equals": "revised\n"}},
              release_request={"pins": self.pins, "revision": self.p["rev"]})
        self.assertNotIn("release_request", t)
        release = f("release.request", **self.args)
        other = f("ticket.submit", id="EDIT-2", project="docs", dedup=release["dedup"],
                  title="New issue", scope=["site/readme"], acceptance=["Revise text"])
        self.assertEqual(other["id"], "EDIT-2")
        self.assertNotIn("release_request", other)
        self.assertFalse(other["authorized"])
        attempt = f("claim", ticket=t["id"])["id"]
        f("git.prepare", ticket=t["id"], attempt=attempt)
        self.assertEqual(f.fail("git.commit", ticket=t["id"], attempt=attempt), "no_change")
        self.assertFalse(f("release.list", project="docs"))

    def test_baseline_pass_cannot_replace_fresh_checks(self):
        f = self.f
        # A baseline has no release metadata. The candidate fails its actual protected command.
        script = "import pathlib; assert not pathlib.Path('MILLWRIGHT-RELEASE.json').exists(); print('content')"
        spec = dict(id="content", cases=["content"], argv=["python3", "-Ic", script])
        policy = dict(self.policy, static_only=False, checks=[spec], required=["content"])
        p = f("project.policy", project="docs", expected=self.p["rev"], policy=policy)
        self.assertTrue(f("check.baseline", project="docs")["passed"])
        t = f("release.request", **dict(self.args, expected=p["rev"]))
        result = f("run", ticket=t["id"])
        proof = f("record", kind="proof", id=result["candidate"])
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["tests"][0]["state"], "failed")
        self.assertFalse(f("release.list", project="docs"))


if __name__ == "__main__":
    unittest.main()
