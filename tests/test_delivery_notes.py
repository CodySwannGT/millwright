"""Release and correction checks through the installed CLI, with disposable projects."""
import base64
import json
import unittest
import tempfile
from pathlib import Path

from helper import Factory, ROOT
from test_control import repo, patch


class Notes(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.addCleanup(self.f, "release.stop", project="clinic")

    def submit(self, **params):
        return self.f(
            "ticket.submit", id="COPY-7", project="clinic", title="Refresh wording",
            acceptance=["Use appointment wording"], authorized=True, scope=["app/**"],
            verification={"Use appointment wording": {"path": "app/index.html",
                                                        "contains": "<h1>Home comfort appointment</h1>"}},
            edits=["copy.patch"], **params,
        )["id"]

    def test_default_blocks_unsupported_action(self):
        f = self.f
        f("project.create", id="clinic")
        ticket = self.submit(note=dict(
            title="Printable permit", body="Your visit now includes a printable permit.",
            action="Print it from Appointments.", evidence=["browser", "product"],
        ))
        self.assertEqual(f.fail("run", ticket=ticket), "unapproved_claim")
        self.assertFalse(f("release.list", project="clinic"))
        self.assertFalse(f("notes.feed", project="clinic")["history"])
        self.assertNotIn("permit", f("notes.draft", project="clinic", format="email")["body"])

    def test_verified_copy_and_correction(self):
        f = self.f
        policy = json.loads((ROOT / "examples/verified-notes.json").read_bytes())
        contract = policy["note_contracts"]["COPY-7"]
        approved = contract["corrections"].pop()
        p = f("project.create", id="clinic", policy=policy)
        # The ticket contains no authored note. Copy is composed from the approved change.
        delivered = f("run", ticket=self.submit())
        self.assertEqual(delivered["state"], "completed")
        rid = delivered["release"]
        release = f("record", kind="release", id=rid)
        change, = release["manifest"]["changes"]
        self.assertEqual(change["note"], contract["note"])
        self.assertEqual(change["checks"], contract["checks"])
        feed = f("notes.feed", project="clinic")
        self.assertEqual(feed["history"][0]["notes"], [contract["note"]])
        script = f("release.preview", release=rid, path="/millwright.js")
        self.assertIn(b"Appointment details", base64.b64decode(script["content"]))
        correct = dict(release=rid, expected=0)
        for invalid in (
            dict(approved, action="Download your permit."),
            dict(approved, restriction="Every plan includes meal delivery."),
            dict(approved, es=dict(title="Guía", body="Imprima su permiso.", action="Descargar.",
                                   restriction="Se aplica a todas las visitas.")),
            approved,
        ):
            self.assertEqual(f.fail("release.correct", **correct, note=invalid), "unapproved_claim")
        self.assertEqual(f.fail("release.correct", **correct,
                                note={k:v for k,v in approved.items() if k != "restriction"}),
                         "incomplete_correction")
        self.assertEqual(f("notes.feed", project="clinic"), feed)
        self.assertFalse(f("list", kind="correction"))
        policy = p["policy"]
        contract = policy["note_contracts"]["COPY-7"]
        contract["corrections"].append(approved)
        contract["checks"].append("future-only")
        p = f("project.policy", project="clinic", expected=p["rev"], policy=policy)
        self.assertEqual(f.fail("release.correct", **correct, note=approved), "unverified_note")
        contract["checks"].pop()
        f("project.policy", project="clinic", expected=p["rev"], policy=policy)
        proof = f("release.correct", **correct, note=approved)
        self.assertEqual(proof["run"], release["manifest"]["run"])
        approval, = proof["approvals"].values()
        self.assertEqual(approval["checks"], change["checks"])
        self.assertEqual(f("notes.feed", project="clinic")["history"][0]["notes"], [approved])
        self.assertIn(approved["action"], f("notes.draft", project="clinic", format="email")["body"])
        self.assertEqual(f("record", kind="release", id=rid)["manifest"], release["manifest"])
        self.assertEqual(f("release.readback", release=rid), release["receipt"])
        latest = f("record", kind="project", id="clinic")
        f("project.policy", project="clinic", expected=latest["rev"], policy=dict(policy, required=["extra"]))
        self.assertEqual(f.fail("release.readback", release=rid), "policy_changed")

    def test_missing_claim_proof(self):
        f = self.f
        policy = json.loads((ROOT / "examples/verified-notes.json").read_bytes())
        policy["note_contracts"]["COPY-7"]["checks"].append("never-ran")
        f("project.create", id="clinic", policy=policy)
        x = f("run", ticket=self.submit(), until="commit")
        proof = f("check.run", candidate=x["candidate"])
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["reason"], "unverified_note")
        self.assertEqual(f.fail("git.land", candidate=x["candidate"]), "proof_required")

    def test_generated_story_requires_actual_journey(self):
        f = self.f
        trial = tempfile.TemporaryDirectory()
        self.addCleanup(trial.cleanup)
        root = Path(trial.name)/"fixture"
        repo(root, {"visit.txt":"A\n"})
        f("project.adopt", id="clinic", repos=dict(app=str(root)), policy=dict(static_only=True))
        ticket = f("ticket.submit", project="clinic", title="Rename a file label", authorized=True,
                   acceptance=["label"], scope=["app/**"], edits=[patch("visit.txt","A\n","B\n")],
                   verification={"label": {"path": "app/visit.txt", "equals": "B\n"}},
                   scenario="waitlist")
        x = f("run", ticket=ticket["id"], until="commit")
        proof = f("check.run", candidate=x["candidate"])
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["reason"], "unverified_note")
