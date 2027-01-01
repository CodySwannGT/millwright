"""A ticket that starts by itself and names nobody goes to an agent that may work on the project, or waits and says so."""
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
        for left, state in (("two", "ready"), ("", "suspended")):
            with patch.object(agents, "launch", spent), self.assertRaises(core.Error):
                self.c.call("run", dict(ticket=t["id"], until="commit"))
            self.c.lock()
            self.assertEqual(self.of("1")["state"], state)
            if left:
                self.assertEqual(self.reserved()["profile"], left)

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
