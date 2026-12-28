"""Exercise the real encrypted backup and controller while the age reader waits."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helper import BIN, Factory, ROOT


class SnapshotBoundary(unittest.TestCase):
    def test_git_maintenance_cannot_outlive_the_writer(self):
        # A snapshot can start immediately after a Git write. Check the effective
        # policy instead of trying to catch a detached process in a tiny race.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        sys.path.insert(0, str(ROOT / "engine"))
        try:
            from knowledge import git
        finally:
            sys.path.pop(0)
        git(root, "init", "-b", "main")
        for key in ("maintenance.autoDetach", "gc.autoDetach"):
            git(root, "config", key, "true")
            self.assertEqual(git(root, "config", "--bool", "--get", key), "false")
        git(root, "commit", "--allow-empty", "-qm", "Before snapshot")
        self.assertFalse((root / ".git/objects/maintenance.lock").exists())

    def test_frozen_tar_releases_consumed_space_and_preserves_bytes(self):
        import io
        import tarfile

        sys.path.insert(0, str(ROOT / "engine"))
        try:
            from backup_snapshot import FrozenTar
        finally:
            sys.path.pop(0)

        def archive(target):
            with tarfile.open(fileobj=target, mode="w") as tar:
                for i in range(48):
                    info = tarfile.TarInfo(str(i))
                    info.size = 777
                    tar.addfile(info, io.BytesIO(bytes([i]) * info.size))

        with tempfile.TemporaryDirectory() as tmp:
            reference = io.BytesIO()
            archive(reference)
            with FrozenTar(tmp) as snapshot:
                snapshot.part_size = 2048
                archive(snapshot)
                self.assertEqual(len(snapshot.parts), 16)
                self.assertEqual(snapshot.tell(), len(reference.getvalue()))
                self.assertTrue(all(f.tell() == 2048 for f in snapshot.parts[:-1]))
                self.assertEqual(list(Path(tmp).iterdir()), [])

                class Target(io.BytesIO):
                    def write(stream, data):
                        # Each part in this fixture fits in a single read.
                        self.assertEqual(sum(f.closed for f in snapshot.parts), stream.count)
                        stream.count += 1
                        return super().write(data)

                out = Target()
                out.count = 0
                snapshot.drain(out)
                self.assertTrue(all(f.closed for f in snapshot.parts))
                self.assertEqual(out.getvalue(), reference.getvalue())

            with self.assertRaisesRegex(OSError, "output"):
                with FrozenTar(tmp) as broken:
                    broken.part_size = 2048
                    archive(broken)
                    class Full:
                        def write(self, data):
                            raise OSError("output")
                    broken.drain(Full())
            self.assertTrue(all(f.closed for f in broken.parts))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_incomplete_frozen_data_cannot_be_published(self):
        import io
        from unittest.mock import patch

        sys.path.insert(0, str(ROOT / "engine"))
        try:
            from backup_snapshot import FrozenTar
            from core import Error
        finally:
            sys.path.pop(0)

        class ShortOutput:
            def write(self, data):
                return len(data) - 1

        with tempfile.TemporaryDirectory() as tmp:
            for failure in ("early_end", "short_write"):
                with self.subTest(failure=failure):
                    with self.assertRaises(Error) as caught:
                        with FrozenTar(tmp) as tar:
                            tar.part_size = 512
                            tar.write(bytes(2049))
                            if failure == "early_end":
                                tar.parts[-1].truncate(0)
                                tar.drain(io.BytesIO())
                            else:
                                tar.drain(ShortOutput())
                    self.assertEqual(caught.exception.code, "INCOMPLETE_SNAPSHOT")
                    self.assertTrue(all(f.closed for f in tar.parts))
            with self.assertRaises(OSError):
                with FrozenTar(tmp) as tar:
                    tar.part_size = 512
                    tar.write(bytes(512))
                    with patch.object(tempfile, "TemporaryFile", side_effect=OSError("full")):
                        tar.write(b"x")
            self.assertTrue(tar.parts[0].closed)
            self.assertEqual(list(Path(tmp).iterdir()), [])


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
        boundary = f("audit.verify")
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
        self.assertEqual(receipt["snapshot_audit"], boundary)
        self.assertGreater(f("audit.verify")["count"], boundary["count"])
        lookup = f.rpc(dict(op="backup.receipt", args=request))
        self.assertTrue(lookup["ok"], lookup)
        self.assertEqual(lookup["result"], receipt)
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.dest.read_bytes()).hexdigest())
        self.assertEqual(receipt["bytes"], self.dest.stat().st_size)
        self.assertEqual(len(f("list", kind="backup")), 1)
        restored = Factory(self.root / "restored")
        result = restored("restore", identity=str(self.identity), file=str(self.dest), sha256=receipt["sha256"])
        self.assertEqual(result["snapshot_audit"], boundary)
        self.assertEqual([p["id"] for p in restored("list", kind="project")], ["before"])
        self.assertEqual((restored.home / "intelligence" / "value").read_text(), "before")

    def test_checked_restore_refuses_the_wrong_history_before_writer_transfer(self):
        f = self.factory
        f("project.create", id="before")
        boundary = f("audit.verify")
        receipt = f("backup", recipient=self.recipient, output=str(self.dest))
        args = dict(file=str(self.dest), identity=str(self.identity), sha256=receipt["sha256"])
        restored = Factory(self.root / "checked")
        fresh = restored("audit.verify")
        owner = Path(json.loads((f.home / "writer.json").read_bytes())["path"])
        marker = owner.read_bytes()
        self.assertEqual(restored.fail("restore.checked", **args), "INVALID_SNAPSHOT_AUDIT")
        for bad in [None, {}, dict(boundary, extra=0), dict(boundary, count=True),
                    dict(boundary, count=float(boundary["count"])), dict(boundary, head="invalid")]:
            self.assertEqual(restored.fail("restore.checked", **args, snapshot_audit=bad), "INVALID_SNAPSHOT_AUDIT")
        for bad in [dict(boundary, head="0"*64), dict(boundary, count=boundary["count"] + 1), f("audit.verify")]:
            self.assertEqual(restored.fail("restore.checked", **args, snapshot_audit=bad), "SNAPSHOT_AUDIT_MISMATCH")
            self.assertEqual(owner.read_bytes(), marker)
            self.assertEqual(restored("audit.verify"), fresh)
            self.assertFalse(restored("list", kind="restore"))
            self.assertFalse(restored("list", kind="project"))
        f("project.create", id="later")
        got = restored("restore.checked", **args, snapshot_audit=boundary)
        self.assertEqual(got["snapshot_audit"], receipt["snapshot_audit"])
        self.assertNotEqual(owner.read_bytes(), marker)
        self.assertTrue(restored("status")["instance"]["paused"])
        self.assertEqual([p["id"] for p in restored("list", kind="project")], ["before"])

    def test_failed_encryption_never_publishes_or_replaces_an_archive(self):
        args = dict(output=str(self.dest), recipient="age1invalid")
        self.factory.fail("backup", **args)
        self.assertFalse(self.dest.exists())
        self.dest.write_bytes(b"keep")
        args["recipient"] = self.recipient
        self.assertEqual(self.factory.fail("backup", **args), "EXPORT_OCCUPIED")
        self.assertEqual(self.dest.read_bytes(), b"keep")
        self.assertFalse(self.factory("list", kind="backup"))

    def workspace(self):
        f = self.factory
        f("project.create", id="copy")
        ticket = f("ticket.submit", project="copy", title="Change heading", scope=["app/**"],
                   acceptance=["browser"], authorized=True)
        slot = f("claim", ticket=ticket["id"])
        row = f("git.prepare", ticket=ticket["id"], attempt=slot["id"])
        return slot["id"], Path(row["paths"]["app"])

    def test_rehearsal_round_trip_uses_identical_snapshot_and_independent_keys(self):
        f = self.factory
        f("project.create", id="snapshot")
        source = f("audit.verify")
        key = self.root / "one-use"
        sibling = self.root / "trial.age"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        receipt = f("backup", output=str(self.dest), recipient=self.recipient,
                    rehearsal=dict(output=str(sibling), recipient=recipient))
        self.assertEqual(receipt["snapshot_audit"], source)
        proof = receipt["rehearsal"]
        self.assertEqual(proof, dict(bytes=sibling.stat().st_size,
                                     sha256=hashlib.sha256(sibling.read_bytes()).hexdigest()))
        self.assertNotEqual(receipt["sha256"], proof["sha256"])
        self.assertEqual(receipt["sha256"], hashlib.sha256(self.dest.read_bytes()).hexdigest())
        self.assertEqual([receipt], f("list", kind="backup"))
        owner_bytes = subprocess.check_output(["age", "-d", "-i", self.identity, self.dest])
        trial_bytes = subprocess.check_output(["age", "-d", "-i", key, sibling])
        self.assertTrue(owner_bytes and owner_bytes == trial_bytes)
        for wrong, archive in ((key, self.dest), (self.identity, sibling)):
            rejected = subprocess.run(["age", "-d", "-i", wrong, archive], capture_output=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse(rejected.stdout)
        bad = ["backup_unavailable", receipt["id"]]
        self.assertNotIn(bad, f("health", deep=True)["alerts"])
        self.dest.write_bytes(b"corrupt")
        self.assertIn(bad, f("health", deep=True)["alerts"])
        restored = Factory(self.root / "restored")
        args = dict(identity=str(key), file=str(sibling))
        self.assertEqual(restored.fail("restore", sha256=receipt["sha256"], **args), "BACKUP_MISMATCH")
        result = restored("restore", sha256=proof["sha256"], **args)
        self.assertEqual(result["snapshot_audit"], source)
        self.assertGreater(restored("audit.verify")["count"], source["count"])
        self.assertEqual([p["id"] for p in restored("list", kind="project")], ["snapshot"])
        self.assertTrue(restored("status")["instance"]["paused"])

    def test_bad_rehearsal_keeps_retained_path_free(self):
        sibling = self.root / "trial.age"
        args = dict(output=str(self.dest), recipient=self.recipient)
        def refuse(path, recipient):
            reason = self.factory.fail("backup", **args, rehearsal=dict(output=str(path), recipient=recipient))
            self.assertFalse(self.dest.exists())
            return reason
        self.assertEqual(refuse(sibling, self.recipient), "INVALID_REHEARSAL")
        self.assertEqual(refuse(self.dest, "age1invalid"), "EXPORT_OCCUPIED")
        self.assertEqual(refuse(self.factory.home / "trial", "age1invalid"), "USE_OFFSITE_STORAGE")
        refuse(sibling, "age1invalid")
        self.assertFalse(sibling.exists())
        sibling.write_bytes(b"keep")
        self.assertEqual(refuse(sibling, "age1invalid"), "EXPORT_OCCUPIED")
        self.assertEqual(sibling.read_bytes(), b"keep")
        self.assertFalse(self.factory("list", kind="backup"))

    def test_scheduler_can_write_during_capture_and_drift_aborts_export(self):
        self.workspace()
        f = self.factory
        target = f.home / "intelligence" / "source"
        target.write_bytes(b"one")
        old = target.stat()
        # Stop at the real workspace inventory, before draft copying and encryption.
        gate = self.root / "git"
        import shlex
        gate.write_text('#!/bin/sh\nset -eu\ndir=$(dirname "$0")\ncase " $* " in *" ls-files "*) '
                        'touch "$dir/ready"; while [ ! -f "$dir/go" ]; do sleep 0.05; done;; esac\n'
                        'exec ' + shlex.quote(shutil.which("git")) + ' "$@"\n')
        gate.chmod(0o700)
        ready, go = self.root / "ready", self.root / "go"
        env = dict(os.environ, MW_HOME=str(f.home), PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        cmd = [BIN, "backup", "--output", str(self.dest), "--recipient", self.recipient]
        with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True) as proc:
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                db = sqlite3.connect(f.home / "state.db", timeout=.25)
                try:
                    db.execute("begin immediate")
                finally:
                    db.close()
                f("schedule.record", id="during-copy", stage="expected", due=int(time.time()) + 60)
                self.assertGreater(f("health")["runs"], 0)
                replacement = target.with_suffix(".new")
                replacement.write_bytes(b"two")
                os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
                replacement.replace(target)
            finally:
                go.touch()
                proc.wait(timeout=20)
            self.assertEqual(json.load(proc.stdout)["reason"], "SNAPSHOT_CHANGED")
            self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.dest.exists())
        self.assertFalse(f("list", kind="backup"))
        self.assertFalse(list(f.home.glob("tmp*")))
        receipt = f("backup", output=str(self.dest), recipient=self.recipient)
        self.assertTrue(receipt["sha256"])

    def test_repeated_drafts_round_trip_as_independent_files(self):
        attempt, folder = self.workspace()
        block = os.urandom(256 * 1024)
        paths = ["first/data.bin", "second/data.bin", "third/data.bin"]
        for name in paths:
            (folder / name).parent.mkdir()
            (folder / name).write_bytes(block)
        receipt = self.factory("backup", output=str(self.dest), recipient=self.recipient)
        self.assertLess(receipt["bytes"], 2 * len(block))
        restored = Factory(self.root / "restored")
        restored("restore", identity=str(self.identity), file=str(self.dest), sha256=receipt["sha256"])
        root = Path(restored("record", kind="workspace", id=attempt)["paths"]["app"])
        for name in paths:
            self.assertEqual((root / name).read_bytes(), block)
            self.assertEqual((root / name).stat().st_nlink, 1)
        (root / paths[0]).write_text("changed")
        self.assertEqual((root / paths[1]).read_bytes(), block)
        self.assertTrue(restored("audit.verify")["count"])

    def test_copy_references_cannot_escape_or_overwrite(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
        try:
            from backup_snapshot import expand
            from core import Error
        finally:
            sys.path.pop(0)
        src = "workspaces/a/code/file"
        root = self.root / "data"
        (root / src).parent.mkdir(parents=True)
        (root / src).write_bytes(b"evidence")
        for name in ["../escape", "workspaces/a/code/../../../escape", "/outside",
                     "workspaces/a/code/.git", "workspaces/b/code/file", src]:
            with self.subTest(name=name), self.assertRaises(Error):
                expand(root, dict(schema=2, copies={name: src}, workspaces={"a": ""}))
        self.assertFalse((self.root / "escape").exists())
        self.assertEqual((root / src).read_bytes(), b"evidence")
