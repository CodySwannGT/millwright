"""Checks of different projects run beside each other while the machine has room. Those of one project only if the later one
builds on the earlier one (test_stacked_checks)."""
import ctypes
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch as mock

from helper import ROOT
sys.path.insert(0, str(ROOT / "engine"))
import metric_events
import ops_health
from core import Context, Error, now
from test_control import patch, repo
import work

# Another process of the same factory. Its check goes on until it has seen a check of every ticket named, or gives up.
# With "apart" no ticket can be built on top of another one, as when their checks share a place outside.
CHECK = """
import sys, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import agents, controller, delivery_scope, delivery_stack, work
ticket, seen, expected = sys.argv[2], Path(sys.argv[3]), sys.argv[4].split(",")
work.TURN = .05
if sys.argv[5] == "apart":
    delivery_stack.apart = lambda *args: False
real = delivery_scope.execute
def execute(c, run, *rest):
    began = time.monotonic_ns()
    (seen / run["ticket"]).touch()
    until = time.monotonic() + 20
    while not all((seen / x).exists() for x in expected):
        assert time.monotonic() < until, "nobody else checks"
        time.sleep(.02)
    time.sleep(.2)
    with open(seen / "runs", "a") as f:
        print(began, time.monotonic_ns(), file=f)
    return real(c, run, *rest)
with patch.object(agents, "qualified"), patch("metric_events.host_sample", return_value={}), \\
     patch.object(delivery_scope, "execute", side_effect=execute):
    for _ in range(3):
        reply = controller.invoke(dict(schema=1, op="run", args=dict(ticket=ticket)))
        if reply["reason"] != "stale_base":  # The other ticket landed first. This one moves to the new base.
            break
assert reply["ok"], reply
print(reply["result"]["state"])
"""

