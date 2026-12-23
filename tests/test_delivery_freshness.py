"""Exercise freshness through the installed CLI with real signed, local, static releases."""

import json
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import time
import unittest

from helper import Factory
from test_control import git, repo


class DeliveryFreshness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.f = Factory(root / "home")
        source = root / "web"
        repo(source, {"guide.md": "Original\n"})
        (source / "guide.md").write_text("Current\n")
        git(source, "commit", "-am", "Refresh guide")
        self.project = self.f("project.adopt", id="site", repos={"web": str(source)},
                              policy=dict(static_only=True),
                              missions=[dict(id="ship", title="Ship", needs=[dict(kind="delivery")])])
        self.mirror = self.project["mirrors"]["web"]
        self.release = self.ship("FIRST")
        self.rid = self.release["id"]

    def ship(self, name):
        self.f("release.request", project="site", id=name, title=name, expected=self.project["rev"],
               pins={"web": git(self.mirror, "rev-parse", "main")}, authorized=True)
        done = self.f("run", ticket=name)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        return self.f("record", kind="release", id=done["release"])

    def check(self, reason):
        mission, = self.f("mission.status", project="site", id="ship")["missions"]
        check, = mission["checks"]
        self.assertEqual(check["reason"], reason, check)
        self.assertEqual(check["state"] == "ready", reason == "delivery_observed")
        return check["evidence"]

    def change(self, kind, row, **changes):
        # Simulate age or damaged local metadata without changing activation order.
        with closing(sqlite3.connect(self.f.home / "state.db")) as db, db:
            cursor = db.execute("update records set data=? where kind=? and id=?",
                                (json.dumps(dict(row, **changes)), kind, row["id"]))
            self.assertEqual(cursor.rowcount, 1)

    def age(self, row):
        self.change("release", row, updated=int(time.time()) - 90000)

    def readback(self, request):
        result = self.f.rpc(dict(op="release.readback", args={"release": self.rid}, request=request))
        self.assertTrue(result["ok"], result.get("reason"))
        self.assertEqual(result["result"], self.release["receipt"])

    def test_legacy_activation_live_refresh_and_replay(self):
        self.check("delivery_observed")
        self.age(self.release)
        self.check("delivery_stale")
        self.assertFalse(self.f("list", kind="release_readback"))
        before = self.f("record", kind="release", id=self.rid)
        deployment = self.f("record", kind="deployment", id="site")
        self.readback("inspect-a")
        observation = self.f("record", kind="release_readback", id=self.rid)
        self.assertTrue(observation["verified"])
        self.assertEqual(self.check("delivery_observed")["observed"], observation["updated"])
        self.change("release_readback", observation, updated=int(time.time()) - 90000)
        self.readback("inspect-a")
        self.check("delivery_stale")
        self.readback("inspect-b")
        self.check("delivery_observed")
        self.assertEqual(self.f("record", kind="release", id=self.rid), before)
        self.assertEqual(self.f("record", kind="deployment", id="site"), deployment)

    def test_failed_target_supersedes_success_until_fresh_read(self):
        self.readback("healthy")
        target = Path(self.release["receipt"]["path"]) / "application.tar"
        original = target.read_bytes()
        target.write_bytes(b"modified")
        self.check("delivery_observed")  # Status never probes the target.
        self.assertEqual(self.f.fail("release.readback", release=self.rid), "target_mismatch")
        target.write_bytes(original)
        self.readback("healthy")
        self.check("delivery_readback_failed")
        self.readback("restored")
        self.check("delivery_observed")
        signature = self.f.home / "artifacts" / self.release["signature"]
        original = signature.read_bytes()
        signature.write_bytes(original[::-1])
        self.assertEqual(self.f.fail("release.readback", release=self.rid), "artifact_corrupt")
        self.check("delivery_evidence_missing")
        signature.write_bytes(original)
        self.check("delivery_readback_failed")
        self.readback("revalidated")
        self.check("delivery_observed")

    def test_old_pins_and_revised_project_cannot_renew(self):
        self.age(self.release)
        git(self.mirror, "update-ref", "refs/heads/main", "main~1")
        self.readback("different-head")
        self.check("delivery_changed")
        git(self.mirror, "update-ref", "refs/heads/main", self.release["manifest"]["pins"]["web"])
        self.check("delivery_stale")
        self.f("project.policy", project="site", expected=self.project["rev"], policy=self.project["policy"])
        self.readback("different-revision")
        self.check("delivery_changed")
        self.assertFalse(self.f("list", kind="release_readback"))

    def test_receipt_and_exact_deployment_binding(self):
        self.age(self.release)
        self.readback("current")
        d = self.f("record", kind="deployment", id="site")
        self.change("deployment", d, rev=d["rev"] + 1)
        self.check("delivery_changed")
        self.change("deployment", d)
        self.check("delivery_observed")
        r = self.f("record", kind="release", id=self.rid)
        self.change("release", r, receipt=dict(r["receipt"], path="wrong"))
        self.check("delivery_changed")
        self.assertEqual(self.f.fail("release.readback", release=self.rid), "target_mismatch")
        self.check("delivery_readback_failed")

    def test_historical_readback_never_refreshes_active_release(self):
        self.readback("first")
        old = self.f("record", kind="release_readback", id=self.rid)
        second = self.ship("SECOND")
        self.age(second)
        self.readback("retired")
        self.assertEqual(self.f("list", kind="release_readback"), [old])
        self.check("delivery_stale")
        self.f("release.rollback", release=second["id"])
        self.check("delivery_observed")
        self.age(self.f("record", kind="release", id=self.rid))
        self.check("delivery_stale")
        self.readback("reactivated")
        self.check("delivery_observed")
