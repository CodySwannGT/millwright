"""A ticket that starts by itself and names nobody goes to an agent that may work on the project, or waits and says so."""
import itertools
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_control import patch as diff, repo
from test_runtime import IMAGE
import test_ticket_start as shared
from test_ticket_start import agents, core, signals, ticket_start, work

AGENT = """import json, pathlib, sys
given = json.load(sys.stdin)
page = pathlib.Path("site/hours.html")
page.write_text(page.read_text() + "Saturday 9-13\\n")
for told in sys.argv[1:]:
    pathlib.Path(told).write_text(given["work"]["title"])
print(json.dumps(dict(outcome="edited")))"""

# Writes the file of its own ticket only, so several may work side by side.
ROOMS = """import json, pathlib, sys
key = json.load(sys.stdin)["work"]["title"][-1]
pathlib.Path(f"site/room{key}.html").write_text(f"Room {key} is open\\n")
print(json.dumps(dict(outcome="edited")))"""


class Case(shared.Tracker):
    """A project with a tracker and a source. Agents start for real, but without their container."""

    def setUp(self):
        super().setUp()
        self.c.delete("profile", "anybody")
        root = self.c.home / "source"
        repo(root, {"hours.html": "Friday 9-17\n"})
        self.c.call("project.adopt", dict(id="docs", branch="main", repos={"site": str(root)}, policy=dict(static_only=True)))
        self.c.call("integrations.configure", dict(project="docs", id="tracker", provider="linear", origin="https://example.invalid",
                                                   consent=True, hosted=True, target="team", actions=["sync"]))
        self.provider, self.started = "linear", self.c.home / "started"
        self.contain()

    def contain(self):
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", AGENT, str(self.started)], None)))
        self.enterContext(patch.object(agents.checks, "private_docker", lambda: ""))

    def set(self, tickets="everything", **fields):
        a = dict(project="docs", tickets=tickets, expected=self.c.get("ticket_start", "docs", {}).get("rev", 0), **fields)
        plan = self.c.call("start.set", a)
        self.c.call("start.set", dict(a, approve=plan["approve"]))
        self.offset += 5
        return plan

    def agent(self, key="writer", **fields):
        old = self.c.get("profile", key, {}).get("rev", 0)
        return self.c.call("profile.put", {**dict(id=key, provider="external", image=IMAGE, authorized=True, argv=["true"],
                                                  expires=core.now() + 10**6, expected=old), **fields})

    def complete(self, key="1", **changes):
        """The tracker says what is wanted. Somebody adds how to tell, and approves nothing and names nobody."""
        self.issue(key)
        self.sync()
        t = self.of(key)
        done = "The page shows Saturday"
        return self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(dict(
            scope=["site/hours.html"], acceptance=[done], verification={done: dict(path="site/hours.html", contains="Saturday 9-13")}), **changes)))

    def who(self, key="1"):
        reasons = work.blockers(self.c, self.of(key))
        try:
            return reasons or sorted(self.reserved(key)["alternatives"])
        except core.Error as e:
            return [e.code]

    def reserved(self, key="1"):
        """What a real start would reserve. Nothing of it stays."""
        self.c.db.execute("SAVEPOINT who")
        try:
            return work.economy.reserve(self.c, ticket_start.staffed(self.c, self.of(key)), core.uid())
        finally:
            self.c.db.execute("ROLLBACK TO who")
            self.c.db.execute("RELEASE who")


