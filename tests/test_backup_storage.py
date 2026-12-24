"""Prove owner-only staging, refusal and recovery on disposable controller homes."""
from contextlib import closing
import hashlib
import io
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

from helper import ROOT


class Staging(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.pool = self.root / "pool"
        self.pool.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import backup_storage
        import controller
        import core
        self.storage = backup_storage
        self.error = core.Error
        self.invoke = controller.invoke
        self.instance = self.invoke(dict(schema=1, op="setup"))["instance"]
        self.plan = dict(directory=str(self.pool), device=self.pool.stat().st_dev, inode=self.pool.stat().st_ino,
                         limit=2 << 20, reserve=1 << 20)
        self.output = self.root / "snapshot.age"
        self.args = dict(scratch=self.plan, output=str(self.output), recipient="age1" + "a"*58)

    def rpc(self, op="backup.staged", **meta):
        return self.invoke(dict(schema=1, op=op, args=self.args, target=self.instance, **meta))

    def test_old_entry_points_and_unpinned_volume_refused(self):
        for op in ["backup", "offboard", "backup.staged"]:
            self.assertEqual(self.rpc(op)["reason"], "INVALID_SCRATCH")
        del self.args["scratch"]
        self.assertEqual(self.rpc()["reason"], "INVALID_SCRATCH")
        self.assertFalse(self.output.exists())

    def test_worker_and_unspent_invitation_cannot_request_export(self):
        invitation = self.root / "invite"
        self.invoke(dict(schema=1, op="invite", args=dict(id="builder", output=str(invitation))))
        worker = secrets.token_hex(32)
        invite = "invite:" + invitation.read_text().strip() + ":" + worker
        with patch.object(self.storage, "check_plan", side_effect=AssertionError("reached scratch")):
            self.assertEqual(self.rpc(token=invite)["reason"], "denied")
            self.assertTrue(self.invoke(dict(schema=1, op="join", token=invite))["ok"])
            self.assertEqual(self.rpc(token=worker)["reason"], "denied")
        self.assertFalse(self.output.exists())

    def test_invalid_bounds_or_path(self):
        for key, value in (("limit", True), ("limit", 1.2), ("reserve", 0), ("limit", 2**63),
                           ("inode", -1), ("device", False), ("directory", "relative"),
                           ("directory", str(self.home)), ("directory", str(self.pool)+"/../pool"),
                           ("directory", str(self.pool)+"/"), ("other", 1)):
            plan = dict(self.plan, device=self.plan["device"]+1)
            plan[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(self.error):
                self.storage.check_plan(self.home, plan)

    def test_symlink_and_changed_directory_refused(self):
        with self.storage.directory(self.pool, self.plan):
            self.pool.rename(self.root / "previous")
            self.pool.symlink_to(self.root / "previous", target_is_directory=True)
            with self.assertRaises(OSError), self.storage.directory(self.pool, self.plan):
                self.fail()
            self.pool.unlink()
            self.pool.mkdir(mode=0o700)
            with self.assertRaises(self.error), self.storage.directory(self.pool, self.plan):
                self.fail()
        self.pool.chmod(0o755)
        altered = dict(self.plan, inode=self.pool.stat().st_ino)
        with self.assertRaises(self.error), self.storage.directory(self.pool, altered):
            self.fail()

    def test_native_platform_boundary(self):
        if not hasattr(os, "O_TMPFILE") or not hasattr(os, "posix_fallocate"):
            with self.assertRaisesRegex(self.error, "SCRATCH_UNAVAILABLE"):
                self.storage.anonymous(-1)
            return
        second = Path("/dev/shm")
        if not second.is_dir() or second.stat().st_dev == self.home.stat().st_dev:
            with self.assertRaises(self.error):
                self.storage.check_plan(self.home, self.plan)
            return
        with tempfile.TemporaryDirectory(dir=second) as temp:
            p = Path(temp)
            plan = dict(self.plan, directory=temp, inode=p.stat().st_ino, device=p.stat().st_dev, limit=8192)
            with self.storage.stage(self.home, plan) as snapshot:
                snapshot.reserve()
                snapshot.write(b"frozen")
                f = snapshot.finish()
                self.assertEqual(f.tell(), 6)
                self.assertEqual(os.fstat(f.fileno()).st_nlink, 0)
                f.seek(0)
                self.assertEqual(f.read(), b"frozen")
                self.assertEqual(list(p.iterdir()), [])
            self.assertTrue(f.closed)

    def test_broken_snapshot_never_publishes_a_valid_prefix(self):
        # The staging descriptor accepts a complete input or signals failure.
        # Exercise a short write, early end, and a short write to the compressor.
        class ShortOutput:
            def write(self, data):
                return len(data) - 1

        for cause in ("write", "read", "send"):
            with self.subTest(cause=cause), tempfile.TemporaryFile(dir=self.pool) as f:
                snap = self.storage.Snapshot(f, self.plan, self.pool)
                payload = b"frozen" * 42000
                with self.assertRaisesRegex(self.error, "INCOMPLETE_SNAPSHOT"):
                    if cause == "write":
                        with patch.object(f, "write", side_effect=lambda data: len(data) - 1):
                            snap.write(payload)
                    else:
                        snap.write(payload)
                        if cause == "read":
                            with patch.object(f, "read", side_effect=[payload[:8], b""]):
                                snap.drain(io.BytesIO())
                        else:
                            snap.drain(ShortOutput())

    def test_named_plaintext_not_accepted(self):
        with tempfile.NamedTemporaryFile(dir=self.pool) as f:
            with self.assertRaisesRegex(self.error, "SCRATCH_CHANGED"):
                self.storage.Snapshot(f, self.plan, self.pool)

    def emulate_device(self):
        # Exercise the actual descriptor and archive pipeline on a one-volume Mac.
        self.enterContext(patch.object(self.storage, "check_plan", return_value=self.pool))
        self.handles = []
        def create(fd):
            self.assertEqual(os.fstat(fd).st_ino, self.plan["inode"])
            self.handles.append(tempfile.TemporaryFile(dir=self.pool))
            return self.handles[-1]
        self.create = self.enterContext(patch.object(self.storage, "anonymous", side_effect=create))
        def reserve(fd, offset, limit):
            with closing(sqlite3.connect(self.home / "state.db", timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            self.assertEqual(offset, 0)
            os.ftruncate(fd, limit)
        self.allocate = self.enterContext(patch.object(os, "posix_fallocate", create=True, side_effect=reserve))

    def closed(self):
        self.assertTrue(all(f.closed for f in self.handles))
        self.assertEqual(list(self.pool.iterdir()), [])

    def test_scratch_open_failure_never_falls_back(self):
        self.emulate_device()
        self.create.side_effect = OSError()
        self.assertEqual(self.rpc()["reason"], "SCRATCH_UNAVAILABLE")
        self.assertFalse(self.output.exists())

    def test_stalled_open_does_not_hold_the_database_writer(self):
        from concurrent.futures import ThreadPoolExecutor

        self.emulate_device()
        waiting, release = threading.Event(), threading.Event()
        def wait(fd):
            waiting.set()
            self.assertTrue(release.wait(15))
            raise OSError()
        self.create.side_effect = wait
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.rpc)
            try:
                self.assertTrue(waiting.wait(15))
                with closing(sqlite3.connect(self.home / "state.db", timeout=0)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.rollback()
            finally:
                release.set()
            self.assertEqual(future.result()["reason"], "SCRATCH_UNAVAILABLE")

    def test_preflight_and_allocation_failure(self):
        self.emulate_device()
        self.plan["reserve"] = 2**62
        self.assertEqual(self.rpc(request="reserve")["reason"], "SCRATCH_CAPACITY")
        self.assertEqual(self.rpc(request="reserve")["reason"], "reconcile")
        self.assertFalse(self.create.called)
        self.plan["reserve"] = 1 << 20
        self.allocate.side_effect = OSError()
        self.assertEqual(self.rpc()["reason"], "SCRATCH_CAPACITY")
        self.assertFalse(self.output.exists())
        self.closed()

    def test_both_destinations_resolve_without_the_writer(self):
        self.emulate_device()
        other = self.pool / "other.age"
        self.args["rehearsal"] = dict(recipient="age1" + "b"*58, output=str(other))
        other.touch()
        lookup, visited = Path.resolve, []
        def probe(path, *args, **kwargs):
            if path in (self.output, other):
                with closing(sqlite3.connect(self.home / "state.db", timeout=0)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.rollback()
                visited.append(path)
            return lookup(path, *args, **kwargs)
        with patch.object(Path, "resolve", probe):
            self.assertEqual(self.rpc(request="busy")["reason"], "EXPORT_OCCUPIED")
            self.assertEqual(self.rpc(request="busy")["reason"], "reconcile")
        self.assertEqual(visited, [self.output, other])
        self.assertFalse(self.create.called or self.output.exists())
        self.assertEqual(other.read_bytes(), b"")

    def test_limit_and_late_permission_loss(self):
        self.emulate_device()
        self.plan["limit"] = 2000
        self.assertEqual(self.rpc()["reason"], "SCRATCH_LIMIT")
        self.plan["limit"] = 2 << 20
        self.allocate.side_effect = lambda *_: self.pool.chmod(0o755)
        self.assertEqual(self.rpc()["reason"], "SCRATCH_CHANGED")
        self.assertFalse(self.output.exists())
        self.closed()

    @unittest.skipUnless(shutil.which("age-keygen"), "needs age")
    def test_two_receivers_identical_archive_replay_and_restore(self):
        self.emulate_device()
        keys = [self.root / f"key{i}" for i in range(2)]
        recipients = []
        for key in keys:
            subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
            recipients.append(subprocess.check_output(["age-keygen", "-y", key], text=True).strip())
        other = self.root / "owner.age"
        self.args.update(recipient=recipients[0], rehearsal=dict(recipient=recipients[1], output=str(other)))
        (self.home / "intelligence" / "check").write_text("preserved")
        response = self.rpc(request="stable")
        self.assertTrue(response["ok"], response)
        self.assertEqual(response, self.rpc(request="stable"))
        self.assertEqual(self.allocate.call_count, 1)
        self.closed()
        receipt = response["result"]
        streams = []
        for key, destination, proof in zip(keys, (self.output, other), (receipt, receipt["rehearsal"]), strict=True):
            self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), proof["sha256"])
            streams.append(subprocess.check_output(["age", "-d", "-i", key, destination]))
        self.assertEqual(streams[0], streams[1])
        with tarfile.open(fileobj=io.BytesIO(streams[0]), mode="r:gz") as tar:
            self.assertEqual(tar.extractfile("intelligence/check").read(), b"preserved")
        import gzip
        self.assertEqual(len(gzip.decompress(streams[0])), receipt["scratch"]["bytes"])
        with patch.dict(os.environ, MW_HOME=str(self.root / "recovered")):
            self.invoke(dict(schema=1, op="setup"))
            restored = self.invoke(dict(schema=1, op="restore", args=dict(
                file=str(self.output), identity=str(keys[0]), sha256=receipt["sha256"])))
            self.assertTrue(restored["ok"], restored)
            self.assertEqual((self.root / "recovered/intelligence/check").read_text(), "preserved")
