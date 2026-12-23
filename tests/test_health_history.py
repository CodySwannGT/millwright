"""Health readback with long histories and changing storage."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helper import ROOT


class HealthHistory(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch

        self.patch = patch
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        from core import Context
        import ops_health

        self.health = ops_health
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = Context(self.root / "home", "health-test", True)
        self.addCleanup(self.c._writer_lock.close)
        self.addCleanup(self.c.db.close)
        self.policy = ops_health.limits(self.c, {})

    def test_latest_order_and_clock_alerts_survive_interleaved_history(self):
        c = self.c
        stamp = int(time.time())
        for i in range(200):
            c.put("unrelated", str(i), dict(stage="failed", body="x" * 2048))
        self.assertEqual(self.health.investigate(c, self.policy, False)["runs"], 0)
        for i in reversed(range(350)):
            c.put("schedule", "scheduler-" + str(i), dict(time=stamp, due=stamp, stage="success"))
        c.put("schedule", "scheduler-2", dict(time=stamp, due=stamp, stage="empty", blocked="unavailable"))
        c.put("schedule", "scheduler-late", dict(time=stamp-1, due=stamp+300, stage="started"))
        c.put("schedule", "z", dict(time=stamp, due=stamp-2, stage="expected"))
        c.put("schedule", "a", dict(time=True, due=stamp+2, stage="empty"))
        c.put("schedule", "b", dict(time=stamp, due=stamp, stage="failed"))
        report = self.health.investigate(c, self.policy, False)
        self.assertEqual((report["runs"], report["terminal"]), (354, 351))
        self.assertEqual(report["last_scheduler_cycle"]["id"], "scheduler-2")
        self.assertEqual(report["alerts"][:4], [
            ["missed_or_failed", "z"], ["invalid_clock", "a"],
            ["missed_or_failed", "b"], ["unavailable", "scheduler"],
        ])

    def test_disappearing_or_replaced_directory_fails_closed(self):
        actual_open = os.open
        area = self.c.home / "area"
        area.mkdir()
        sub = area / "child"
        sub.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_bytes(b"x" * 400)
        for failure in ("moved", "symlink", "denied"):
            def swap(path, *args, **kwargs):
                if path == "child":
                    if failure == "denied":
                        raise PermissionError()
                    sub.rename(self.root / "away")
                    if failure == "symlink":
                        sub.symlink_to(outside)
                return actual_open(path, *args, **kwargs)

            with self.patch.object(os, "open", swap):
                result = self.health.pressure(self.c, self.policy, detailed=True)
            self.assertEqual(result["alerts"], [["storage_measurement_unavailable"]])
            self.assertFalse(result["by_area"])
            if sub.is_symlink():
                sub.unlink()
            if (self.root / "away").exists():
                (self.root / "away").rename(sub)

    def test_counts_once_without_following_links_or_recursing(self):
        area = self.c.home / "nested"
        area.mkdir()
        (area / "loop").symlink_to(self.c.home)
        p = area
        for _ in range(70):
            p = p / "d"
            p.mkdir()
        file = p / "keep"
        file.write_bytes(b"x" * 85)
        (p / "link").hardlink_to(file)
        root_link = self.c.home / "keep"
        root_link.hardlink_to(file)
        before = self.health.footprint(self.c)
        self.assertEqual(before.get("nested", 0), 0)
        root_link.unlink()
        limit = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(65)
            counted = self.health.footprint(self.c)
        finally:
            sys.setrecursionlimit(limit)
        self.assertEqual(counted["nested"], 85)
        self.assertEqual(sum(counted.values()), sum(before.values()))