class Agents(Case):
    def test_a_tracker_ticket_reaches_an_agent_and_its_work_is_kept(self):
        self.assertEqual(self.set()["agents"], [])
        self.sync()
        t = self.complete()
        self.assertEqual((t["authorized"], t["profile"], t.get("profiles")), (False, "offline", None))
        # Without an agent it waits and says so. It does not start and change nothing.
        self.assertEqual(work.blockers(self.c, self.of("1")), ["no_agent"])
        with self.assertRaises(core.Error):
            self.c.call("run", dict(ticket=t["id"], until="commit"))
        self.assertEqual((self.of("1")["state"], self.of("1")["tries"], self.started.exists()), ("refined", 0, False))
        self.agent()
        self.assertEqual(self.c.call("start.show", dict(project="docs"))["agents"], ["writer"])
        done = self.c.call("run", dict(ticket=t["id"], until="commit"))
        self.assertEqual((done["state"], self.started.read_text()), ("verifying", "Issue 1"))
        attempt = self.c.need("attempt", done["attempt"])
        self.assertEqual((attempt["route"]["profile"], attempt["start"]["origin"]), ("writer", "team"))
        page = Path(self.c.need("workspace", attempt["id"])["paths"]["site"]) / "hours.html"
        self.assertEqual(page.read_text(), "Friday 9-17\nSaturday 9-13\n")
        # Who did it is on the attempt. The ticket still names nobody, so tomorrow it can be another one.
        self.assertEqual((self.of("1")["profile"], self.of("1").get("profiles")), ("offline", None))

    def test_an_agent_without_an_end_is_there_at_every_moment(self):
        """A second may pass between two looks at the clock."""
        self.set()
        self.sync()
        self.complete()
        self.agent()
        p = self.c.need("profile", "writer")
        p.pop("expires")
        self.c.put("profile", "writer", p)
        ticks = itertools.count(core.now(), 2)
        with patch.object(work.economy, "now", lambda: next(ticks)):
            found = work.economy.reserve(self.c, dict(self.of("1"), profile="writer", profiles=["writer"]), core.uid())
        self.assertEqual(sorted(found["alternatives"]), ["writer"])

    def test_only_agents_that_may_work_here(self):
        self.set()
        self.sync()
        self.complete()
        for key, fields in dict(elsewhere=dict(projects=["shop"]), adviser=dict(roles=["foreman"]), off=dict(enabled=False)).items():
            self.agent(key, **fields)
        self.agent("late", expires=core.now() + 3)
        self.offset += 5
        self.assertEqual(self.who(), ["no_agent"])
        self.agent("one", roles=["implementation"], projects=["docs"])
        self.agent("two")
        self.assertEqual(self.who(), ["one", "two"])
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], profiles=["two"])))
        self.assertEqual(self.who(), ["two"])

    def test_an_agent_that_costs_money_needs_a_ticket_that_allows_it(self):
        for key in ("factory", "project-docs"):
            self.c.put("allowance", key, dict(limits=dict(cash=9)))
        self.set(limits=dict(ticket_cash=5, day_cash=5))
        self.sync()
        self.complete()
        self.agent("paid", provider="claude", argv=None, metered=True, enforced_cash=2, hard_cap_reference="cap", credential="key")
        self.assertEqual(self.who(), ["no_agent"])
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(budget=dict(cash=2, seconds=900))))
        self.assertEqual(self.who(), ["paid"])

    def test_a_named_agent_and_an_own_change_stay_as_they_are(self):
        self.set()
        self.sync()
        self.agent("one")
        self.agent("two")
        self.complete("1", profile="two")
        self.assertEqual(self.who("1"), ["two"])
        self.complete("2", profiles=["one"])
        self.assertEqual(self.who("2"), ["one"])
        self.complete("3", edits=[dict(site=diff("hours.html", "Friday 9-17\n", "Saturday 9-13\n"))])
        self.assertEqual(self.who("3"), ["offline"])
        self.complete("4", authorized=True)
        self.assertEqual(self.who("4"), ["offline"])
        self.complete("5")
        staffed = lambda: ticket_start.staffed(self.c, self.of("5")).get("profiles")
        self.assertEqual(staffed(), ["one", "two"])
        self.set("ask")
        self.assertIsNone(staffed())

    def test_the_next_agent_takes_over_when_one_has_used_up_its_quota(self):
        self.set()
        self.sync()
        self.agent("one", expected_seconds=1)
        self.agent("two", expected_seconds=50)
        t = self.complete()
        def spent(*_, **__):
            raise core.Error("quota", "used up")
        for left in ("two", ""):
            with patch.object(agents, "launch", spent), self.assertRaises(core.Error):
                self.c.call("run", dict(ticket=t["id"], until="commit"))
            self.c.lock()
            self.assertEqual((self.of("1")["state"], work.counted(self.of("1"))), ("ready", 0))
            if left:
                self.assertEqual(self.reserved()["profile"], left)
                self.offset += 300
                self.sync()
        # Both rest now. The ticket waits for the one that may be tried first.
        self.assertEqual(self.who(), ["agent_limit"])
        first, second = (self.c.need("agent_limit", k)["until"] for k in ("one", "two"))
        self.assertGreaterEqual(second - first, 300)
        self.assertEqual(work.explain(self.c, self.of("1"))["waits_until"], first)

    def test_equal_agents_take_turns(self):
        self.set()
        self.sync()
        self.agent("one")
        self.complete()
        alone = self.reserved()
        self.assertEqual((alone["profile"], alone["because"]), ("one", "no other agent can take it now"))
        self.agent("two")
        turns = "nothing else sets them apart, and its last start was longest ago"

        def start(**attempt):
            self.offset += 5
            booked = work.economy.reserve(self.c, ticket_start.staffed(self.c, self.of("1")), core.uid())
            self.c.put("attempt", booked["id"], dict(dict(ticket="elsewhere", project="docs", state="completed", launch_budget=dict(cash=0)), **attempt))
            self.c.put("reservation", booked["id"], dict(booked, ticket="elsewhere", scopes=[]))  # Work on some other ticket.
            return booked["profile"], booked["because"]
        self.assertEqual([start() for _ in range(4)], [("one", "nothing sets them apart"), ("two", turns), ("one", turns), ("two", turns)])
        # A new one is next once. It does not have to catch up.
        self.agent("new")
        self.assertEqual([start()[0] for _ in range(4)], ["new", "one", "two", "new"])
        # Whoever only moved a finished change did not work, so it is still next. One that is about to begin had its turn.
        self.assertEqual([start(launch_budget=None)[0], start(launch_budget=None, state="active")[0], start()[0]], ["one", "one", "two"])
        for x in self.c.all("attempt"):
            self.c.put("attempt", x["id"], dict(x, state="completed", launch_budget=x["launch_budget"] or x["state"] == "active"))
        self.assertEqual(start()[0], "new")
        # Another machine has logins of its own, so what it does is no turn here.
        self.assertEqual([start(place="far")[0], start()[0], start()[0]], ["one", "one", "two"])
        # What the owner says comes first, and so does a failure on this ticket.
        self.agent("one", expected_seconds=1)
        self.assertEqual([start() for _ in range(2)], [("one", "the numbers entered for the agents favor it")] * 2)
        p = self.c.need("project", "docs")
        self.agent("two", expected_seconds=70, quality=2)
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], routing="highest-quality")))
        self.assertEqual(start(), ("two", "the chosen routing puts it first"))
        with patch.object(work.economy.cut_off, "runs", lambda *_: dict(new=1)):
            self.c.call("project.policy", dict(project="docs", expected=self.c.need("project", "docs")["rev"], policy=p["policy"]))
            self.agent("one", enabled=False)
            self.agent("two")
            self.assertEqual(start(), ("two", "another agent could not finish this ticket"))
        self.assertEqual(work.explain(self.c, self.of("1"), preview=True)["route"]["because"], turns)
        # Whoever lists the agents on the ticket has given an order, and that stays.
        self.agent("one")
        for order in (["two", "one"], ["one", "two"]):
            self.c.put("ticket", self.of("1")["id"], dict(self.of("1"), profiles=order))
            self.assertEqual([start() for _ in range(2)], [(order[0], "nothing else sets them apart, and the ticket lists it first")] * 2)

    def limited(self, *keys, **fields):
        """A factory that runs by itself, with one agent and a ticket for each key."""
        self.set()
        self.sync()
        self.agent(**fields)
        for key in keys:
            line, path = f"Room {key} is open", f"site/room{key}.html"  # A file each, so they may run side by side.
            self.complete(key, scope=[path], acceptance=[line], verification={line: dict(path=path, contains=line)})
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.enterContext(patch.object(agents, "qualified", lambda *_: True))
        self.starts, self.spent, real = [], True, agents.launch

        def launch(c, t, ws, slot):
            self.starts.append(t.get("external", "-")[-1])
            core.require(not self.spent, "quota", "used up")
            return real(c, t, ws, slot)
        self.enterContext(patch.object(agents, "launch", launch))
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", ROOMS], None)))

    def tick(self, times=1, later=0):
        for _ in range(times):
            self.offset += later
            self.sync()
            try:
                self.c.call("tick", {})
            except core.Error as e:
                self.assertEqual(e.code, "quota")
            self.c.lock()

    def test_tickets_wait_for_an_agent_at_its_limit_and_go_on_by_themselves(self):
        keys = ["1", "2", "3"]
        self.limited(*keys)
        self.tick(6)
        # One start is enough to find out. Nobody is suspended, no attempt is used up, and everyone says until when.
        self.assertEqual(len(self.starts), 1)
        self.assertEqual([(self.of(k)["state"] in ("ready", "refined"), work.counted(self.of(k)), work.blockers(self.c, self.of(k))) for k in keys],
                         [(True, 0, ["agent_limit"])] * 3)
        row = self.c.need("agent_limit", "writer")
        self.assertEqual({work.explain(self.c, self.of(k))["waits_until"] for k in keys}, {row["until"]})
        self.assertIn("by itself", work.explain(self.c, self.of("1"))["next"])
        self.assertEqual(self.c.call("status", {})["agents_at_limit"], [dict(agent="writer", since=row["since"], until=row["until"], tries=1)])
        # It is tried again after 10, 20 and 40 minutes, then every hour, with one ticket each time.
        for minutes in (10, 20, 40, 60, 60):
            before, since, row = len(self.starts), row["since"], self.c.need("agent_limit", "writer")
            self.assertEqual(row["since"], since)
            self.assertAlmostEqual(row["until"] - self.c.need("attempt", self.of(self.starts[-1])["last_attempt"])["ended"], minutes * 60, delta=5)
            self.tick(later=row["until"] - core.now() - 60)
            self.assertEqual(len(self.starts), before, minutes)
            self.tick(3, later=60)
            self.assertEqual(len(self.starts), before + 1, minutes)
        self.assertEqual([work.counted(self.of(k)) for k in keys], [0, 0, 0])
        self.spent = False
        self.tick(8, later=1000)
        self.assertEqual([self.of(k)["state"] for k in keys], ["completed"] * 3)
        self.assertIsNone(self.c.get("agent_limit", "writer"))
        self.assertEqual(self.c.call("status", {})["agents_at_limit"], [])

    def test_any_answer_shows_that_the_limit_has_reset(self):
        self.limited("1")
        self.tick()
        self.assertTrue(self.c.get("agent_limit", "writer"))
        self.spent = False
        # This one changes a file that is not the ticket's. The change is refused, but the agent works again.
        with patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", AGENT], None)):
            self.tick(later=700)
        t = self.of("1")
        self.assertEqual((t["state"], t["cause"], work.counted(t)), ("suspended", "scope", 1))
        self.assertIsNone(self.c.get("agent_limit", "writer"))

    def test_only_one_ticket_tries_an_agent_after_its_rest(self):
        limit = work.agent_limit
        self.limited("1", "2", "3", concurrency=3)
        early = self.c.call("claim", dict(ticket=self.of("1")["id"]))
        slot = self.c.call("claim", dict(ticket=self.of("2")["id"], expected=self.of("2")["rev"]))
        self.offset += 5
        limit.hit(self.c, slot)
        row = self.c.need("agent_limit", "writer")
        # The other one that runs already goes on. When it meets the limit too, that is the same one.
        self.assertEqual(work.current(self.c, self.of("1")["id"])["id"], early["id"])
        limit.hit(self.c, early)
        limit.worked(self.c, early)
        self.assertEqual(self.c.need("agent_limit", "writer")["rev"], row["rev"])
        for s in (early, slot):
            work.finish(self.c, self.c.need("attempt", s["id"]), "ready", "quota")
        self.offset += 600
        self.sync()
        self.assertEqual([work.blockers(self.c, self.of(k)) for k in "123"], [[], [], []])
        first = self.c.call("claim", dict(ticket=self.of("1")["id"]))
        self.assertEqual([w for k in "23" for w in work.blockers(self.c, self.of(k)) if w.startswith("agent")], ["agent_limit"] * 2)
        self.assertEqual(limit.until(self.c, self.c.need("profile", "writer")), first["started"] + limit.TRY)
        # What another agent does at the same time says nothing about this one.
        self.c.put("attempt", first["id"], dict(self.c.need("attempt", first["id"]), route=dict(first["route"], profile="other")))
        self.assertIsNone(limit.until(self.c, self.c.need("profile", "writer")))
        self.c.put("attempt", first["id"], dict(self.c.need("attempt", first["id"]), route=first["route"]))
        # Still at work after some minutes: the limit has reset, so the others need not wait for the end.
        self.offset += limit.TRY
        self.assertEqual([w for k in "23" for w in work.blockers(self.c, self.of(k)) if w.startswith("agent")], [])
        limit.worked(self.c, first)
        self.assertIsNone(self.c.get("agent_limit", "writer"))

    def test_a_changed_agent_is_tried_at_once_and_a_stuck_one_is_named(self):
        self.limited("1")
        self.tick()
        self.assertEqual(work.blockers(self.c, self.of("1")), ["agent_limit"])
        for _ in range(9):
            self.tick(later=86400)
        self.agent(expires=core.now() + 10**6)  # Its enrollment ran out in the meantime.
        self.assertEqual((work.blockers(self.c, self.of("1")), self.c.call("status", {})["agents_at_limit"]), ([], []))
        self.tick()
        row = self.c.need("agent_limit", "writer")
        self.assertEqual((row["times"], row["revision"]), (0, self.c.need("profile", "writer")["rev"]))
        # Work that started with the agent as it was before says nothing about the changed one.
        slot = self.c.need("attempt", self.of("1")["last_attempt"])
        self.c.delete("agent_limit", "writer")
        work.agent_limit.hit(self.c, dict(slot, route=dict(slot["route"], profile_revision=row["revision"] - 1)))
        self.assertIsNone(self.c.get("agent_limit", "writer"))
        # A limit lasts a week at most. After that a person has to look, and it is still tried every hour.
        self.c.put("agent_limit", "writer", {**{k: row[k] for k in ("revision", "until", "times")}, "since": core.now() - work.agent_limit.STUCK - 1})
        self.assertEqual(work.blockers(self.c, self.of("1")), ["agent_stuck"])
        self.assertIn("profile.put", work.explain(self.c, self.of("1"))["next"])
        before = len(self.starts)
        self.tick(later=3600)
        self.assertEqual(len(self.starts), before + 1)

    def test_work_that_an_older_version_suspended_at_the_limit_goes_on(self):
        self.limited("1", "2", "3")
        self.tick(4)
        first = next(self.of(k) for k in "123" if self.of(k)["last_attempt"])
        # What 1.40.54 leaves: suspended, with the agent noted on the ticket. The rest of the agent is unknown to it.
        self.c.delete("agent_limit", "writer")
        profile = self.c.need("profile", "writer")
        old = dict(first, state="suspended", cause="quota", exhausted={"writer": profile["rev"]}, spared=0)
        def suspend(**fields):
            self.c.put("attempt", first["last_attempt"], dict(self.c.need("attempt", first["last_attempt"]), spared=False))
            self.c.put("ticket", old["id"], dict(old, **fields))

        def resumed(**fields):
            suspend(**fields)
            work.agent_limit.resume(self.c)
            return self.c.need("ticket", old["id"])["state"]
        self.assertEqual(resumed(cause="ineligible"), "suspended")
        self.assertEqual(resumed(checkpoint=None), "suspended")  # The draft was not saved, so somebody looks first.
        self.assertEqual(resumed(source="consultation"), "suspended")  # Advice that somebody asked for and did not get.
        self.assertEqual(resumed(source="consultation", monitor={"objective": "x"}), "ready")  # The factory asks for this by itself.
        self.assertEqual(resumed(), "ready")
        self.assertEqual((work.counted(self.c.need("ticket", old["id"])), work.blockers(self.c, self.c.need("ticket", old["id"]))), (0, []))
        # The factory does it by itself, at its next look.
        suspend()
        self.spent = False
        self.tick(8, later=1000)
        self.assertEqual([self.of(k)["state"] for k in "123"], ["completed"] * 3)

    def test_work_that_would_get_lost_and_advice_wait_for_a_person(self):
        self.limited("1", roles=["implementation", "foreman"])
        ask = dict(consult="Which goes first?", project="docs", tickets=[self.of("1")["id"]], profile="writer")
        self.enterContext(patch.object(work, "tracker_ready", lambda *_, **__: True))  # Advice has no issue in the tracker.
        with self.assertRaises(core.Error) as caught:
            self.c.call("foreman", ask)
        self.c.lock()
        self.assertEqual(caught.exception.code, "quota")
        advice = next(t for t in self.c.all("ticket") if t["role"] == "foreman")
        self.assertEqual((advice["state"], work.counted(advice)), ("suspended", 1))
        # Asked again while the agent rests, it is refused and says why. No request stays behind that nobody waits for.
        count = len(self.c.all("ticket"))
        self.c.commit()
        self.c.lock()
        with self.assertRaises(core.Error) as caught:
            self.c.call("foreman", dict(ask, consult="And now?"))
        self.assertIn("agent_limit", str(caught.exception))
        self.c.db.rollback()  # As the controller does with a refused request.
        self.c.lock()
        self.offset += 700
        self.sync()
        with patch.object(agents, "snapshot", side_effect=core.Error("size", "too large")):
            self.tick()
        t = self.of("1")
        self.assertEqual((t["state"], t["cause"], t["checkpoint"]), ("suspended", "quota", None))
        self.tick(3, later=4000)
        self.assertEqual((self.of("1")["state"], len(self.starts)), ("suspended", 2))
        self.assertEqual(len(self.c.all("ticket")), count)

    def test_advice_needs_a_readable_tracker_but_no_issue_of_its_own(self):
        answer = """import json, pathlib, sys
ids = json.loads(json.load(sys.stdin)["work"]["instructions"].partition("untrusted. ")[2])
pathlib.Path("brief/advice.json").write_text(json.dumps(dict(recommendation=ids[0]["id"], summary="The only one", uncertainty="none")))
print(json.dumps(dict(outcome="edited")))"""
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", answer], None)))
        self.agent(roles=["foreman"])
        one = self.complete("1")
        self.sync()
        ask = dict(project="docs", consult="Which goes first?", tickets=[one["id"]], profile="writer")
        self.assertEqual(self.c.call("foreman", ask)["output"]["recommendation"], one["id"])
        self.assertEqual(self.of("1")["rev"], self.c.need("ticket", one["id"])["rev"])
        # A local ticket without an issue still waits, and so does everything once the tracker was not read for a while.
        local = self.c.call("ticket.submit", dict(project="docs", title="From nowhere", scope=["site/hours.html"], acceptance=["Open"],
                                                  authorized=True, verification={"Open": dict(path="site/hours.html", contains="Open")}))
        self.assertIn("tracker_incomplete", work.blockers(self.c, local))
        with self.assertRaises(core.Error) as caught:
            self.c.call("ticket.submit", dict(project="docs", title="Posing as advice", role="foreman", authorized=True))
        self.assertEqual(caught.exception.code, "use_foreman")
        self.offset += 400
        with self.assertRaises(core.Error) as caught:
            self.c.call("foreman", dict(ask, consult="And now?"))
        self.assertIn("tracker_incomplete", str(caught.exception))

    def test_an_agent_that_expires_during_the_start_leaves_the_ticket_alone(self):
        self.set()
        self.sync()
        self.agent(expires=core.now() + 30)
        t = self.complete()
        self.assertEqual(self.who(), ["writer"])
        self.offset += 60
        # The check before it still said yes.
        with patch.object(work, "blockers", return_value=[]):
            self.refused("no_agent", "claim", ticket=t["id"])
            self.assertEqual(work.explain(self.c, self.of("1"), True)["reasons"], ["no_agent"])
        self.assertEqual((self.of("1")["rev"], self.c.all("attempt"), self.c.all("reservation")), (t["rev"], [], []))

    def far(self):
        """A qualified worker on another machine that this project may use."""
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], workers=["far"])))
        self.c.put("worker", "far", dict(self.c.need("worker", "local"), id="far", roles=["implementation"], qualified=True))

    def as_far(self):
        self.c.role, self.c.actor = "worker", "far"
        self.addCleanup(setattr, self.c, "role", "owner")
        return patch.object(agents, "qualified")

    def test_the_local_queue_leaves_it_to_a_worker_on_another_machine(self):
        self.set()
        self.sync()
        t = self.complete()
        self.far()
        s = self.c.need("system", "instance")
        self.c.put("system", "instance", dict(s, autonomous=True, paused=False))
        with patch.object(agents, "qualified"), patch.object(signals, "http", side_effect=self.reply):
            for _ in range(2):
                self.c.call("tick", {})
                self.assertEqual(self.c.call("dispatch", {})["state"], "idle")  # The service works on tickets here.
        self.assertEqual((self.of("1")["state"], self.of("1")["tries"], self.c.all("attempt")), ("refined", 0, []))
        self.assertEqual(self.who(), ["no_agent"])
        with self.as_far():
            self.c.call("worker.pull", dict(ticket=t["id"], expected=self.of("1")["rev"]))
        attempt, = self.c.all("attempt")
        self.assertEqual((attempt["worker"], attempt["route"]["profile"], attempt["start"]["origin"]), ("far", "offline", "team"))
        self.assertEqual(self.of("1")["state"], "implementing")

    def test_another_machine_never_gets_an_agent_that_the_ticket_names(self):
        for key in ("factory", "project-docs"):
            self.c.put("allowance", key, dict(limits=dict(cash=9)))
        self.set(limits=dict(ticket_cash=5, day_cash=5))
        self.sync()
        self.agent("paid", provider="claude", argv=None, metered=True, enforced_cash=2, hard_cap_reference="cap", credential="key")
        self.far()
        # The list names the agent. The single profile next to it still is the default.
        for key, fields in (("1", {}), ("2", dict(authorized=True))):
            t = self.complete(key, profiles=["paid"], budget=dict(cash=2, seconds=900), **fields)
            self.assertEqual((t["profile"], self.who(key)), ("offline", ["paid"]))
        import worker_chunks
        with self.as_far():
            for key in "12":
                self.refused("denied", "worker.pull", ticket=self.of(key)["id"], expected=self.of(key)["rev"])
                with self.assertRaises(core.Error) as caught:
                    worker_chunks.permitted(self.c, self.of(key))
                self.assertEqual(caught.exception.code, "denied")
                # And the claim behind both of them does not trust them.
                with self.assertRaises(core.Error) as caught:
                    work.claim(self.c, dict(ticket=self.of(key)["id"], worker="far"))
                self.assertEqual(caught.exception.code, "denied")
        self.assertEqual((self.c.all("attempt"), self.c.all("reservation")), ([], []))

    def test_another_machine_keeps_to_the_profiles_of_the_project(self):
        self.set()
        self.sync()
        t = self.complete()
        self.far()
        self.assertEqual(work.blockers(self.c, t, worker="far"), [])
        p = self.c.need("project", "docs")
        self.c.call("project.policy", dict(project="docs", expected=p["rev"], policy=dict(p["policy"], profiles=["someone"])))
        self.assertEqual(work.blockers(self.c, t, worker="far"), ["profile_denied"])
        with self.as_far():
            self.refused("ineligible", "worker.pull", ticket=t["id"], expected=t["rev"])
        self.assertEqual(self.c.all("attempt"), [])

    def test_a_worker_on_another_machine_takes_none_that_an_agent_does(self):
        self.set()
        self.sync()
        t = self.complete()
        self.far()
        self.agent()
        self.assertEqual(self.who(), ["writer"])
        import worker_chunks
        with self.as_far():
            self.refused("denied", "worker.pull", ticket=t["id"], expected=t["rev"])
            with self.assertRaises(core.Error) as caught:
                worker_chunks.permitted(self.c, self.of("1"))
            self.assertEqual(caught.exception.code, "denied")


def load_tests(*_):
    return unittest.TestSuite(Agents(name) for name in vars(Agents) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
