"""Health readback with long histories and changing storage."""
import os
import shutil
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


class RetiredEvidence(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        from core import Context
        import ops_health

        self.health = ops_health
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        c = self.c = Context(self.root / "home", "retired-health", True)
        self.addCleanup(c.close)
        self.policy = ops_health.limits(c, {})
        self.out = c.blob(b"private test instrument")
        c.put("project", "lab", dict(managed=True))
        c.put("decision", "lab", dict(scope="disposable", project="lab", source="q", withdrawn=False, answer={"isolated": True}))
        c.put("question", "q", dict(state="answered", project="lab", scope="disposable", rule="lab", evidence=["commission"], tickets=["t"]))
        c.put("ticket", "t", dict(project="lab", tries=1, last_attempt="a", state="completed", cause="qualification",
                                  proofs=[dict(candidate="fixture")]))
        c.put("attempt", "a", dict(ticket="t", version=0, state="completed", reason="qualification", commission=True))
        c.put("reservation", "a", dict(ticket="t", status="settled"))
        c.put("candidate", "fixture", dict(project="lab", ticket="t", attempt="a"))
        c.put("index", "lab", dict(blob=self.out))
        run = dict(state="failed", passed=False, candidate="fixture", ticket="t", project="lab", run="r", evidence=[self.out])
        c.put("verification", "r", run)
        c.put("proof", "fixture", run)
        self.aged = [["stale_cache", "index", "lab"], ["stale_cache", "proof", "fixture"]]

    def read(self, deep=True):
        from unittest.mock import patch

        with patch.object(self.health, "now", return_value=int(time.time()) + 604810):
            report = self.health.investigate(self.c, self.policy, deep)
        # This temporary home has no backup. A release guest may lack host tools.
        alerts = report["alerts"].copy()
        alerts.remove(["backup_overdue"])
        missing = [["missing_tool", tool] for tool in ("git", "docker", "age", "openssl") if not shutil.which(tool)]
        self.assertCountEqual([a for a in alerts if a[0] == "missing_tool"], missing)
        return [a for a in alerts if a[0] != "missing_tool"], report.get("historical", [])

    def test_historical_age_remains_visible_without_refresh(self):
        before = self.c.db.total_changes
        self.assertEqual(self.read(), ([], self.aged))
        self.assertEqual(self.c.db.total_changes, before)
        self.c.put("cache", "other", dict())
        self.assertEqual(self.read(), ([["stale_cache", "cache", "other"]], self.aged))

    def test_quiet_scheduler_cannot_hide_changed_historical_outputs(self):
        from unittest.mock import patch
        import controller

        path = self.c.home / "artifacts" / self.out
        original = path.read_bytes()
        self.c.unlock()
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.c.home)))
        self.enterContext(patch.object(self.health, "online", return_value=True))
        stamp = int(time.time()) + 604810
        self.enterContext(patch.object(time, "time", side_effect=lambda: stamp))

        def request(op, **meta):
            reply = controller.invoke(dict(schema=1, op=op, **meta), timer=op == "tick")
            self.assertTrue(reply["ok"], reply.get("reason"))
            return reply["result"]

        token = request("tick")["poll"]
        before = request("audit.verify")
        self.assertEqual(request("health")["historical"], self.aged)
        stamp += 5
        path.write_bytes(b"x" * len(original))
        self.assertEqual(request("tick", poll=token)["state"], "waiting")
        broken = request("health")
        self.assertFalse(broken.get("historical"))
        for alert in self.aged:
            self.assertIn(alert, broken["alerts"])
            self.assertIn(["changed_instrument_output", *alert[1:], self.out], broken["alerts"])
        path.write_bytes(original)
        stamp += 5
        self.assertEqual(request("tick", poll=token)["state"], "waiting")
        self.assertEqual(request("health")["historical"], self.aged)
        self.assertEqual(request("audit.verify"), before)

    def test_worker_still_depends_on_retained_checks(self):
        self.c.put("worker", "retained", dict(enabled=True, probe="t", proofs=[dict(candidate="fixture")]))
        self.assertEqual(self.read(), (self.aged, []))

    def test_age_is_not_an_integrity_exemption(self):
        path = self.c.home / "artifacts" / self.out
        for name in ("changed", "missing"):
            if name == "changed":
                path.write_bytes(b"unexpected")
            else:
                path.unlink()
            faults, _ = self.read()
            for _, k, i in self.aged:
                self.assertIn([name + "_instrument_output", k, i, self.out], faults)
            self.assertEqual(self.read(False)[1], [])

    def test_missing_index_references_are_not_history(self):
        for attr in ("readiness", "inventory"):
            self.c.put("index", "lab", dict(blob=self.out, **{attr: "a" * 64}))
            for deep in (True, False):
                faults, _ = self.read(deep)
                self.assertIn(self.aged[0], faults)
                self.assertIn(["missing_instrument_output", "index", "lab", "a" * 64], faults)

    def test_empty_proof_has_no_witness(self):
        for kind, key in (("proof", "fixture"), ("verification", "r")):
            self.c.put(kind, key, dict(self.c.need(kind, key), evidence=[]))
        self.assertIn(self.aged[1], self.read()[0])

    def test_work_or_ambiguous_origin_stays_actionable(self):
        for kind, key, values in [
            ("objective", "goal", dict(project="lab")),
            ("question", "q", dict(tickets="t")),
            ("question", "q", dict(project="other")),
            ("question", "q", dict(state="superseded")),
            ("worker", "ghost", dict(proofs=[dict(candidate="absent")])),
            ("decision", "lab", dict(withdrawn=True)),
            ("ticket", "other", dict(project="lab")),
            ("reservation", "a", dict(status="reserved")),
            ("attempt", "a", dict(commission=False)),
            ("worker", "other", dict(probe="t")),
        ]:
            with self.subTest(kind=kind):
                self.c.db.execute("savepoint row")
                self.c.put(kind, key, dict(self.c.get(kind, key, {}), **values))
                self.assertTrue(all(alert in self.read()[0] for alert in self.aged))
                self.c.db.execute("rollback to row")
                self.c.db.execute("release row")

    def test_unattached_or_unfinished_proof_is_still_alerted(self):
        for kind, key, values in [
            ("proof", "fixture", dict(state="running")),
            ("proof", "fixture", dict(candidate="other")),
            ("candidate", "fixture", dict(attempt="other")),
            ("verification", "r", dict(passed=True)),
            ("worker", "other", dict(proofs=[dict(candidate="fixture")])),
        ]:
            self.c.db.execute("savepoint row")
            self.c.put(kind, key, dict(self.c.get(kind, key, {}), **values))
            self.assertIn(self.aged[1], self.read()[0])
            if values.get("state") == "running":
                self.assertIn(["missing_verdict", "fixture"], self.read()[0])
            self.c.db.execute("rollback to row")
            self.c.db.execute("release row")

    def test_index_still_requires_its_main_artifact(self):
        self.c.put("index", "lab", dict(inventory=self.out, readiness=self.out))
        for deep in (True, False):
            alerts, history = self.read(deep)
            self.assertIn(self.aged[0], alerts)
            self.assertNotIn(self.aged[0], history)
            self.assertIn(["missing_instrument_output", "index", "lab", "blob"], alerts)

    def test_shallow_measurement_verifies_retired_objects_once(self):
        from unittest.mock import patch

        sidecar = self.c.blob(b"old inventory")
        self.c.put("index", "lab", dict(blob=self.out, readiness=sidecar, inventory=sidecar))
        for deep in (False, True):
            with patch.object(self.health.hashlib, "file_digest", wraps=self.health.hashlib.file_digest) as checksum:
                self.assertEqual(self.read(deep), ([], self.aged))
                self.assertEqual(checksum.call_count, 2)
        (self.c.home / "artifacts" / sidecar).write_bytes(b"new inventory")
        for deep in (True, False):
            alerts, history = self.read(deep)
            self.assertIn(["changed_instrument_output", "index", "lab", sidecar], alerts)
            self.assertIn(self.aged[0], alerts)
            self.assertEqual(history, self.aged[1:])

    def test_untrusted_artifact_reference_never_resolves(self):
        from unittest.mock import patch

        self.c.put("index", "lab", dict(blob=self.out, inventory="../state.db"))
        with patch.object(self.health.hashlib, "file_digest", wraps=self.health.hashlib.file_digest) as checksum:
            alerts, history = self.read()
        self.assertIn(["missing_instrument_output", "index", "lab", "inventory"], alerts)
        self.assertIn(self.aged[0], alerts)
        self.assertEqual(history, self.aged[1:])
        self.assertEqual(checksum.call_count, 1)

    def test_redirected_artifact_directory_cannot_exempt_age(self):
        folder = self.c.home / "artifacts"
        original = folder.rename(self.root / "old-objects")
        folder.symlink_to(original, target_is_directory=True)
        for deep in (False, True):
            alerts, history = self.read(deep)
            self.assertEqual(history, [])
            for warning in self.aged:
                self.assertIn(warning, alerts)
                self.assertIn(["missing_instrument_output", *warning[1:], self.out], alerts)

    def test_shared_corruption_is_attributed_once_per_record_in_any_order(self):
        original = self.c.all
        self.c.put("index", "current", dict(blob=self.out))
        self.c.put("index", "lab", dict(blob=self.out, inventory=self.out, readiness=self.out))
        (self.c.home / "artifacts" / self.out).write_bytes(b"changed")
        for reverse in (False, True):
            self.c.all = lambda kind: original(kind)[::-1] if reverse else original(kind)
            for deep in (False, True):
                alerts, history = self.read(deep)
                self.assertEqual(history, [])
                for kind, key in (("index", "current"), ("index", "lab"), ("proof", "fixture")):
                    self.assertEqual(alerts.count(["changed_instrument_output", kind, key, self.out]), 1)
