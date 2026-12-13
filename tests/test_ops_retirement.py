"""Never use a real installation here. All authorities, work and key material are disposable."""

import hashlib
import json
import os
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
