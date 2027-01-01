"""A project in several repositories trusts the issue list of each. A ticket waits only for the list that it came from."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_control import repo
from test_runtime import IMAGE
import test_ticket_start as shared
from test_ticket_start import agents, core, signals, ticket_start, work

import capabilities
import feedback_readiness
import knowledge
import lanes
import readiness
import readiness_operations
import ticket_prepare
import trackers

AGENT = """import json, pathlib, sys
given = json.load(sys.stdin)["work"]
for name in given["scope"]:
    page = pathlib.Path(name)
    page.write_text(page.read_text() + "Saturday 9-13\\n")
print(json.dumps(dict(outcome="edited")))"""
SHOWN = "Saturday is open"


class Lists(shared.Tracker.__base__):
    """One product in three repositories. Two lists are on GitHub, the third is somewhere else."""

    def setUp(self):
        super().setUp()
        self.c.delete("profile", "anybody")
        self.clock, self.down, roots = 0, set(), {}
        self.rows = {name: {} for name in ("web", "api", "ops")}
        (self.c.home / "source").mkdir()
        for name in self.rows:
            roots[name] = self.c.home / "source" / name
            repo(roots[name], {"hours.txt": "Friday 9-17\n"})
        sources = {name: dict(repo="Team/" + name) for name in ("web", "api")}
        self.c.call("project.adopt", dict(id="shop3", branch="main", policy=dict(static_only=True),
                                          repos={k: str(v) for k, v in roots.items()}))
        self.c.put("project", "shop3", dict(self.project(), dependencies=dict(sources=sources)))
        for name in ("web", "api"):
            self.connect(name)
        self.connect("ops", provider="linear", target="team", repo="ops")

    def project(self):
        return self.c.need("project", "shop3")

    def connect(self, name, **fields):
        fields.setdefault("credential", "key-" + name)
        return self.c.call("integrations.configure", {**dict(
            project="shop3", id=name, provider="github", origin="https://example.invalid", consent=True, hosted=True,
            target="team/" + name, actions=["sync"], expected=self.c.get("route", name, {}).get("rev", 0)), **fields})

    def issue(self, name, key="7", **fields):
        self.clock += 1
        self.rows[name][key] = dict(dict(title=f"Hours in {name}", body="Saturday is missing", closed=False), **fields,
                                    at=f"2026-01-01T00:00:{self.clock:02}Z")

    def reply(self, c, r, path, body=None, *_):
        if r["id"] in self.down:
            raise core.Error("unavailable", "the list does not answer")
        rows = self.rows[r["id"]]
        if r["provider"] == "github":
            return [dict(number=int(k), updated_at=v["at"], title=v["title"], body=v["body"], labels=[], user=dict(login="sam"),
                         state="closed" if v["closed"] else "open", author_association="MEMBER") for k, v in rows.items()]
        nodes = [dict(id=k, updatedAt=v["at"], title=v["title"], description=v["body"], priority=1,
                      state=dict(name="Todo", type="completed" if v["closed"] else "unstarted")) for k, v in rows.items()]
        return dict(data=dict(team=dict(defaultIssueState=dict(name="Todo"), issues=dict(
            nodes=nodes, pageInfo=dict(hasNextPage=False, endCursor=None)))))

    def sync(self, *names):
        self.offset += 5
        with patch.object(signals, "http", side_effect=self.reply):
            for name in names or self.rows:
                try:
                    self.c.call("integrations.sync", dict(id=name))
                except core.Error:
                    self.c.lock()
        self.offset += 5

    def of(self, name, key="7"):
        return next(t for t in self.c.all("ticket") if t.get("external") == name + "/" + key)

    def waits(self, name):
        return "tracker_incomplete" in work.blockers(self.c, self.of(name), False)

    def complete(self, name, scope, **fields):
        t, done = self.of(name), {f"{SHOWN} in {path}": dict(path=path, contains="Saturday 9-13") for path in scope}
        return self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            scope=scope, acceptance=list(done), verification=done, **fields)))


class Trust(Lists):
    def test_work_comes_from_every_list_also_with_equal_numbers(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        self.assertEqual(trackers.of(self.project()), ["web", "api", "ops"])
        self.assertEqual(len({self.of(name)["id"] for name in self.rows}), 3)
        self.assertEqual([self.waits(name) for name in self.rows], [False] * 3)

    def test_a_list_that_cannot_be_read_stops_only_its_own_tickets(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        self.down = {"api"}
        for _ in range(3):
            self.offset += 200
            self.sync()
        self.assertEqual([self.waits(name) for name in self.rows], [False, True, False])
        told = work.explain(self.c, self.of("api"))
        self.assertIn("the issue list api", told["next"])
        self.assertEqual({k: told["issue_list"][k] for k in ("id", "repository", "current")}, dict(id="api", repository="api", current=False))
        self.assertTrue(work.explain(self.c, self.of("web"))["issue_list"]["current"])
        with patch.object(readiness_operations, "grant", return_value=None):  # As if every list had its credential.
            rows = readiness_operations.assess(self.c, self.project(), dict(kind="intake"))
        self.assertEqual({r["evidence"]["route"]: r["state"] == "ready" for r in rows if "route" in r["evidence"]},
                         dict(web=True, api=False, ops=True))
        # What has no issue of its own needs one list that answers.
        advice = dict(self.of("web"), external=None)
        self.assertEqual((work.tracker_ready(self.c, self.project(), advice, internal=True),
                          work.tracker_ready(self.c, self.project(), advice)), (True, False))
        self.down = set(self.rows)
        self.offset += 400
        self.sync()
        self.assertEqual([self.waits(name) for name in self.rows], [True] * 3)
        self.assertFalse(work.tracker_ready(self.c, self.project(), advice, internal=True))
        # It comes back by itself.
        self.down = set()
        self.sync()
        self.assertEqual([self.waits(name) for name in self.rows], [False] * 3)

    def test_a_ticket_is_checked_against_its_own_list_only(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        p, web, api = self.project(), self.of("web"), self.of("api")
        for wrong in (dict(web, external="api/7"), dict(web, external="elsewhere/7"), dict(web, tracker_revision="other"), dict(web, id="LOCAL")):
            self.assertFalse(work.tracker_ready(self.c, p, wrong))
        self.issue("api", closed=True)
        self.sync("api")
        self.assertEqual((self.of("api")["external_closed"], self.of("web")["external_closed"]), (True, False))
        self.assertEqual(self.of("web")["rev"], web["rev"])
        self.assertNotEqual(self.of("api")["rev"], api["rev"])

    def test_one_change_may_touch_two_repositories(self):
        self.c.call("profile.put", dict(id="writer", provider="external", image=IMAGE, authorized=True, argv=["true"],
                                        expires=core.now() + 10**6))
        for patched in (patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", AGENT], None)),
                        patch.object(agents.checks, "private_docker", lambda: ""), patch.object(agents, "qualified", lambda *_: True)):
            self.enterContext(patched)
        for name in self.rows:
            self.issue(name)
        self.sync()
        a = dict(project="shop3", tickets="everything", expected=0, waiting="include")
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        self.offset += 5
        self.sync()
        self.complete("web", ["web/hours.txt", "api/hours.txt"])
        self.complete("ops", ["ops/hours.txt"])
        for name, changed in (("web", ["api", "web"]), ("ops", ["ops"])):
            done = self.c.call("run", dict(ticket=self.of(name)["id"]))
            self.c.lock()
            self.assertEqual((done["state"], done["authorized"]), ("completed", False), done)
            self.assertEqual(sorted(self.c.need("candidate", done["candidate"])["changed"]), changed)
            self.sync()

    def test_an_agent_learns_in_which_repository_the_issue_is(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        briefs = {name: knowledge.brief(self.c, self.of(name), "implementation")["work"] for name in self.rows}
        self.assertEqual({name: b["issue_from"] for name, b in briefs.items()}, dict(web="web", api="api", ops="ops"))
        local = self.c.call("ticket.submit", dict(project="shop3", title="Something local", scope=["web/hours.txt"]))
        self.assertNotIn("issue_from", knowledge.brief(self.c, local, "implementation")["work"])
        self.assertNotIn("issue_list", work.explain(self.c, local))
        self.assertEqual(trackers.repository(self.c, self.project(), "nowhere"), None)

    def test_a_list_that_becomes_trusted_starts_nothing_that_was_there_before(self):
        a = dict(project="shop3", tickets="everything", expected=0)
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        self.connect("new", hosted=False)  # Read for some time already, and not trusted yet.
        self.rows["new"] = {}
        self.issue("web")
        self.sync()
        for name in ("new", "api", "web"):
            self.issue(name, "1")
        self.sync()
        waits = lambda name, key: "start_waiting" in ticket_start.reasons(self.c, self.project(), self.of(name, key))
        self.assertFalse(waits("api", "1"))
        # As github.setup does when a connection starts to be one of the project's lists.
        self.c.put("route", "new", dict(self.c.need("route", "new"), hosted=True))
        trackers.save(self.c, self.project(), trackers.joined(self.project(), "new"))
        self.assertIn("start_unread", ticket_start.reasons(self.c, self.project(), self.of("new", "1")))  # Until it is read as a trusted one.
        # A list that is taken out and comes back is one that comes later, too.
        self.c.call("integrations.remove", dict(id="api", expected=self.c.need("route", "api")["rev"]))
        self.assertNotIn("api", trackers.of(self.project()))
        self.offset += 30 * 86400
        self.issue("api", "2")
        self.connect("api")
        self.sync()
        self.issue("api", "3")
        self.issue("new", "2")
        self.sync()
        self.assertEqual([waits(*t) for t in (("new", "1"), ("new", "2"), ("api", "1"), ("api", "2"), ("api", "3"))], [True, False, True, True, False])
        self.assertFalse(waits("web", "1"))  # Nothing changes for the list that stayed.

    def test_the_only_list_starts_anew_when_it_was_removed(self):
        self.c.call("project.create", dict(id="small"))
        def connect():
            self.c.call("integrations.configure", dict(
                project="small", id="only", provider="github", origin="https://example.invalid", consent=True, hosted=True, credential="key-only",
                target="team/only", actions=["sync"], expected=self.c.get("route", "only", {}).get("rev", 0)))
        connect()
        self.rows["only"] = {}
        a = dict(project="small", tickets="everything", expected=0)
        self.c.call("start.set", dict(a, approve=self.c.call("start.set", a)["approve"]))
        self.sync("only")
        waits = lambda key: "start_waiting" in ticket_start.reasons(self.c, self.c.need("project", "small"), self.of("only", key))
        self.issue("only", "1")
        self.sync("only")
        self.c.call("integrations.remove", dict(id="only", expected=self.c.need("route", "only")["rev"]))
        self.offset += 30 * 86400
        self.issue("only", "2")
        connect()
        self.sync("only")
        self.issue("only", "3")
        self.sync("only")
        self.assertEqual([waits(key) for key in "23"], [True, False])

    def test_where_no_list_is_trusted_nobody_is_told_to_trust_one(self):
        self.c.call("project.create", dict(id="small"))
        self.c.call("integrations.configure", dict(project="small", id="side", provider="github", origin="https://example.invalid", consent=True,
                                                   credential="key-side", target="team/side", actions=["sync"]))
        self.rows["side"] = {}
        self.issue("side")
        self.sync("side")
        told = work.explain(self.c, self.of("side"))["issue_list"]
        self.assertEqual((told["id"], told["current"], "trusted" in told), ("side", True, False))

    def test_an_agent_that_completes_a_ticket_learns_it_too(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        for name in ("api", None):
            t = self.of(name) if name else self.c.call("ticket.submit", dict(project="shop3", title="Something local"))
            self.c.put(ticket_prepare.KIND, t["id"], dict(project="shop3", gaps=["missing_scope"]))
            given = {}

            def launch(c, t, workspace, slot):
                given.update(json.loads((Path(workspace["paths"]["prepare"]) / "ticket.json").read_text()))
                raise core.Error("enough")

            job = dict(t, scope=["prepare/report.json"], consultation=dict(prepares=t["id"]))
            with patch.object(ticket_prepare, "approved", return_value=True), patch.object(agents, "launch", launch), \
                    patch.object(ticket_prepare, "_request", return_value={}), self.assertRaises(core.Error):
                ticket_prepare.prepare(self.c, job, dict(id="slot"))
            self.assertEqual((given["ticket"], given.get("opened_in")), (t["id"], name))

    def test_each_list_that_does_not_answer_is_a_gap_of_its_own(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        self.down = {"web", "api"}
        self.offset += 400
        self.sync()
        mission = dict(id="m", title="Keep the hours right", rev=1, needs=[dict(kind="intake")])
        with patch.object(readiness_operations, "grant", return_value=None), patch.object(readiness, "definitions", return_value=[mission]):
            actions = readiness.report(self.c, self.project())[1].values()
        self.assertEqual(len([a for a in actions if a["kind"] == "intake"]), 2, actions)

    def test_a_path_is_judged_by_the_list_that_its_report_reached(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        self.down = {"api"}
        self.offset += 400
        self.sync()
        need = dict(kind="path", id="crash", environment="live")
        key = capabilities.key("shop3", "crash", "live")
        with patch.object(readiness_operations, "grant", return_value=None):
            for name, route in (("api", "api"), ("elsewhere", None), ("web", None)):
                self.c.put("capability_receipt", key, dict(data=dict(delivery=dict(tracker=name))))
                found = feedback_readiness.pathway(self.c, self.project(), need)
                self.assertEqual((found["evidence"].get("route"), found["reason"] == "path_unverified"), (route, route is None), name)


class Choice(Lists):
    def test_a_project_with_one_list_stays_as_it_was(self):
        self.c.call("project.create", dict(id="small"))
        before = set(self.c.need("project", "small"))
        self.c.call("integrations.configure", dict(project="small", id="only", provider="linear", origin="https://example.invalid",
                                                   consent=True, hosted=True, target="small", actions=["sync"]))
        p = self.c.need("project", "small")
        self.assertEqual((p["tracker"], set(p) - before), ("only", {"tracker"}))
        # Taking away the only list does not let its tickets start unchecked.
        self.c.call("integrations.remove", dict(id="only", expected=self.c.need("route", "only")["rev"]))
        p = self.c.need("project", "small")
        self.assertEqual(p["tracker"], "only")
        self.assertFalse(work.tracker_ready(self.c, p, dict(project="small", id="t")))

    def test_the_same_issues_are_not_trusted_twice(self):
        before = self.project()
        for fields in (dict(target="Team/WEB"), dict(target="team/web", origin="http://127.0.0.1:9")):
            self.refused("authority_conflict", "integrations.configure", project="shop3", id="again", provider="github", consent=True,
                         hosted=True, actions=["sync"], **dict(dict(origin="https://example.invalid"), **fields))
        for origin in ("https://example.invalid", "https://EXAMPLE.invalid", "https://example.invalid:443", "https://example.invalid/"):
            self.refused("authority_conflict", "integrations.plan", project="shop3", id="again", provider="linear", hosted=True,
                         target="team", origin=origin, actions=["sync"])
        self.assertEqual(self.project(), before)
        # Another server may use the same short name for other issues.
        for _ in range(2):
            self.connect("other", provider="linear", target="team", origin="https://other.invalid")
            self.connect("port", provider="linear", target="team", origin="https://example.invalid:8443")
            self.assertEqual(trackers.of(self.project()), ["web", "api", "ops", "other", "port"])

    def test_a_list_names_only_a_repository_of_its_project(self):
        self.refused("route_repository", "integrations.plan", project="shop3", id="new", provider="linear", hosted=True, target="new",
                     origin="https://example.invalid", actions=["sync"], repo="elsewhere")

    def test_a_repository_that_joined_later_brings_its_own_list(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        before = {t["id"]: t for t in self.c.all("ticket")}
        root = self.c.home / "source/lab"
        repo(root, {"hours.txt": "Friday 9-17\n"})
        p = self.project()
        asked = dict(project="shop3", expected=p["rev"], name="lab", path=str(root),
                     source=dict(repo="Team/lab", commit=knowledge.git(root, "rev-parse", "HEAD")))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        self.assertEqual(trackers.of(self.project()), ["web", "api", "ops"])
        self.assertEqual([self.waits(name) for name in self.rows], [False] * 3)
        self.rows["lab"] = {}
        self.connect("lab")
        self.issue("lab")
        self.sync()
        self.assertEqual(trackers.of(self.project()), ["web", "api", "ops", "lab"])
        new, = (t for t in self.c.all("ticket") if t["id"] not in before)
        self.assertEqual((new["title"], self.waits("lab")), ("Hours in lab", False))
        self.assertEqual({k: self.c.need("ticket", k)["title"] for k in before}, {k: t["title"] for k, t in before.items()})

    def test_taking_a_list_away_leaves_the_others(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        self.c.call("integrations.remove", dict(id="api", expected=self.c.need("route", "api")["rev"]))
        self.assertEqual(trackers.of(self.project()), ["web", "ops"])
        self.assertEqual([self.waits(name) for name in self.rows], [False, True, False])
        rows = readiness_operations.assess(self.c, self.project(), dict(kind="intake"))
        self.assertEqual({r["evidence"]["route"] for r in rows}, {"web", "ops"})
        self.assertIn("trust the issue list api as well", work.explain(self.c, self.of("api"))["next"])
        # Without the first one, the next takes its place. An older version then goes on with that one.
        self.c.call("integrations.remove", dict(id="web", expected=self.c.need("route", "web")["rev"]))
        self.assertEqual((self.project()["tracker"], "trackers" in self.project()), ("ops", False))
        self.connect("web")
        self.sync()
        self.assertEqual(trackers.of(self.project()), ["ops", "web"])
        self.assertFalse(self.waits("web"))

    def test_an_older_version_goes_on_with_the_first_list(self):
        """It reads only `tracker`. What it does not know stays in the record and counts again afterwards."""
        for name in self.rows:
            self.issue(name)
        self.sync()
        with patch.object(trackers, "of", lambda p: [p["tracker"]] if p.get("tracker") else []):
            self.assertEqual([self.waits(name) for name in self.rows], [False, True, True])
            p = self.project()
            self.c.put("project", "shop3", dict(p, policy=p["policy"]))
        self.assertEqual([self.waits(name) for name in self.rows], [False] * 3)

    def test_lanes_and_chat_take_an_issue_from_any_trusted_list(self):
        for name in self.rows:
            self.issue(name)
        self.sync()
        p = self.project()
        self.assertEqual([lanes.issue_terms(self.c, p, self.of(name))["queue"] for name in self.rows], ["web", "api", "ops"])
        with self.assertRaises(core.Error):
            lanes.issue_terms(self.c, dict(p, trackers=["ops"]), self.of("api"))
        chat = dict(provider="slack", project="shop3", channel="team", actions=["chat"], members=dict(u1="sam"), id="chat")
        for name in self.rows:
            said = dict(op="submit", channel="team", user="u1", title="Hours", external=name + "/7")
            self.assertEqual(signals.chat(self.c, chat, dict(id=name, at=core.now(), payload=said))["ticket"], self.of(name)["id"])
        found = self.c.call("integrations.discover", dict(project="shop3"))
        self.assertEqual((found["tracker"], found["trackers"]), ("web", ["web", "api", "ops"]))


if __name__ == "__main__":
    unittest.main()
