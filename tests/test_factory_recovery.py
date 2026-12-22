"""Real local encryption, packaging and failure checks for the optional AWS recovery component."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from helper import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import aws_archive
import factory_recovery as recovery
import recovery_drill
import rehearse
from factory_common import Invalid, save


class Recovery(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.key = self.work / "age.key"
        self.cfg = dict(controller="a"*32, recipient="public-recipient")
        self.archive = self.work / ("mw-" + "b"*32 + ".age")
        self.data = b"age-encryption.org/v1\ninvalid"
        self.archive.write_bytes(self.data)
        self.archive.chmod(0o600)
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.record = dict(version="uploaded", size=len(self.data), updated=int(time.time()), sha256=self.digest)

    def test_retention_permissions_and_transport(self):
        resources = recovery.template("HostRole", "forge")["Resources"]
        bucket = resources["Archive"]
        self.assertEqual(bucket["DeletionPolicy"], "Retain")
        props = bucket["Properties"]
        self.assertEqual(props["VersioningConfiguration"]["Status"], "Enabled")
        self.assertTrue(all(props["PublicAccessBlockConfiguration"].values()))
        rule, = props["LifecycleConfiguration"]["Rules"]
        self.assertNotIn("Expiration", rule)
        self.assertEqual(rule["NoncurrentVersionExpiration"]["NoncurrentDays"], 14)
        statement, = resources["Writer"]["Properties"]["PolicyDocument"]["Statement"]
        self.assertEqual(statement["Action"], "s3:PutObject")
        self.assertNotIn("*", json.dumps(statement["Resource"]))
        self.assertIn(recovery.KEY, json.dumps(statement["Resource"]))
        self.assertEqual(statement["Condition"]["Bool"]["aws:SecureTransport"], "true")
        with self.assertRaises(Invalid):
            recovery.template("wrong/role", "forge")
        with self.assertRaises(Invalid):
            recovery.command({"../redirect": b""}, self.cfg, "apply")
        script = recovery.command(recovery.scripts(), self.cfg, "status")
        self.assertLess(len(script), 15000)
        self.assertNotIn("AGE-SECRET", script)
        subprocess.run(["sh", "-n"], check=True, input=script.encode())

    def test_match_version_metadata_integrity_and_time(self):
        cfg = dict(self.cfg, bucket="private")
        now = datetime.now(timezone.utc)
        obj = dict(Metadata=self.cfg, ChecksumSHA256=base64.b64encode(bytes.fromhex(self.digest)).decode(),
                   VersionId="uploaded", ContentLength=len(self.data), ServerSideEncryption="AES256",
                   LastModified=now.isoformat())
        proof = recovery.verify_object(cfg, self.record, obj)
        self.assertEqual(proof["sha256"], self.digest)
        for wrong in [dict(VersionId="earlier"), dict(ChecksumSHA256="mismatch"), dict(Metadata={}),
                      dict(ContentLength=0), dict(ServerSideEncryption=""), dict(LastModified=(now-timedelta(days=2)).isoformat())]:
            with self.assertRaises(Invalid):
                recovery.verify_object(cfg, self.record, dict(obj, **wrong))
        with self.assertRaises(Invalid):
            recovery.verify_object(cfg, dict(self.record, version="null"), dict(obj, VersionId="null"))

    @unittest.skipUnless(shutil.which("age-keygen"), "requires the optional operator age-keygen CLI")
    def test_custody_and_local_isolation(self):
        subprocess.run(["age-keygen", "-o", self.key], check=True, capture_output=True)
        self.cfg["recipient"] = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        identity = recovery_drill.key(self.key, self.cfg["recipient"])
        self.assertTrue(identity.startswith("AGE-SECRET-KEY-1"))
        with self.assertRaises(Invalid):
            recovery_drill.key(self.key, "other")
        self.key.chmod(0o640)
        with self.assertRaises(Invalid):
            recovery_drill.key(self.key, self.cfg["recipient"])
        with self.assertRaises(Invalid):
            recovery_drill.container("ubuntu:latest")
        with self.assertRaises(Invalid):
            recovery_drill.rehearse([], dict(self.record, sha256="0"*64), identity, "", self.archive)

    def test_unattended_drill_is_isolated_and_pinned(self):
        image = "sha256:" + "a"*64
        with self.assertRaises(Invalid):
            recovery_drill.container("latest")
        base = recovery_drill.isolated_command(["docker", "--host", "unix:///var/run/docker.sock"], image)
        for disk in (False, True):
            cmd = rehearse.command(base, Path("/srv/millwright"), disk)
            self.assertEqual(cmd[-4:-1], [image, "-IB", "-c"])
            for flag in ("--rm", "--read-only", "--network=none", "--pull=never", "--log-driver=none",
                         "--cap-drop=ALL", "--user=10001:10001", "--ulimit=core=0", "--tmpfs=/tmp:mode=1777"):
                self.assertIn(flag, cmd)
            self.assertFalse(any("bind" in a for a in cmd[:-1]))
            volumes = [a for a in cmd if a.startswith("--mount")]
            self.assertEqual(volumes, ["--mount=type=volume,destination=/scratch"] if disk else [])
            self.assertEqual("--memory-swap=1g" in cmd, disk)
        with self.assertRaises(Invalid):
            rehearse.command(base, Path("/extra:flags"), True)

    def test_refuse_unsafe_upload_before_network_access(self):
        record = dict(output=str(self.archive), recipient=self.cfg["recipient"], bytes=len(self.data), sha256=self.digest)

        def denied(**changes):
            with self.assertRaises((RuntimeError, OSError)):
                aws_archive.send(None, self.cfg, dict(record, **changes), self.work, os.getuid())

        denied(sha256="1"*64)
        denied(output=str(self.key))
        denied(recipient="other")
        denied(bytes=0)
        self.archive.chmod(0o644)
        denied()
        self.archive.unlink()
        self.key.touch()
        self.archive.symlink_to(self.key)
        denied()

    def test_drill_history_bound_to_installation(self):
        self.assertIsNone(recovery.last_drill(self.work, self.cfg))
        proof = dict(controller=self.cfg["controller"], paused=True, approval="d"*64, observed=int(time.time()))
        save(self.work / "recovery-drill.json", proof)
        save(self.work / "recovery.json", dict(approval=proof["approval"]))
        self.assertEqual(recovery.last_drill(self.work, self.cfg), proof["observed"])
        self.assertIsNone(recovery.last_drill(self.work, dict(controller="c"*32)))
        save(self.work / "recovery.json", dict(approval="new"))
        self.assertIsNone(recovery.last_drill(self.work, self.cfg))
