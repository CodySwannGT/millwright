"""One ticket with an error that nobody expected stops alone. The other projects go on in the same pass."""
import errno
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git, patch as diff, repo

sys.path.insert(0, str(ROOT / "engine"))
import core
from core import Context, Error
import agent_limit
import cut_off
import delivery
import delivery_rollout
import faults
import ops_health
import signals
import ticket_start
import work

PRIVATE = "the name of a customer"


class Case(unittest.TestCase):
    """Two projects, each with one page."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        for name in ("one", "two"):
            repo(self.root / name, {"page": "old\n"})
            c.call("project.adopt", dict(id=name, repos={"web": str(self.root / name)}, policy=dict(static_only=True)))
        c.put("worker", "local", dict(c.need("worker", "local"), slots=2))
        c.put("system", "instance", dict(c.need("system", "instance"), slots=2))
        self.enterContext(patch("agents.qualified"))
        self.enterContext(patch("metric_events.host_sample", return_value={"host.load": 0}))
        ended = subprocess.Popen(["true"])
        ended.wait()
        self.gone = ended.pid

    def ticket(self, project):
        self.c.call("ticket.submit", dict(
            id=project + "-1", project=project, title="Change the page", authorized=True, scope=["web/page"], acceptance=["page"],
            verification=dict(page=dict(path="web/page", equals="new\n")), edits=[dict(web=diff("page", "old\n", "new\n"))] * 4))

    def lose(self, project):
        """The process of this ticket ended while its finished work was being checked."""
        self.ticket(project)
        self.c.call("run", dict(ticket=project + "-1", until="commit"))
        x = self.c.need("attempt", self.t(project)["attempt"])
        self.c.put("attempt", x["id"], dict(x, automatic=True, driver=self.gone))
        self.c.commit()

    def t(self, project):
        return self.c.need("ticket", project + "-1")

    def failing(self, module, name, error, of=lambda a: a["id"] == "one" or a.get("project") == "one", times=99):
        """This function fails for the first project, as often as `times` says."""
        real, left = getattr(module, name), [error] * times

        def step(*args, **fields):
            if left and any(isinstance(a, dict) and "id" in a and of(a) for a in args):
                raise left.pop()
            return real(*args, **fields)
        return patch.object(module, name, step)

    def states(self):
        return [self.t(name)["state"] for name in ("one", "two")]


class Recovery(Case):
    def setUp(self):
        super().setUp()
        for name in ("one", "two"):
            self.lose(name)

    def recover(self, later=0, how=work.recover):
        """As the service does it: each pass is a process of its own, and the one before has ended. For a ticket that rests,
        `later` seconds have passed since then."""
        for x in self.c.all("attempt"):
            if x["state"] == "active":
                gone = dict(driver=self.gone) if x["driver"] == os.getpid() else {}
                past = {}
                if x.get("faults", {}).get("again"):
                    past = {k: x[k] - later for k in ("started", "expires", "reserved_until", "waiting")}
                    past.update(waits=[[a - later, b - later] for a, b in x.get("waits", [])],
                                faults=dict(x["faults"], again=x["faults"]["again"] - later))
                self.c.put("attempt", x["id"], dict(x, **gone, **past))
        return how(self.c)

    def x(self, project="one"):
        return self.c.need("attempt", self.t(project)["attempt"])

    def test_the_other_project_goes_on_in_the_same_pass(self):
        with self.failing(delivery, "reconcile", KeyError(PRIVATE)):
            self.recover()
            self.assertEqual(self.states(), ["verifying", "completed"])
            # It is tried again after 1, 5 and 30 minutes, and not before.
            for n, pause in enumerate((60, 300, 1800), 1):
                self.assertEqual(self.x()["faults"]["times"], n)
                self.assertAlmostEqual(self.x()["faults"]["again"] - faults.now(), pause, delta=5)
                self.assertEqual(self.recover(pause - 10), [])
                self.assertEqual(self.x()["faults"]["times"], n)
                found = self.recover(10)
                self.assertEqual(bool(found), n == 3)
            stopped, = found
            self.assertEqual((stopped["id"], stopped["state"], stopped["cause"], bool(stopped["checkpoint"])),
                             ("one-1", "suspended", "unexpected_error", True))
            # It is not tried on every pass from then on.
            self.assertEqual(self.recover(), [])
        row, = self.c.all("fault")
        self.assertEqual((row["kind"], row["of"], row["reason"]), ("ticket", "one-1", "KeyError"))
        self.assertRegex(row["at"], r"^\w+\.py:\d+$")
        # Its text stays out of everything that is kept.
        self.assertFalse(self.c.db.execute("select count(*) from events where data like ?", (f"%{PRIVATE}%",)).fetchone()[0])
        self.assertEqual(git(self.root / "home/repos/one/web.git", "show", "main:page"), "old")

    def test_a_trouble_of_half_an_hour_passes(self):
        """It needs nobody, and the pauses use up neither the time of the run nor its budget."""
        end = self.x()["reserved_until"]
        with self.failing(delivery, "reconcile", subprocess.TimeoutExpired("git", 1), times=3):
            for later in (0, 60, 300):
                self.recover(later)
                self.assertEqual(self.states(), ["verifying", "completed"])
            self.assertLess(end, faults.now() + 1800)
            self.recover(1800)
        self.assertEqual(self.states(), ["completed", "completed"])
        x = self.c.need("attempt", self.t("one")["last_attempt"])
        self.assertGreaterEqual(sum(b - a for a, b in x["waits"]), 60 + 300 + 1800)
        self.assertLess(work.worked(x), 300)

    def test_during_a_pause_its_place_is_free(self):
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), slots=1))
        self.c.put("worker", "local", dict(self.c.need("worker", "local"), slots=1))
        self.c.call("ticket.submit", dict(
            id="two-2", project="two", title="Change it again", authorized=True, scope=["web/page"], acceptance=["page"],
            verification=dict(page=dict(path="web/page", equals="newer\n")), edits=[dict(web=diff("page", "new\n", "newer\n"))] * 4))
        full = lambda: "capacity" in work.blockers(self.c, self.c.need("ticket", "two-2"))
        self.assertTrue(full())
        with self.failing(delivery, "reconcile", KeyError("x")):
            self.recover()
        self.recover()
        self.assertEqual(work.blockers(self.c, self.c.need("ticket", "two-2")), [])
        self.assertFalse(work._lost(self.c))  # Nothing to start a process for.
        shown = lambda: self.c.call("explain", dict(ticket="one-1"))["waits_until"]
        self.assertEqual(shown(), self.x()["faults"]["again"])
        self.recover(60, lambda c: work.recover(c, drive=False))
        self.assertEqual((work._lost(self.c), shown()), (True, None))

    def test_after_a_pause_it_waits_for_a_place_like_any_other_ticket(self):
        """However long that takes, and also when somebody asks. Nothing runs beyond the places."""
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), slots=1))
        x = self.x("two")
        self.c.put("attempt", x["id"], dict(x, driver=os.getppid()))  # Its process works on and has the only place.
        with self.failing(delivery, "reconcile", KeyError("x"), times=1):
            self.recover()
        end = lambda: work.ends(self.x(), work.now()) - work.now()
        left, seen = end(), self.x()["faults"]
        for later, how in ((60, work.recover), (86400, work.recover), (0, lambda c: work.recover(c, early=True))):
            self.assertEqual(self.recover(later, how), [])
            self.assertEqual((self.states(), self.x()["faults"]["times"]), (["verifying", "verifying"], 1))
            self.assertFalse(work._lost(self.c))  # The service starts no process for it either.
            self.assertAlmostEqual(end(), left, delta=5)
        self.assertLess(self.x()["faults"]["again"], seen["again"])
        # Another ticket cannot have the place that it takes now.
        self.c.put("attempt", x["id"], dict(self.x("two"), driver=self.gone, state="suspended"))
        self.assertTrue(work._lost(self.c))
        taken = []
        real = delivery.reconcile
        with patch.object(delivery, "reconcile", lambda *a, **k: taken.append(work.placement(
                self.c, self.c.need("project", "two"), self.t("two"))[0]) or real(*a, **k)):
            self.recover()
        self.assertEqual((self.t("one")["state"], "capacity" in taken[0]), ("completed", True))

    def resting(self):
        """One place, and the only ticket that needs it is in its pause. Returns whether another one could have the place."""
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), slots=1))
        self.c.put("attempt", self.x("two")["id"], dict(self.x("two"), state="suspended"))
        with self.failing(delivery, "reconcile", KeyError("x"), times=1):
            self.recover()
        self.assertEqual(self.x()["driver"], self.gone)  # This process works on, but no longer on this ticket.
        free = lambda: "capacity" not in work.placement(self.c, self.c.need("project", "two"), self.t("two"))[0]
        self.assertTrue(free())
        return free

    def test_going_on_with_it_by_hand_takes_a_place_too(self):
        free, x, seen, real = self.resting(), self.x(), [], delivery.reconcile
        on = lambda: self.c.call("run", {"ticket": "one-1", "continue": x["fence"]})
        other = self.x("two")
        self.c.put("attempt", other["id"], dict(other, state="active", driver=os.getppid()))
        with self.assertRaises(Error) as found:
            on()
        self.assertEqual((found.exception.code, self.x()), ("capacity", x))
        self.c.put("attempt", other["id"], other)
        with patch.object(delivery, "reconcile", lambda *a, **k: seen.append((free(), self.x()["faults"]["again"])) or real(*a, **k)):
            on()
        self.assertEqual((seen[0], self.t("one")["state"]), ((False, None), "completed"))

    def at_limit(self):
        """The allowance of its agent is used up, which keeps every new session from starting."""
        p = self.c.need("profile", self.x()["route"]["profile"])
        self.c.put("agent_limit", p["id"], dict(revision=p["rev"], since=work.now(), times=0, until=work.now() + 3000))
        self.assertEqual(work.placement(self.c, self.c.need("project", "one"), self.t("one"))[0], ["agent_limit"])

    def test_it_goes_on_although_the_agent_is_at_its_limit(self):
        """Only its check is left, and that needs no agent."""
        with self.failing(delivery, "reconcile", KeyError("x"), times=1):
            self.recover()
        self.at_limit()
        self.recover(60)
        self.assertEqual(self.t("one")["state"], "completed")

    def test_going_on_by_hand_does_not_wait_for_the_agent_either(self):
        self.resting()
        self.at_limit()
        self.c.call("run", {"ticket": "one-1", "continue": self.x()["fence"]})
        self.assertEqual(self.t("one")["state"], "completed")

    def test_one_that_an_older_version_goes_on_with_has_a_place(self):
        """That version knows no pause. It goes on at once and leaves the mark, and it may still do so after the next update."""
        free, x = self.resting(), self.x()
        for again in (x["faults"]["again"], 1):  # The pause may be over by then, or not.
            with self.subTest(again):
                self.c.put("attempt", x["id"], dict(x, driver=os.getppid(), faults=dict(x["faults"], again=again)))
                self.assertFalse(free())
                self.assertEqual(work.recover(self.c, early=True), [])
                self.assertEqual(self.x()["driver"], os.getppid())
                self.assertIsNone(self.c.call("explain", dict(ticket="one-1"))["waits_until"])
        # When that process ends too, it waits for a place like before.
        self.c.put("attempt", x["id"], dict(self.x(), driver=self.gone))
        self.assertTrue(free())
        self.recover()
        self.assertEqual(self.t("one")["state"], "completed")

    def test_another_process_may_have_taken_it_up_meanwhile(self):
        """Going on with one ticket takes long, and the list of this pass is old by then."""
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), slots=3))
        self.c.put("worker", "local", dict(self.c.need("worker", "local"), slots=3))
        x = self.x()
        self.c.put("attempt", x["id"], dict(x, faults=dict(state="verifying", times=1, again=1), waiting=1))
        first, real = [], work.settle

        def settle(c, key, drive):
            if not first:
                first.append(key)
                for id in {self.x()["id"], self.x("two")["id"]} - {key}:
                    other = c.need("attempt", id)
                    c.put("attempt", id, dict(other, driver=os.getppid(), **({"faults": dict(other["faults"], again=None)} if "faults" in other else {})))
                return []
            return real(c, key, drive)
        with patch.object(work, "settle", settle), patch.object(self.c, "all", lambda kind, real=self.c.all: sorted(
                real(kind), key=lambda r: "faults" in r) if kind == "attempt" else real(kind)):
            work.recover(self.c)
        self.assertEqual((self.x()["state"], self.x()["driver"], self.x()["faults"]["again"]), ("active", os.getppid(), None))
        self.assertEqual(self.c.all("fault"), [])

    def test_the_service_starts_another_ticket_during_a_pause(self):
        repo(self.root / "three", {"page": "old\n"})
        self.c.call("project.adopt", dict(id="three", repos={"web": str(self.root / "three")}, policy=dict(static_only=True)))
        self.c.put("attempt", self.x("two")["id"], dict(self.x("two"), driver=os.getppid()))  # Its process works on.
        with self.failing(delivery, "reconcile", KeyError("x")):
            self.recover()
        self.ticket("three")
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.c.poll = 5
        with patch.object(work, "recover"):
            self.assertEqual(self.c.call("tick", {}), dict(state="working", start=True))
            x = self.x()
            self.c.put("attempt", x["id"], dict(x, driver=os.getppid(), faults=dict(x["faults"], again=None)))
            self.assertEqual(self.c.call("tick", {})["start"], False)

    def test_a_changed_rule_ends_it_also_during_a_pause(self):
        with self.failing(delivery, "reconcile", KeyError("x"), times=1):
            self.recover()
        p = self.c.need("project", "one")
        self.c.call("project.policy", dict(project="one", expected=p["rev"], policy=p["policy"]))
        self.recover()
        self.assertEqual((self.t("one")["state"], self.t("one")["cause"]), ("suspended", "stale_policy"))

    def test_a_trouble_while_it_rests_is_not_counted(self):
        """Each pass still asks whether anything ends it. Even where that is what fails, the pause stays as it is."""
        with patch.object(
                work, "current", lambda c, t, *a, real=work.current, **k: {}["x"] if t == "one-1" else real(c, t, *a, **k)):
            began = work.now() - 50  # It waited already for its turn. That is one wait, not two.
            self.c.put("attempt", self.x()["id"], dict(self.x(), waiting=began))
            self.recover()
            seen = self.x()["faults"]
            self.recover()
            self.assertEqual((self.x()["faults"], self.x()["waiting"]), (seen, began))

    def test_somebody_who_asks_gets_a_try_at_once(self):
        asks = lambda c: c.call("recover", {})
        with self.failing(delivery, "reconcile", KeyError("x"), times=2):
            self.recover()
            self.recover(how=asks)
            self.assertEqual((self.states()[0], self.x()["faults"]["times"]), ("verifying", 2))
            self.recover(how=asks)
        self.assertEqual(self.states(), ["completed", "completed"])

    def test_a_ticket_that_got_further_is_counted_anew(self):
        x = dict(state="active", faults=dict(state="verifying", times=3, again=0))
        self.assertEqual([faults.pause(x, state)["times"] for state in ("verifying", "integrating")], [4, 1])
        self.assertEqual(faults.pause({}, "verifying")["times"], 1)

    def test_what_concerns_the_whole_factory_stops_everything(self):
        for error in (sqlite3.OperationalError("locked"), OSError(errno.ENOSPC, "full"), MemoryError()):
            with self.subTest(error), self.failing(delivery, "reconcile", error), self.assertRaises(type(error)):
                self.recover()
            self.c.db.rollback()
            self.c.lock()
            self.assertEqual((self.t("one")["state"], self.c.all("fault")), ("verifying", []))

    def test_a_home_that_is_gone_stops_everything(self):
        """Whatever the error then says. Otherwise every ticket would stop by itself and wait for a person."""
        away = self.root / "away"
        for lost in (self.root / "home", self.root / "home/repos"):
            for error in (FileNotFoundError(errno.ENOENT, "gone"), Error("git_failed")):
                def gone(c, *args):
                    lost.rename(away)
                    if lost.name == "repos":
                        lost.symlink_to(self.root / "nowhere")  # A disk of its own that is not there.
                    raise error
                with self.subTest(lost=lost.name, error=error), patch.object(work, "current", gone):
                    with self.assertRaises(type(error)):
                        self.recover()
                lost.unlink(missing_ok=True)
                away.rename(lost)
                self.c.db.rollback()
                self.c.lock()
                self.assertEqual((self.states(), self.c.all("fault")), (["verifying", "verifying"], []))

    def test_a_controller_that_was_replaced_writes_nothing_more(self):
        """Also where it first looks at the ticket, and not only while it goes on with it."""
        with patch.object(work, "current", side_effect=Error("WRITER_FENCED")), self.assertRaisesRegex(Error, "WRITER_FENCED"):
            self.recover()
        self.assertEqual(self.states(), ["verifying", "verifying"])
        with patch.object(work, "run", side_effect=Error("WRITER_DRIFT")), self.assertRaisesRegex(Error, "WRITER_DRIFT"):
            self.recover()
        self.assertEqual(self.c.all("fault"), [])

    def test_a_full_disk_while_the_draft_is_read_stops_everything(self):
        self.c.put("attempt", self.x()["id"], dict(self.x(), expires=0))
        with patch.object(__import__("agents"), "snapshot", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
            self.recover()
        self.c.db.rollback()
        self.c.lock()
        self.recover()
        self.assertEqual((self.t("one")["cause"], bool(self.t("one")["checkpoint"])), ("stale_attempt", True))

    def test_ending_the_checks_of_one_does_not_keep_the_other(self):
        """Of several lost ones, every check is ended first."""
        real, first = work.checking, [[dict(ticket="one-1"), dict(ticket="two-1")]]
        with patch.object(work, "checking", lambda *a: first.pop() if first else real(*a)), self.failing(
                work, "interrupt_check", KeyError(PRIVATE), times=1):
            self.recover()
        self.assertEqual(self.states(), ["completed", "completed"])
        self.assertEqual([r["of"] for r in self.c.all("fault")], ["one-1"])

    def test_a_ticket_whose_process_lives_is_left_to_it(self):
        x = self.c.need("attempt", self.t("one")["attempt"])
        self.c.put("attempt", x["id"], dict(x, driver=os.getppid()))
        with patch.object(
                work, "current", lambda c, t, *a, real=work.current, **k: {}["x"] if t == "one-1" else real(c, t, *a, **k)):
            for _ in range(5):
                self.recover()
        self.assertEqual(self.states(), ["verifying", "completed"])
        self.assertEqual((self.x()["id"], "faults" in self.x()), (x["id"], False))

    def test_a_draft_that_cannot_be_read_does_not_keep_the_ticket_from_stopping(self):
        with self.failing(delivery, "reconcile", KeyError(PRIVATE)), patch.object(
                __import__("agents"), "snapshot", side_effect=UnicodeDecodeError("utf-8", b"x", 0, 1, "no")):
            for later in (0, *faults.PAUSES):
                self.recover(later)
        self.assertEqual((self.t("one")["state"], self.t("one")["cause"]), ("suspended", "unexpected_error"))


class Called(Case):
    def test_an_answer_reaches_its_ticket_past_one_that_fails(self):
        for name in ("one", "two"):
            self.ticket(name)
            self.c.put("ticket", name + "-1", dict(self.t(name), state="waiting", wait=dict(key=name)))
        self.c.put("ticket", "one-1", {k: v for k, v in self.t("one").items() if k != "wait"})
        self.c.put("callback", core.digest(dict(key="two")), dict(result="success"))
        self.c.call("recover", {})
        self.assertEqual(self.states(), ["waiting", "ready"])


class Pass(Case):
    def tick(self):
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        return self.c.call("tick", {})

    def alerts(self, later=0):
        with patch.object(ops_health, "now", lambda at=ops_health.now() + later: at):
            return [a for a in self.c.call("health", {})["alerts"] if a[0] == "unexpected_error"]

    def test_the_queue_goes_on_without_a_ticket_that_cannot_be_judged(self):
        for name in ("one", "two"):
            self.ticket(name)
        with patch.object(work, "blockers", lambda c, t, *a, real=work.blockers, **k: {}["x"] if t["project"] == "one" else real(c, t, *a, **k)):
            self.tick()
            self.assertEqual(self.states(), ["submitted", "completed"])
            self.assertEqual(self.c.call("dispatch", {})["state"], "idle")
            # The same fault is written down once, not on every pass.
            self.assertEqual(self.c.need("fault", "ticket:one-1")["rev"], 1)
            alert, = self.alerts()
            self.assertEqual(alert[:4], ["unexpected_error", "ticket", "one-1", "KeyError"])
            self.assertRegex(alert[4], r"^work\.py:\d+$")
        self.assertEqual(self.alerts(faults.FRESH + 1), [])
        self.tick()
        self.assertEqual(self.states(), ["completed", "completed"])

    def test_dispatch_takes_the_next_ticket(self):
        for name in ("one", "two"):
            self.ticket(name)
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        with patch.object(work, "blockers", lambda c, t, *a, real=work.blockers, **k: {}["x"] if t["project"] == "one" else real(c, t, *a, **k)):
            with patch("assurance.schedule", side_effect=KeyError("x"), __module__="assurance", __name__="schedule") as checks:
                self.assertEqual(self.c.call("dispatch", {})["ticket"], "two-1")
            checks.assert_called()

    def test_every_loop_over_tickets_goes_on_after_one_that_fails(self):
        for name in ("one", "two"):
            self.ticket(name)
        for module, loop, asks, state, cause in (
                (cut_off, "resume", "why", "suspended", "stale_policy"), (agent_limit, "resume", "asked", "suspended", "quota"),
                (ticket_start, "resume", "text", "suspended", "ineligible"), (ticket_start, "fill", "active", "submitted", None)):
            with self.subTest(module.__name__ + "." + loop):
                for name in ("one", "two"):
                    t = self.c.need("ticket", name + "-1")
                    self.c.put("ticket", t["id"], dict(t, state=state, cause=cause, scope=[], authorized=False))
                    p = self.c.need("project", name)
                    self.c.put("project", name, dict(p, policy=dict(p["policy"], review=dict(bindings=["x"]))))
                asked = []

                def fails(*args):
                    asked.append(next(a for a in reversed(args) if not isinstance(a, Context)))
                    return {}["x"]
                with patch.object(module, asks, fails):
                    getattr(module, loop)(self.c)
                self.assertEqual(len(asked), 2)

    def test_every_connection_and_release_gets_its_turn(self):
        for name in ("a", "b"):
            self.c.put("route", name, dict(enabled=True, interval=1, actions=["sync"], provider="linear", project="one"))
        with patch.object(signals, "sync", side_effect=KeyError("x")) as asked:
            signals.poll(self.c)
        self.assertEqual(asked.call_count, 2)
        for name in ("a", "b"):
            self.c.put("release", name, dict(restoring=True, state="paused", manifest=dict(rollout=dict(post_deploy=["x"])), flag=dict(expires=0)))
        with patch.object(delivery_rollout, "watching", return_value=["gone", "a", "b"]):
            with patch.object(delivery, "rollback", side_effect=KeyError("x")) as asked:
                delivery.expire_flags(self.c)
            self.assertEqual(asked.call_count, 2)
            for name in ("a", "b"):
                self.c.put("release", name, dict(self.c.need("release", name), restoring=False))
            with patch.object(delivery_rollout, "run", side_effect=KeyError("x")) as asked:
                delivery_rollout.schedule(self.c)
            self.assertEqual(asked.call_count, 2)
        self.assertEqual({r["id"] for r in self.c.all("fault")}, {"route:a", "route:b", "release:gone", "release:a", "release:b"})

    def test_a_step_that_fails_leaves_the_other_steps_and_the_work(self):
        steps = ("readiness.schedule", "guardrail_look.schedule", "host_settings.schedule", "ticket_prepare.schedule", "ticket_voice.schedule",
                 "assurance.schedule", "knowledge.renew", "improvement.due", "economy.maintain", "economy_trials.reconcile_parents")
        for step in steps:
            __import__(step.partition(".")[0])
        broken = {step: self.enterContext(patch(step, side_effect=KeyError("x"))) for step in steps}
        for step, fake in broken.items():
            fake.__module__, _, fake.__name__ = step.partition(".")
        self.assertEqual(self.tick()["state"], "idle")
        self.assertEqual({r["of"] for r in self.c.all("fault")}, set(steps))
        self.ticket("two")
        self.assertEqual(self.tick()["state"], "completed")

    def test_without_a_worker_the_reason_stays_that_there_is_none(self):
        with patch("agents.qualified", side_effect=Error("worker_unqualified")), patch("assurance.schedule", side_effect=KeyError("x")) as checks:
            with self.assertRaisesRegex(Error, "worker_unqualified"):
                self.tick()
        checks.assert_called()

    def test_a_decision_that_cannot_be_matched_stays_with_its_project(self):
        for name in ("one", "two"):
            p = self.c.need("project", name)
            self.c.put("project", name, dict(p, policy=dict(p["policy"], intent={name: {}})))
            self.c.put("decision", name, dict(project=name, withdrawn=True, effective=1))
        with patch("intent.reconcile", side_effect=KeyError("x")) as asked:
            self.tick()
        self.assertEqual({a.args[1]["id"] for a in asked.call_args_list}, {"one", "two"})


class Undone(Case):
    def put(self, n):
        self.c.put("note", str(n), dict(n=n))

    def kept(self):
        return [r["n"] for r in self.c.all("note")]

    def test_only_what_the_failed_piece_had_not_saved_is_undone(self):
        self.put(1)
        with faults.apart(self.c, "ticket", "T") as failed:
            self.put(2)
            raise KeyError("x")
        self.assertEqual((self.kept(), failed), ([1], ["KeyError"]))
        with faults.apart(self.c, "ticket", "T") as failed:
            self.put(3)
            self.c.commit()
            self.put(4)
            raise Error("busy")
        self.assertEqual((self.kept(), failed), ([1, 3], ["busy"]))
        with faults.apart(self.c, "ticket", "T") as failed:
            self.put(5)
            self.c.unlock()
            raise KeyError("x")
        self.put(6)  # The store can be written again.
        self.assertEqual((self.kept(), failed), ([1, 3, 5, 6], ["KeyError"]))
        with faults.apart(self.c, "ticket", "T") as failed:
            self.put(7)
            self.c.commit()
        self.assertEqual((self.kept(), failed), ([1, 3, 5, 6, 7], []))

    def test_what_concerns_everybody_leaves_nothing_of_the_piece(self):
        """Also when nobody around it holds the store, and when somebody stops the process."""
        for error in (OSError(errno.ENOSPC, "full"), KeyboardInterrupt()):
            with self.subTest(error):
                self.put(1)
                self.c.unlock()
                with self.assertRaises(type(error)), faults.apart(self.c, "ticket", "T"):
                    self.put(2)
                    raise error
                self.assertFalse(self.c.db.in_transaction)
                self.c.lock()
                self.assertEqual((self.kept(), self.c.all("fault")), ([1], []))
                self.c.delete("note", "1")

    def test_the_same_fault_is_news_again_after_an_hour_or_when_it_changes(self):
        def fail(error, later=0):
            with patch.object(faults, "now", lambda at=faults.now() + later: at), faults.apart(self.c, "ticket", "T"):
                raise error
            return self.c.need("fault", "ticket:T")["rev"]
        self.assertEqual([fail(KeyError("a")), fail(KeyError("b")), fail(ValueError("a")), fail(ValueError("a"), faults.AGAIN + 1)], [1, 1, 2, 3])


if __name__ == "__main__":
    unittest.main()
