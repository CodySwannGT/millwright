"""One lost linked checkout must not silently erase a draft or prevent every future backup."""

from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from helper import Factory, ROOT
from test_control import git, repo


class MissingWorkspace(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.f = Factory(self.base / "writer")
        self.source = self.base / "origin"
        repo(self.source, {"index": "first\n", "obsolete": "delete\n"})
        project = self.f("project.adopt", id="articles", repos={"app": str(self.source)},
                         policy={"static_only": True})
        self.mirror = Path(project["mirrors"]["app"])
        self.start = git(self.mirror, "rev-parse", "main")
        self.ticket = self.f(
            "ticket.submit", title="Second edition", project="articles", scope=["app/**"], authorized=True,
            acceptance=["new"], verification={"new": {"path": "app/index", "equals": "second\n"}},
        )["id"]
        t = self.f("run", ticket=self.ticket, until="planning")
        self.id = t["attempt"]
        self.slot = self.row("attempt", self.id)
        self.checkout = Path(self.row("workspace", self.id)["paths"]["app"])
        (self.checkout / "index").write_text("second\n")
        (self.checkout / "obsolete").unlink()
        (self.checkout / "scripts").mkdir()
        (self.checkout / "scripts/verify").write_bytes(b"draft\n")
        (self.checkout / "scripts/verify").chmod(0o755)
        self.wait = dict(project="articles", repo="app", run="independent", commit=self.start, number=1, check="text")
        self.suspend = dict(attempt=self.id, fence=self.slot["fence"], wait=self.wait)

    def row(self, kind, key):
        return self.f("record", kind=kind, id=key)

    def lose(self):
        saved = self.f("suspend", **self.suspend)
        self.args = dict(attempt=self.id, checkpoint=saved["checkpoint"])
        self.cp = self.row("checkpoint", saved["checkpoint"])
        shutil.rmtree(self.checkout)
        self.f("pause", reason="maintenance")

    def test_prune_preserves_a_waiting_or_cancelled_draft_without_a_candidate(self):
        saved = self.f("suspend", **self.suspend)
        workspace = self.row("workspace", self.id)
        self.assertNotIn("candidate", workspace)
        for state in ("waiting", "cancelled"):
            ticket = self.row("ticket", self.ticket)
            if state == "cancelled":
                ticket = self.f("ticket.cancel", ticket=self.ticket, expected=ticket["rev"], reason="Stop trial")
            with self.subTest(state=state):
                self.assertEqual(ticket["state"], state)
                self.assertEqual(self.f.fail("git.prune", attempt=self.id), "unmerged")
                self.assertEqual(self.row("workspace", self.id), workspace)
                self.assertEqual(self.row("ticket", self.ticket), ticket)
                self.assertEqual(ticket["checkpoint"], saved["checkpoint"])
                self.assertEqual(git(self.checkout, "branch", "--show-current"), workspace["branch"])
                self.assertEqual((self.checkout / "index").read_bytes(), b"second\n")
                self.assertEqual((self.checkout / "scripts/verify").read_bytes(), b"draft\n")
                self.assertFalse((self.checkout / "obsolete").exists())

    def test_prune_requires_a_landed_candidate_and_clean_worktree(self):
        resume = {"ticket": self.ticket, "continue": self.slot["fence"]}
        committed = self.f("run", until="commit", **resume)
        candidate = self.row("candidate", committed["candidate"])
        self.assertEqual(self.f.fail("git.prune", attempt=self.id), "unmerged")
        self.assertEqual(self.f("run", until="land", **resume)["state"], "staging")
        self.assertEqual(self.f.fail("git.prune", attempt=self.id), "workspace_busy")
        self.assertTrue(self.checkout.is_dir())
        done = self.f("run", **resume)
        self.assertEqual(done["state"], "completed")
        held = self.f("ticket.hold", ticket=self.ticket, expected=done["rev"], hold=True)
        self.assertEqual(self.f.fail("git.prune", attempt=self.id), "workspace_busy")
        self.f("ticket.hold", ticket=self.ticket, expected=held["rev"], hold=False)
        note = self.checkout / "note"
        note.write_bytes(b"unpublished")
        self.assertEqual(self.f.fail("git.prune", attempt=self.id), "at_risk")
        self.assertEqual(note.read_bytes(), b"unpublished")
        note.unlink()
        retired = self.f("git.prune", attempt=self.id)
        self.assertTrue(retired["removed"])
        self.assertEqual(self.f("git.prune", attempt=self.id), retired)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(git(self.mirror, "rev-parse", "main"), candidate["pins"]["app"])
        self.assertEqual(git(self.mirror, "branch", "--list", retired["branch"]), "")

    def test_prune_preflights_every_checkout_and_resumes_after_exit(self):
        f = Factory(self.base / "multi")
        extra = self.base / "second"
        repo(extra, {"text": "appendix\n"})
        project = f("project.adopt", id="both", repos=dict(book=str(self.source), notes=str(extra)),
                    policy=dict(static_only=True))
        tid = f("ticket.submit", project="both", title="Edit book", scope=["book/index"], authorized=True,
                acceptance=["new"], verification={"new": {"path": "book/index", "equals": "second\n"}})["id"]
        key = f("run", ticket=tid, until="planning")["attempt"]
        work = f("record", kind="workspace", id=key)
        book, notes = (Path(work["paths"][n]) for n in ("book", "notes"))
        (book / "index").write_bytes(b"second\n")
        done = f("run", ticket=tid, **{"continue": f("record", kind="attempt", id=key)["fence"]})
        self.assertEqual(done["state"], "completed")
        left, right = (project["mirrors"][n] for n in ("book", "notes"))
        git(right, "worktree", "lock", str(notes))
        self.assertEqual(f.fail("git.prune", attempt=key), "workspace_busy")
        self.assertTrue(book.is_dir())
        self.assertTrue(notes.is_dir())
        self.assertNotIn("pruning", f("record", kind="workspace", id=key))
        git(right, "worktree", "unlock", str(notes))

        # Stop after removing the first checkout but before retiring its branch.
        command = """
import json,os,sys
sys.path.insert(0,sys.argv[1])
import controller,delivery
git = delivery.git
def interrupt(repo, *args, **kwargs):
    result = git(repo, *args, **kwargs)
    if args[:2] == ("worktree", "remove"):
        os._exit(71)
    return result
delivery.git = interrupt
controller.invoke(json.load(sys.stdin))
"""
        body = dict(schema=1, op="git.prune", request="interrupt-prune", args=dict(attempt=key))
        result = subprocess.run([sys.executable, "-IB", "-c", command, str(ROOT / "engine")],
                                env=dict(os.environ, MW_HOME=str(f.home)), input=json.dumps(body),
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 71, (result.stdout, result.stderr))
        self.assertEqual(f.rpc(body)["reason"], "reconcile")
        self.assertFalse(book.exists())
        self.assertTrue(git(left, "branch", "--list", work["branch"]))
        draft = notes / "text"
        draft.write_bytes(b"later edit\n")
        self.assertEqual(f.fail("git.prune", attempt=key), "at_risk")
        self.assertEqual(draft.read_bytes(), b"later edit\n")
        self.assertTrue(git(left, "branch", "--list", work["branch"]))
        draft.write_bytes(b"appendix\n")
        retired = f("git.prune", attempt=key)
        self.assertTrue(retired["removed"])
        self.assertNotIn("pruning", retired)
        self.assertEqual(f("git.prune", attempt=key), retired)
        self.assertFalse(notes.exists())
        for mirror in (left, right):
            self.assertEqual(git(mirror, "branch", "--list", work["branch"]), "")
        self.assertEqual(git(left, "show", "main:index"), "second")
        self.assertEqual(git(right, "show", "main:text"), "appendix")

    def test_callback_identity_must_match_the_registered_types(self):
        self.f("suspend", **self.suspend)
        attempts = self.f("list", kind="attempt")
        for alias in (True, 1.0):
            with self.subTest(alias=alias):
                status = self.f.fail("callback", **dict(self.wait, number=alias), result="success")
                self.assertEqual(status, "invalid_wait")
        self.assertEqual(self.f("list", kind="callback"), [])
        self.assertEqual(self.row("ticket", self.ticket)["state"], "waiting")
        actual = self.f("callback", **self.wait, result="success")
        self.assertEqual(self.row("ticket", self.ticket)["state"], "ready")
        self.assertEqual(self.f.fail("callback", **dict(self.wait, number=True), result="failure"),
                         "invalid_wait")
        self.assertEqual(self.f("callback", **self.wait, result="success"), actual)
        self.assertEqual(self.f.fail("callback", **self.wait, result="failure"), "conflicting_callback")
        self.assertEqual(self.f("list", kind="callback"), [actual])
        self.assertEqual(self.f("list", kind="attempt"), attempts)

    def test_wait_identity_rejected_before_saving_or_releasing_the_slot(self):
        for change in (dict(run=True), dict(check=["text"]), dict(number=1.0), dict(check="  "),
                       dict(run=1.0), dict(run=" "), dict(number=0), dict(repo=["app"])):
            with self.subTest(change=change):
                bad = dict(self.wait, **change)
                self.assertEqual(self.f.fail("suspend", **dict(self.suspend, wait=bad)), "invalid_wait")
                self.assertEqual(self.f.fail("callback", **bad, result="success"), "invalid_wait")
        self.assertEqual(self.row("attempt", self.id)["state"], "active")
        self.assertEqual(self.f("list", kind="checkpoint"), [])
        self.assertEqual(self.f("list", kind="callback"), [])
        self.assertEqual((self.checkout / "scripts/verify").read_bytes(), b"draft\n")

    def test_integer_run_and_text_run_remain_distinct(self):
        wait = dict(self.wait, run=9187)
        self.f("suspend", **dict(self.suspend, wait=wait))
        self.assertEqual(self.f.fail("callback", **dict(wait, run="9187"), result="failure"), "unknown_wait")
        self.assertEqual(self.f.fail("callback", **dict(wait, run=9187.0), result="failure"), "invalid_wait")
        result = self.f("callback", **wait, result="success")
        self.assertEqual(self.f("list", kind="callback"), [result])
        self.assertEqual(self.row("ticket", self.ticket)["state"], "ready")

    def test_missing_root_is_not_a_checkpoint_of_total_deletion(self):
        shutil.rmtree(self.checkout)
        self.assertEqual(self.f.fail("suspend", **self.suspend), "workspace_changed")
        self.assertEqual(self.f("list", kind="checkpoint"), [])
        self.assertEqual(self.row("ticket", self.ticket)["attempt"], self.id)

    def test_encrypted_backup_after_lost_waiting_checkout(self):
        self.lose()
        f = self.f
        key = self.base / "identity"
        subprocess.check_output(["age-keygen", "-o", key], stderr=subprocess.DEVNULL)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        dest = self.base / "snapshot.age"
        opts = {"recipient": recipient, "output": str(dest)}
        self.assertFalse(f.rpc(dict(op="backup", args=opts))["ok"])
        self.assertFalse(dest.exists())
        plan = f("workspace.recover", **self.args)
        self.assertEqual(plan["missing"], ["app"])
        self.assertEqual(plan["digest"], self.cp["digest"])
        self.assertFalse(self.checkout.exists())
        self.assertEqual(f.fail("workspace.recover", **self.args, approve="wrong"), "stale_recovery")
        self.assertFalse(self.checkout.exists())
        applied = f("workspace.recover", **self.args, approve=plan["plan"])
        self.assertEqual(applied["restored"], ["app"])
        self.assertEqual(applied, f("workspace.recover", **self.args, approve=plan["plan"]))
        self.assertEqual(f("workspace.recover", **self.args)["missing"], [])
        self.assertEqual(self.row("checkpoint", self.args["checkpoint"]), self.cp)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.start)
        self.assertEqual(git(self.source, "status", "--porcelain"), "")
        self.assertEqual(self.row("ticket", self.ticket)["state"], "waiting")
        before = f("list", kind="reservation")
        b = f("backup", **opts)
        self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), b["sha256"])
        later = Factory(self.base / "new")
        later("restore", identity=str(key), file=str(dest), sha256=b["sha256"])
        self.assertEqual(f.fail("setup"), "WRITER_FENCED")
        self.assertTrue(later("setup")["paused"])
        self.assertEqual(later("list", kind="reservation"), before)
        w = later("record", kind="workspace", id=self.id)
        folder = Path(w["paths"]["app"])
        self.assertTrue(folder.resolve().is_relative_to(later.home))
        self.assertEqual((folder / "index").read_text(), "second\n")
        self.assertFalse((folder / "obsolete").exists())
        self.assertEqual((folder / "scripts/verify").read_bytes(), b"draft\n")
        self.assertTrue((folder / "scripts/verify").stat().st_mode & 0o111)
        self.assertEqual(git(folder, "rev-parse", "HEAD"), self.start)
        self.assertEqual(git(folder, "branch", "--show-current"), w["branch"])
        later("callback", **self.wait, result="success")
        later("resume")
        result = later("run", ticket=self.ticket)
        self.assertEqual(result["state"], "completed", result.get("cause"))
        self.assertTrue(later("audit.verify")["head"])

    def test_stale_approval_and_changed_contents(self):
        self.lose()
        plan = self.f("workspace.recover", **self.args)
        self.f("callback", **self.wait, result="success")
        self.assertEqual(self.f.fail("workspace.recover", **self.args, approve=plan["plan"]), "stale_recovery")
        self.assertFalse(self.checkout.exists())
        opts = dict(self.args, approve=self.f("workspace.recover", **self.args)["plan"])
        self.f("workspace.recover", **opts)
        changed = self.checkout / "index"
        changed.write_text("another worker's draft\n")
        self.assertEqual(self.f.fail("workspace.recover", **opts), "workspace_changed")
        self.assertEqual(changed.read_text(), "another worker's draft\n")
        shutil.rmtree(self.checkout)
        self.assertEqual(self.f.fail("workspace.recover", **opts), "stale_recovery")
        self.assertFalse(self.checkout.exists())

    def test_no_implicit_fallback_or_partial_publication(self):
        self.lose()
        self.assertEqual(self.f.fail("workspace.recover", attempt=self.id), "checkpoint_required")
        plan = self.f("workspace.recover", **self.args)
        ref = self.cp["files"]["app/scripts/verify"][0]
        artifact = self.f.home / "artifacts" / ref
        artifact.write_bytes(b"changed")
        self.assertEqual(self.f.fail("workspace.recover", **self.args, approve=plan["plan"]), "artifact_corrupt")
        self.assertFalse(self.checkout.exists())
        self.assertFalse(self.f("list", kind="workspace_recovery"))

    def test_existing_partial_folder_and_changed_git_registration(self):
        gitdir = Path((self.checkout / ".git").read_text().strip().removeprefix("gitdir: "))
        self.lose()
        self.checkout.mkdir()
        self.assertEqual(self.f.fail("workspace.recover", **self.args), "workspace_changed")
        self.checkout.rmdir()
        self.checkout.symlink_to(self.source, target_is_directory=True)
        self.assertEqual(self.f.fail("workspace.recover", **self.args), "workspace_changed")
        self.assertEqual((self.source / "index").read_text(), "first\n")
        self.checkout.unlink()
        (gitdir / "gitdir").write_text(str(self.source / ".git") + "\n")
        self.assertEqual(self.f.fail("workspace.recover", **self.args), "workspace_changed")
        self.assertFalse(self.checkout.exists())

    def test_delete_every_tracked_file_without_losing_the_repository(self):
        (self.checkout / "index").unlink()
        shutil.rmtree(self.checkout / "scripts")
        self.lose()
        self.assertEqual(self.cp["files"], {})
        plan = self.f("workspace.recover", **self.args)
        self.f("workspace.recover", **self.args, approve=plan["plan"])
        self.assertEqual([p.name for p in self.checkout.iterdir()], [".git"])

    def test_missing_active_checkout_cannot_claim_unsaved_edits(self):
        f = self.f
        shutil.rmtree(self.checkout)
        args = {"attempt": self.id}
        self.assertEqual(f.fail("workspace.recover", **args), "workspace_busy")
        t = self.row("ticket", self.ticket)
        f("ticket.hold", ticket=self.ticket, expected=t["rev"], hold=True)
        f("recover")
        held = self.row("ticket", self.ticket)
        self.assertEqual(held["state"], "suspended")
        self.assertFalse(held.get("checkpoint"))
        plan = f("workspace.recover", **args)
        self.assertEqual(plan["source"], "commit")
        self.assertTrue(plan["unsaved_changes_unknown"])
        self.assertEqual(plan["pins"], {"app": self.start})
        self.assertFalse(self.checkout.exists())
        f("workspace.recover", **args, approve=plan["plan"])
        self.assertEqual((self.checkout / "index").read_text(), "first\n")
        self.assertFalse((self.checkout / "scripts/verify").exists())
        self.assertEqual(held, self.row("ticket", self.ticket))
        self.assertFalse(f("list", kind="checkpoint"))

    def test_wrong_attempt_cannot_borrow_other_checkpoint(self):
        self.lose()
        self.f("callback", **self.wait, result="success")
        self.f("resume")
        again = self.f("run", ticket=self.ticket, until="planning")
        self.assertEqual(self.f.fail("workspace.recover", **self.args), "workspace_busy")
        token = again["attempt"]
        item = self.row("attempt", token)
        saved = self.f("suspend", attempt=token, fence=item["fence"], wait=dict(self.wait, number=2))
        self.assertEqual(self.f.fail("workspace.recover", attempt=self.id,
                                     checkpoint=saved["checkpoint"]), "invalid_checkpoint")
        self.assertFalse(self.checkout.exists())

    def test_draft_after_commit_relinks_only_its_branch(self):
        r = self.f("git.commit", ticket=self.ticket, attempt=self.id)
        pin = r["pins"]["app"]
        self.assertNotEqual(pin, self.start)
        self.suspend["wait"]["commit"] = pin
        (self.checkout / "index").write_text("third draft\n")
        self.lose()
        plan = self.f("workspace.recover", **self.args)
        self.assertEqual(plan["pins"], {"app": pin})
        self.f("workspace.recover", **self.args, approve=plan["plan"])
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD"), pin)
        self.assertEqual(git(self.checkout, "show", "HEAD:index"), "second")
        self.assertEqual((self.checkout / "index").read_text(), "third draft\n")
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.start)

    def test_worker_cannot_approve_and_lost_index_stays_missing(self):
        gitdir = Path((self.checkout / ".git").read_text().strip().removeprefix("gitdir: "))
        self.lose()
        f = self.f
        plan = f("workspace.recover", **self.args)
        invite, credential = self.base / "invite", self.base / "credential"
        f("invite", id="reader", output=str(invite))
        f("join", file=str(invite), output=str(credential))
        options = dict(self.args, approve=plan["plan"])
        result = f.rpc(dict(op="workspace.recover", token=credential.read_text().strip(), args=options))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "denied")
        self.assertFalse(self.checkout.exists())
        (gitdir / "index").unlink()
        self.assertEqual(f.fail("workspace.recover", **options), "workspace_changed")
        self.assertFalse(self.checkout.exists())

    def test_reconstruct_only_missing_repository_and_keep_exclusions(self):
        f = Factory(self.base / "multi")
        extra = self.base / "second"
        repo(extra, {"text": "appendix\n", ".env.stage": "omitted\n"})
        policy = dict(static_only=True, omit_private={"notes/.env.stage": git(extra, "rev-parse", "HEAD:.env.stage")})
        f("project.adopt", id="both", repos=dict(book=str(self.source), notes=str(extra)), policy=policy)
        tid = f("ticket.submit", project="both", title="Edit both", scope=["book/**", "notes/**"],
                authorized=True, acceptance=["new"], verification={"new": {"path": "book/index", "equals": "new"}})["id"]
        stage = f("run", ticket=tid, until="planning")
        key = stage["attempt"]
        paths = f("record", kind="workspace", id=key)["paths"]
        left, right = Path(paths["book"]), Path(paths["notes"])
        ref = left / "index"
        state = ref.stat()
        self.assertFalse((right / ".env.stage").exists())
        shutil.rmtree(right)
        f("ticket.hold", expected=stage["rev"], hold=True, ticket=tid)
        f("recover")
        plan = f("workspace.recover", attempt=key)
        self.assertEqual(plan["missing"], ["notes"])
        keep = left / "extra"
        keep.write_text("keep")
        self.assertEqual(f.fail("workspace.recover", attempt=key, approve=plan["plan"]), "workspace_changed")
        self.assertFalse(right.exists())
        self.assertEqual(keep.read_text(), "keep")
        keep.unlink()
        f("workspace.recover", attempt=key, approve=plan["plan"])
        self.assertEqual((ref.stat().st_ino, ref.stat().st_mtime_ns), (state.st_ino, state.st_mtime_ns))
        self.assertEqual((right / "text").read_text(), "appendix\n")
        self.assertFalse((right / ".env.stage").exists())
        self.assertEqual(git(right, "status", "--porcelain"), "")