# Asks for a check at the same moment as another process. Every time the database is let go, the other one gets a chance:
# a decision and its record that are not one transaction then let both through.
RACE = """
import json, sys, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import agents, controller, core, delivery_scope, work
candidate, other, seen = sys.argv[2], sys.argv[3], Path(sys.argv[4])
decide, real, release = work.check_waits, delivery_scope.execute, core.Context.unlock
def until(name):
    end = time.monotonic() + 30
    while not (seen / name).exists():
        assert time.monotonic() < end, name
        time.sleep(.005)
def slowly(*args, **more):
    waits = decide(*args, **more)
    time.sleep(.3)
    return waits
def unlock(c):
    release(c)
    time.sleep(.3)
def execute(*args):
    until(other + ".answered")  # The check goes on until the other process has its answer.
    return real(*args)
with patch.object(agents, "qualified"), patch("metric_events.host_sample", return_value={}), \\
     patch.object(core.Context, "unlock", unlock), \\
     patch.object(work, "check_waits", side_effect=slowly), patch.object(delivery_scope, "execute", side_effect=execute):
    (seen / (candidate + ".ready")).touch()
    until(other + ".ready")
    reply = controller.invoke(dict(schema=1, op="check.run", args=dict(candidate=candidate)))
(seen / (candidate + ".answered")).touch()
print(reply["reason"] if not reply["ok"] else reply["result"]["state"])
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        self.enterContext(mock("agents.qualified"))
        self.host = {"host.load": 0, "host.available_bytes": 64 << 30}
        self.enterContext(mock("metric_events.host_sample", side_effect=lambda _: self.host))
        self.idle = None
        self.enterContext(mock("metric_events.idle_seconds", side_effect=lambda: self.idle))
        self.enterContext(mock("os.cpu_count", return_value=8))
        for name in ("one", "two"):
            repo(self.root / name, {"f1": "one\n", "f2": "one\n"})
            c.call("project.adopt", dict(id=name, repos={"site": str(self.root / name)}, policy=dict(static_only=True)))
        self.slots(3)

    def slots(self, n):
        for kind, name in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, name, dict(self.c.need(kind, name), slots=n))
        self.c.commit()

    def ticket(self, project, n=1):
        name, id = f"f{n}", f"{project}-{n}"
        self.c.call("ticket.submit", dict(
            id=id, project=project, title=f"Change {name}", authorized=True, scope=["site/" + name], acceptance=[name],
            verification={name: dict(path="site/" + name, equals="two\n")}, edits=[dict(site=patch(name, "one\n", "two\n"))]))
        return self.c.call("run", dict(ticket=id, until="commit"))["candidate"]

    def checking(self, project="one", ago=300, id="other", **fields):
        """A check that somebody else runs."""
        at = now() - ago
        self.c.put("proof", id, dict(dict(state="running", passed=False, project=project, start=at, updated=at), **fields))


class Together(Base):
    def refused(self, candidate, **more):
        with self.assertRaises(Error) as raised:
            self.c.call("check.run", dict(candidate=candidate, **more))
        return raised.exception.code

    def test_two_projects_check_at_the_same_time(self):
        for project in ("one", "two"):
            self.ticket(project)
        self.assertEqual(self.go(["one-1", "two-1"], "one-1,two-1"), ["completed", "completed"])

    def go(self, tickets, expected, how=""):
        for id in tickets:
            # Hand the finished draft over to the other process, as an automatic run would have it.
            t = self.c.need("ticket", id)
            work.finish(self.c, self.c.need("attempt", t["attempt"]), "ready", "handed_over",
                        checkpoint=__import__("agents").snapshot(self.c, t, self.c.need("attempt", t["attempt"])))
            self.c.put("ticket", id, dict(self.c.need("ticket", id), drafted=self.c.need("ticket", id)["checkpoint"]))
        self.c.commit()
        self.c.unlock()
        seen = self.root / "seen"
        seen.mkdir()
        lanes = [subprocess.Popen([sys.executable, "-B", "-c", CHECK, str(ROOT / "engine"), id, str(seen), expected, how],
                                  env=dict(os.environ, MW_HOME=str(self.c.home)), text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for id in tickets]
        out = [lane.communicate(timeout=120) for lane in lanes]
        self.c.lock()
        self.assertEqual([lane.returncode for lane in lanes], [0] * len(lanes), out)
        return [o.strip() for o, _ in out]

    def test_two_processes_cannot_both_take_the_last_place(self):
        mine = [self.ticket("one"), self.ticket("two")]
        for n, (slots, others) in enumerate(((1, 0), (2, 1), (1, 0), (2, 1))):
            self.slots(slots)
            self.c.db.execute("delete from records where kind='proof'")
            if others:
                self.checking("three")
            self.c.commit()
            self.c.unlock()
            seen = self.root / f"race{n}"
            seen.mkdir()
            lanes = [subprocess.Popen([sys.executable, "-B", "-c", RACE, str(ROOT / "engine"), a, b, str(seen)],
                                      env=dict(os.environ, MW_HOME=str(self.c.home)), text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for a, b in (mine, mine[::-1])]
            out = [lane.communicate(timeout=90) for lane in lanes]
            self.c.lock()
            self.assertEqual(sorted(o.strip() for o, _ in out), ["ci_capacity", "passed"], (slots, others, n, out))

    def test_a_ticket_that_had_its_turn_is_not_sent_away_by_a_second_look(self):
        """Free processors change from one moment to the next. The turn and the start of the check are one decision."""
        self.ticket("two")
        t = self.c.need("ticket", "two-1")
        work.finish(self.c, self.c.need("attempt", t["attempt"]), "ready", "handed_over")
        self.checking("one")
        looks = []

        def room(*_):
            looks.append(len(looks))
            return len(looks) == 1
        with mock.object(work, "room", side_effect=room):
            self.assertEqual(self.c.call("run", dict(ticket="two-1"))["state"], "completed")
        self.assertEqual(looks, [0])

    def test_a_turn_holds_for_one_check_of_that_ticket(self):
        mine = self.ticket("two")
        t = self.c.need("ticket", "two-1")
        slot = dict(self.c.need("attempt", t["attempt"]), automatic=True)
        self.checking("one")
        check = lambda: self.c.call("check.run", dict(candidate=mine, fresh=True))
        work.turn(self.c, t, slot, (), checks=True)
        with mock.object(work, "room", return_value=False):
            self.assertTrue(check()["passed"])
            self.assertEqual(self.refused(mine, fresh=True), "ci_capacity")  # The next one is decided anew.
        self.c.admitted = "another candidate"
        with mock.object(work, "room", return_value=False):
            self.assertEqual(self.refused(mine, fresh=True), "ci_capacity")
        # It ends with the transaction, whatever stopped the check in between.
        work.turn(self.c, t, slot, (), checks=True)
        self.c.commit()
        with mock.object(work, "room", return_value=False):
            self.assertEqual(self.refused(mine, fresh=True), "ci_capacity")
        # Having had its turn lets nobody past a check of its own project.
        work.turn(self.c, t, slot, (), checks=True)
        self.checking("two", id="later")
        self.assertEqual(self.refused(mine, fresh=True), "ci_capacity")

    def test_two_tickets_of_one_project_still_go_one_after_the_other(self):
        """Unless one is built on top of the other: how those two are checked beside each other is in test_stacked_checks."""
        for n in (1, 2):
            self.ticket("one", n)
        states = self.go(["one-1", "one-2"], "", "apart")
        runs = sorted(tuple(map(int, line.split())) for line in (self.root / "seen/runs").read_text().splitlines())
        self.assertGreaterEqual(len(runs), 2)
        self.assertEqual([], [(a, b) for a, b in zip(runs, runs[1:]) if b[0] < a[1]])
        self.assertEqual(states, ["completed", "completed"])

    def test_a_check_beside_another_needs_another_project_a_slot_and_room(self):
        mine = self.ticket("two")
        self.checking("two")
        self.assertEqual(self.refused(mine), "ci_capacity")
        self.checking("one")
        self.slots(1)
        self.assertEqual(self.refused(mine), "ci_capacity")
        self.slots(3)
        for host in ({"host.load": 7.5}, {"host.load": 0, "host.available_bytes": (1536 << 20) - 1}):
            with self.subTest(host):
                self.host = host
                self.assertEqual(self.refused(mine), "ci_capacity")
        self.host = {"host.load": 7, "host.available_bytes": 1536 << 20}
        self.assertTrue(self.c.call("check.run", dict(candidate=mine))["passed"])

    def test_a_check_that_just_started_counts_in_full(self):
        self.host = {"host.load": 6.5}
        self.checking(ago=30)
        self.assertTrue(work.check_waits(self.c, "two"))
        self.checking(ago=61)
        self.assertFalse(work.check_waits(self.c, "two"))

    def test_one_check_always_runs(self):
        self.host = {"host.load": 99, "host.available_bytes": 0}
        self.assertTrue(self.c.call("check.run", dict(candidate=self.ticket("two")))["passed"])
        # One that says nothing for ten minutes keeps nobody waiting, and one of unknown origin keeps everybody.
        self.checking()
        self.assertTrue(work.check_waits(self.c, "two", now() + 599))
        self.assertFalse(work.check_waits(self.c, "two", now() + 601))
        self.host = {}
        self.checking(project=None)
        self.assertTrue(work.check_waits(self.c, "two"))

    def test_the_turn_follows_the_same_rule(self):
        self.ticket("two")
        t = self.c.need("ticket", "two-1")
        slot = self.c.need("attempt", t["attempt"])
        for project, waits in (("two", True), ("one", False)):
            self.checking(project)
            self.assertEqual(work._ahead(self.c, t, slot, ("verifying",), True), waits, project)


class Room(Base):
    """Free processors decide, not the load."""

    def seen(self, *samples):
        self.c.put("telemetry", "scheduler", dict(idle=[[now() - ago, idle] for ago, idle in samples]))

    def free(self):
        return round(metric_events.free_cores(self.c, self.host), 1)

    def test_a_high_load_with_free_processors_takes_another_ticket(self):
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        self.ticket("one")
        slot = self.c.need("attempt", self.c.need("ticket", "one-1")["attempt"])
        self.c.put("attempt", slot["id"], dict(slot, started=now() - 600))
        self.c.call("ticket.submit", dict(id="two-1", project="two", title="Change f1", authorized=True, scope=["site/f1"],
                                          acceptance=["f1"], verification={"f1": dict(path="site/f1", equals="two\n")},
                                          edits=[dict(site=patch("f1", "one\n", "two\n"))]))
        reasons = lambda: self.c.call("explain", dict(ticket="two-1"))["reasons"]
        self.host, self.idle = {"host.load": 30}, 1000
        self.assertEqual(reasons(), ["machine_busy"])
        self.seen((60, 1000 - 60 * 3))
        self.assertEqual((self.free(), reasons(), work.check_waits(self.c, "two")), (3, [], False))
        self.host = {"host.load": 0}
        self.seen((60, 1000 - 60 * .5))
        self.assertEqual((self.free(), reasons()), (.5, ["machine_busy"]))

    def test_only_a_sample_of_the_last_minutes_counts(self):
        self.host, self.idle = {"host.load": 6}, 1000
        for samples, free in (((), 2), (((10, 990),), 2), (((181, 0),), 2), (((60, 1001),), 2),  # The load decides.
                              (((20, 900),), 5), (((180, 100),), 5), (((90, 550), (30, 970)), 5), (((400, 0), (40, 960)), 1),
                              (((60, 0),), 8)):
            with self.subTest(samples):
                self.seen(*samples)
                self.assertEqual(self.free(), free)
        self.idle = None
        self.seen((60, 900))
        self.assertEqual(self.free(), 2)

    def test_the_factory_keeps_two_samples_at_least_half_a_minute_apart(self):
        at, job = now(), dict(id="scheduler-1", stage="completed", due=now())
        (self.c.home / "logs").mkdir(exist_ok=True)
        kept = []
        for after, idle in ((0, 10), (29, 20), (30, 30), (59, 40), (60, 50), (1, 60)):
            self.idle = idle
            with mock.object(ops_health, "now", return_value=at + after):
                ops_health.sample(self.c, ops_health.limits(self.c, {}), dict(job, time=at + after))
            kept.append([[t - at, i] for t, i in self.c.need("telemetry", "scheduler")["idle"]])
        self.assertEqual(kept, [[[0, 10]], [[0, 10]], [[0, 10], [30, 30]], [[0, 10], [30, 30]], [[30, 30], [60, 50]],
                                [[60, 50], [1, 60]]])


class Counter(unittest.TestCase):
    def test_this_system_says_how_long_its_processors_were_idle(self):
        before, at = metric_events.idle_seconds(), time.monotonic()
        time.sleep(.5)
        took = metric_events.idle_seconds() - before
        self.assertGreaterEqual(took, 0)
        # A Mac books the time of a sleeping processor only when that wakes up: up to 5 s too much here with 18 of them.
        self.assertLessEqual(took, (time.monotonic() - at + 1) * os.cpu_count())

    def test_a_processor_that_waits_for_the_disk_is_not_free(self):
        tick = os.sysconf("SC_CLK_TCK")
        line = "cpu  " + " ".join(str(n * tick) for n in (1, 2, 3, 40, 500, 6, 7, 8, 9, 10)) + "\n"
        with mock("metric_events.sys.platform", "linux"), mock("metric_events.Path") as path:
            path.return_value.open.return_value = io.StringIO(line)
            self.assertEqual(metric_events.idle_seconds(), 40)
        path.assert_called_once_with("/proc/stat")

    def test_reading_it_on_a_mac_keeps_nothing_open(self):
        """Each call of mach_host_self adds a reference to the process. A factory reads this for weeks."""
        for failed in (0, 5):
            with self.subTest(failed), mock("metric_events.sys.platform", "darwin"), mock("ctypes.CDLL") as load:
                system = load.return_value
                system.mach_host_self.return_value, system.mach_task_self.return_value = 11, 7
                system.host_statistics.return_value = failed
                self.assertEqual(metric_events.idle_seconds(), None if failed else 0)
                system.mach_host_self.assert_called_once_with()
                system.mach_port_deallocate.assert_called_once_with(7, 11)
        if sys.platform == "darwin":  # Here the system itself can say how many there are.
            system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            system.mach_host_self.restype = ctypes.c_uint
            me, host, held = system.mach_task_self(), system.mach_host_self(), []
            self.addCleanup(system.mach_port_deallocate, me, host)
            for _ in range(2):
                n = ctypes.c_uint()
                self.assertEqual(system.mach_port_get_refs(me, host, 0, ctypes.byref(n)), 0)
                held.append(n.value)
                for _ in range(50):
                    self.assertIsNotNone(metric_events.idle_seconds())
            self.assertEqual(*held)


if __name__ == "__main__":
    unittest.main()
