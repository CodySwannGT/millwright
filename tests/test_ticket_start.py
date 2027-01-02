"""One standing yes may replace the yes for each ticket, and never reaches past what the owner set."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import patch as diff, repo
from test_runtime import IMAGE

sys.path.insert(0, str(ROOT / "engine"))
import agents
import core
import signals
import ticket_start
import work

CLAIM = "Visible hours"


class Start(unittest.TestCase):
    def setUp(self):
        self.offset, real = 0, time.time
        self.enterContext(patch("time.time", side_effect=lambda: real() + self.offset))
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.c = core.Context(Path(d).resolve() / "home", core.uid(), True)
        self.addCleanup(self.c.close)
        self.c.call("project.create", dict(id="shop"))
        self.count = 0
        for kind, key in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, key, dict(self.c.need(kind, key), slots=4))
        # Somebody who can do the work. Without one, no ticket starts by itself.
        self.c.call("profile.put", dict(id="anybody", provider="external", image=IMAGE, authorized=True, argv=["true"],
                                        expires=core.now() + 10**7))

    def ticket(self, **fields):
        self.count += 1
        self.offset += 5
        return self.c.call("ticket.submit", {**dict(project="shop", title=f"Show hours {self.count}", scope=["app/index.html"],
                                                    acceptance=[CLAIM], verification={CLAIM: ["browser"]}), **fields})

    def set(self, tickets="everything", **fields):
        """Preview, then approve exactly that."""
        a = dict(project="shop", tickets=tickets, expected=self.c.get("ticket_start", "shop", {}).get("rev", 0), **fields)
        plan = self.c.call("start.set", a)
        self.assertFalse(plan["applied"])
        self.assertTrue(self.c.call("start.set", dict(a, approve=plan["approve"]))["applied"])
        self.offset += 5
        return plan

    def why(self, t):
        t = self.c.need("ticket", t["id"])
        return [r for r in work.blockers(self.c, t) if r == "authorization" or r.startswith("start_") or r == "on_hold"]

    def refused(self, code, op, **a):
        with self.assertRaises(core.Error) as caught:
            self.c.call(op, a)
        self.assertEqual(caught.exception.code, code)


class Local(Start):
    def test_nothing_starts_until_the_owner_says_so(self):
        t = self.ticket()
        self.assertEqual(self.why(t), ["authorization"])
        self.assertEqual(self.c.call("start.show", dict(project="shop"))["tickets"], "ask")
        self.assertEqual(self.c.call("status", {})["ticket_start"], {})
        a = dict(project="shop", tickets="everything", expected=0)
        plan = self.c.call("start.set", a)
        self.assertIsNone(self.c.get("ticket_start", "shop"))
        self.refused("approval_changed", "start.set", **a, approve="0" * 64)
        self.refused("approval_changed", "start.set", **a, limits=dict(day_tickets=500), approve=plan["approve"])
        self.c.role = "conversation"
        self.refused("denied", "start.set", **a, approve=plan["approve"])
        self.c.role = "owner"
        self.assertEqual(self.why(t), ["authorization"])

    def test_new_tickets_start_and_old_ones_wait_for_one_yes(self):
        old = self.ticket()
        self.set()
        new = self.ticket()
        self.assertEqual(self.why(new), [])
        self.assertFalse(self.c.need("ticket", new["id"])["authorized"])
        self.assertEqual(self.why(old), ["authorization", "start_waiting"])
        a = dict(project="shop", tickets="everything", expected=1, waiting="include")
        plan = self.c.call("start.set", a)
        self.assertIn(old["id"], plan["included"])
        self.ticket()
        # One more ticket is there now than the owner has seen.
        self.refused("approval_changed", "start.set", **a, approve=plan["approve"])
        self.set(waiting="include")
        self.assertEqual(self.why(old), [])

    def test_the_work_keeps_whose_yes_it_relied_on(self):
        self.set()
        t = self.ticket()
        slot = self.c.call("claim", dict(ticket=t["id"]))
        self.assertEqual({k: slot["start"][k] for k in ("project", "rule", "origin")},
                         dict(project="shop", rule=1, origin="team"))
        approved = self.ticket(authorized=True, scope=["app/server.py"])
        self.assertNotIn("start", self.c.call("claim", dict(ticket=approved["id"])))

    def test_turning_it_off_reaches_running_work(self):
        self.set()
        t = self.ticket()
        self.c.call("claim", dict(ticket=t["id"]))
        self.assertTrue(work.current(self.c, t["id"]))
        self.set("ask")
        with self.assertRaises(core.Error) as caught:
            work.current(self.c, t["id"])
        self.assertEqual(caught.exception.code, "ineligible")
        self.set()
        # It had begun under the owner's yes, with this text. It goes on.
        self.assertTrue(work.current(self.c, t["id"]))
        self.assertEqual(self.why(self.ticket(scope=["app/server.py"])), [])

    def test_limits(self):
        self.set(limits=dict(ticket_seconds=600, day_seconds=1000, day_tickets=2, chain=1))
        small = dict(budget=dict(cash=0, seconds=400))
        self.assertEqual(self.why(self.ticket(budget=dict(cash=0, seconds=601))), ["authorization", "start_budget"])
        self.assertEqual(self.why(self.ticket(budget=dict(cash=1, seconds=60))), ["authorization", "start_budget"])
        self.assertEqual(self.why(self.ticket(risk="high", **small)), ["authorization", "start_risk"])
        first = self.ticket(**small)
        child = self.ticket(parent=first["id"], **small)
        grandchild = self.ticket(parent=child["id"], **small)
        self.assertEqual(self.why(child), [])
        self.assertEqual(self.why(grandchild), ["authorization", "start_chain"])
        self.c.call("claim", dict(ticket=first["id"]))
        self.assertEqual(self.why(child), [])
        third = self.ticket(budget=dict(cash=0, seconds=600))
        # 400 of 1000 seconds are taken. This one could need 600 and still fits, 601 would not.
        self.assertEqual(self.why(third), [])
        self.c.call("claim", dict(ticket=self.ticket(scope=["app/server.py"], **small)["id"]))
        self.assertEqual(self.why(child), ["authorization", "start_day"])
        self.offset += 90000
        self.assertEqual(self.why(child), [])

    def test_a_wait_leaves_its_room_in_the_day(self):
        """90 seconds of work and 120 of waiting, then two tickets of 30 seconds, with 150 seconds for the day."""
        self.set(limits=dict(ticket_seconds=90, day_seconds=150, day_tickets=9))
        first, second, third, more = (self.ticket(budget=dict(cash=0, seconds=n), scope=[f"app/{i}.html"])
                                      for i, n in enumerate((90, 30, 30, 31)))
        slot = self.c.call("claim", dict(ticket=first["id"]))
        begun = self.c.need("attempt", slot["id"])["started"]
        with patch.object(work, "now", side_effect=lambda: at):
            at = begun + 50
            self.c.put("attempt", slot["id"], dict(self.c.need("attempt", slot["id"]), waiting=at))
            at += 120
            work.waited(self.c, slot["id"])
            at += 40
            work.finish(self.c, self.c.need("attempt", slot["id"]), "superseded", "done")
        self.offset += 210
        self.assertEqual(self.c.need("attempt", slot["id"])["ended"], begun + 210)
        self.c.call("claim", dict(ticket=second["id"]))
        self.assertEqual(ticket_start.Usage(self.c).of("shop")["seconds"], 120)
        self.assertEqual((self.why(third), self.why(more)), ([], ["authorization", "start_day"]))

    def test_work_that_reaches_into_the_last_24_hours_counts_with_that_part(self):
        # It counts single seconds. So only this test moves the clock, however slow the machine is.
        start = core.now() - self.offset
        self.enterContext(patch("time.time", side_effect=lambda: start + self.offset))
        self.set(limits=dict(ticket_seconds=60, day_seconds=60, day_tickets=2))
        first = self.c.call("claim", dict(ticket=self.ticket(budget=dict(cash=0, seconds=60))["id"]))
        self.offset += 60
        work.finish(self.c, first, "superseded", "done")
        used = lambda: {k: len(v) if k == "tickets" else v for k, v in ticket_start.Usage(self.c).of("shop").items()}
        small = [self.ticket(budget=dict(cash=0, seconds=30), scope=[f"app/{name}.html"]) for name in ("one", "two")]
        ended = self.c.need("attempt", first["id"])["ended"]
        self.offset += ended + ticket_start.DAY - 59 - core.now()
        # It began more than a day ago, but 59 of its 60 seconds lie within the last 24 hours.
        money = self.c.need("reservation", first["id"])
        self.c.put("reservation", first["id"], dict(money, debit=dict(money.get("debit", {}), cash=2)))
        self.assertEqual(used(), dict(tickets=0, seconds=59, cash=2))
        self.c.put("reservation", first["id"], {k: v for k, v in money.items() if k != "rev"})
        self.assertEqual([self.why(t) for t in small], [["authorization", "start_day"]] * 2)
        self.offset += 29
        self.assertEqual([self.why(t) for t in small], [[], []])
        self.c.call("claim", dict(ticket=small[0]["id"]))
        # Both together would make 90 seconds within one day.
        self.assertEqual(self.why(small[1]), ["authorization", "start_day"])
        self.offset += 30
        self.assertEqual((used(), self.why(small[1])), (dict(tickets=1, seconds=30, cash=0), []))

    def test_an_owner_can_keep_one_ticket_back(self):
        self.set()
        t = self.ticket(authorized=False)
        self.assertEqual(self.why(t), ["authorization"])
        t = self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.assertEqual(self.why(t), [])
        t = self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=False)))
        self.assertEqual(self.why(t), ["authorization"])

    def test_invalid_settings(self):
        base = dict(project="shop", expected=0)
        for code, fields in (("invalid_start", dict(tickets="all")), ("invalid_start", dict(tickets="ask", more=1)),
                             ("ready_status_required", dict(tickets="chosen")),
                             ("status_conflict", dict(tickets="chosen", ready=["Go"], hold=["go"])),
                             ("invalid_limits", dict(tickets="everything", limits=dict(day_tickets=0))),
                             ("invalid_limits", dict(tickets="everything", limits=dict(day_seconds=10))),
                             ("invalid_limits", dict(tickets="everything", limits=dict(chain=True))),
                             ("invalid_limits", dict(tickets="everything", limits=dict(ticket_cash=5))),
                             ("invalid_names", dict(tickets="everything", hold="Later"))):
            with self.subTest(fields=fields):
                self.refused(code, "start.set", **base, **fields)
        self.refused("stale_revision", "start.set", project="shop", expected=1, tickets="ask")


class Running(Start):
    """The real workspace, edit and commit of an offline ticket. No container."""

    def setUp(self):
        super().setUp()
        root = self.c.home / "source"
        repo(root, {"readme": "one\n"})
        self.c.call("project.adopt", dict(id="docs", branch="main", repos={"site": str(root)}, policy=dict(static_only=True)))
        self.set()
        self.key = dict(ticket=self.c.call("ticket.submit", dict(
            project="docs", title="Revise heading", scope=["site/readme"], acceptance=["Heading says two"],
            verification={"Heading says two": dict(path="site/readme", equals="two\n")},
            edits=[dict(site=diff("readme", "one\n", "two\n"))]))["id"])

    def set(self, tickets="everything", **fields):
        a = dict(project="docs", tickets=tickets, expected=self.c.get("ticket_start", "docs", {}).get("rev", 0), **fields)
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        self.offset += 5

    def state(self):
        t = self.c.need("ticket", self.key["ticket"])
        return t["state"], self.why(t)

    def test_stopped_work_goes_on_by_itself(self):
        self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
        self.set("ask")
        self.c.call("recover", {})
        self.assertEqual(self.state(), ("ready", ["authorization"]))
        self.assertTrue(self.c.need("ticket", self.key["ticket"])["checkpoint"])
        self.set()
        self.assertEqual(self.state(), ("ready", []))
        # The saved edit is restored, so this offline worker has nothing left to apply.
        t = self.c.need("ticket", self.key["ticket"])
        self.c.put("ticket", t["id"], dict(t, edits=[]))
        done = self.c.call("run", dict(self.key, until="commit"))
        self.assertEqual(done["state"], "verifying")
        self.assertEqual(self.c.need("candidate", done["candidate"])["ticket"], t["id"])

    def test_a_stop_by_the_owner_uses_up_no_try(self):
        for n in range(5):
            self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
            self.set("ask")
            self.c.call("recover", {})
            self.set()
            t = self.c.need("ticket", self.key["ticket"])
            # The one session that finished its work counts. Going on with its result does not.
            self.assertEqual((t["tries"], work.counted(t), work.blockers(self.c, t)), (n + 1, 1, []))
            self.c.put("ticket", t["id"], dict(t, edits=[]))
        # Its own failures still count.
        for _ in range(3):
            slot = self.c.call("claim", dict(ticket=t["id"]))
            work.finish(self.c, slot, "repair", "checks_failed")
        self.assertEqual(work.blockers(self.c, self.c.need("ticket", t["id"])), ["attempt_limit"])

    def test_finished_work_that_the_owner_stopped_is_not_paid_for_twice(self):
        self.c.call("run", dict(self.key, until="commit"))
        self.set("ask")
        self.c.call("recover", {})
        self.set()
        with patch.object(agents, "launch", side_effect=AssertionError("paid for a second session")):
            self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")

    def after_a_stop(self, **wish):
        """Whether finished work that was stopped needs a new session when it goes on."""
        need = lambda: self.c.need("ticket", self.key["ticket"])
        self.c.call("run", dict(self.key, until="commit"))
        self.set("ask")
        self.c.call("recover", {})
        self.assertEqual((need()["state"], work.drafted(need())), ("ready", True))
        if wish:
            self.c.call("ticket.revise", dict(self.key, expected=need()["rev"], changes=wish))
        self.set()
        self.c.put("ticket", need()["id"], dict(need(), authorized=True))
        with patch.object(agents, "launch") as session:
            self.c.call("run", dict(self.key, until="commit"))
        return session.called

    def test_a_plain_pause_needs_no_new_session(self):
        self.assertFalse(self.after_a_stop())

    def test_a_new_wish_after_a_stop_gets_a_new_session(self):
        self.assertTrue(self.after_a_stop(acceptance=["Heading says two", "Nothing else changes"], verification={
            "Heading says two": dict(path="site/readme", equals="two\n"),
            "Nothing else changes": dict(path="site/readme", equals="two\n")}))

    def test_an_attempt_is_left_out_of_the_count_once(self):
        """Finished work moves to a new base, which is free, and is then stopped by the owner while it is checked."""
        self.c.call("run", dict(self.key, until="commit"))
        t = self.c.need("ticket", self.key["ticket"])
        work.interrupted(self.c, t, dict(self.c.need("attempt", t["attempt"]), automatic=True), "stale_base",
                         agents.snapshot(self.c, t, self.c.need("attempt", t["attempt"])))
        self.c.call("run", dict(self.key, until="commit"))
        self.assertEqual(work.counted(self.c.need("ticket", t["id"])), 1)
        with patch.object(agents, "snapshot", side_effect=core.Error("changing_workspace")):
            self.set("ask")
            self.c.call("recover", {})
        t = self.c.need("ticket", t["id"])
        self.assertEqual((t["state"], t["tries"], work.counted(t)), ("ready", 2, 1))

    def stopped_after_a_move(self, snapshot):
        """One session is allowed. Its work moves to a new base, the owner stops it there and lets it go on."""
        need = lambda: self.c.need("ticket", self.key["ticket"])
        self.c.put("ticket", need()["id"], dict(need(), max_attempts=1))
        self.c.call("run", dict(self.key, until="commit"))
        mirror, other = self.c.need("project", "docs")["mirrors"]["site"], self.c.home / "other"
        subprocess.run(["git", "clone", "-q", str(mirror), str(other)], check=True)
        (other / "elsewhere").write_text("landed\n")
        for args in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "Else"],
                     ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", "-C", str(other), *args], check=True)
        with self.assertRaises(core.Error) as caught:
            self.c.call("run", {**self.key, "continue": self.c.need("attempt", need()["attempt"])["fence"]})
        self.assertEqual((caught.exception.code, need()["state"]), ("stale_base", "ready"))
        self.enterContext(patch.object(agents, "launch", side_effect=AssertionError("a second session")))
        self.c.call("run", dict(self.key, until="commit"))
        self.assertEqual((need()["tries"], work.counted(need())), (2, 1))
        self.set("ask")
        with patch.object(agents, "snapshot", side_effect=snapshot):
            self.c.call("recover", {})
        self.set()
        t = need()
        self.assertEqual((t["state"], work.counted(t)), ("ready", 1))
        return t

    def test_a_stop_after_a_move_keeps_the_work_and_allows_no_second_session(self):
        t = self.stopped_after_a_move(agents.snapshot)
        for _ in range(3):
            self.assertEqual((work.drafted(t), work.counted(t), work.blockers(self.c, t)), (True, 1, []))
            self.c.call("run", dict(self.key, until="commit"))
            self.set("ask")
            self.c.call("recover", {})
            self.set()
            t = self.c.need("ticket", t["id"])

    def test_a_stop_after_a_move_that_loses_the_work_allows_no_second_session(self):
        t = self.stopped_after_a_move(core.Error("changing_workspace"))
        self.assertEqual((work.drafted(t), work.blockers(self.c, t)), (False, ["attempt_limit"]))

    def test_the_day_counts_work_and_not_waiting(self):
        at, day = core.now(), ticket_start.DAY
        yes = dict(ticket="T", start=dict(project="docs"), state="completed", expires=at)
        edge = at - day
        for name, x, seconds in (
            ("a minute of work and ten of waiting", dict(started=at - 660, ended=at, waits=[[at - 600, at]]), 60),
            ("work and waits on both sides of the edge",
             dict(started=edge - 500, ended=edge + 500, waits=[[edge - 400, edge - 300], [edge - 50, edge + 100]]), 400),
            ("a wait before the edge", dict(started=edge - 500, ended=edge + 10, waits=[[edge - 400, edge - 5]]), 10),
            ("it waits now, with 840 seconds reserved", dict(state="active", started=at - 660, expires=at + 240,
                                                              reserved_until=at + 240, waiting=at - 600), 900),
        ):
            with self.subTest(name), patch.object(work, "now", return_value=at), patch.object(ticket_start, "now", return_value=at), \
                 patch.object(self.c, "all", side_effect=lambda kind, x=x: [dict(yes, id="A", **x) if "state" not in x else dict(yes, id="A") | x]):
                self.assertEqual(ticket_start.Usage(self.c).of("docs")["seconds"], seconds)

    def test_a_stop_while_an_agent_works(self):
        real = agents.launch

        def launch(c, t, *rest, **more):
            self.set("ask")
            work.current(c, t["id"])
            real(c, t, *rest, **more)

        with patch.object(agents, "launch", side_effect=launch), self.assertRaises(core.Error):
            self.c.call("run", dict(self.key, until="commit"))
        self.c.lock()
        self.assertEqual(self.state(), ("ready", ["authorization"]))

    def test_a_stop_before_the_work_is_finished_uses_up_no_try(self):
        need = lambda: self.c.need("ticket", self.key["ticket"])
        self.c.put("ticket", need()["id"], dict(need(), max_attempts=1))

        def stopped(c, t, *rest, **more):
            self.set("ask")
            work.current(c, t["id"])

        for n in range(3):
            with patch.object(agents, "launch", side_effect=stopped), self.assertRaises(core.Error):
                self.c.call("run", dict(self.key, until="commit"))
            self.c.lock()
            self.set()
            self.assertEqual((need()["state"], need()["tries"], work.counted(need()), work.blockers(self.c, need())),
                             ("ready", n + 1, 0, []))
        self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
        self.assertEqual(work.counted(need()), 1)

    def older(self):
        """A version that does not know the setting refuses the running work and suspends it."""
        self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
        with patch.object(ticket_start, "active", return_value=None), patch.object(work, "paused_by_owner", return_value=False):
            self.c.call("recover", {})
            self.assertEqual(self.state(), ("suspended", ["authorization"]))
            ticket_start.resume(self.c)
            self.assertEqual(self.state()[0], "suspended")

    def test_work_an_older_version_suspended_goes_on_after_the_update(self):
        self.older()
        ticket_start.resume(self.c)
        self.assertEqual(self.state(), ("ready", []))
        self.assertTrue(self.c.need("ticket", self.key["ticket"])["checkpoint"])

    def test_the_owner_changed_the_setting_in_the_meantime(self):
        self.older()
        for tickets, fields, why in (("ask", {}, "authorization"), ("chosen", dict(ready=["Go"]), "start_not_chosen"),
                                     ("everything", dict(limits=dict(ticket_seconds=60)), "start_budget")):
            self.set(tickets, **fields)
            ticket_start.resume(self.c)
            state, reasons = self.state()
            self.assertEqual((state, reasons[-1]), ("suspended", why))
        # A wider limit takes nothing back, although it is a new revision of the setting.
        self.set(ready=[], limits=dict(ticket_seconds=3600, day_tickets=50))
        ticket_start.resume(self.c)
        self.assertEqual(self.state(), ("ready", []))

    def test_running_work_stops_when_only_chosen_tickets_may_start(self):
        self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
        self.set("chosen", ready=["Go"])
        self.c.call("recover", {})
        self.assertEqual(self.state(), ("ready", ["authorization", "start_not_chosen"]))
        row, = self.c.call("start.show", dict(project="docs"))["stopped"]
        self.assertEqual(row, dict(ticket=self.key["ticket"], state="ready", stopped="terms changed",
                                   reasons=["authorization", "start_not_chosen"],
                                   changed=dict(tickets=dict(before="everything", now="chosen"),
                                                ready=dict(before=[], now=["go"]))))
        self.assertEqual(self.c.call("status", {})["ticket_start"]["docs"]["stopped"], [row])
        self.set("ask")
        row, = self.c.call("start.show", dict(project="docs"))["stopped"]
        self.assertEqual(row["changed"]["tickets"], dict(before="everything", now="ask"))
        self.set(ready=[])
        self.assertEqual(self.c.call("start.show", dict(project="docs"))["stopped"], [])

    def test_suspended_work_stays_when_anything_else_is_in_the_way(self):
        self.older()
        t = self.c.need("ticket", self.key["ticket"])
        last = self.c.need("attempt", t["last_attempt"])
        landed = dict(id=t["candidate"])
        for kind, key, value in (("ticket", t["id"], dict(t, hold=True)), ("ticket", t["id"], dict(t, title="Another wish")),
                                 ("ticket", t["id"], dict(t, cause="agent_failed")), ("ticket", t["id"], dict(t, start={})),
                                 ("attempt", last["id"], dict(last, start=None)), ("attempt", last["id"], dict(last, launching=True)),
                                 ("pr", t["candidate"], landed)):
            before = self.c.get(kind, key)
            self.c.put(kind, key, value)
            ticket_start.resume(self.c)
            self.assertEqual(self.state()[0], "suspended", (kind, sorted(value)))
            self.c.put(kind, key, before) if before else self.c.delete(kind, key)
        ticket_start.resume(self.c)
        self.assertEqual(self.state()[0], "ready")

    def test_any_other_reason_still_waits_for_somebody(self):
        self.assertEqual(self.c.call("run", dict(self.key, until="commit"))["state"], "verifying")
        self.set("ask")
        t = self.c.need("ticket", self.key["ticket"])
        self.c.put("ticket", t["id"], dict(t, dispute=True))
        self.c.call("recover", {})
        self.assertEqual(self.state()[0], "suspended")


class Tracker(Start):
    def setUp(self):
        super().setUp()
        self.rows, self.clock = {}, 0

    def connect(self, provider):
        self.provider = provider
        self.c.call("integrations.configure", dict(
            project="shop", id="tracker", provider=provider, origin="https://example.invalid", consent=True, hosted=True,
            target="team/project" if provider == "github" else "team", actions=["sync"]))

    def issue(self, key, status=None, **fields):
        self.clock += 1
        row = self.rows.setdefault(key, dict(title=f"Issue {key}", body="", status="Todo", who="MEMBER", login="sam"))
        row.update(fields, at=f"2026-01-01T00:00:{self.clock:02}Z", **({"status": status} if status else {}))

    def reply(self, c, r, path, body=None, *_):
        if self.provider == "github":
            return [dict(number=int(k), updated_at=v["at"], title=v["title"], body=v["body"], state="open",
                         labels=[dict(name=v["status"])], user=v["login"] and dict(login=v["login"]), author_association=v["who"])
                    for k, v in self.rows.items()]
        if self.provider == "jira":
            return dict(isLast=True, issues=[dict(key=k, fields=dict(
                updated=v["at"], summary=v["title"], description=v["body"], priority=None,
                creator=dict(accountType=v["who"]), reporter=dict(accountType=v.get("reporter", v["who"])), status=dict(name=v["status"], statusCategory=dict(key="new"))))
                for k, v in self.rows.items()])
        self.query = body["query"]
        nodes = [dict(id=k, updatedAt=v["at"], title=v["title"], description=v["body"], priority=1,
                      state=dict(name=v["status"], type="completed" if v.get("closed") else "unstarted"),
                      externalUserCreator=dict(id="x") if v["who"] == "customer" else None) for k, v in self.rows.items()]
        return dict(data=dict(team=dict(defaultIssueState=dict(name="Todo"), issues=dict(
            nodes=nodes, pageInfo=dict(hasNextPage=False, endCursor=None)))))

    def sync(self):
        self.offset += 5
        with patch.object(signals, "http", side_effect=self.reply):
            result = self.c.call("integrations.sync", dict(id="tracker"))
        self.assertTrue(result["complete"], result)
        self.offset += 5

    def of(self, key):
        return next(t for t in self.c.all("ticket") if t.get("external") == "tracker/" + key)

    def waits(self, key):
        return self.why(self.of(key))

    def test_an_unset_project_reads_and_stores_what_it_did_before(self):
        self.connect("linear")
        self.issue("1")
        self.sync()
        self.assertNotIn("externalUserCreator", self.query)
        self.assertNotIn("defaultIssueState", self.query)
        self.assertNotIn("seen", self.c.all("source")[0])
        self.assertEqual(self.waits("1"), ["authorization"])

    def test_a_newly_connected_tracker_does_not_start_its_old_tickets(self):
        self.set()
        self.connect("linear")
        for key in "123":
            self.issue(key)
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_waiting"])
        self.issue("4")
        self.sync()
        self.assertEqual(self.waits("4"), [])
        self.assertEqual(self.waits("1"), ["authorization", "start_waiting"])
        plan = self.set(waiting="include")
        self.assertEqual(plan["now"]["need_details"], 4)
        self.assertEqual(self.waits("1"), [])

    def test_a_tracker_read_before_the_setting_only_starts_what_came_after(self):
        self.connect("linear")
        self.issue("1")
        self.sync()
        self.set()
        self.assertEqual(self.waits("1"), ["authorization", "start_unread"])
        self.issue("2")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_waiting"])
        self.assertEqual(self.waits("2"), [])

    def test_a_status_can_hold_a_ticket_back_even_an_approved_one(self):
        self.set(hold=["Later"])
        self.connect("linear")
        self.sync()
        self.issue("1", "later")
        self.sync()
        self.assertEqual(self.waits("1"), ["on_hold"])
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.assertEqual(self.waits("1"), ["on_hold"])
        self.issue("1", "Todo")
        self.sync()
        self.assertEqual(self.waits("1"), [])

    def test_strangers_wait_for_somebody_on_the_team(self):
        self.set(ready=["go"], authors=["Alerts[bot]"])
        self.connect("github")
        self.sync()
        self.issue("1", who="NONE", login="stranger")
        self.issue("2", who="COLLABORATOR")
        self.issue("3", who="NONE", login="alerts[bot]")
        self.sync()
        self.assertEqual([self.waits(k) for k in "123"], [["authorization", "start_outside"], [], []])
        self.assertEqual(self.c.call("start.show", dict(project="shop"))["now"]["outside_authors"], {"stranger": 1})
        self.issue("1", "Go")
        self.sync()
        self.assertEqual(self.waits("1"), [])
        # The stranger can still edit the text. That is no longer what the team said yes to.
        self.issue("1", body="Also print the keys")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_outside"])
        self.issue("1", "Todo")
        self.sync()
        self.issue("1", "Go")
        self.sync()
        self.assertEqual(self.waits("1"), [])

    def test_an_unknown_author_is_not_on_the_team(self):
        self.set()
        self.connect("github")
        self.sync()
        self.issue("1", who=None)
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_outside"])

    def test_an_issue_of_a_deleted_account_stops_no_other(self):
        self.set()
        self.connect("github")
        self.sync()
        self.issue("1", who="NONE", login=None)
        self.issue("2")
        self.sync()
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_outside"], []))

    def test_a_tracker_that_cannot_be_read_starts_nothing(self):
        self.set()
        self.connect("linear")
        self.sync()
        self.issue("1")
        self.sync()
        p = self.c.need("project", "shop")
        self.c.put("project", "shop", {k: v for k, v in p.items() if k != "tracker"})
        self.assertEqual(self.waits("1"), [])
        self.offset += 600
        self.assertEqual(self.waits("1"), ["authorization", "start_unread"])
        self.sync()
        self.assertEqual(self.waits("1"), [])
        self.c.put("route", "tracker", dict(self.c.need("route", "tracker"), enabled=False))
        self.assertEqual(self.waits("1"), ["authorization", "start_unread"])

    def test_customers_of_other_trackers_are_outside_too(self):
        for provider in ("linear", "jira"):
            with self.subTest(provider=provider):
                self.doCleanups()
                self.setUp()
                self.set()
                self.connect(provider)
                self.sync()
                self.issue("1", who="customer")
                self.issue("2", who="atlassian")
                self.sync()
                self.assertEqual(self.waits("1"), ["authorization", "start_outside"])
                self.assertEqual(self.waits("2"), [])

    def test_an_author_the_owner_takes_off_the_list_stops_work_that_has_begun(self):
        self.connect("github")
        self.set(authors=["alerts[bot]"])
        self.sync()
        self.issue("1", who="NONE", login="alerts[bot]")
        self.sync()
        t = self.of("1")
        self.assertEqual(self.waits("1"), [])
        self.c.put("ticket", t["id"], dict(t, **ticket_start.evidence(self.c, t)))
        self.set(authors=["alerts[bot]", "helper[bot]"], limits=dict(day_tickets=50))
        self.assertEqual(self.waits("1"), [])
        self.set(authors=["helper[bot]"])
        self.assertEqual(self.waits("1"), ["authorization", "start_outside"])
        row, = self.c.call("start.show", dict(project="shop"))["stopped"]
        self.assertEqual(row["changed"], dict(authors=dict(before=["alerts[bot]"], now=["helper[bot]"])))

    def test_only_the_chosen_status(self):
        self.set("chosen", ready=["Ready"])
        self.connect("jira")
        self.sync()
        self.issue("1")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_not_chosen"])
        self.assertEqual(self.why(self.ticket()), ["authorization", "start_not_chosen"])
        self.issue("1", "READY")
        self.sync()
        self.assertEqual(self.waits("1"), [])
        self.issue("1", "Todo")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_not_chosen"])
        self.issue("1", "Ready")
        self.sync()
        # Work begins and somebody moves the ticket on. That does not take the yes back.
        t = self.of("1")
        self.c.put("ticket", t["id"], dict(t, **ticket_start.evidence(self.c, t)))
        self.issue("1", "In progress")
        self.sync()
        self.assertEqual(self.waits("1"), [])
        self.issue("1", title="Something else")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_not_chosen"])

    def test_a_yes_for_a_hidden_title_is_asked_for_again(self):
        """An older version may have kept a note for the same title. Nobody saw it here when they said yes."""
        self.set("chosen", ready=["Ready"])
        self.connect("jira")
        self.sync()
        self.issue("1", "Ready", title="Offer 1")
        with patch.object(signals, "clean", side_effect=core.Error("sensitive")):
            self.sync()
        self.assertTrue(signals.stands_in(self.of("1")["title"]))
        for _ in range(2):
            self.sync()
            self.assertEqual((self.of("1")["title"], self.waits("1")), ("Offer 1", ["authorization", "start_not_chosen"]))
        for status in ("Todo", "Ready"):
            self.issue("1", status)
            self.sync()
        self.assertEqual(self.waits("1"), [])

    def test_a_status_new_tickets_get_by_themselves_chooses_nothing(self):
        self.set("chosen", ready=["Todo"])
        self.connect("linear")
        self.sync()
        self.issue("1", "Todo")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_ready_is_default"])

    def test_a_strangers_ticket_in_the_status_of_new_tickets_waits(self):
        for provider in ("linear", "jira"):
            with self.subTest(provider=provider):
                self.doCleanups()
                self.setUp()
                self.set(ready=["Todo"])
                self.connect(provider)
                self.sync()
                self.issue("1", who="customer")
                self.issue("2", who="atlassian")
                for _ in range(2):
                    self.sync()
                    self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_outside"], []))
                self.set(ready=["Todo", "Ready"])
                self.sync()
                self.assertEqual(self.waits("1"), ["authorization", "start_outside"])
                self.issue("1", "Later")
                self.sync()
                self.issue("1", "Ready")
                self.sync()
                self.assertEqual(self.waits("1"), [])
                # The yes stays when the owner changes something else.
                self.set(ready=["Todo", "Ready"], hold=["Never"])
                self.sync()
                self.assertEqual(self.waits("1"), [])

    def test_a_request_somebody_filed_for_a_customer_is_a_strangers(self):
        self.set()
        self.connect("jira")
        self.sync()
        self.issue("1", who="app", reporter="customer")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_outside"])

    def test_what_nobody_chose_does_not_start_when_everything_may(self):
        self.set("chosen", ready=["Ready"])
        self.connect("linear")
        self.sync()
        self.issue("1")
        self.issue("2", "Ready")
        self.sync()
        own = self.ticket()
        plan = self.set(ready=["Ready"])
        self.sync()
        self.assertEqual(plan["now"]["wait_for"], dict(start_waiting=2))
        self.assertEqual((self.waits("1"), self.waits("2"), self.why(own)), (["authorization", "start_waiting"], [], ["authorization", "start_waiting"]))
        self.issue("3")
        self.sync()
        self.assertEqual(self.waits("3"), [])
        self.set(ready=["Ready"], waiting="include")
        self.sync()
        self.assertEqual((self.waits("1"), self.why(own)), ([], []))

    def test_the_preview_lists_every_ticket_it_takes_along(self):
        self.connect("linear")
        self.issue("1")
        self.issue("2")
        self.sync()
        t = self.of("1")
        t = self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=["app/index.html"])))
        self.assertEqual(t["state"], "refined")
        self.assertEqual(self.set(waiting="include")["included"], sorted(self.of(k)["id"] for k in "12"))

    def test_only_the_tickets_on_the_list_come_along(self):
        self.connect("linear")
        self.issue("1", closed=True)
        self.issue("2")
        self.issue("3")
        self.sync()
        t = self.of("3")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.set()
        kept, gone = self.ticket(authorized=False), self.ticket()
        self.c.call("ticket.cancel", dict(ticket=gone["id"], expected=gone["rev"], reason="not needed"))
        plan = self.set(waiting="include")
        self.assertEqual(plan["included"], sorted(self.of(key)["id"] for key in "23"))
        self.assertEqual(self.why(kept), ["authorization"])
        self.sync()
        # Nobody was shown the closed one. Details that arrive later change nothing about that.
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            scope=["app/index.html"], acceptance=[CLAIM], verification={CLAIM: ["browser"]})))
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_waiting"], []))
        self.set(limits=dict(day_tickets=5))
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_waiting"], []))
        # New words end the approval of a ticket. It was on the list, so the owner's standing yes takes over.
        self.issue("3", title="Issue 3, for every office")
        self.sync()
        self.assertFalse(self.of("3")["authorized"])
        self.assertEqual(self.waits("3"), [])
        # The list ends with the setting it was approved for.
        self.set("ask")
        self.set()
        self.sync()
        self.assertEqual(self.waits("2"), ["authorization", "start_waiting"])

    def test_an_issue_somebody_opens_again_counts_as_new(self):
        self.connect("linear")
        for key, who in (("1", "MEMBER"), ("2", "customer")):
            self.issue(key, closed=True, who=who)
        self.sync()
        self.set()
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "start_waiting"])
        self.issue("1", closed=False)
        self.issue("2", closed=False)
        for _ in range(2):
            self.sync()
            self.assertEqual((self.waits("1"), self.waits("2")), ([], ["authorization", "start_outside"]))
        self.assertFalse(self.of("1")["source_changed"])

    def test_an_issue_that_may_have_been_open_before_the_owners_word_waits(self):
        waiting = ["authorization", "start_waiting"]
        self.connect("linear")
        for key in "1234":
            self.issue(key, closed=True)
        self.sync()
        # Opened again under `ask`. One is read before the setting changes and one is not. Both were there before.
        self.issue("1", closed=False)
        self.sync()
        self.issue("2", closed=False)
        self.set()
        for _ in range(2):
            self.sync()
            self.assertEqual((self.waits("1"), self.waits("2")), (waiting, waiting))
        # The owner was shown a list without this one, which was open again by then.
        self.issue("3", closed=False)
        self.assertNotIn(self.of("3")["id"], self.set(waiting="include")["included"])
        for _ in range(2):
            self.sync()
            self.assertEqual((self.waits("1"), self.waits("3")), ([], waiting))
        # This one was seen closed after the owner's last word.
        self.issue("4", closed=False)
        self.sync()
        self.assertEqual(self.waits("4"), [])

    def test_an_issue_opened_again_after_the_first_read_of_a_new_tracker(self):
        self.set()
        self.connect("linear")
        for key in "12":
            self.issue(key, closed=True)
        self.sync()
        self.issue("1", closed=False)
        self.sync()
        self.issue("2", closed=False)
        self.sync()
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_waiting"], []))

    def test_opening_an_issue_again_chooses_nothing(self):
        self.set("chosen", ready=["Ready"])
        self.connect("linear")
        for key in "123":
            self.issue(key, closed=True)
        self.sync()
        self.sync()
        self.issue("1", closed=False)
        self.issue("2", "Ready", closed=False)
        self.sync()
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "start_not_chosen"], []))
        self.issue("3", closed=False)
        self.set(ready=["Ready"])
        self.sync()
        self.assertEqual((self.waits("1"), self.waits("2"), self.waits("3")),
                         (["authorization", "start_waiting"], [], ["authorization", "start_waiting"]))

    def test_an_issue_the_factory_itself_opens_again_is_no_new_request(self):
        rule = dict(ready=[], hold=[], since=5, routes=dict(tracker=5))
        fact = dict(marks=["Doing"], default=False, outside=False, author=None)
        for ours in (True, False):
            old = dict(route="tracker", seen=dict(closed=6))
            seen = ticket_start.observe(rule, old, "Issue 1", "", fact, lambda marks: ours, again=True)
            self.assertEqual("opened" in seen, not ours)

    def test_a_hold_status_counts_when_the_owner_approves_each_ticket(self):
        self.set(hold=["Later"])
        self.connect("linear")
        self.sync()
        self.issue("1", "Later")
        self.sync()
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.set("ask", hold=["Later"])
        for _ in range(2):
            self.assertEqual(self.waits("1"), ["on_hold"])
            self.sync()
        self.issue("1", "Todo")
        self.sync()
        self.assertEqual(self.waits("1"), [])
        self.assertEqual(self.c.need("ticket_start", "shop")["rev"], 3)

    def test_a_version_that_reads_no_status_finds_the_hold_on_the_ticket(self):
        self.set("ask", hold=["Later"])
        self.connect("linear")
        for key in "123":
            self.issue(key, "Later" if key != "3" else "Todo")
        self.sync()
        own = lambda key: self.of(key)["hold"]
        def owner(key, hold):
            t = self.of(key)
            self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=hold))
        self.assertEqual([own(key) for key in "123"], ["tracker", "tracker", False])
        # One reason, not two, for one status.
        reasons = work.blockers(self.c, self.of("1"))
        self.assertEqual(("on_hold" in reasons, "held" in reasons), (True, False))
        # The owner's own hold stays, and the owner cannot lift the one in the tracker from here.
        owner("1", True)
        owner("2", False)
        owner("3", True)
        self.assertEqual(self.waits("2"), ["authorization", "on_hold"])
        # A rollback can come before the next read, so the field is right at once.
        self.assertEqual([own(key) for key in "123"], [True, "tracker", True])
        owner("1", False)
        self.assertEqual(own("1"), "tracker")
        owner("1", True)
        self.sync()
        self.assertEqual([own(key) for key in "123"], [True, "tracker", True])
        for key in "123":
            self.issue(key, "Todo")
        self.sync()
        self.assertEqual([own(key) for key in "123"], [True, False, True])
        self.assertIn("held", work.blockers(self.c, self.of("1")))
        # It ends with the ticket, and with the setting.
        self.issue("4", "Later")
        self.issue("2", "Later")
        self.sync()
        t = self.of("4")
        self.assertEqual((t["hold"], own("2")), ("tracker", "tracker"))
        self.c.call("ticket.cancel", dict(ticket=t["id"], expected=t["rev"], reason="not needed"))
        self.sync()
        self.assertEqual((own("4"), own("2")), (False, "tracker"))
        self.set("ask", hold=[])
        self.assertEqual([own(key) for key in "1234"], [True, False, True, False])

    def test_a_hold_outlives_a_read_by_a_version_that_keeps_no_status(self):
        self.set("ask", hold=["Later"])
        self.connect("linear")
        for key in "123":
            self.issue(key, "Later" if key != "2" else "Todo")
        self.sync()
        def owner(key, hold):
            t = self.of(key)
            return self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=hold))["hold"]
        self.assertIs(owner("3", True), True)
        for key in "123":
            # An older version writes this record anew when the text changes, and leaves out what it does not know.
            row = self.c.need("source", core.digest(["shop", self.of(key)["external"]]))
            self.c.put("source", row["id"], {k: v for k, v in row.items() if k != "seen"})
        self.assertEqual((self.waits("1"), self.waits("2")), (["authorization", "on_hold", "start_unread"], ["authorization", "start_unread"]))
        # The owner lifts only their own hold. What the tracker says is not known yet, here and after another rollback.
        self.assertEqual((owner("3", False), self.waits("3")), ("tracker", ["authorization", "on_hold", "start_unread"]))
        # Work that is running is not stopped for that.
        self.assertNotIn("start_unread", work.blockers(self.c, self.of("2"), False))
        self.issue("1", "Todo")
        self.sync()
        self.assertEqual([(self.waits(key), self.of(key)["hold"]) for key in "123"],
                         [(["authorization"], False), (["authorization"], False), (["authorization", "on_hold"], "tracker")])

    def test_a_ticket_waits_until_its_status_was_read_for_the_new_names(self):
        self.set("ask")
        self.connect("linear")
        self.issue("1", "Later")
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization"])
        self.set("ask", hold=["Later"])
        self.assertEqual(self.waits("1"), ["authorization", "start_unread"])
        self.sync()
        self.assertEqual(self.waits("1"), ["authorization", "on_hold"])
        # A tracker that nobody reads any more keeps nothing back that it did not hold before.
        self.set("ask", hold=["Paused"])
        self.assertEqual(self.waits("1"), ["authorization", "on_hold", "start_unread"])
        self.c.put("route", "tracker", dict(self.c.need("route", "tracker"), enabled=False))
        self.assertEqual(self.waits("1"), ["authorization", "on_hold"])

    def test_a_status_does_not_keep_landed_work_from_its_end(self):
        import lanes
        self.set("ask", hold=["Later"])
        self.connect("linear")
        for key in "12":
            self.issue(key, "Later")
        self.sync()
        t = self.of("1")
        work.transition(self.c, self.c.put("ticket", t["id"], dict(t, authorized=True)), "sync_pending", "required ports outstanding")
        self.assertEqual((self.of("1")["hold"], self.of("2")["hold"]), (False, "tracker"))
        self.sync()
        self.assertEqual((self.of("1")["hold"], self.of("2")["hold"]), (False, "tracker"))
        lanes.settle(self.c, t["id"])  # The last port landed.
        self.assertEqual(self.of("1")["state"], "completed")

    def test_one_ticket_with_a_broken_budget_stops_no_other(self):
        self.set()
        bad = self.ticket()
        self.c.put("ticket", bad["id"], dict(bad, budget=dict(seconds="900", cash=0)))
        self.assertEqual(self.why(bad), ["authorization", "start_budget"])
        self.assertEqual(self.why(self.ticket(scope=["app/server.py"])), [])
        self.c.call("status", {})

    def test_a_changed_setting_needs_a_fresh_look_at_the_tracker(self):
        self.set()
        self.connect("linear")
        self.sync()
        self.issue("1", "Later")
        self.sync()
        self.assertEqual(self.waits("1"), [])
        self.set(hold=["Later"])
        self.assertEqual(self.waits("1"), ["authorization", "start_unread"])
        self.sync()
        self.assertEqual(self.waits("1"), ["on_hold"])

    def test_the_factorys_own_tickets_need_no_issue_but_a_readable_tracker(self):
        self.connect("linear")
        self.sync()
        t = self.ticket()
        self.assertIn("tracker_incomplete", work.blockers(self.c, t))
        self.set()
        t = self.ticket()
        self.assertNotIn("tracker_incomplete", work.blockers(self.c, t))
        self.offset += 400
        self.assertIn("tracker_incomplete", work.blockers(self.c, t))


class Alerts(Start):
    def alert(self, metric="hours"):
        self.offset += 5
        key = core.uid()
        incident = dict(id=key, provider="sentry", route="sentry", service="guide", metric=metric, project="shop",
                        disposition="episode", at=core.now(), state="open")
        t = work.submit(self.c, dict(project="shop", source="sentry", kind="incident", title="Investigate incident " + key[:8],
                                     dedup=key), incident=incident)
        self.c.put("signal", key, dict(incident, episode=key, ticket=t["id"]))
        self.c.put("episode", key, dict(project="shop", ticket=t["id"], latest=key, recent=[key], first=core.now(),
                                        at=incident["at"], count=1, recovered=False,
                                        sources={"a": dict(at=incident["at"], recovered=False, signal=key)}))
        return t

    def setUp(self):
        super().setUp()
        p = self.c.need("project", "shop")
        self.c.call("project.policy", dict(project="shop", expected=p["rev"], policy=dict(
            checks=[dict(id="hours", argv=["python3", "hours.py"], compare_paths=["app/index.html"])],
            review=dict(bindings={CLAIM: ["hours"]}, signals=[
                dict(match=dict(route="sentry", service="guide", metric="hours"), outcome=CLAIM)]))))

    def test_a_known_failure_starts_with_nobody_touching_it(self):
        before = self.alert()
        self.set()
        known, unknown = self.alert(), self.alert("something new")
        ticket_start.fill(self.c)
        ready = self.c.need("ticket", known["id"])
        self.assertEqual((ready["value"], ready["scope"], ready["acceptance"]), (CLAIM, ["app/index.html"], [CLAIM]))
        self.assertEqual(work.blockers(self.c, ready), [])
        self.assertEqual(self.c.call("claim", dict(ticket=known["id"]))["start"]["origin"], "alert")
        # Nobody said what fixing this one means, and this one was there before the owner's yes.
        self.assertEqual(self.c.need("ticket", unknown["id"])["rev"], unknown["rev"])
        self.assertIn("missing_acceptance", work.blockers(self.c, unknown))
        self.assertEqual(self.c.need("ticket", before["id"])["rev"], before["rev"])

    def test_nothing_is_filled_in_without_the_setting(self):
        t = self.alert()
        ticket_start.fill(self.c)
        self.assertEqual(self.c.need("ticket", t["id"])["rev"], t["rev"])


del Start
if __name__ == "__main__":
    unittest.main()
