"""Real ledger and controller. Clock and controller connection only are simulated."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import ROOT


class SchedulerPoll(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "factory"
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import controller
        import core
        import ops_health
        self.call = controller.invoke
        self.core = core
        self.stamp = int(time.time())
        self.enterContext(patch.object(time, "time", side_effect=lambda: self.stamp))
        self.enterContext(patch.object(ops_health, "online", return_value=True))
        self.rpc("setup")
        self.db = sqlite3.connect(self.home / "state.db", isolation_level=None)
        self.addCleanup(self.db.close)

    def rpc(self, op, **args):
        reply = self.call(dict(schema=1, op=op, args=args))
        self.assertTrue(reply["ok"], reply.get("reason"))
        return reply["result"]

    def poll(self, after=None, **meta):
        r = self.call(dict(schema=1, op="tick", poll=after, **meta), timer=True)
        self.assertTrue(r["ok"], r.get("reason"))
        return r["result"]

    def test_quiet_period_never_becomes_a_new_completion(self):
        old = self.poll()
        self.assertEqual(old["state"], "idle")
        runs = self.rpc("list", kind="schedule")
        events = self.rpc("audit.verify")
        for step in [5, 5, 4]:
            self.stamp += step
            waiting = self.poll(old.get("poll"))
            self.assertEqual(waiting["state"], "waiting")
            self.assertEqual(waiting["poll"], old["poll"])
        self.assertEqual(self.rpc("list", kind="schedule"), runs)
        self.assertEqual(self.rpc("audit.verify"), events)
        self.stamp += 1
        self.assertEqual(self.poll(old["poll"])["state"], "idle")
        self.assertEqual(len(self.rpc("list", kind="schedule")), 2)

    def test_real_records_wake_the_next_poll_and_explicit_ticks_run(self):
        old = self.poll()["poll"]
        self.rpc("schedule.record", id="missing", stage="expected", due=self.stamp-1)
        self.assertEqual(self.poll(old)["state"], "idle")
        self.assertIn(["missed_or_failed", "missing"], self.rpc("health", controller=True)["alerts"])
        token = self.poll()["poll"]
        first = self.poll(token, request="named")
        self.assertEqual(first, dict(state="idle"))
        self.assertEqual(first, self.poll(token, request="named"))
        self.assertEqual(self.rpc("tick"), dict(state="idle"))
        self.assertEqual(len(self.rpc("list", kind="schedule")), 6)

    def test_freshness_uses_the_real_terminal_and_not_the_polls(self):
        self.rpc("health.configure", expected=0, max_idle=24)
        k = self.poll()["poll"]
        self.stamp += 5
        self.assertEqual(self.poll(k)["state"], "waiting")
        self.stamp += 20
        self.assertIn(["stale_scheduler_proof"], self.rpc("health", controller=True)["alerts"])
        self.assertEqual(self.poll(k)["state"], "idle")
        self.assertNotIn(["stale_scheduler_proof"], self.rpc("health", controller=True)["alerts"])

    def test_automatic_hold_even_during_quiet_period(self):
        from types import SimpleNamespace
        k = self.poll()["poll"]
        with patch("ops_health.shutil.disk_usage", return_value=SimpleNamespace(free=4 << 20)):
            self.assertEqual(self.poll(k), dict(state="held", reason="storage_pressure"))
        self.assertTrue(self.rpc("record", kind="system", id="instance")["paused"])
        self.assertEqual(self.poll(k)["state"], "idle")
        self.assertFalse(self.rpc("record", kind="system", id="instance")["paused"])

    def put(self, kind, key, **fields):
        c = self.core.Context(self.home, "fixture")
        try:
            c.put(kind, key, fields)
            c.unlock()
        finally:
            c.close()

    def test_real_lease_and_recovery_cannot_wait(self):
        from knowledge import git
        repo = self.home.parent / "site"
        repo.mkdir()
        git(repo, "init", "-b", "main")
        (repo / "readme").write_text("old")
        git(repo, "add", "readme")
        git(repo, "commit", "-m", "initial")
        self.rpc("project.adopt", id="docs", repos={"site": str(repo)}, policy={"static_only": True})
        self.rpc("ticket.submit", id="sample", project="docs", title="Update", scope=["site/readme"],
                 authorized=True, acceptance=["Heading"], verification={"Heading": dict(path="site/readme", equals="ok")})
        old = self.poll()["poll"]
        a = self.rpc("claim", ticket="sample")
        self.stamp = a["expires"] - 1
        self.assertEqual(self.poll(old), {"state": "idle"})
        self.assertEqual(self.rpc("record", kind="attempt", id=a["id"])["state"], "active")
        self.stamp += 1
        self.assertEqual(self.poll(), {"state": "idle"})
        self.assertEqual(self.rpc("record", kind="attempt", id=a["id"])["reason"], "stale_attempt")
        self.assertEqual(self.rpc("record", kind="reservation", id=a["id"])["status"], "settled")

    def test_earliest_watch_and_route_retry_are_hard_deadlines(self):
        self.put("mission_watch", "unavailable", due=self.stamp + 9)
        self.put("route", "test", enabled=True, interval=3, actions=["sync"], provider="github")
        self.put("sync", "test", retry=self.stamp + 14)
        k = self.poll()["poll"]
        self.stamp += 8
        self.assertEqual(self.poll(k)["state"], "waiting")
        self.stamp += 1
        self.assertEqual(self.poll(k), {"state": "idle"})
        self.assertEqual(self.rpc("record", kind="mission_watch", id="unavailable")["due"], self.stamp + 300)
        k = self.poll()["poll"]
        self.stamp += 5
        with patch("signals.sync") as refresh:
            self.assertEqual(self.poll(k), {"state": "idle"})
            refresh.assert_called_once()

    def test_scheduled_withdrawal_cannot_slide(self):
        self.put("project", "docs", policy=dict(intent={"order": {}}))
        self.put("decision", "order", project="docs", withdrawn=True, effective=self.stamp+10)
        with patch("intent.pending", return_value=False), patch("intent.reconcile") as update:
            k = self.poll()["poll"]
            self.stamp += 9
            self.assertEqual(self.poll(k)["state"], "waiting")
            update.assert_not_called()
            self.stamp += 1
            self.assertEqual(self.poll(k)["state"], "idle")
            update.assert_called_once()

    def test_restart_explicit_and_clock_uncertainty_require_full_cycle(self):
        old = self.poll()["poll"]
        self.assertEqual(self.call(dict(schema=1, op="tick", poll=old))["result"], {"state": "idle"})
        old = self.poll()["poll"]
        self.assertEqual(self.poll()["state"], "idle")
        self.assertEqual(self.poll(old)["state"], "idle")
        self.assertEqual(self.poll(dict(old, until=True))["state"], "idle")
        old = self.poll()["poll"]
        self.stamp -= 1
        self.assertEqual(self.poll(old)["state"], "idle")

    def test_concurrent_arrival_and_backfill_invalidate_quietness(self):
        def race(ctx):
            ctx.unlock()
            self.put("sync", "observed", fresh=True)
            ctx.lock()
            return {"complete": True}

        with patch("metrics.advance", side_effect=race):
            self.assertEqual(self.poll(), {"state": "idle"})
        with patch("metrics.advance", return_value={"complete": False}):
            self.assertEqual(self.poll(), {"state": "idle"})

    def test_automatic_dispatch_and_pending_comparisons_always_run(self):
        state = self.rpc("record", kind="system", id="instance")
        self.rpc("pause", expected=state["rev"])
        self.put("qualification", "one", state="running")
        with patch("economy_exchange.reconcile") as recover:
            for _ in range(2):
                self.assertEqual(self.poll(), {"state": "idle"})
            self.assertEqual(recover.call_count, 2)
        self.put("qualification", "one", state="interrupted")
        state = self.rpc("record", kind="system", id="instance")
        self.put("system", "instance", **dict(state, autonomous=True))
        self.assertEqual(self.poll(), {"state": "idle"})

    def test_crash_after_started_cannot_authorize_wait_or_clear_alert(self):
        k = self.poll()["poll"]
        self.stamp += 31
        with patch("work.recover", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.poll(k)
        self.assertEqual(self.poll(k)["state"], "idle")
        self.stamp += 1201
        self.poll()
        self.assertIn("missed_or_failed", {row[0] for row in self.rpc("health", controller=True)["alerts"]})

    def test_offset_arrival_preserves_next_host_observation(self):
        first = self.stamp
        self.poll()
        self.stamp += 295
        self.put("sync", "change", fresh=True)
        k = self.poll()["poll"]
        self.assertEqual(self.rpc("record", kind="telemetry", id="scheduler")["sampled"], first)
        self.stamp += 5
        self.assertEqual(self.poll(k)["state"], "idle")
        self.assertEqual(self.rpc("record", kind="telemetry", id="scheduler")["sampled"], first+300)

    def test_short_limit_and_nonintegral_poll_intervals(self):
        self.rpc("health.configure", expected=0, max_idle=12)
        first = self.stamp
        k = self.poll().get("poll")
        self.stamp += 5
        self.assertEqual(self.poll(k)["state"], "idle")
        self.stamp = first+13
        self.assertNotIn(["stale_scheduler_proof"], self.rpc("health", controller=True)["alerts"])
        self.rpc("health.configure", expected=1, max_idle=60)
        first = self.stamp
        k = self.poll()["poll"]
        completions = []
        for i in range(1, 12):
            self.stamp = first + int(i*5.2)
            reply = self.poll(k)
            k = reply.get("poll")
            if reply["state"] == "idle":
                completions.append(self.stamp-first)
        self.assertGreaterEqual(len(completions), 2)
