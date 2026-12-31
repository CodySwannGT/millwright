"""More than one slot: tickets worked on at the same time, and finished work that survives it."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch as mock

ROOT = Path(__file__).parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "tests")]
import core
from core import Context, Error, now
from test_control import git, patch, repo
import work

FILES = {f"f{n}": "one\n" for n in range(4)}
# Another process of the same factory. Only the worker's qualification is assumed.
LANE = """
import sys, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[2])
import agents, core, work
work.TURN = .05
with patch.object(agents, "qualified"), patch("metric_events.host_sample", return_value={}):
    for _ in range(400):
        c = core.Context(Path(sys.argv[1]), core.uid(), False)
        try:
            c.call(sys.argv[3], {})
            c.unlock()
            done = all(t["state"] in ("completed", "suspended") for t in c.all("ticket"))
        finally:
            c.db.close()
            c._writer_lock.close()
        if done:
            break
        time.sleep(.05)
"""


class Clock:
    """The clock as only `work` sees it. Other code waits as usual."""
    def __init__(self, **changed):
        vars(self).update(changed)

    def __getattr__(self, name):
        return getattr(time, name)


class Slots(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        self.enterContext(mock.object(work, "TURN", 0))
        self.enterContext(mock("agents.qualified"))
        self.host = {"host.load": 0, "host.available_bytes": 64 << 30}
        self.enterContext(mock("metric_events.host_sample", side_effect=lambda _: self.host))
        self.enterContext(mock("os.cpu_count", return_value=8))
        repo(self.root / "src", FILES)
        c.call("project.adopt", dict(id="docs", repos={"site": str(self.root / "src")},
                                     policy=dict(static_only=True)))
        self.slots(3)

    def slots(self, n):
        for kind, name in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, name, dict(self.c.need(kind, name), slots=n))
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        self.c.commit()

    def ticket(self, n, **extra):
        name = f"f{n}"
        return self.c.call("ticket.submit", dict(dict(
            id=f"T{n}", project="docs", title=f"Change {name}", authorized=True, scope=["site/" + name],
            acceptance=[name], verification={name: dict(path="site/" + name, equals="two\n")},
            edits=[dict(site=patch(name, "one\n", "two\n"))]), **extra))

    def at(self, n):
        return self.c.need("ticket", f"T{n}")

    def begin(self, n):
        """A ticket whose draft is committed and not yet checked."""
        self.ticket(n)
        self.c.call("run", dict(ticket=f"T{n}", until="commit"))
        return self.c.need("attempt", self.at(n)["attempt"])

    def go_on(self, slot):
        return self.c.call("run", {"ticket": slot["ticket"], "continue": slot["fence"]})

    def sessions(self, n):
        return sum(e["kind"] == "transition" and "workspace anchored" in e["data"]
                   for e in map(dict, self.c.db.execute("select kind,data from events where id=?", (f"T{n}",))))

    def text(self, name):
        return git(self.c.need("project", "docs")["mirrors"]["site"], "show", "main:" + name)

    def land(self, name, text):
        """Something else lands in the project."""
        mirror, clone = self.c.need("project", "docs")["mirrors"]["site"], self.root / "other"
        subprocess.run(["git", "clone", "-q", str(mirror), str(clone)], check=True)
        (clone / name).write_text(text)
        git(clone, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "Something else")
        git(clone, "push", "-q", "origin", "HEAD:main")

    def test_finished_work_moves_to_the_new_base_without_another_session(self):
        slot = self.begin(1)
        self.ticket(2)
        self.assertEqual(self.c.call("run", dict(ticket="T2"))["state"], "completed")
        with self.assertRaises(Error) as raised:
            self.go_on(slot)
        self.assertEqual(raised.exception.code, "stale_base")
        self.assertEqual((self.at(1)["state"], self.at(1)["drafted"]), ("ready", self.at(1)["checkpoint"]))
        with mock("agents.launch", side_effect=AssertionError("paid for a second session")):
            self.assertEqual(self.c.call("run", dict(ticket="T1"))["state"], "completed")
        self.assertEqual((self.text("f1"), self.text("f2")), ("two", "two"))
        self.assertIsNone(self.at(1)["drafted"])
        self.assertEqual((self.at(1)["tries"], self.at(1)["spared"]), (2, 1))

    def test_moving_a_draft_uses_up_no_attempt(self):
        self.ticket(1, max_attempts=1)
        self.c.call("run", dict(ticket="T1", until="commit"))
        self.ticket(2)
        self.c.call("run", dict(ticket="T2"))
        with self.assertRaises(Error):
            self.go_on(self.c.need("attempt", self.at(1)["attempt"]))
        self.assertEqual(self.c.call("run", dict(ticket="T1"))["state"], "completed")

    def test_work_on_a_file_that_changed_starts_again_from_what_landed(self):
        slot = self.begin(1)
        self.land("f1", "one and a half\n")
        with self.assertRaises(Error):
            self.go_on(slot)
        self.assertEqual(self.at(1)["state"], "ready")
        seen = []

        def session(c, t, ws, x):
            seen.append((Path(ws["paths"]["site"]) / "f1").read_text())
            raise Error("stop_here")
        with mock("agents.launch", side_effect=session), self.assertRaises(Error):
            self.c.call("run", dict(ticket="T1"))
        self.assertEqual(seen, ["one and a half\n"])
        self.assertEqual((self.at(1)["tries"], self.at(1)["spared"]), (2, 0))

    def test_a_person_who_runs_one_step_gets_the_answer_at_once(self):
        slot = self.begin(1)
        self.land("f2", "changed\n")
        with self.assertRaises(Error) as raised:
            self.c.call("run", {"ticket": "T1", "continue": slot["fence"], "until": "land"})
        self.assertEqual((raised.exception.code, self.at(1)["state"]), ("stale_base", "suspended"))

    def test_a_ticket_waits_for_the_checks_and_for_a_release_of_its_project(self):
        slot = self.begin(1)
        other = self.begin(2)
        self.c.put("attempt", other["id"], dict(self.c.need("attempt", other["id"]), automatic=True, driver=os.getpid()))
        self.c.put("proof", "elsewhere", dict(state="running"))
        waited = []

        def later(_):
            self.c.lock()
            waited.append(self.at(1)["state"])
            if len(waited) == 1:  # The other check ends, and that ticket goes on to its release.
                self.c.put("proof", "elsewhere", dict(self.c.need("proof", "elsewhere"), state="passed"))
                self.c.put("ticket", "T2", dict(self.at(2), state="staging"))
            elif len(waited) == 2:
                self.c.put("ticket", "T2", dict(self.at(2), state="completed"))
        with mock.object(work, "time", Clock(sleep=later)):
            self.assertEqual(self.go_on(slot)["state"], "completed")
        self.assertEqual(waited, ["verifying", "verifying"])

    def test_waiting_uses_none_of_the_time_and_an_expiring_login_still_ends_it(self):
        slot, clock = self.begin(1), [now()]
        self.c.put("proof", "elsewhere", dict(state="running"))
        x = self.c.need("attempt", slot["id"])
        left = x["expires"] - clock[0]

        def later(_):
            self.c.lock()
            clock[0] += 400
            row = self.c.need("proof", "elsewhere")
            done = clock[0] - x["started"] > 2000
            self.c.put("proof", "elsewhere", dict(row, state="passed" if done else "running"))
        with mock.object(core, "now", side_effect=lambda: clock[0]), mock.object(work, "now", side_effect=lambda: clock[0]), \
             mock.object(work, "time", Clock(sleep=later, time=lambda: clock[0])):
            work.turn(self.c, self.at(1), dict(slot, automatic=True), ("staging",), checks=True)
            after = self.c.need("attempt", slot["id"])
            self.assertEqual(after["expires"] - clock[0], left)
            self.assertGreaterEqual(after["waited"], 2000)
            self.assertEqual(self.c.need("reservation", slot["id"])["waited"], after["waited"])
            self.c.put("attempt", slot["id"], dict(after, profile_expires=clock[0] + 100))
            self.c.put("proof", "elsewhere", dict(self.c.need("proof", "elsewhere"), state="running"))
            with self.assertRaises(Error) as raised:
                work.turn(self.c, self.at(1), dict(slot, automatic=True), ("staging",), checks=True)
        self.assertEqual(raised.exception.code, "stale_attempt")

    def test_nobody_waits_for_a_ticket_whose_driver_is_gone_or_for_another_project(self):
        slot, other = self.begin(1), self.begin(2)
        self.c.put("ticket", "T2", dict(self.at(2), state="staging"))
        gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        x = dict(self.c.need("attempt", other["id"]), automatic=True)
        for change in (dict(driver=int(gone.stdout)), dict(driver=os.getpid(), automatic=False)):
            self.c.put("attempt", other["id"], dict(self.c.need("attempt", other["id"]), **dict(x, rev=0) | change))
            self.assertFalse(work._ahead(self.c, self.at(1), dict(slot, automatic=True), ("staging",), True))
        self.c.put("attempt", other["id"], dict(self.c.need("attempt", other["id"]), automatic=True, driver=os.getpid()))
        self.assertTrue(work._ahead(self.c, self.at(1), dict(slot, automatic=True), ("staging",), True))
        self.assertFalse(work._ahead(self.c, dict(self.at(1), project="other"), slot, ("staging",), True))

    def test_a_ticket_starts_beside_one_at_work_and_never_first(self):
        self.ticket(2)
        self.assertEqual(self.c.call("dispatch", {}), dict(state="idle", lanes=2))
        self.begin(1)
        got = self.c.call("dispatch", {})
        self.assertEqual((got["state"], got["ticket"], got["outcome"]), ("worked", "T2", "completed"))
        self.assertEqual(self.c.call("dispatch", {})["state"], "idle")

    def test_the_number_can_be_changed_on_a_running_factory(self):
        def configure(**changes):
            self.c.call("configure", dict(changes, expected=self.c.need("system", "instance")["rev"], autonomous=False))
            return self.c.need("system", "instance")["slots"], self.c.need("worker", "local")["slots"]
        self.assertEqual(configure(slots=5), (5, 5))
        self.assertEqual(configure(slots=6, local_slots=2), (6, 2))
        self.assertEqual(configure(incident_reserve=1), (6, 2))
        for wrong in (0, 7, "2", True):
            with self.subTest(wrong), self.assertRaises(Error) as raised:
                configure(local_slots=wrong)
            self.assertEqual(raised.exception.code, "capacity")

    def test_a_busy_machine_takes_no_further_ticket(self):
        slot = self.begin(1)
        self.ticket(2)
        self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), started=now() - 600))
        for host in ({"host.load": 7.5}, {"host.load": 1, "host.available_bytes": (1536 << 20) - 1}):
            with self.subTest(host):
                self.host = host
                self.assertEqual(self.c.call("dispatch", {})["state"], "idle")
                seen = self.c.call("explain", dict(ticket="T2"))
                self.assertEqual((seen["reasons"], seen["next"]),
                                 (["machine_busy"], "less load or more free memory on this machine"))
        self.host = {"host.load": 7, "host.available_bytes": 1536 << 20}
        self.assertEqual(self.c.call("dispatch", {})["ticket"], "T2")

    def test_a_session_that_just_started_counts_in_full(self):
        slot = self.begin(1)
        self.ticket(2)
        for host in ({"host.load": 6.5}, {"host.load": 0, "host.available_bytes": 2 << 30}):
            with self.subTest(host):
                self.host = host
                self.assertEqual(self.c.call("explain", dict(ticket="T2"))["reasons"], ["machine_busy"])
        self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), started=now() - 60))
        self.assertEqual(self.c.call("explain", dict(ticket="T2"))["reasons"], [])

    def test_a_busy_machine_still_works_on_one_ticket_and_does_what_a_person_asks(self):
        self.host = {"host.load": 99, "host.available_bytes": 0}
        self.ticket(1)
        self.assertEqual(self.c.call("tick", {})["state"], "completed")
        self.begin(2)
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=False))
        self.ticket(3)
        self.assertEqual(self.c.call("run", dict(ticket="T3"))["state"], "completed")

    def test_work_that_runs_goes_on_when_the_machine_gets_busy(self):
        slot, other = self.begin(1), self.begin(2)
        self.host = {"host.load": 99, "host.available_bytes": 0}
        self.assertEqual(work.current(self.c, "T1")["id"], slot["id"])
        self.assertEqual(self.go_on(slot)["state"], "completed")
        self.assertEqual(self.c.need("attempt", other["id"])["state"], "active")

    def test_a_machine_that_reports_nothing_is_not_held_back(self):
        self.begin(1)
        self.ticket(2)
        self.host = {}
        self.assertEqual(self.c.call("dispatch", {})["ticket"], "T2")

    def test_one_slot_a_pause_or_manual_mode_change_nothing(self):
        self.begin(1)
        self.ticket(2)
        for change in (dict(slots=1), dict(paused=True), dict(autonomous=False)):
            with self.subTest(change):
                kept = self.c.need("system", "instance")
                self.c.put("system", "instance", dict(kept, **change))
                self.c.commit()
                before = self.c.db.execute("select max(seq) from events").fetchone()[0]
                self.assertEqual(self.c.call("dispatch", {}), dict(state="idle", lanes=0))
                self.assertEqual(self.c.db.execute("select max(seq) from events").fetchone()[0], before)
                self.c.put("system", "instance", dict(self.c.need("system", "instance"),
                                                      **{k: kept.get(k) for k in ("slots", "paused", "autonomous")}))
        self.assertEqual(self.at(2)["state"], "submitted")

    def test_a_ticket_whose_process_died_is_picked_up_while_the_loop_is_busy(self):
        slot = self.begin(1)
        gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), automatic=True, driver=int(gone.stdout)))
        self.assertEqual(self.c.call("dispatch", {})["tickets"], ["T1"])
        self.assertEqual(self.at(1)["state"], "completed")

    def test_separate_processes_finish_every_ticket_of_one_project(self):
        for n in range(4):
            self.ticket(n)
        self.c.unlock()
        lanes = [subprocess.Popen([sys.executable, "-B", "-c", LANE, str(self.root / "home"), str(ROOT / "engine"), op],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                 for op in ("tick", "dispatch", "dispatch")]
        errors = [lane.communicate(timeout=180)[1] for lane in lanes]
        self.c.lock()
        self.assertEqual([lane.returncode for lane in lanes], [0, 0, 0], errors)
        self.assertEqual([self.at(n)["state"] for n in range(4)], ["completed"] * 4)
        self.assertEqual([self.text(f"f{n}") for n in range(4)], ["two"] * 4)
        self.assertGreater(self.c.call("audit.verify", {})["count"], 0)


if __name__ == "__main__":
    unittest.main()
