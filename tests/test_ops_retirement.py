"""Never use a real installation here. All authorities, work and key material are disposable."""

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helper import Factory, ROOT


def inspect(home, report, instance, confirm=None, escrow=None):
    command = [sys.executable, "-IB", ROOT / "engine/ops_retirement.py", "--home", str(home),
               "--instance", instance, "--export", report["output"], "--manifest-sha256",
               report["retirement"]["digest"]]
    if confirm:
        command.extend(["--confirm",confirm])
    if escrow:
        command.extend(["--escrow",str(escrow)])
    r = subprocess.run(command, capture_output=True, text=True)
    if r.returncode not in (0,1) or not r.stdout:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def hashes(home):
    return {p.relative_to(home):hashlib.sha256(p.read_bytes()).digest() for p in home.rglob("*") if p.is_file()}


class Retirement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.a = Factory(self.p/"source")
        self.b = Factory(self.p/"sibling")
        self.a("project.create",id="overlap")
        self.b("project.create",id="overlap")
        self.before = hashes(self.b.home)
        self.key = self.p/"identity"
        subprocess.run(["age-keygen","-o",self.key],check=True,capture_output=True)
        self.args = dict(instance=self.a("setup")["uuid"],output=str(self.p/"export.age"),
                         recipient=subprocess.check_output(["age-keygen","-y",self.key]).decode().strip())

    def restore(self,report):
        c = Factory(self.p/"replacement")
        c("restore",file=self.args["output"],identity=str(self.key),sha256=report["sha256"])
        self.assertTrue(c("setup")["paused"])
        self.assertEqual(c("list",kind="binding"),[])
        self.assertEqual(c("list",kind="invitation"),[])
        self.assertFalse(any(r["enabled"] for r in c("list",kind="grant")))
        self.assertEqual(c("list",kind="project")[0]["id"],"overlap")
        self.assertEqual(self.a.fail("list",kind="ticket"),"WRITER_FENCED")

    def test_verified_removal(self):
        root = self.a.home
        source = self.p/"input"
        source.write_text("test-only")
        source.chmod(0o600)
        self.a("credential.grant",file=str(source),actors=["owner"],expires=int(time.time())+3600,
               action="read",project="overlap",ref="secret://test")
        self.a("invite",id="new",output=str(self.p/"invitation"))
        report = self.a("offboard",**self.args,retain_until=0)
        self.assertFalse(any((root/"keys").iterdir()))
        def probe(directory=root,confirm=None):
            return inspect(directory,report,self.args["instance"],confirm)
        self.assertEqual(probe()["reason"],"CUSTODY_REQUIRED")
        self.restore(report)
        self.assertEqual(probe(self.b.home)["reason"],"INSTANCE_MISMATCH")
        self.assertEqual(probe(confirm="remove:wrong")["reason"],"CONFIRMATION_MISMATCH")
        preview = probe()
        self.assertEqual(preview["status"],"eligible",preview)
        ok = preview["confirmation"]
        archive = Path(self.args["output"])
        data = archive.read_bytes()
        archive.write_bytes(data[:-2])
        self.assertEqual(probe(confirm=ok)["reason"],"BACKUP_MISMATCH")
        archive.write_bytes(data)
        link = root/"artifacts/link"
        link.symlink_to(self.b.home/"state.db")
        self.assertEqual(probe(confirm=ok)["reason"],"UNSAFE_ENTRY")
        link.unlink()
        os.link(self.b.home/"state.db",link)
        self.assertEqual(probe(confirm=ok)["reason"],"UNSAFE_ENTRY")
        link.unlink()
        link.write_text("new customer data")
        self.assertEqual(probe(confirm=ok)["reason"],"TREE_CHANGED")
        link.unlink()
        proof = probe(confirm=ok)
        self.assertEqual(proof["status"],"removed",proof)
        self.assertFalse(root.exists())
        self.assertEqual(proof, probe(confirm=ok))
        self.assertEqual(proof,json.loads(Path(str(archive)+".removed.json").read_bytes()))
        self.assertEqual(self.before,hashes(self.b.home))
        self.assertEqual(self.b("list",kind="project")[0]["id"],"overlap")

    def test_interrupted_removal(self):
        previous = self.a("backup", recipient=self.args["recipient"], output=str(self.p/"old.age"))
        report = self.a("offboard", **self.args, retain_until=0)
        blocked = Factory(self.p/"unrelated")
        self.assertEqual(blocked.fail("restore",file=previous["output"],sha256=previous["sha256"],
                                     identity=str(self.key)), "STALE_BACKUP")
        self.restore(report)
        home = self.a.home
        preview = inspect(home,report,self.args["instance"])
        quarantine = home.parent / (".mw-retiring-" + report["retirement"]["id"])
        home.rename(quarantine)
        (quarantine / "writer.json").unlink()
        proof = inspect(home,report,self.args["instance"],preview["confirmation"])
        self.assertEqual(proof["status"],"removed")
        self.assertFalse(quarantine.exists())
        self.assertEqual(self.before,hashes(self.b.home))
        home.mkdir(mode=0o700)
        self.assertEqual(inspect(home,report,self.args["instance"],preview["confirmation"])["reason"],
                         "REUSE_DETECTED")

    def test_retained(self):
        report = self.a("offboard",**self.args,retain_until=int(time.time())+86400)
        self.restore(report)
        held = inspect(self.a.home,report,self.args["instance"],"remove")
        self.assertEqual(held["reason"],"RETAINED")
        self.assertTrue((self.a.home/"state.db").exists())
        self.assertEqual(self.before,hashes(self.b.home))

    def test_operator_material_blocks_retirement(self):
        (self.a.home/"draft").write_text("operator")
        self.assertEqual(self.a.fail("offboard",**self.args,retain_until=0),"UNOWNED_MATERIAL")
        self.assertFalse(Path(self.args["output"]).exists())
        self.assertEqual(self.a("setup")["uuid"],self.args["instance"])

    def test_escrow(self):
        release = self.a.home/"keys/release.pem"
        release.write_text("only-copy")
        release.chmod(0o600)
        report = self.a("offboard",**self.args,retain_until=0)
        self.restore(report)
        def probe(**args):
            return inspect(self.a.home,report,self.args["instance"],**args)
        self.assertEqual(probe()["reason"],"KEY_CUSTODY_REQUIRED")
        held = self.p/"release.pem"
        held.write_bytes(release.read_bytes())
        held.chmod(0o600)
        self.assertEqual(probe(escrow=self.p)["status"],"eligible")

    def authority(self):
        return Path(json.loads((self.a.home / "writer.json").read_bytes())["path"])

    def interrupt(self, home, operation, args, *, after=False):
        # Stop inside the owner RPC. No cleanup handlers run after the interruption.
        program = """
import os, runpy, signal, sys
authority, when, script = sys.argv[1:]
replace = os.replace
def interrupted(src, dst, *a, **kw):
    if os.fspath(dst) != authority:
        return replace(src, dst, *a, **kw)
    if when == 'after':
        replace(src, dst, *a, **kw)
    os.kill(os.getpid(), signal.SIGKILL)
os.replace = interrupted
runpy.run_path(script, run_name="__main__")
"""
        result = subprocess.run(
            [sys.executable, "-IBc", program, self.authority(), "after" if after else "before",
             ROOT / "engine/controller.py"], input=json.dumps(dict(schema=1, op=operation, args=args)),
            env=dict(os.environ, MW_HOME=str(home)), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, -signal.SIGKILL)

    def recover(self, stage):
        # Two genuine archives have the same owner. Only one was in transfer.
        first = self.a("backup", output=str(self.p / "previous.age"), recipient=self.args["recipient"])
        self.a("project.create", id="later")
        archive = Path(self.args["output"])
        if stage == "retiring":
            self.interrupt(self.a.home, "offboard", dict(self.args, retain_until=0))
        elif stage == "retired":
            self.a("offboard", **self.args, retain_until=0)
        else:
            self.a("backup", output=str(archive), recipient=self.args["recipient"])
        inputs = dict(file=str(archive), identity=str(self.key), sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        if stage != "retiring":
            interrupted = Factory(self.p / "interrupted")
            self.interrupt(interrupted.home, "restore", inputs)
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
        replacement = Factory(self.p / "replacement")
        self.assertEqual(replacement.fail("restore", file=first["output"], identity=str(self.key),
                                          sha256=first["sha256"]), "STALE_BACKUP")
        self.assertEqual(replacement("restore", **inputs)["source"], inputs["sha256"])
        self.assertTrue(replacement("setup")["paused"])
        self.assertEqual({r["id"] for r in replacement("list", kind="project")}, {"overlap", "later"})
        self.assertEqual(self.a.fail("list", kind="project"), "WRITER_FENCED")
        if stage != "retiring":
            self.assertEqual(interrupted.fail("setup"), "WRITER_FENCED")
        self.assertEqual(Factory(self.p / "replay").fail("restore", **inputs), "STALE_BACKUP")
        self.assertEqual(hashes(self.b.home), self.before)

    def test_interrupted_writer_transfer(self):
        self.recover("ordinary")

    def test_interrupted_retirement(self):
        self.recover("retiring")

    def test_interrupted_transfer_of_retired_writer(self):
        self.recover("retired")

    def test_lost_reply_does_not_grant_a_second_writer(self):
        receipt = self.a("backup", output=self.args["output"], recipient=self.args["recipient"])
        inputs = dict(file=receipt["output"], identity=str(self.key), sha256=receipt["sha256"])
        target = Factory(self.p / "replacement")
        with self.authority().open("rb") as waiting:
            previous = waiting.read()
            self.interrupt(target.home, "restore", inputs, after=True)
            fcntl.flock(waiting, fcntl.LOCK_SH | fcntl.LOCK_NB)
            waiting.seek(0)
            self.assertNotEqual(waiting.read(), previous)
        self.assertTrue(target("setup")["paused"])
        self.assertEqual(target("list", kind="project")[0]["id"], "overlap")
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
        self.assertEqual(Factory(self.p / "again").fail("restore", **inputs), "STALE_BACKUP")

    def test_distinguish_decryption_failure_from_a_busy_controller(self):
        receipt = self.a("backup", output=self.args["output"], recipient=self.args["recipient"])
        args = dict(file=receipt["output"], identity=str(self.key), sha256=receipt["sha256"])
        target = Factory(self.p / "replacement")
        other = self.p / "other"
        subprocess.run(["age-keygen", "-o", other], check=True, capture_output=True)
        before = self.authority().read_bytes()
        self.assertEqual(target.fail("restore", **dict(args, identity=str(other))), "BACKUP_DECRYPTION_FAILED")
        with self.authority().open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_SH)
            self.assertEqual(target.fail("restore", **args), "WRITER_BUSY")
            self.assertEqual(self.a.fail("offboard", **dict(self.args, output=str(self.p / "busy.age"))), "WRITER_BUSY")
        self.assertFalse((self.p / "busy.age").exists())
        self.assertEqual(self.authority().read_bytes(), before)
        self.assertEqual(target("list", kind="project"), [])
        self.assertEqual(target("restore", **args)["source"], receipt["sha256"])

    def test_short_append_preserves_the_serving_writer(self):
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT / "engine"))
        try:
            import ops_writer
        finally:
            sys.path.pop(0)

        write = os.pwrite
        authority = self.authority()
        previous = authority.read_bytes()
        with authority.open("r+b") as owner:
            ops_writer.exclusive(owner)
            for size in (0, 1, 15, 73):
                with self.subTest(size=size), patch.object(os, "pwrite", lambda fd, data, where: write(fd, data[:size], where)):
                    with self.assertRaisesRegex(ops_writer.Error, "TRANSFER_INCOMPLETE"):
                        with ops_writer.transfer(owner, previous, "b" * 64, "c" * 64):
                            self.fail("published a partial transfer")
                    self.assertEqual(authority.read_bytes(), previous)
                    self.assertEqual(list(authority.parent.glob(".transfer-*")), [])
        self.assertEqual(self.a("list", kind="project")[0]["id"], "overlap")

    def test_late_authority_change_prevents_publication(self):
        sys.path.insert(0, str(ROOT / "engine"))
        try:
            import ops_writer
        finally:
            sys.path.pop(0)

        authority = self.authority()
        changed = self.p / "changed"
        changed.write_bytes(b"new observation")
        with authority.open("r+b") as owner:
            ops_writer.exclusive(owner)
            with self.assertRaisesRegex(ops_writer.Error, "WRITER_FENCED"):
                with ops_writer.transfer(owner, authority.read_bytes(), "b" * 64, "c" * 64,
                                         commit_retirement=lambda: changed.replace(authority)):
                    self.fail("replaced changed authority")
        self.assertEqual(authority.read_bytes(), b"new observation")
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
