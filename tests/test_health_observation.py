"""An independent writer can make progress during an ordinary storage observation."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import ROOT


class Observation(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "home"
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import controller
        import ops_health
        self.invoke = controller.invoke
        self.health = ops_health
        self.instance = self.invoke(dict(schema=1, op="setup"))["instance"]
        self.conn = sqlite3.connect(self.home / "state.db", timeout=0, isolation_level=None)
        self.addCleanup(self.conn.close)

    def call(self, op, args, **kw):
        result = self.invoke(dict(schema=1, op=op, args=args, target=self.instance, **kw))
        self.assertTrue(result["ok"], result["reason"])
        return result["result"]

    def writer(self, expected):
        if expected:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.rollback()
        else:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.conn.execute("BEGIN IMMEDIATE")

    def test_latest_telemetry_and_pause_after_walk(self):
        def walk(c):
            self.assertFalse(c.db.in_transaction)
            self.writer(True)
            authority = json.loads((self.home / "writer.json").read_text())
            with open(authority["path"], "rb") as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for stage in ("expected", "started", "success"):
                self.call("schedule.record", dict(id="scheduler-live", stage=stage, due=int(time.time()) + 60))
            self.call("pause", dict(expected=1))
            return {"logs": 12}
        with patch.object(self.health, "footprint", walk):
            result = self.call("health", {})
        self.assertTrue(result["storage"]["paused"])
        self.assertEqual(result["terminal"], 1)
        self.assertEqual(result["last_scheduler_cycle"]["stage"], "success")
        self.assertNotIn(["missing_or_changed_telemetry"], result["alerts"])

    def test_new_ceiling_requires_new_measurement(self):
        walks = []
        def walk(c):
            walks.append(c.db.in_transaction)
            if len(walks) == 1:
                self.writer(True)
                self.call("health.configure", dict(max_bytes=50))
                return {}
            self.writer(False)
            return {"artifacts": 51}
        with patch.object(self.health, "footprint", walk):
            observed = self.call("health", {})
            self.assertEqual(walks, [False, True])
            self.assertEqual(observed["storage"]["bytes"], 51)
            self.assertIn(["storage_ceiling"], observed["alerts"])
            self.assertFalse(observed["storage"]["paused"])
            self.assertTrue(self.call("health.refresh", {})["storage"]["automatic"])
            self.assertTrue(self.call("health", {})["storage"]["paused"])
            self.assertEqual(walks, [False, True, True, True])

    def test_only_an_unrequested_plain_read_releases_the_writer(self):
        walks = []
        def walk(c):
            walks.append(c.db.in_transaction)
            self.writer(False)
            return {}
        with patch.object(self.health, "footprint", walk):
            self.call("health", {}, request="named")
            self.call("health", dict(heartbeat=str(self.home / "heartbeat")))
            self.call("health", dict(deep=True))
            self.call("health", dict(max_bytes=99))
            self.call("health", dict(max_bytes=0))
            self.call("health.refresh", {})
        self.assertEqual(walks, [True] * 6)

    def test_unreadable_subtree_keeps_alert_and_transaction(self):
        def denied(c):
            self.writer(True)
            raise PermissionError()
        original = self.health.investigate
        def check(c, *args):
            self.writer(False)
            return original(c, *args)
        with patch.object(self.health, "footprint", denied), patch.object(self.health, "investigate", check):
            result = self.call("health", {})
        self.assertIn(["storage_measurement_unavailable"], result["alerts"])
        self.writer(True)
