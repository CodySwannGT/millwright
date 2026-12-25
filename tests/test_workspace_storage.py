"""Confirmed and reversible storage changes on closed local candidates only."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from helper import BIN, Factory, ROOT
from test_control import git, repo


class StoredCheckout(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.base = Path(self.scratch.name).resolve()
        self.f = Factory(self.base / "owner")
        self.origin = self.base / "origin"
        repo(self.origin, {"index": "before\n", ".gitignore": "personal\n"})
        project = self.f("project.adopt", id="site", repos={"app": str(self.origin)}, policy={"static_only": True})
        self.mirror = Path(project["mirrors"]["app"])
        ticket = self.f("ticket.submit", project="site", authorized=True, title="Small edit", scope=["app/**"],
                        acceptance=["text"], verification={"text": {"path": "app/index", "equals": "after\n"}})
        self.ticket = ticket["id"]
        self.attempt = self.f("run", ticket=self.ticket, until="planning")["attempt"]
        self.root = Path(self.get("workspace", self.attempt)["paths"]["app"])
        (self.root / "index").write_text("after\n")
        (self.root / "bin").mkdir()
        (self.root / "bin/show").write_bytes(b"sample\n")
        (self.root / "bin/show").chmod(0o755)
        self.candidate = self.f("git.commit", ticket=self.ticket, attempt=self.attempt)
        self.pin = self.candidate["pins"]["app"]
        self.branch = git(self.root, "branch", "--show-current")

    def get(self, kind, key):
        return self.f("record", kind=kind, id=key)

    def settle(self):
        row = self.get("ticket", self.ticket)
        self.f("ticket.cancel", ticket=self.ticket, expected=row["rev"], reason="retired example")

    def plan(self, mode="compact", **kwargs):
        return self.f("workspace.storage", attempt=self.attempt, mode=mode, **kwargs)

    def apply(self, mode="compact"):
        preview = self.plan(mode)
        self.assertTrue(preview["change"])
        result = self.plan(mode, approve=preview["plan"])
        self.assertEqual(result, self.plan(mode, approve=preview["plan"]))
        self.assertFalse(self.plan(mode)["change"])
        return result

    def refused(self, mode="compact", **kwargs):
        return self.f.fail("workspace.storage", attempt=self.attempt, mode=mode, **kwargs)

    def check_source(self):
        self.assertEqual((self.root / "index").read_text(), "after\n")
        self.assertEqual((self.root / "bin/show").read_bytes(), b"sample\n")
        self.assertTrue(os.access(self.root / "bin/show", os.X_OK))
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.pin)
        self.assertEqual(git(self.root, "branch", "--show-current"), self.branch)

    def test_keep_unmerged_commit_and_exact_recovery_without_remote(self):
        self.settle()
        before = self.get("ticket", self.ticket)
        charge = self.get("reservation", self.attempt)
        link = (self.root / ".git").read_bytes()
        main = git(self.mirror, "rev-parse", "main")
        self.assertNotEqual(main, self.pin)
        self.assertTrue(self.plan()["change"])
        self.check_source()
        self.assertEqual(self.refused(approve="old"), "stale_storage")
        self.check_source()
        result = self.apply()
        self.assertEqual(result["state"], "compact")
        self.assertEqual(result["files"], 3)
        self.assertGreater(result["bytes"], 0)
        self.assertEqual((self.root / ".git").read_bytes(), link)
        self.assertFalse((self.root / "index").exists())
        self.assertEqual(git(self.mirror, "rev-parse", "refs/heads/" + self.branch), self.pin)
        self.assertEqual(self.f.fail("git.prune", attempt=self.attempt), "workspace_compact")
        self.assertEqual(self.f.fail("workspace.recover", attempt=self.attempt), "workspace_compact")
        shutil.rmtree(self.origin)
        self.assertEqual(self.apply("expanded")["state"], "expanded")
        self.check_source()
        self.assertEqual(git(self.mirror, "rev-parse", "main"), main)
        self.assertEqual(before, self.get("ticket", self.ticket))
        self.assertEqual(charge, self.get("reservation", self.attempt))
        self.assertEqual(self.candidate, self.get("candidate", self.candidate["id"]))
        self.f("audit.verify")

    def test_active_then_held_ticket_is_not_available(self):
        self.assertEqual(self.refused(), "workspace_busy")
        self.settle()
        row = self.get("ticket", self.ticket)
        self.f("ticket.hold", ticket=self.ticket, expected=row["rev"], hold=True)
        self.assertEqual(self.refused(), "workspace_busy")
        self.check_source()

    def backup(self, expect=True):
        key = self.base / "identity"
        if not key.exists():
            subprocess.run(["age-keygen", "-o", key], capture_output=True, check=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        command = self.f if expect else self.f.fail
        return command("backup", output=str(self.base / "restore.age"), recipient=recipient)

    def test_ordinary_archive_restores_every_checkout_file_and_git_registration(self):
        self.settle()
        self.apply()
        backup = self.backup()
        self.assertFalse((self.root / "index").exists())
        target = Factory(self.base / "new")
        target("restore", file=backup["output"], identity=str(self.base / "identity"), sha256=backup["sha256"])
        self.assertEqual(self.f.fail("setup"), "WRITER_FENCED")
        self.f = target
        restored = self.get("workspace", self.attempt)
        self.root = Path(restored["paths"]["app"])
        self.assertTrue(self.root.is_relative_to(target.home))
        self.check_source()
        self.assertNotIn("storage", restored)
        self.assertFalse(self.plan("expanded")["change"])
        self.assertEqual(self.get("ticket", self.ticket)["state"], "cancelled")
        target("audit.verify")

    def test_dirty_missing_or_untracked_files_are_not_duplicates(self):
        self.settle()
        args = dict(approve=self.plan()["plan"])
        path = self.root / "index"
        path.write_text("draft\n")
        self.assertEqual(self.refused(**args), "workspace_changed")
        self.assertEqual(path.read_text(), "draft\n")
        path.unlink()
        self.assertEqual(self.refused(**args), "workspace_changed")
        path.write_text("after\n")
        for name in ("new", "personal"):
            extra = self.root / name
            extra.write_text("mine\n")
            self.assertEqual(self.refused(**args), "workspace_changed")
            self.assertEqual(extra.read_text(), "mine\n")
            extra.unlink()
        self.check_source()

    def test_replaced_link_and_changed_index_or_mode_are_not_duplicates(self):
        self.settle()
        args = dict(approve=self.plan()["plan"])
        p = self.root / "bin/show"
        p.chmod(0o600)
        self.assertEqual(self.refused(**args), "workspace_changed")
        twin = self.base / "twin"
        p.chmod(0o755)
        os.link(p, twin)
        self.assertEqual(self.refused(**args), "workspace_changed")
        p.unlink()
        p.symlink_to(twin)
        self.assertEqual(self.refused(**args), "workspace_changed")
        p.unlink()
        twin.rename(p)
        git(self.root, "update-index", "--chmod=-x", "bin/show")
        self.assertEqual(self.refused(**args), "workspace_changed")
        self.assertTrue(os.access(p, os.X_OK))

    def test_old_approval_after_change_of_state(self):
        self.settle()
        old = self.plan()
        self.apply()
        denied = self.plan("expanded", reserve=2**61)
        self.assertFalse(denied["ready"])
        self.assertEqual(self.refused("expanded", reserve=2**61, approve=denied["plan"]), "storage_pressure")
        self.assertFalse((self.root / "index").exists())
        self.apply("expanded")
        self.assertEqual(self.refused(approve=old["plan"]), "stale_storage")
        self.check_source()

    def test_never_overwrite_a_new_file_in_a_compact_checkout(self):
        self.settle()
        self.apply()
        prior = self.plan("expanded")
        p = self.root / "index"
        p.write_text("edited\n")
        self.assertEqual(self.refused("expanded", approve=prior["plan"]), "workspace_changed")
        self.assertEqual(self.backup(False), "workspace_changed")
        self.assertFalse((self.base / "restore.age").exists())
        self.assertEqual(p.read_text(), "edited\n")

    def stop_during(self, mode):
        prior = self.plan(mode)
        args = dict(attempt=self.attempt, mode=mode, approve=prior["plan"])
        body = dict(schema=1, op="workspace.storage", request="unacknowledged-" + mode, args=args)
        # Terminate after the first rename or hardlink, just before dropping the private copy.
        command = """
