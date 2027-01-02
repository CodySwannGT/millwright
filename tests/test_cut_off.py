"""Work that was cut off goes on by itself when that is safe, and says why when it is not. Agents run without their container."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_commission_inventory
from test_control import repo
import test_ticket_agent as shared
from test_ticket_agent import agents, core, work
from test_ticket_start import ticket_start

sys.path.insert(0, str(shared.Path(__file__).resolve().parents[1] / "engine"))
try:
    import cut_off
    import delivery
    import ticket_prepare
    import ticket_voice
    import worker_io
finally:
    sys.path.pop(0)

# The first start never ends by itself. The next one does the work.
SLOW = """import json, pathlib, sys, time
seen = pathlib.Path(sys.argv[1])
first = not seen.exists()
with seen.open("a") as f:
    f.write("x")
if first:
    time.sleep(120)
page = pathlib.Path("site/hours.html")
page.write_text(page.read_text() + "Saturday 9-13\\n")
print(json.dumps(dict(outcome="edited")))"""


class Case(shared.Case):
    def setUp(self):
        super().setUp()
        self.set()
        self.sync()
        self.agent()
        self.complete()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.enterContext(patch.object(agents, "qualified", lambda *_: True))
        self.c.commit()

    def tick(self, later=0):
        self.offset += later
        self.sync()
        self.c.call("tick", {})
        self.c.lock()
        return self.of("1")

    def starts(self):
        return self.started.read_text().count("x") if self.started.exists() else 0

    def cut(self, **fields):
        """A ticket as `recover` leaves it: its time was over while an agent worked on it."""
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        self.c.put("attempt", slot["id"], dict(slot, driver=1, automatic=True, **fields))
        work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", "stale_attempt")
        return self.of("1")

    def again(self, t):
        """What becomes of it at the next look."""
        cut_off.resume(self.c)
        return self.c.need("ticket", t["id"])


class Brief(worker_io.selectors.SelectSelector):
    """Looks at the clock often, as after waking up. The machine sleeps at the first wait in which nothing comes."""
    pause, slept = .1, False

    def select(self, timeout=None):
        ready = super().select(min(timeout, self.pause))
        Brief.slept = Brief.slept or not ready
        return ready


class Told(worker_io.selectors.SelectSelector):
    """Time passes only here, a second at most for each wait in which nothing comes. The machine sleeps at the end of the first.

    So nothing depends on how busy the machine is that runs this. One of these clocks stands still during sleep."""
    day, awake, nap = 1000.0, 0.0, 0

    def select(self, timeout=None):
        if not (ready := super().select(0)):
            step = min(timeout, 1)
            Told.day, Told.awake, Told.nap = Told.day + step + Told.nap, Told.awake + step, 0
        return ready


class Going(Case):
    def test_a_killed_process_costs_one_start_and_nobodys_time(self):
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", SLOW, str(self.started)], None)))
        home, ident, ticket = self.c.home, self.c.instance, self.of("1")["id"]
        self.c.close()
        child = os.fork()
        if not child:
            try:
                os.setsid()
                c = core.Context(home, ident, True)
                work.run(c, dict(ticket=ticket))
            finally:
                os._exit(1)
        until = time.monotonic() + 30
        while not self.starts() and time.monotonic() < until:
            time.sleep(.05)
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        self.c = core.Context(home, ident, True)
        slot, = self.c.all("attempt")
        self.assertEqual((slot["state"], slot["launching"], self.starts()), ("active", True, 1))
        self.assertLess(abs(time.monotonic_ns() - int((home / "pulse" / slot["id"]).read_text())), 60 * 10**9)
        t = self.tick()
        self.assertEqual((t["state"], self.starts(), t["tries"], work.counted(t)), ("completed", 2, 2, 2))
        first = self.c.need("attempt", slot["id"])
        self.assertEqual((first["reason"], first["launching"]), ("launch_reconcile", False))
        self.assertEqual(list((home / "pulse").iterdir()), [])

    def test_a_program_whose_time_was_over_ends_before_the_ticket_goes_on(self):
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", SLOW, str(self.started)], None)))
        home, ident, ticket = self.c.home, self.c.instance, self.of("1")["id"]
        self.c.close()
        child = os.fork()
        if not child:
            try:
                os.setsid()
                work.run(core.Context(home, ident, True), dict(ticket=ticket))
            finally:
                os._exit(1)
        self.addCleanup(lambda: child and os.killpg(child, signal.SIGKILL))
        until = time.monotonic() + 30
        while not self.starts() and time.monotonic() < until:
            time.sleep(.05)
        self.c = core.Context(home, ident, True)
        slot, = self.c.all("attempt")
        t = self.tick(5000)  # The machine has just woken up. The program has not noticed yet.
        self.assertEqual((t["state"], t["cause"], cut_off.why(self.c, t), self.starts()), ("suspended", "stale_attempt", None, 1))
        self.assertIn("its earlier run has to end first", work.explain(self.c, t)["next"])
        self.offset += 400
        self.assertFalse(ticket_voice._stopped(self.c, t))  # Nobody has to look.
        self.assertEqual(self.tick()["state"], "suspended")
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        child = None
        self.assertEqual((self.tick()["state"], self.starts()), ("completed", 2))
        self.assertEqual(list((home / "pulse").iterdir()), [])

    def test_it_does_not_wait_for_a_program_that_never_ends_or_is_not_its_own(self):
        t = self.cut()
        sign = self.c.home / "pulse" / t["last_attempt"]
        sign.parent.mkdir(exist_ok=True)
        for what, ago, later, state in (("it is still there", 0, 0, "suspended"), ("it hangs", 0, 3700, "ready"),
                                        ("another program has its number now", 60, 0, "ready")):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                sign.write_text(str(time.monotonic_ns() - ago * 10**9))
                self.offset += later
                self.c.recheck = float("inf")
                self.assertEqual(self.again(t)["state"], state)
                self.assertEqual(sign.exists(), state == "suspended")
                if state == "suspended":
                    self.assertLessEqual(self.c.recheck, cut_off.now() + cut_off.BEAT)  # Nothing else says when it has ended.
                    # Only work that was cut off goes on by itself. For any other, somebody is called at once.
                    self.assertEqual([cut_off.ending(self.c, dict(t, cause=cause)) for cause in (t["cause"], "checks_failed")], [True, False])
                self.offset -= later
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_an_older_draft_does_not_hide_that_the_newer_one_is_lost(self):
        real = worker_io.exchange

        def exchange(*a, **k):
            found = real(*a, **k)
            self.offset += 5000
            return found
        with patch.object(worker_io, "exchange", exchange):
            first = self.tick()
            self.assertEqual((first["state"], cut_off.why(self.c, first)), ("suspended", None))
            with patch.object(agents, "snapshot", side_effect=OSError(28, "No space left on device")):
                t = self.tick()
        self.assertEqual((t["state"], t["tries"], t["checkpoint"]), ("suspended", 2, first["checkpoint"]))
        self.assertIn("its draft could not be saved", work.explain(self.c, t)["next"])
        self.assertEqual((self.again(t)["state"], cut_off.why(self.c, t)), ("suspended", "draft_not_saved"))

    def test_a_laptop_that_slept_past_the_end(self):
        real, naps = worker_io.exchange, [5000]

        def exchange(*a, **k):
            found = real(*a, **k)
            self.offset += naps.pop() if naps else 0
            return found
        with patch.object(worker_io, "exchange", exchange):
            self.assertEqual(self.tick()["state"], "suspended")
            t = self.of("1")
            self.assertEqual((t["cause"], bool(t["checkpoint"]), cut_off.why(self.c, t)), ("stale_attempt", True, None))
            t = self.tick()
        self.assertEqual((t["state"], work.counted(t)), ("completed", 2))
        # Nobody worked while it slept, so the ticket and the day are not charged for it.
        slept = next(a for a in self.c.all("attempt") if a.get("reason") == "stale_attempt")
        self.assertLess(self.c.need("reservation", slept["id"])["debit"]["seconds"], 60)
        self.assertLess(work.worked(slept), 60)
        self.assertGreater(slept["ended"] - slept["started"], 4900)

    def test_an_agent_that_slept_is_cut_off_and_one_that_is_slow_is_not(self):
        quick = [sys.executable, "-c", "import time; time.sleep(30)"]
        # The last one had used up its time when the machine fell asleep. Its half a second is exact in both clocks.
        for jump, left, away, code in ((5000, 20, False, "stale_attempt"), (5000, 20, True, "worker_lost"),
                                       (0, 1, False, "agent_timeout"), (20, 15, False, "agent_timeout"), (5000, .5, False, "agent_timeout")):
            with self.subTest(code, jump=jump, left=left), patch.multiple(Told, day=1000.0, awake=0.0, nap=jump):
                budget = dict(expires=Told.day + left, remaining_seconds=left)
                with patch.object(worker_io.time, "time", lambda: Told.day), patch.object(worker_io.time, "monotonic", lambda: Told.awake), \
                        patch.object(worker_io.selectors, "DefaultSelector", Told), self.assertRaises(core.Error) as e:
                    worker_io.exchange(quick, None, dict(os.environ), ".", b"", budget, away=away)
                self.assertEqual(e.exception.code, code)

    def test_a_run_of_minutes_is_no_sleep_and_a_clock_set_back_gives_no_more_time(self):
        """Both clocks move at the first wait in which nothing comes: the time of day, and the one that stands still during sleep."""
        quick = [sys.executable, "-c", "import time; time.sleep(5)"]
        real, steady = time.time, time.monotonic
        for what, day, awake, until, left in (("it took its time", 40, 40, 35, 90), ("the clock was set back", -1000, 40, 35, 35)):
            with self.subTest(what), patch.object(Brief, "slept", False), \
                    patch.object(worker_io.selectors, "DefaultSelector", Brief):
                budget = dict(expires=real() + until, remaining_seconds=left)
                with patch.object(worker_io.time, "time", lambda: real() + day * Brief.slept), \
                        patch.object(worker_io.time, "monotonic", lambda: steady() + awake * Brief.slept), \
                        self.assertRaises(core.Error) as e:
                    worker_io.exchange(quick, None, dict(os.environ), ".", b"", budget)
                self.assertEqual(e.exception.code, "agent_timeout")

    def test_a_step_by_hand_leaves_no_sign_of_life_and_a_strangers_process_counts_as_running(self):
        t = self.of("1")
        self.assertEqual(work.run(self.c, dict(ticket=t["id"], until="commit"))["state"], "verifying")
        self.assertEqual(list((self.c.home / "pulse").iterdir()), [])
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertTrue(work.alive(1))

    def test_only_the_time_it_worked_is_charged(self):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        booked, limit = self.c.need("reservation", slot["id"]), slot["reserved_until"] - slot["started"]
        mine, gone, sign = os.getpid(), 1 << 30, self.c.home / "pulse" / slot["id"]
        for what, driver, began, seen, charged in (
                ("it slept", mine, 200, None, 200),
                ("it really took longer", mine, 2000, None, 2000),
                ("the machine was off", gone, -1000, 1300, 310),  # Its clock starts anew, so the last sign is the later one.
                ("only the process was killed", gone, 400, -100, 400),
                ("nobody noticed for hours", gone, 7000, -6000, limit),
                ("it left no sign, as in an older version", gone, 200, None, limit)):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                second, clock = 10**9, time.monotonic_ns()
                self.c.put("attempt", slot["id"], dict(slot, driver=driver, automatic=True))
                self.c.put("reservation", booked["id"], dict(booked, started_ns=clock - began * second))
                if seen is not None:
                    sign.parent.mkdir(exist_ok=True)
                    sign.write_text(str(clock + seen * second))
                self.offset += 9000
                work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", "stale_attempt")
                self.assertAlmostEqual(self.c.need("reservation", slot["id"])["debit"]["seconds"], charged, delta=5)
                self.assertAlmostEqual(work.worked(self.c.need("attempt", slot["id"])), charged, delta=5)
                self.assertFalse(sign.exists())
                self.offset -= 9000
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def cut_while_checked(self):
        class Killed(BaseException):
            pass
        with patch.object(delivery, "verify", side_effect=Killed), self.assertRaises(Killed):
            self.tick()
        self.c.lock()
        self.assertEqual(self.of("1")["state"], "verifying")
        self.offset += 5000
        return self.c.all("attempt")[0]

    def test_a_change_that_was_being_checked_needs_no_agent_again(self):
        slot = self.cut_while_checked()
        with patch.object(agents, "launch", side_effect=AssertionError("no agent is needed")):
            t = self.tick()
        self.assertEqual((t["state"], t["tries"], work.counted(t)), ("completed", 2, 1))
        self.assertEqual(self.c.need("attempt", slot["id"])["reason"], "stale_attempt")

    def test_an_agent_looks_again_when_the_ticket_or_a_rule_has_changed_meanwhile(self):
        slot = self.cut_while_checked()
        for change in (dict(intent={"opening-hours": 3}), dict(version=slot["version"] + 1)):
            with self.subTest(change):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("attempt", slot["id"], dict(slot, **change))
                work.recover(self.c)
                t = self.again(self.of("1"))
                self.assertEqual((t["state"], bool(t["checkpoint"]), t.get("drafted")), ("ready", True, None))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        work.recover(self.c)
        self.assertTrue(self.again(self.of("1"))["drafted"])


class Overtaken(Case):
    """What the work must keep to is changed while an agent works on it, or while its work is checked."""
    def setUp(self):
        super().setUp()
        self.decide(1)

    def decide(self, value):
        q = self.c.call("decision.ask", dict(
            project="docs", tickets=[self.of("1")["id"]], rule="hours", scope="docs", audience=["owner"], fields=["until"],
            question="Until when?", options=[1, 2], recommendation="1", evidence=["terms"]))
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer={"until": value}, rationale="So it is"))

    def read_again(self):
        root = self.c.home / "source"
        (root / "news.html").write_text("Closed in May\n")
        for command in (["add", "-A"], ["-c", "user.name=a", "-c", "user.email=a@example.invalid", "commit", "-qm", "News"]):
            subprocess.run(["git", "-C", str(root), *command], check=True)
        self.c.call("project.refresh", dict(project="docs", expected=self.c.need("project", "docs")["rev"]))

    def during(self, module, name, change):
        """Change something at the first call of this step."""
        real, todo = getattr(module, name), [change]

        def step(*a, **k):
            result = real(*a, **k) if module is worker_io else None
            if todo:
                self.c.lock()
                todo.pop()()
                self.c.unlock()
                if module is delivery:
                    self.c.lock()
            return result if module is worker_io else real(*a, **k)
        return patch.object(module, name, step)

    def goes_on(self, module, name, change, why, **launch):
        with self.during(module, name, change):
            stopped = self.tick()
        self.assertEqual((stopped["state"], stopped["cause"], bool(stopped["checkpoint"])), ("suspended", why, True))
        self.assertIsNone(cut_off.why(self.c, stopped))
        with patch.object(agents, "launch", wraps=agents.launch) as launched:
            t = self.tick()
        self.assertEqual((t["state"], launched.call_count), ("completed", 1 if name == "exchange" or why == "stale_intent" else 0), t["cause"])
        return t

    def test_a_renewed_agent(self):
        self.goes_on(worker_io, "exchange", lambda: self.agent(expires=core.now() + 10**7), "profile_changed")

    def test_a_project_that_was_read_again(self):
        self.goes_on(worker_io, "exchange", self.read_again, "stale_policy")

    def test_a_rule_that_was_decided_anew(self):
        self.goes_on(worker_io, "exchange", lambda: self.decide(2), "stale_intent")

    def test_finished_work_is_only_checked_again_also_on_newer_source(self):
        t = self.goes_on(delivery, "verify", self.read_again, "stale_policy")
        self.assertEqual(work.counted(t), 1)

    def take_in(self):
        root = self.c.home / "prices"
        repo(root, {"list.html": "Bread 3\n"})
        asked = dict(project="docs", expected=self.c.need("project", "docs")["rev"], name="prices", path=str(root))
        shown = self.c.call("project.extend", asked)
        self.assertEqual((shown["tickets"], shown["by_hand"]), ([self.of("1")["id"]], []))
        self.c.call("project.extend", dict(asked, approve=shown["approve"]))

    def test_a_project_that_took_in_another_repository(self):
        scope = self.of("1")["scope"]
        t = self.goes_on(worker_io, "exchange", self.take_in, "stale_policy")
        first, last = (self.c.need("workspace", a["id"]) for a in self.c.all("attempt") if a["ticket"] == t["id"])
        self.assertEqual((set(first["paths"]), set(last["paths"])), ({"site"}, {"site", "prices"}))
        self.assertEqual(t["scope"], scope)
        sent = self.c.need("release", t["release"])["manifest"]
        self.assertEqual((set(sent["pins"]), sent["reconciliation"]["material"]), ({"site", "prices"}, ["site/hours.html"]))

    def test_finished_work_is_only_checked_again_when_the_project_took_in_another_repository(self):
        t = self.goes_on(delivery, "verify", self.take_in, "stale_policy")
        self.assertEqual(work.counted(t), 1)

    def test_an_agent_looks_at_finished_work_again_when_a_rule_has_changed(self):
        self.goes_on(delivery, "verify", lambda: self.decide(2), "stale_intent")

    def forbidden(self, change, blocker):
        with self.during(worker_io, "exchange", change):
            stopped = self.tick()
        self.assertIn(stopped["cause"], cut_off.CUT)
        t = self.tick()
        self.assertEqual((t["state"], t["tries"]), ("ready", stopped["tries"]))
        self.assertIn(blocker, " ".join(work.blockers(self.c, t)))

    def test_an_agent_that_may_no_longer_work_is_not_started(self):
        self.forbidden(lambda: self.agent(enabled=False), "no_agent")

    def test_a_rule_that_was_withdrawn_is_asked_for_first(self):
        def withdraw():
            rule = self.c.need("decision", "hours")
            self.c.call("decision.revise", dict(rule="hours", expected=rule["rev"], answer=rule["answer"], withdraw=True, rationale="No longer"))
        self.forbidden(withdraw, "decision:hours")


class Waiting(Case):
    def test_what_is_not_certain_waits_for_a_person_and_says_why(self):
        t = self.cut()
        last = self.c.need("attempt", t["last_attempt"])
        self.c.put("candidate", "c1", dict(ticket=t["id"]))
        for code, kind, key, value in (
                ("may_have_landed", "ticket", t["id"], dict(t, review_target=dict(number=1))),
                ("may_have_landed", "ticket", t["id"], dict(t, review_submission=dict(publication="p"))),
                ("may_have_landed", "pr", "landing", dict(project="docs", state="landing")),
                ("done_by_hand", "attempt", last["id"], dict(last, automatic=False)),
                ("draft_not_saved", "workspace", last["id"], dict(ticket=t["id"])),
                ("long_ago", "attempt", last["id"], dict(last, ended=last["ended"] - 8 * 86400)),
                ("too_often", "ticket", t["id"], dict(t, tries=4))):
            with self.subTest(code, kind=kind):
                self.c.db.execute("SAVEPOINT one")
                if kind == "pr":
                    self.c.put("ticket", t["id"], dict(t, candidate=key))
                self.c.put(kind, key, value)
                now = self.again(t)
                self.assertEqual((now["state"], cut_off.why(self.c, now)), ("suspended", code))
                self.assertIn(cut_off.MEANING[code], work.explain(self.c, now)["next"])
                self.assertIn(cut_off.MEANING[code], ticket_voice._text(self.c, dict(now, state="suspended"), [], [])[0]) if ticket_voice._stopped(self.c, now) else None
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        self.offset += 6 * 86400  # The factory may have been paused for some days.
        self.assertEqual(self.again(t)["state"], "ready")

    def test_another_machine_that_never_came_back_and_a_cost_nobody_knows(self):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        booked = self.c.need("reservation", slot["id"])
        self.c.put("worker", "far", dict(self.c.need("worker", "local")))
        self.c.put("attempt", slot["id"], dict(slot, worker="far"))
        self.c.put("reservation", booked["id"], dict(booked, metered=True, limits=dict(booked["limits"], cash=3), debit=dict(booked["debit"], cash=3)))
        self.offset += 9000
        recovered, = work.recover(self.c)
        booked = self.c.need("reservation", slot["id"])
        self.assertEqual((recovered["cause"], booked["debit"]["cash"]), ("stale_attempt", 3))
        self.assertAlmostEqual(booked["debit"]["seconds"], slot["reserved_until"] - slot["started"], delta=5)
        self.assertEqual(self.again(recovered)["state"], "ready")
        # What comes back from there afterwards is turned away.
        with self.assertRaises(core.Error) as e:
            work.current(self.c, t["id"])
        self.assertEqual(e.exception.code, "missing")

    def test_after_three_cuts_it_says_so_until_somebody_changes_it(self):
        for n in range(3):
            t = self.cut()
            self.assertEqual(self.again(t)["state"], "suspended" if n == 2 else "ready")
        self.assertEqual((work.counted(t), cut_off.why(self.c, t)), (3, "too_often"))
        self.offset += 400
        self.assertIn("it was cut off too often", ticket_voice._text(self.c, t, [], [])[0])
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(max_attempts=8)))
        self.sync()
        self.assertEqual(self.again(self.cut())["state"], "ready")

    def test_other_reasons_and_other_kinds_of_work_keep_their_own_rules(self):
        t = self.cut()
        for changes in (dict(cause="checks_failed"), dict(role="foreman"), dict(role="evaluation"), dict(experiment="e"), dict(state="repair")):
            with self.subTest(changes):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("ticket", t["id"], dict(t, **changes))
                self.assertEqual(self.again(t)["state"], changes.get("state", "suspended"))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        # The filling in of a ticket is tried again later, and has not failed for good.
        self.c.put("ticket_fill", t["id"], dict(key="k", state="queued", runs=1))
        ticket_prepare._failed(self.c, dict(prepares=t["id"], key="k"), "stale_attempt")
        self.assertIsNone(self.c.need("ticket_fill", t["id"])["key"])
        for why in ("stale_policy", "profile_changed"):  # Nor does it count as a try when something around it was changed.
            row = self.c.put("ticket_fill", t["id"], dict(self.c.need("ticket_fill", t["id"]), key="k", state="queued", runs=1))
            ticket_prepare._failed(self.c, dict(prepares=t["id"], key="k"), why)
            self.assertEqual((self.c.need("ticket_fill", t["id"])["key"], self.c.need("ticket_fill", t["id"])["runs"]), (None, 0), row)
        # Somebody put it on hold in the meantime. It goes back in line and does not start.
        self.c.put("ticket", t["id"], dict(t, hold="later"))
        self.assertIn("held", work.blockers(self.c, self.again(t)))


class Probe(test_commission_inventory.CommissionInventory):
    def test_a_test_of_the_machine_does_not_go_on(self):
        _, t, last = self.lost()
        self.c.put("attempt", last["id"], dict(last, automatic=True))
        self.assertIsNone(cut_off.why(self.c, t))  # Only its being a test of the machine speaks against it.
        cut_off.resume(self.c)
        self.assertEqual(self.c.need("ticket", t["id"])["state"], "suspended")


def load_tests(loader, *_):
    own = [case(name) for case in (Going, Overtaken, Waiting) for name in vars(case) if name.startswith("test_")]
    return unittest.TestSuite([*own, Probe("test_a_test_of_the_machine_does_not_go_on")])


if __name__ == "__main__":
    unittest.main()
