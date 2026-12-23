"""Owner reads of committed data while the controller has outstanding work."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT


class OwnerSnapshot(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "factory"
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import core
        import controller
        self.core = core
        self.invoke = controller.invoke
        self.instance = self.call("setup")["instance"]
        self.db = sqlite3.connect(self.home / "state.db", isolation_level=None)
        self.addCleanup(self.db.close)
        self.args = dict(kind="system", id="instance")

    def call(self, op, args=None, **meta):
        return self.invoke(dict(schema=1, op=op, args=args or {}, **meta))

    def test_consistent_reader_during_uncommitted_work(self):
        # A write transaction owns the slot. Fail quickly if the reader
        # tries to take it too. No sleep or throughput threshold.
        connect = sqlite3.connect
        def instant(path, **kw):
            return connect(path, **dict(kw, timeout=0))
        before = self.call("record", self.args)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("update records set data=json_set(data,'$.rev',77) where kind='system' and id='instance'")
        with patch.object(sqlite3, "connect", instant):
            observed = self.call("record", self.args, target=self.instance)
            self.assertEqual(observed["result"], before["result"])
            self.assertEqual(observed["revision"], before["revision"])
            self.assertEqual(self.call("list", dict(kind="system"))["result"], [before["result"]])
            self.assertEqual(self.call("list", dict(kind="project", workloads=True))["result"], [])
            with self.assertRaises(sqlite3.OperationalError):
                self.call("record", self.args, request="persist")
        self.db.commit()
        self.assertEqual(self.call("record", self.args)["revision"], 77)

    def test_same_snapshot_cannot_write(self):
        c = self.core.Context(self.home, "snapshot", snapshot=True)
        self.addCleanup(c._writer_lock.close)
        self.addCleanup(c.db.close)
        self.assertTrue(c.snapshot)
        before = c.call("record", self.args)
        self.db.execute("update records set data=json_set(data,'$.rev',99) where kind='system' and id='instance'")
        self.assertEqual(before, c.call("record", self.args))
        with self.assertRaises(sqlite3.OperationalError):
            c.put("project", "mutate", {})
        self.assertEqual(c.db.total_changes, 0)

    def test_target_restriction_and_retry(self):
        count = lambda: self.db.execute("select count(*) from requests").fetchone()[0]
        n = count()
        self.assertEqual(self.call("record", self.args, target="elsewhere")["reason"], "wrong_instance")
        self.assertEqual(self.call("record", dict(self.args, id="gone"))["reason"], "missing")
        self.assertFalse(self.call("list", dict(kind="system"), restricted=True)["ok"])
        self.assertEqual(count(), n)
        first = self.call("record", self.args, request="persist")
        self.assertTrue(first["ok"])
        self.assertEqual(count(), n + 1)
        self.db.execute("update records set data=json_set(data,'$.rev',77) where kind='system' and id='instance'")
        self.assertEqual(self.call("record", self.args, request="persist"), first)
        self.assertEqual(self.call("list", dict(kind="system"), request="persist")["reason"], "request_conflict")
        self.assertEqual(self.call("record", self.args)["revision"], 77)
        self.assertEqual(count(), n + 1)

    def test_fence_race_and_missing_authority(self):
        import ops_writer
        real = ops_writer.fcntl.flock
        def retire(fd, mode):
            self.db.execute("insert into records values('retirement','retired','{}')")
            real(fd, mode)
        with patch.object(ops_writer.fcntl, "flock", retire):
            with self.assertRaisesRegex(self.core.Error, "WRITER_FENCED"):
                self.call("list", dict(kind="project"))
        self.db.execute("delete from records where kind='retirement'")
        meta = self.home / "writer.json"
        meta.unlink()
        with self.assertRaisesRegex(self.core.Error, "WRITER_AUTHORITY_OFFLINE"):
            self.call("record", self.args)
        self.assertFalse(meta.exists())

    def test_legacy_home_still_enrolls_once(self):
        self.db.execute("delete from records where kind='writer'")
        (self.home / "writer.json").unlink()
        self.assertTrue(self.call("record", self.args)["ok"])
        prior = json.loads((self.home / "writer.json").read_bytes())
        self.assertTrue(self.call("list", dict(kind="project"))["ok"])
        self.assertEqual(json.loads((self.home / "writer.json").read_bytes()), prior)
        self.assertEqual(self.db.execute("select count(*) from records where kind='writer'").fetchone()[0], 1)