import json,os,sys
sys.path.insert(0,sys.argv[1])
import controller
def interrupt(op, args):
    if op=='os.remove' and '/.restore-' in str(args[0]):
        os._exit(71)
sys.addaudithook(interrupt)
print(controller.invoke(json.load(sys.stdin)))
"""
        done = subprocess.run([sys.executable, "-IB", "-c", command, str(ROOT / "engine")], capture_output=True,
                              env=dict(os.environ, MW_HOME=str(self.f.home)), input=json.dumps(body), text=True)
        self.assertEqual(done.returncode, 71, (done.stdout, done.stderr))
        self.assertEqual(self.f.rpc(body)["reason"], "reconcile")
        self.assertEqual(self.get("workspace", self.attempt)["storage"]["state"], "changing")
        self.assertEqual(self.refused(mode, approve=prior["plan"]), "stale_storage")
        paths = list(self.root.parent.glob(".restore-*"))
        self.assertEqual(len(paths), 1)
        return paths[0]

    def test_resume_both_directions_after_process_exit_and_archive_the_interrupted_state(self):
        self.settle()
        moved = self.stop_during("compact")
        self.assertTrue(moved.is_file())
        self.backup()
        self.apply()
        self.assertFalse(moved.exists())
        partial = self.stop_during("expanded")
        self.assertEqual(partial.stat().st_nlink, 2)
        self.apply("expanded")
        self.assertFalse(partial.exists())
        self.check_source()

    def test_interruption_allows_an_approved_return_instead(self):
        self.settle()
        self.stop_during("compact")
        self.apply("expanded")
        self.check_source()
        self.apply()
        self.stop_during("expanded")
        self.apply()
        self.apply("expanded")
        self.check_source()

    def test_never_clean_a_changed_file_after_a_process_exit(self):
        self.settle()
        moved = self.stop_during("compact")
        moved.write_bytes(b"unexpected")
        self.assertEqual(self.refused(), "workspace_changed")
        self.assertEqual(self.refused("expanded"), "workspace_changed")
        self.assertEqual(moved.read_bytes(), b"unexpected")

    def test_settled_worker_and_changed_branch_cannot_apply_it(self):
        self.settle()
        preview = self.plan()
        invite, credential = self.base / "invite", self.base / "credential"
        self.f("invite", id="reader", output=str(invite))
        self.f("join", file=str(invite), output=str(credential))
        result = self.f.rpc(dict(op="workspace.storage", token=credential.read_text().strip(),
                                 args=dict(attempt=self.attempt, mode="compact", approve=preview["plan"])))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "denied")
        git(self.root, "commit", "--allow-empty", "-m", "advanced")
        self.assertEqual(self.refused(approve=preview["plan"]), "branch_changed")
        self.assertEqual((self.root / "index").read_text(), "after\n")

    def test_stash_and_unrelated_inputs_cannot_disappear(self):
        self.settle()
        args = dict(approve=self.plan()["plan"])
        (self.root / "index").write_text("work in progress")
        git(self.root, "stash", "push", "-m", "attention")
        self.assertEqual(self.refused(**args), "workspace_changed")
        self.assertIn("attention", git(self.root, "stash", "list"))
        self.check_source()

    def test_schedule_progress_competing_owner_and_a_hold_while_releasing_files(self):
        self.settle()
        prior = self.plan()
        args = dict(attempt=self.attempt, mode="compact", approve=prior["plan"])
        command = """
