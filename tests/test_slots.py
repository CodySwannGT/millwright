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
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import agents, controller, core, work
work.TURN = .05
def call(op):
    q = dict(schema=1, op=op, args={})
    return controller.invoke(dict(q, poll=None) if op == "tick" else q, timer=op == "tick")
with patch.object(agents, "qualified"), patch("metric_events.host_sample", return_value={}):
    ends, more = map(int, sys.argv[3:])  # How many tickets come to an end, and how often to look again after that.
    for _ in range(400):
        reply = call(sys.argv[2])
        assert reply["ok"], reply
        tickets = controller.invoke(dict(schema=1, op="list", args=dict(kind="ticket")))["result"]
        if sum(t["state"] in ("completed", "suspended") for t in tickets) >= ends:
            if not more:
                break
            more -= 1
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

    def ticket(self, n, yes=True, **extra):
        name = f"f{n}"
        return self.c.call("ticket.submit", dict(dict(
            id=f"T{n}", project="docs", title=f"Change {name}", scope=["site/" + name],
            acceptance=[name], verification={name: dict(path="site/" + name, equals="two\n")},
            edits=[dict(site=patch(name, "one\n", "two\n"))]), **(extra if yes is None else dict(extra, authorized=yes))))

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
        self.assertEqual((self.at(1)["tries"], work.counted(self.at(1))), (2, 2))

    def collide(self, **extra):
        """A finished draft of T1 whose own file changed underneath it."""
        self.ticket(1, **extra)
        self.c.call("run", dict(ticket="T1", until="commit"))
        self.land("f1", "one and a half\n")
        with self.assertRaises(Error):
            self.go_on(self.c.need("attempt", self.at(1)["attempt"]))
        self.assertEqual(self.at(1)["state"], "ready")
        return self.at(1)["checkpoint"]

    def test_no_session_is_paid_beyond_the_limit(self):
        draft = self.collide(max_attempts=1)
        with mock("agents.launch", side_effect=AssertionError("paid for a session beyond the limit")):
            self.c.call("run", dict(ticket="T1"))
            t = self.at(1)
            self.assertEqual((t["state"], work.counted(t)), ("suspended", 1))
            self.c.call("ticket.revise", dict(ticket="T1", expected=t["rev"], changes=dict(authorized=True)))
            self.assertEqual(self.c.call("explain", dict(ticket="T1"))["reasons"], ["attempt_limit"])
        self.assertTrue(self.c.need("checkpoint", draft)["files"])
        self.assertIn(draft, str(self.c.call("history", dict(ticket="T1"))))
        self.c.call("ticket.revise", dict(ticket="T1", expected=self.at(1)["rev"], changes=dict(max_attempts=2)))
        with mock("agents.launch", side_effect=Error("stop_here")) as session, self.assertRaises(Error):
            self.c.call("run", dict(ticket="T1"))
        self.assertTrue(session.called)

    def moved(self, **extra):
        """A finished draft of T1 that only has to move to a new base."""
        self.ticket(1, **extra)
        self.c.call("run", dict(ticket="T1", until="commit"))
        self.ticket(2)
        self.c.call("run", dict(ticket="T2"))
        with self.assertRaises(Error) as raised:
            self.go_on(self.c.need("attempt", self.at(1)["attempt"]))
        self.assertEqual((raised.exception.code, work.drafted(self.at(1))), ("stale_base", True))

    def takers(self):
        """Every way to take a ticket that leads to a session, by name."""
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(
            p["policy"], workers=["far"], worker_transfer_mib=16)))
        self.c.put("worker", "far", dict(self.c.need("worker", "local"), id="far", roles=["implementation"], qualified=True))
        self.c.commit()
        key = lambda: dict(ticket="T1", expected=self.at(1)["rev"])

        def far(op, **more):
            with mock.multiple(self.c, role="worker", actor="far"):
                return self.c.call(op, dict(key(), **more))
        return {
            "claim": lambda: self.c.call("claim", key()),
            "claim for another machine": lambda: work.claim(self.c, dict(key(), worker="far")),
            "assignment": lambda: self.c.call("foreman", dict(assign="T1", expected=self.at(1)["rev"])),
            "worker.pull": lambda: far("worker.pull"),
            "worker.checkout": lambda: far("worker.checkout", mib=16),
        }

    def test_only_the_run_that_moves_a_draft_goes_past_the_limit(self):
        self.moved(max_attempts=1)
        before = self.at(1), self.c.all("attempt"), self.c.all("reservation")
        for name, take in self.takers().items():
            with self.subTest(name):
                with self.assertRaises(Error) as raised:
                    take()
                self.assertEqual((raised.exception.code, str(raised.exception)), ("ineligible", '["attempt_limit"]'))
                self.assertEqual((self.at(1), self.c.all("attempt"), self.c.all("reservation")), before)
        self.assertEqual(work.blockers(self.c, self.at(1), worker="far"), ["attempt_limit"])
        self.assertEqual(work.blockers(self.c, self.at(1)), [])
        with mock("agents.launch", side_effect=AssertionError("paid for a session beyond the limit")):
            self.assertEqual(self.c.call("run", dict(ticket="T1"))["state"], "completed")

    def test_the_next_step_leads_to_the_end(self):
        """An agent that does what `explain`, `status` and a refusal say finishes the ticket, and pays for no session."""
        self.moved(max_attempts=1)
        self.ticket(3)
        self.c.commit()
        self.c.unlock()
        import controller
        self.enterContext(mock.dict(os.environ, MW_HOME=str(self.c.home)))
        ask = lambda op, **args: controller.invoke(dict(schema=1, op=op, args=args))
        told = ask("explain", ticket="T1")["result"]
        self.assertEqual((told["eligible"], told["next"], told["next_reason"]), (True, "run", "finished_draft"))
        listed = {x["ticket"]: (x["next"], x["next_reason"]) for x in ask("status")["result"]["queue"]}
        self.assertEqual((listed["T1"], listed["T3"]), (("run", "finished_draft"), ("claim", None)))
        refused = ask("claim", ticket="T1")
        self.assertEqual((refused["ok"], refused["reason"], refused["message"], refused["next"]),
                         (False, "ineligible", '["attempt_limit"]', "run"))
        with mock("agents.launch", side_effect=AssertionError("paid for a session beyond the limit")):
            reply = ask(refused["next"], ticket="T1")
        self.assertEqual((reply["ok"], reply["result"]["state"]), (True, "completed"))

    def test_a_worker_elsewhere_is_told_to_take_another_ticket(self):
        self.moved(max_attempts=1)
        self.takers()
        with mock.multiple(self.c, role="worker", actor="far"), self.assertRaises(Error) as raised:
            self.c.call("worker.pull", dict(ticket="T1", expected=self.at(1)["rev"]))
        self.assertIn("another ticket", raised.exception.next)

    def test_a_claim_without_a_ticket_passes_over_a_draft_at_its_limit(self):
        self.moved(max_attempts=1)
        self.ticket(3)
        self.assertEqual(self.c.call("claim", {})["ticket"], "T3")

    def test_a_draft_that_somebody_takes_for_a_session_counts_from_then_on(self):
        self.moved(max_attempts=2)
        slot = self.c.call("claim", dict(ticket="T1"))
        self.assertEqual((work.drafted(self.at(1)), work.counted(self.at(1))), (False, 2))
        self.assertTrue(self.at(1)["checkpoint"])  # The session starts from it.
        work.finish(self.c, slot, "repair", "checks_failed")
        self.assertEqual(work.blockers(self.c, self.at(1)), ["attempt_limit"])

    def test_a_ticket_that_changed_since_its_draft_needs_an_ordinary_attempt(self):
        for limit, state in ((1, "suspended"), (2, None)):
            with self.subTest(limit):
                n = limit + 1
                self.ticket(n, max_attempts=limit)
                self.c.call("run", dict(ticket=f"T{n}", until="commit"))
                self.ticket(0 if limit == 1 else 1)
                self.c.call("run", dict(ticket="T0" if limit == 1 else "T1"))
                with self.assertRaises(Error):
                    self.go_on(self.c.need("attempt", self.at(n)["attempt"]))
                self.c.call("ticket.revise", dict(ticket=f"T{n}", expected=self.at(n)["rev"],
                                                  changes=dict(value="Something else is wanted", authorized=True)))
                with mock("agents.launch", side_effect=Error("stop_here")) as session:
                    if state:
                        self.c.call("run", dict(ticket=f"T{n}"))
                    else:
                        self.assertRaises(Error, self.c.call, "run", dict(ticket=f"T{n}"))
                self.assertEqual((session.called, work.counted(self.at(n))), (not state, limit))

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

    def wait(self, later, **clock):
        x = self.c.need("attempt", self.at(1)["attempt"])
        self.c.put("attempt", x["id"], dict(x, automatic=True, driver=os.getpid()))
        self.c.put("proof", "elsewhere", dict(state="running"))
        self.clock = [now()]
        tell = lambda: self.clock[0]
        with mock.object(core, "now", side_effect=tell), mock.object(work, "now", side_effect=tell), \
             mock.object(work.economy, "now", side_effect=tell), mock.object(work, "time", Clock(sleep=later, time=tell)):
            work.turn(self.c, self.at(1), dict(x, automatic=True), ("staging",), checks=True)
        return x

    def test_waiting_uses_none_of_the_time(self):
        self.begin(1)

        def later(_):
            self.c.lock()
            self.clock[0] += 700
            row = self.c.need("proof", "elsewhere")
            self.c.put("proof", "elsewhere", dict(row, state="passed" if self.clock[0] > start + 2000 else "running"))
        start = now()
        x = self.wait(later)
        after = self.c.need("attempt", x["id"])
        [[a, b]] = after["waits"]
        self.assertIn(b - a, (2100, 2800))
        self.assertEqual(after["expires"] - x["expires"], b - a)
        self.assertEqual(after["reserved_until"] - x["reserved_until"], b - a)
        self.assertEqual(self.c.need("reservation", x["id"])["waited"], b - a)

    def test_a_clock_that_moves_during_the_count_changes_nothing(self):
        slot = self.begin(1)
        start = slot["started"]
        time_is, put = [start + 100], self.c.put

        def tick():  # A second passes at every look at the clock.
            time_is[0] += 1
            return time_is[0]

        def write(*a, **k):  # And one at every write.
            time_is[0] += 1
            return put(*a, **k)
        for step in ("look", "write"):
            with self.subTest(step):
                x = self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), waiting=time_is[0]))
                before = self.c.need("reservation", slot["id"]).get("waited", 0)
                with mock.object(work, "now", side_effect=tick if step == "look" else lambda: time_is[0]), \
                     mock.object(self.c, "put", side_effect=write if step == "write" else put):
                    time_is[0] += 50
                    after = work.waited(self.c, slot["id"])
                a, b = after["waits"][-1]
                self.assertEqual({b - a, after["expires"] - x["expires"], after["reserved_until"] - x["reserved_until"],
                                  self.c.need("reservation", slot["id"])["waited"] - before}, {b - a})
        open_wait = dict(state="active", started=start, expires=start + 900, reserved_until=start + 900, waiting=start + 100)
        with mock.object(work, "now", side_effect=tick):
            self.assertEqual(work.worked(open_wait), 900)

    def test_the_end_of_an_attempt_is_one_moment(self):
        slot = self.begin(1)
        start = slot["started"]
        self.c.put("attempt", slot["id"], dict(slot, waiting=start + 100))
        clock = iter(range(start + 200, start + 900))
        with mock.object(work, "now", side_effect=lambda: next(clock)):
            work.finish(self.c, slot, "suspended", "stopped")
        x = self.c.need("attempt", slot["id"])
        self.assertEqual((x["waits"][-1][1], work.worked(x)), (x["ended"], 100))

    def test_a_second_wait_adds_to_the_first(self):
        slot, start = self.begin(1), now()
        for a, b in ((start, start + 40), (start + 60, start + 70)):
            self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), waiting=a))
            with mock.object(work, "now", return_value=b):
                after = work.waited(self.c, slot["id"])
        self.assertEqual(after["waits"], [[start, start + 40], [start + 60, start + 70]])
        self.assertEqual(after["expires"] - slot["expires"], 50)
        self.assertEqual(self.c.need("reservation", slot["id"])["waited"], 50)

    def test_only_work_after_the_edge_counts(self):
        """Work 0-100, wait 100-300, work 300-400, wait 400-450, work 450-500."""
        x = dict(state="completed", started=0, ended=500, waits=[[100, 300], [400, 450]])
        for since, seconds in ((0, 250), (50, 200), (100, 150), (200, 150), (300, 150), (350, 100), (420, 50),
                               (450, 50), (480, 20), (500, 0), (900, 0)):
            with self.subTest(since):
                self.assertEqual(work.worked(x, since), seconds)
        # It runs: 100 seconds of work, a wait since 100, and 800 more seconds reserved.
        x = dict(state="active", started=0, expires=900, reserved_until=900, waiting=100)
        with mock.object(work, "now", return_value=5000):
            self.assertEqual([work.worked(x, since) for since in (0, 60, 100, 3000)], [900, 840, 800, 800])
            self.assertEqual(work.worked(dict(x, profile_expires=4000)), 100)
        self.assertEqual(work.worked(dict(state="active", started=0, expires=900)), 900)

    def test_an_expiring_login_ends_the_wait(self):
        slot = self.begin(1)
        self.c.put("attempt", slot["id"], dict(slot, profile_expires=now() + 100))

        def later(_):
            self.c.lock()
            self.clock[0] += 101
            self.c.put("proof", "elsewhere", dict(self.c.need("proof", "elsewhere"), state="running"))
        with self.assertRaises(Error) as raised:
            self.wait(later)
        self.assertEqual(raised.exception.code, "stale_attempt")

    def test_a_wait_that_is_cut_off_counts_only_what_it_took(self):
        """The work took 300 seconds and the wait 7. Another process ends it, on a hold or because this one died."""
        for change in ("hold", "lost"):
            with self.subTest(change):
                slot = self.begin(1) if change == "hold" else self.begin(2)
                name = slot["ticket"]
                self.c.put("attempt", slot["id"], dict(slot, started=slot["started"] - 300))
                r = self.c.need("reservation", slot["id"])
                self.c.put("reservation", slot["id"], dict(r, at=r["at"] - 300))

                def later(_):
                    self.c.lock()
                    self.clock[0] += 7
                    if change == "hold":
                        t = self.c.need("ticket", name)
                        self.c.call("ticket.hold", dict(ticket=name, expected=t["rev"], hold=True))
                    else:
                        self.lose(self.c.need("attempt", slot["id"]))
                        self.c.put("workspace", slot["id"], dict(self.c.need("workspace", slot["id"])))
                        t = self.c.need("ticket", name)
                        self.c.put("ticket", name, dict(t, hold=True))
                    self.c.call("recover", {})
                at, self.at = self.at, lambda n, at=self.at: self.c.need("ticket", name)
                try:
                    with self.assertRaises(Error):
                        self.wait(later)
                finally:
                    self.at = at
                spent = self.c.need("reservation", slot["id"])
                self.assertEqual(spent["status"], "settled")
                self.assertIn(spent["debit"]["seconds"], range(300, 320))
                self.assertEqual(spent["waited"], 7)

    def test_a_wait_whose_process_died_goes_on_with_the_time_it_had(self):
        slot = self.lose(self.begin(1))
        # It worked for 300 of its 900 seconds, then waited. The machine came back much later.
        start = now() - 5300
        self.c.put("reservation", slot["id"], dict(self.c.need("reservation", slot["id"]), at=start))
        self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), started=start, waiting=start + 300,
                                               reserved_until=start + 900, expires=start + 900))
        still = []  # The wait is over before the work goes on. Otherwise that work would not count.
        with mock.object(work, "_ahead", side_effect=lambda c, t, x, *_, **k: still.append(c.need("attempt", x["id"])["waiting"])):
            self.assertEqual(self.c.call("dispatch", {})["tickets"], ["T1"])
        self.assertEqual(set(still), {None})
        self.assertEqual(self.at(1)["state"], "completed")
        spent = self.c.need("reservation", slot["id"])
        self.assertIn(spent["waited"], range(5000, 5060))
        self.assertIn(spent["debit"]["seconds"], range(300, 360))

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

    def service(self):
        """The loop of the service, which only says whether a ticket can start."""
        self.c.poll = {}
        self.addCleanup(setattr, self.c, "poll", None)
        try:
            with mock.object(work, "run", side_effect=AssertionError("the loop worked on a ticket")):
                return self.c.call("tick", {})
        finally:
            self.c.poll = None

    def test_the_loop_only_says_whether_a_ticket_can_start(self):
        self.assertEqual(self.service()["state"], "idle")
        self.ticket(1)
        self.assertEqual(self.service(), dict(state="working", start=True))
        self.assertEqual(self.at(1)["state"], "submitted")
        slot = self.c.call("run", dict(ticket="T1", until="commit")) and self.c.need("attempt", self.at(1)["attempt"])
        self.c.put("attempt", slot["id"], dict(slot, automatic=True))
        self.assertEqual(self.service(), dict(state="working", start=False))
        self.ticket(2)
        self.assertEqual(self.service(), dict(state="working", start=True))
        self.slots(1)
        with mock.object(work, "order", side_effect=AssertionError("looked at the queue for nothing")):
            self.assertEqual(self.service(), dict(state="working", start=False))

    def test_optional_work_goes_on_while_a_ticket_waits_for_a_person(self):
        slot = self.begin(1)  # No process works on it by itself.
        self.assertFalse(self.c.need("attempt", slot["id"])["automatic"])
        with mock("assurance.schedule") as optional:
            self.assertEqual(self.service()["state"], "idle")
            self.assertTrue(optional.called)
            optional.reset_mock()
            self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), automatic=True))
            self.assertEqual(self.service()["state"], "working")
            self.assertFalse(optional.called)

    def test_a_ticket_that_cannot_start_does_not_hold_up_the_next(self):
        self.ticket(1, priority=9)
        self.ticket(2)
        reserve = work.economy.reserve

        def spent(c, t, id):
            if t["id"] == "T1":
                raise Error("budget_exhausted")
            return reserve(c, t, id)
        with mock.object(work.economy, "reserve", side_effect=spent):
            self.assertEqual(self.c.call("dispatch", {})["ticket"], "T2")

    def test_a_ticket_starts_beside_one_at_work(self):
        self.begin(1)
        self.ticket(2)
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
                self.assertEqual(self.c.call("dispatch", {})["state"], "idle")
                self.assertEqual(self.c.db.execute("select max(seq) from events").fetchone()[0], before)
                self.c.put("system", "instance", dict(self.c.need("system", "instance"),
                                                      **{k: kept.get(k) for k in ("slots", "paused", "autonomous")}))
        self.assertEqual(self.at(2)["state"], "submitted")

    def lose(self, slot):
        gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        return self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), automatic=True,
                                                      driver=int(gone.stdout)))

    def test_a_ticket_whose_process_died_goes_on_also_while_paused_or_in_manual_mode(self):
        for n, change in enumerate((dict(), dict(paused=True), dict(autonomous=False))):
            with self.subTest(change):
                self.slots(3)
                self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=False))
                self.lose(self.begin(n))
                self.c.put("system", "instance", dict(self.c.need("system", "instance"), **change))
                self.assertTrue(self.service()["start"])
                self.assertEqual(self.c.call("dispatch", {})["tickets"], [f"T{n}"])
                self.assertEqual(self.at(n)["state"], "completed")

    def test_a_ticket_that_waits_for_its_owner_keeps_no_other_from_starting(self):
        slot = self.lose(self.begin(1))
        self.c.put("ticket", "T1", dict(self.at(1), state="integrating", review_target="main"))
        self.ticket(2)
        self.host = {"host.load": 99}
        self.assertEqual(self.c.call("dispatch", {})["ticket"], "T2")
        self.assertEqual(self.c.need("attempt", slot["id"])["state"], "active")

    def test_a_ticket_that_another_process_took_over_is_left_alone(self):
        first, second = self.lose(self.begin(1)), self.lose(self.begin(2))
        run = work.run

        def meanwhile(c, a):  # While this process goes on with T1, another one takes T2.
            c.put("attempt", second["id"], dict(c.need("attempt", second["id"]), driver=os.getpid()))
            return run(c, a)
        with mock.object(work, "run", side_effect=meanwhile), mock.object(work, "interrupt_check") as stopped:
            self.c.call("recover", {})
        self.assertNotIn("T2", [call.args[1]["id"] for call in stopped.call_args_list if call.args[3] == "driver_lost"])
        self.assertEqual((self.at(1)["state"], self.at(2)["state"]), ("completed", "verifying"))

    def test_separate_processes_finish_every_ticket_of_one_project(self):
        for n in range(4):
            self.ticket(n)
        self.lanes(4)
        self.assertEqual([self.at(n)["state"] for n in range(4)], ["completed"] * 4)
        self.assertEqual([self.text(f"f{n}") for n in range(4)], ["two"] * 4)
        self.assertGreater(self.c.call("audit.verify", {})["count"], 0)

    def test_separate_processes_keep_to_the_tickets_of_a_day_together(self):
        """Each of them could start every ticket. What one has started counts for the others at once."""
        a = dict(project="docs", tickets="everything", limits=dict(day_tickets=2), expected=0)
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        time.sleep(1.1)  # Only what comes after the setting starts by itself.
        for n in range(4):
            self.ticket(n, yes=None)  # Nobody said yes to this one in particular.
        self.c.commit()
        self.lanes(2, more=20)
        states = sorted(self.at(n)["state"] for n in range(4))
        self.assertEqual(states, ["completed"] * 2 + ["submitted"] * 2)
        self.assertEqual(len({x["ticket"] for x in self.c.all("attempt")}), 2)
        self.assertEqual([work.blockers(self.c, self.at(n)) for n in range(4) if self.at(n)["state"] == "submitted"],
                         [["authorization", "start_day"]] * 2)

    def lanes(self, ends, more=0):
        self.c.unlock()
        lanes = [subprocess.Popen([sys.executable, "-B", "-c", LANE, str(ROOT / "engine"), op, str(ends), str(more)],
                                  env=dict(os.environ, MW_HOME=str(self.root / "home")), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                 for op in ("tick", "dispatch", "dispatch")]
        errors = [lane.communicate(timeout=180)[1] for lane in lanes]
        self.c.lock()
        self.assertEqual([lane.returncode for lane in lanes], [0, 0, 0], errors)


if __name__ == "__main__":
    unittest.main()
