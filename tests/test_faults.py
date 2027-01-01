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

    def recover(self):
        """As the service does it: each pass is a process of its own, and the one before has ended."""
        for x in self.c.all("attempt"):
            if x["state"] == "active" and x["driver"] == os.getpid():
                self.c.put("attempt", x["id"], dict(x, driver=self.gone))
        return self.c.call("recover", {})

    def test_the_other_project_goes_on_in_the_same_pass(self):
        with self.failing(delivery, "reconcile", KeyError(PRIVATE)):
            self.recover()
            self.assertEqual(self.states(), ["verifying", "completed"])
            for _ in range(faults.TRIES - 2):
                self.assertEqual(self.recover(), [])
            stopped, = self.recover()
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

    def test_a_brief_trouble_passes(self):
        with self.failing(delivery, "reconcile", subprocess.TimeoutExpired("git", 1), times=1):
            self.recover()
            self.assertEqual(self.states(), ["verifying", "completed"])
            self.recover()
        self.assertEqual(self.states(), ["completed", "completed"])

    def test_what_concerns_the_whole_factory_stops_everything(self):
        for error in (sqlite3.OperationalError("locked"), OSError(errno.ENOSPC, "full"), MemoryError()):
            with self.subTest(error), self.failing(delivery, "reconcile", error), self.assertRaises(type(error)):
                self.recover()
            self.c.db.rollback()
            self.c.lock()
            self.assertEqual((self.t("one")["state"], self.c.all("fault")), ("verifying", []))

    def test_a_controller_that_was_replaced_writes_nothing_more(self):
        """Also where it first looks at the ticket, and not only while it goes on with it."""
        with patch.object(work, "current", side_effect=Error("WRITER_FENCED")), self.assertRaisesRegex(Error, "WRITER_FENCED"):
            self.recover()
        self.assertEqual(self.states(), ["verifying", "verifying"])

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
            for _ in range(faults.TRIES + 1):
                self.recover()
        self.assertEqual(self.states(), ["verifying", "completed"])
        self.assertEqual(self.c.need("attempt", x["id"])["state"], "active")

    def test_a_draft_that_cannot_be_read_does_not_keep_the_ticket_from_stopping(self):
        with self.failing(delivery, "reconcile", KeyError(PRIVATE)), patch.object(
                __import__("agents"), "snapshot", side_effect=UnicodeDecodeError("utf-8", b"x", 0, 1, "no")):
            for _ in range(faults.TRIES):
                self.recover()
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

    def test_the_same_fault_is_news_again_after_an_hour_or_when_it_changes(self):
        def fail(error, later=0):
            with patch.object(faults, "now", lambda at=faults.now() + later: at), faults.apart(self.c, "ticket", "T"):
                raise error
            return self.c.need("fault", "ticket:T")["rev"]
        self.assertEqual([fail(KeyError("a")), fail(KeyError("b")), fail(ValueError("a")), fail(ValueError("a"), faults.AGAIN + 1)], [1, 1, 2, 3])


if __name__ == "__main__":
    unittest.main()