import json,os,sys,subprocess
sys.path.insert(0,sys.argv[1])
import controller
q=json.load(sys.stdin)
results=[]
def call(op, **args):
    run=subprocess.run([sys.argv[2],'rpc'],input=json.dumps(dict(schema=1,op=op,args=args)),
                       capture_output=True,text=True,timeout=10)
    return json.loads(run.stdout)
def interrupt(op,args):
    if not results and op=='os.remove' and '/.restore-' in str(args[0]):
        results.append(call("tick")["ok"])
        results.append(call("workspace.storage", **q['args'])["reason"])
        state=call('record',kind='ticket',id=sys.argv[3])['result']
        results.append(call('ticket.hold',ticket=sys.argv[3],expected=state['rev'],hold=True)['ok'])
sys.addaudithook(interrupt)
result=controller.invoke(q)
print(json.dumps([results,result["reason"]]))
"""
        done = subprocess.run([sys.executable, "-IB", "-c", command, str(ROOT / "engine"), str(BIN), self.ticket],
                              capture_output=True, env=dict(os.environ, MW_HOME=str(self.f.home)), text=True,
                              input=json.dumps(dict(schema=1, op="workspace.storage", args=args)), timeout=45)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [[True, "workspace_busy", True], "workspace_busy"])
        self.assertEqual(self.refused(), "workspace_busy")
        row = self.get("ticket", self.ticket)
        self.assertTrue(row["hold"])
        self.f("ticket.hold", ticket=self.ticket, expected=row["rev"], hold=False)
        self.assertEqual(self.plan()["present"], 2)
        self.apply("expanded")
        self.check_source()

    def test_more_than_one_repository_and_private_omissions(self):
        self.settle()
        second = self.base / "second"
        repo(second, {"readme": "appendix\n", ".env.site": "private\n"})
        policy = dict(static_only=True, omit_private={"more/.env.site": git(second, "rev-parse", "HEAD:.env.site")})
        self.f("project.adopt", id="many", repos=dict(app=str(self.origin), more=str(second)), policy=policy)
        ticket = self.f("ticket.submit", project="many", title="Edit two", scope=["app/**", "more/**"],
                        authorized=True, acceptance=["text"], verification={"text": {"path": "app/index", "equals": "2"}})
        self.ticket = ticket["id"]
        self.attempt = self.f("run", ticket=self.ticket, until="planning")["attempt"]
        paths = self.get("workspace", self.attempt)["paths"]
        a, b = Path(paths["app"]), Path(paths["more"])
        (a / "index").write_text("2")
        self.f("git.commit", ticket=self.ticket, attempt=self.attempt)
        self.settle()
        approval = self.plan()["plan"]
        (b / "readme").write_text("newer\n")
        self.assertEqual(self.refused(approve=approval), "workspace_changed")
        self.assertEqual((a / "index").read_text(), "2")
        (b / "readme").write_text("appendix\n")
        self.apply()
        self.assertFalse((b / "readme").exists())
        self.apply("expanded")
        self.assertEqual((a / "index").read_text(), "2")
        self.assertEqual((b / "readme").read_text(), "appendix\n")
        self.assertFalse((b / ".env.site").exists())
        self.assertEqual(git(b, "status", "--porcelain"), "")
