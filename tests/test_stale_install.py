"""The last staging check can see a decision revision made by another controller."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import patch as edit, repo

sys.path.insert(0, str(ROOT / "engine"))
import core
import delivery


class StaleInstall(unittest.TestCase):
    def call(self, op, **args):
        self.c.request = core.uid()
        result = self.c.call(op, args)
        self.c.commit()
        return result

    def submit(self, old, new, **fields):
        return self.call("ticket.submit", project="store", title="Set the hold to " + new,
                         scope=["app/hours"], authorized=True, acceptance=["duration"],
                         verification={"duration": {"path": "app/hours", "equals": new + "\n"}},
                         edits=[dict(app=edit("hours", old + "\n", new + "\n"))], **fields)["id"]

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo(base / "app", {"hours": "48\n"})
        c = self.c = core.Context(base / "home", core.uid(), True)
        self.addCleanup(c.close)
        self.call("project.adopt", id="store", repos={"app": str(base / "app")}, policy={"static_only": True})
        active = self.call("run", ticket=self.submit("48", "36"))
        self.original = c.need("release", active["release"])
        self.tid = self.submit("36", "24")
        question = self.call("decision.ask", project="store", tickets=[self.tid], rule="hold", scope="orders",
                             audience=["owner"], fields=["hours"], question="How many hours?", options=[12, 24],
                             recommendation="12", evidence=["terms"])
        decision = self.call("decision.answer", question=question["id"], expected=question["rev"], answer={"hours": 24})
        stage = self.call("run", ticket=self.tid, until="land")
        self.candidate = stage["candidate"]
        self.slot = c.need("attempt", stage["attempt"])
        release_id = []
        unlock = c.unlock

        def race():
            latest = c.need("deployment", "store").get("pending")
            ready = not release_id and latest and "staging" in c.need("release", latest)["stages"]
            unlock()
            if ready:
                writer = core.Context(c.home, core.uid())
                try:
                    writer.call("decision.revise", dict(rule="hold", expected=decision["rev"], answer={"hours": 12}))
                    writer.unlock()
                finally:
                    writer.close()
                release_id.append(latest)

        with patch.object(c, "unlock", side_effect=race), self.assertRaisesRegex(core.Error, "stale_intent"):
            self.call("run", ticket=self.tid, **{"continue": self.slot["fence"]})
        self.rid, = release_id
        self.assertEqual(c.need("ticket", self.tid)["state"], "suspended")
        self.assertEqual(c.need("deployment", "store")["pending"], self.rid)
        self.assertEqual(c.need("release", self.rid)["state"], "installing")

    def cancel(self):
        return self.call("release.rollback", release=self.rid, reason="decision changed in staging")

    def test_cancel_and_correct_after_a_full_verified_revert(self):
        original = self.original
        before = self.c.need("release", self.rid)
        result = self.cancel()
        self.assertEqual(result["state"], "withdrawn")
        self.assertEqual(result["manifest"], before["manifest"])
        self.assertEqual(result["exposure"], 0)
        self.assertNotIn("receipt", result)
        self.assertEqual(self.cancel(), result)
        deployment = self.c.need("deployment", "store")
        self.assertEqual(deployment["active"], original["id"])
        self.assertIsNone(deployment["pending"])
        self.assertEqual(self.call("release.readback", release=original["id"]), original["receipt"])
        self.assertEqual(self.c.need("ticket", self.tid)["state"], "suspended")
        undo = self.call("run", ticket=self.submit("24", "36"), until="verify")
        self.call("git.land", candidate=undo["candidate"], defer_release=True)
        corrected = self.call("run", ticket=self.submit("36", "12", rules=["hold"]))
        self.assertEqual(corrected["state"], "completed")
        current = self.c.need("release", corrected["release"])
        self.assertEqual(current["manifest"]["intent"], {"hold": 2})
        self.assertEqual(current["manifest"]["previous"], original["id"])
        self.assertIn(self.tid, current["manifest"]["reconciliation"]["cancelled"])
        self.assertEqual(self.cancel(), result)
        self.assertEqual(self.c.need("deployment", "store")["active"], current["id"])
        self.assertGreater(self.call("audit.verify")["count"], 0)

    def test_a_possible_target_write_is_never_implicitly_undone(self):
        root = self.c.home / "targets" / "store" / self.rid
        root.mkdir()
        (root / "application.tar").write_bytes(b"unexpected material")
        with self.assertRaisesRegex(core.Error, "installation_uncertain"):
            self.cancel()
        self.assertEqual(self.c.need("deployment", "store")["pending"], self.rid)
        self.assertEqual(self.c.need("release", self.rid)["state"], "installing")

    def test_ambiguous_effect_or_unfinished_attempt_keeps_reservation(self):
        c = self.c
        release = c.need("release", self.rid)
        ticket = c.need("ticket", self.tid)
        attempt = c.need("attempt", self.slot["id"])
        deployment = c.need("deployment", "store")
        for kind, row, changed in [
            ("release", release, dict(receipt={})),
            ("release", release, dict(container="claimed")),
            ("release", release, dict(stages=["development", "staging", "production-equivalent"])),
            ("attempt", attempt, dict(state="active")),
            ("ticket", ticket, dict(cause="deployment_uncertain")),
            ("deployment", deployment, dict(sequence=deployment["sequence"] + 1)),
            ("deployment", deployment, dict(pending="different")),
        ]:
            with self.subTest(kind=kind, changed=changed):
                c.put(kind, row["id"], dict(row, **changed))
                with self.assertRaisesRegex(core.Error, "installation_uncertain"):
                    self.cancel()
                c.put(kind, row["id"], row)
        self.assertEqual(c.need("deployment", "store")["pending"], self.rid)

    def test_changed_target_and_unreadable_storage_keep_the_reservation(self):
        c = self.c
        project = c.need("project", "store")
        for policy in (dict(project["policy"], remote_target={"origin": "https://store.invalid"}),
                       dict(project["policy"], product=True)):
            c.put("project", "store", dict(project, policy=policy))
            with patch.object(delivery, "production", side_effect=AssertionError("target access")):
                with self.assertRaisesRegex(core.Error, "installation_uncertain"):
                    self.cancel()
        c.put("project", "store", project)
        lstat = Path.lstat

        def denied(path):
            if path.name == self.rid:
                raise PermissionError("target unavailable")
            return lstat(path)

        with patch.object(Path, "lstat", denied), self.assertRaisesRegex(core.Error, "installation_uncertain"):
            self.cancel()
        self.assertEqual(c.need("deployment", "store")["pending"], self.rid)

    def test_only_the_owner_can_close_and_the_previous_release_must_match(self):
        self.c.actor = self.c.role = "worker"
        with self.assertRaisesRegex(core.Error, "denied"):
            delivery.rollback(self.c, self.c.need("release", self.rid), "attempt")
        self.c.role = self.c.actor = "owner"
        (Path(self.original["receipt"]["path"]) / "application.tar").write_bytes(b"changed")
        with self.assertRaisesRegex(core.Error, "target_mismatch"):
            self.cancel()
        self.assertEqual(self.c.need("deployment", "store")["pending"], self.rid)
