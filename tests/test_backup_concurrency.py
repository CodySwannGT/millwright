"""Exercise the real encrypted backup and controller while the age reader waits."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from helper import BIN, Factory


class BackupConcurrency(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.factory = Factory(self.root / "source")
        self.identity = self.root / "identity"
        subprocess.run(["age-keygen", "-o", self.identity], check=True, capture_output=True)
        self.recipient = subprocess.check_output(["age-keygen", "-y", self.identity], text=True).strip()
        self.dest = self.root / "export.age"

    def test_controller_advances_while_encrypting_frozen_snapshot(self):
        f = self.factory
        f("project.create", id="before")
        item = f.home / "intelligence" / "value"
        item.write_text("before")
        # Gate the real encryptor at startup without relying on CPU speed or archive size.
        gate = self.root / "age"
        gate.write_text('#!/bin/sh\nset -eu\ntouch "$READY"\nwhile [ ! -f "$GO" ]; do sleep 0.05; done\n'
                        'exec "$AGE" "$@"\n')
        gate.chmod(0o700)
        ready, go = self.root / "ready", self.root / "go"
        env = dict(os.environ, MW_HOME=str(f.home), AGE=shutil.which("age"), GO=str(go),
                   READY=str(ready), PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        request = dict(op="backup", request="frozen", args=dict(output=str(self.dest), recipient=self.recipient))
        with subprocess.Popen([BIN, "rpc"], env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            proc.stdin.write(json.dumps(dict(schema=1, **request)))
            proc.stdin.close()
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                # Fail fast on a regression instead of waiting for the 45s supervisor timeout.
                db = sqlite3.connect(f.home / "state.db", timeout=.25)
                try:
                    db.execute("begin immediate")
                finally:
                    db.close()
                self.assertFalse(self.dest.exists())
                self.assertFalse(f("list", kind="backup"))
                self.assertEqual(f.rpc(request)["reason"], "reconcile")
                f("project.create", id="after")
                f("schedule.record", id="during-backup", stage="expected", due=int(time.time()) + 60)
                self.assertGreater(f("health")["runs"], 0)
                item.write_text("after")
            finally:
                go.touch()
                proc.wait(timeout=20)
            result = json.load(proc.stdout)
        self.assertTrue(result["ok"], result)
        self.assertEqual(f.rpc(request), result)
        receipt = result["result"]
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.dest.read_bytes()).hexdigest())
        self.assertEqual(receipt["bytes"], self.dest.stat().st_size)
        self.assertEqual(len(f("list", kind="backup")), 1)
        restored = Factory(self.root / "restored")
        restored("restore", identity=str(self.identity), file=str(self.dest), sha256=receipt["sha256"])
        self.assertEqual([p["id"] for p in restored("list", kind="project")], ["before"])
        self.assertEqual((restored.home / "intelligence" / "value").read_text(), "before")

    def test_failed_encryption_never_publishes_or_replaces_an_archive(self):
        args = dict(output=str(self.dest), recipient="age1invalid")
        self.factory.fail("backup", **args)
        self.assertFalse(self.dest.exists())
        self.dest.write_bytes(b"keep")
        args["recipient"] = self.recipient
        self.assertEqual(self.factory.fail("backup", **args), "EXPORT_OCCUPIED")
        self.assertEqual(self.dest.read_bytes(), b"keep")
        self.assertFalse(self.factory("list", kind="backup"))
