"""Restore generated enrollment metadata without trusting local overrides."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest

from helper import BIN, Factory
from test_control import git, repo


class EnrollmentRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src = self.root / "sample"
        repo(self.src, {"title": "initial\n", "clip.webm": "first\n"})
        (self.src / "clip.webm").write_bytes(b"next\0" * 10000)
        git(self.src, "commit", "-am", "next")
        self.pin = git(self.src, "rev-parse", "HEAD")
        self.home = self.root / "owner"
        self.f = Factory(self.home)
        self.args = [str(self.src), "--local"]
        self.identity = self.root / "disposable"
        subprocess.run(["age-keygen", "-o", self.identity], check=True, capture_output=True)
        self.recipient = subprocess.check_output(["age-keygen", "-y", self.identity], text=True).strip()

    def enroll(self, *flags):
        r = subprocess.run([BIN, "enroll", *self.args, *flags], capture_output=True,
                           env=dict(os.environ, MW_HOME=str(self.home), MW_OPERATOR_HOME=str(self.root / "operator")))
        return json.loads(r.stdout)

    def apply(self):
        preview = self.enroll()
        self.assertTrue(preview["ok"], preview)
        result = self.enroll("--approve", preview["result"]["plan_sha256"])
        self.assertTrue(result["ok"], result)
        return result["result"]

    def backup(self, expected):
        dest = self.root / "test.age"
        receipt = self.f("backup", recipient=self.recipient, output=str(dest))
        with tempfile.TemporaryFile() as output:
            subprocess.run(["age", "-d", "-i", self.identity, dest], check=True, stdout=output)
            output.seek(0)
            with tarfile.open(fileobj=output, mode="r:gz") as tf:
                self.assertEqual(json.load(tf.extractfile("restore.json"))["schema"], expected)
        return dict(identity=str(self.identity), file=str(dest), sha256=receipt["sha256"])

    def test_preserved_history_sparse_index_and_replay_after_relocation(self):
        boundary = {"sample": {"clip.webm": git(self.src, "rev-parse", "HEAD:clip.webm")}}
        file = self.root / "assets.json"
        file.write_text(json.dumps(boundary))
        self.args += ["--preserve-assets", str(file)]
        initial = self.apply()
        self.f("ticket.submit", id="DRAFT", project="sample", title="Edit title", authorized=True,
               scope=["sample/title"], acceptance=["Updated"],
               verification={"Updated": {"path": "sample/title", "equals": "after\n"}})
        attempt = self.f("claim", ticket="DRAFT")["id"]
        work = Path(self.f("git.prepare", ticket="DRAFT", attempt=attempt)["paths"]["sample"])
        (work / "title").write_text("draft\n")
        args = self.backup(3)
        self.home.rename(self.root / "offline")
        self.home = self.root / "restored"
        recovered = Factory(self.home)
        self.assertNotIn("reference_conflicts", recovered("restore", **args))
        self.assertTrue(recovered("setup")["paused"])
        with closing(sqlite3.connect(self.home / "state.db")) as db:
            self.assertEqual(db.execute("pragma user_version").fetchone(), (2,))
        restored = recovered("record", kind="project", id="sample")
        self.assertEqual(restored["preserved_assets"], boundary)
        mirror = Path(restored["mirrors"]["sample"])
        self.assertTrue(mirror.is_relative_to(self.home))
        self.assertEqual(git(mirror, "config", "remote.origin.url"), restored["repos"]["sample"])
        self.assertEqual(git(mirror, "rev-parse", "main"), self.pin)
        self.assertEqual(git(mirror, "show", "main~1:clip.webm"), "first")
        git(mirror, "fsck", "--strict", "--full")
        draft = Path(recovered("record", kind="workspace", id=attempt)["paths"]["sample"])
        self.assertTrue(draft.is_relative_to(self.home))
        self.assertEqual((draft / "title").read_text(), "draft\n")
        self.assertFalse((draft / "clip.webm").exists())
        self.assertEqual(git(draft, "ls-files", "-t", "--", "clip.webm"), "S clip.webm")
        self.assertEqual(self.enroll("--check")["result"]["state"], "incomplete")
        result = self.apply()
        self.assertEqual(result["preserved_assets"], initial["preserved_assets"])
        self.assertEqual(self.enroll("--check")["result"], result)
        self.assertFalse((Path(result["references"]["sample"]) / "clip.webm").exists())

    def test_same_home_ordinary_restore_still_verifies(self):
        result = self.apply()
        git(result["mirrors"]["sample"], "pack-refs", "--all")
        git(self.home / "intelligence", "pack-refs", "--all")
        args = self.backup(1)
        self.home.rename(self.root / "offline")
        fresh = Factory(self.home)
        fresh("restore", **args)
        self.assertEqual(self.apply()["state"], "enrolled")
        self.assertEqual(self.enroll("--check")["result"]["state"], "enrolled")
        self.assertTrue(fresh("audit.verify"))

    def test_restore_preserves_edited_knowledge_and_refuses_to_bless_it(self):
        location = Path("intelligence") / self.apply()["manifest"]
        (self.home / location).write_text("private draft\n")
        target = self.root / "new"
        record = Factory(target)("restore", **self.backup(1))
        self.assertEqual(record["reference_conflicts"], ["sample"])
        self.assertEqual((target / location).read_text(), "private draft\n")
        self.home = target
        readback = self.enroll("--approve", self.enroll()["result"]["plan_sha256"])
        self.assertEqual(readback["reason"], "unverified_manifest")

    def test_unrelated_origin_cannot_be_silently_replaced(self):
        mirror = self.apply()["mirrors"]["sample"]
        git(mirror, "config", "remote.origin.url", str(self.root / "other"))
        args = self.backup(1)
        new = Factory(self.root / "new")
        self.assertEqual(new.fail("restore", **args), "REFERENCE_ORIGIN_CHANGED")
        self.assertTrue(self.f("audit.verify"))
        self.assertFalse(new("list", kind="project"))

    def references(self, *flags):
        r = subprocess.run([BIN, "enroll", "--local", "--recover-references", "--project", "sample", *flags],
                           env=dict(os.environ, MW_HOME=str(self.home), MW_OPERATOR_HOME=str(self.root / "operator")),
                           capture_output=True, timeout=60)
        return json.loads(r.stdout)

    def advanced(self):
        file = self.root / "assets.json"
        file.write_text(json.dumps({"sample": {"clip.webm": git(self.src, "rev-parse", "HEAD:clip.webm")}}))
        self.args += ["--preserve-assets", str(file)]
        self.apply()
        self.assertEqual(self.references()["reason"], "paused_restore_required")
        self.f("git.connect", project="sample", repo="sample", id="upstream",
               actions=["fetch"], url=str(self.src))
        (self.src / "title").write_text("advanced\n")
        git(self.src, "commit", "-am", "upstream")
        self.tip = git(self.src, "rev-parse", "HEAD")
        self.f("git.fetch", id="upstream", expected=1)
        args = self.backup(3)
        self.home.rename(self.root / "offline")
        self.home = self.root / "restored"
        self.f = Factory(self.home)
        self.f("restore", **args)
        self.project = self.f("record", kind="project", id="sample")
        self.mirror = Path(self.project["mirrors"]["sample"])
        self.ref = Path(self.project["repos"]["sample"])
        self.assertEqual(self.enroll("--check")["reason"], "project_identity_conflict")
        self.assertFalse(self.ref.exists())

    def test_offline_reference_recovery_preserves_a_verified_forward_fetch(self):
        self.advanced()
        self.src.rename(self.root / "unavailable")
        before = git(self.mirror, "show-ref")
        preview = self.references()
        self.assertTrue(preview["ok"], preview)
        plan = preview["result"]["plan"]
        self.assertEqual(plan["reference_pins"], {"sample": self.pin})
        self.assertEqual(plan["mirror_pins"], {"sample": self.tip})
        self.assertEqual(self.references("--check")["result"]["missing"], ["sample"])
        self.assertEqual(self.references("--approve", "0"*64)["reason"], "approval_mismatch")
        self.assertFalse(self.ref.exists())
        applied = self.references("--approve", preview["result"]["plan_sha256"])
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(self.references("--check")["result"]["state"], "references_verified")
        self.assertEqual(git(self.mirror, "show-ref"), before)
        self.assertEqual(git(self.ref, "show-ref"), self.pin + " refs/heads/main")
        self.assertEqual(git(self.ref, "status", "--porcelain"), "")
        self.assertEqual((self.ref / "title").read_text(), "initial\n")
        self.assertFalse((self.ref / "clip.webm").exists())
        self.assertEqual(git(self.ref, "ls-files", "-t", "--", "clip.webm"), "S clip.webm")
        self.assertTrue(self.f("status")["instance"]["paused"])
        self.assertEqual(self.f("record", kind="project", id="sample"), self.project)
        (self.root / "unavailable").rename(self.src)
        self.assertEqual(self.enroll("--check")["reason"], "reference_changed")

    def test_recovery_refuses_changed_mirrors_pages_and_occupied_destinations(self):
        self.advanced()
        plan = self.references()["result"]
        approval = ["--approve", plan["plan_sha256"]]
        page = self.home / "intelligence" / "sample/project/sample.md"
        original = page.read_bytes()
        page.write_bytes(original + b"\n")
        self.assertEqual(self.references(*approval)["reason"], "unverified_manifest")
        self.assertEqual(page.read_bytes(), original + b"\n")
        page.write_bytes(original)
        self.ref.parent.mkdir(parents=True, exist_ok=True)
        self.ref.symlink_to(self.src)
        self.assertEqual(self.references(*approval)["reason"], "unsafe_enrollment_path")
        self.ref.unlink()
        self.ref.mkdir()
        self.assertEqual(self.references(*approval)["reason"], "reference_path_occupied")
        self.ref.rmdir()
        git(self.mirror, "update-ref", "refs/heads/main", self.pin)
        self.assertEqual(self.references(*approval)["reason"], "inventory_mismatch")
        self.assertFalse(self.ref.exists())
