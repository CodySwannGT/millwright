"""Exercise read-only overlap detection, review and migration on installed controllers."""

import json
import time
import unittest
from unittest.mock import patch

import test_github_app
import test_signals
import signals
from core import Error, digest


def item(n):
    return dict(number=n, title="Confirm the result", body=f"Scope for {n}", state="open", updated_at="2026-12-01")


class Handoff(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_overlap_is_atomic_and_transfer_retains_one_held_ticket(self):
        x = self.fixture(test_signals.Routes)
        f = x.f
        x.route("old", ["sync"], provider="github")
        x.issues = [item(7)]
        self.assertEqual(f("integrations.sync", id="old")["count"], 1)
        ticket, = f("list", kind="ticket")
        held = f("ticket.hold", ticket=ticket["id"], hold=True, expected=ticket["rev"])
        x.route("new", ["sync"], provider="github")
        x.issues = [item(1), item(7)]
        failed = f("integrations.sync", id="new")
        self.assertFalse(failed["complete"])
        self.assertEqual(failed["reason"], "github_handoff_required")
        self.assertEqual(f("list", kind="ticket"), [held])
        args = dict(id="new", from_route="old")
        plan = f("integrations.handoff", **args)
        self.assertEqual(plan["transfers"][0]["ticket"], held["id"])
        self.assertNotIn("Scope for", json.dumps(plan))
        self.assertTrue(f("record", kind="route", id="old")["enabled"])
        self.assertEqual(f.fail("integrations.handoff", **args, approve="wrong"), "handoff_plan_changed")
        q = dict(op="integrations.handoff", args=dict(args, approve=plan["plan_sha256"]), request="transfer")
        receipt = f.rpc(q)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(f.rpc(q), receipt)
        self.assertFalse(f("record", kind="route", id="old")["enabled"])
        self.assertEqual(f.fail("integrations.sync", id="old"), "disabled")
        self.assertFalse(f("record", kind="sync", id="new")["complete"])
        moved, = f("list", kind="ticket")
        self.assertEqual(moved, dict(held, rev=held["rev"]+1, updated=moved["updated"],
                                     external="new/7", dedup=digest(["east", "new/7"])))
        for _ in range(2):
            self.assertEqual(f("integrations.sync", id="new")["count"], 2)
        tickets = f("list", kind="ticket")
        self.assertEqual(len(tickets), 2)
        self.assertFalse(any(t["authorized"] for t in tickets))
        self.assertIn(moved, tickets)
        self.assertEqual(len(f("list", kind="source")), 2)
        x.route("sentry", ["intake"], creator="tracker")
        alert = x.signed("sentry", dict(action="created", data=dict(issue=dict(id=8)), external="old/7"))
        self.assertEqual(f("signals.accept", **alert)["ticket"], held["id"])
        self.assertTrue(f("audit.verify"))

    def test_changed_membership_content_and_ticket_block_the_entire_move(self):
        x = self.fixture(test_signals.Routes)
        f = x.f
        x.route("old", ["sync"], provider="github")
        x.route("new", ["sync"], provider="github")
        x.issues = [item(7), item(8)]
        f("integrations.sync", id="old")
        before = f("list", kind="source")
        args = dict(id="new", from_route="old")
        plan = f("integrations.handoff", **args)
        approval = dict(args, approve=plan["plan_sha256"])
        for rows, reason in [([item(7)], "handoff_membership"), ([item(7), item(7)], "overlap"),
                             ([item(7), dict(item(8), body="Changed")], "handoff_mismatch"),
                             ([item(7), dict(item(8), updated_at="2026-12-02")], "handoff_mismatch")]:
            x.issues = rows
            self.assertEqual(f.fail("integrations.handoff", **approval), reason)
            self.assertEqual(f("list", kind="source"), before)
        x.issues = [item(7), item(8)]
        t = f("list", kind="ticket")[0]
        f("ticket.hold", ticket=t["id"], expected=t["rev"], hold=True)
        self.assertEqual(f.fail("integrations.handoff", **approval), "handoff_plan_changed")
        self.assertEqual(f("list", kind="source"), before)
        self.assertTrue(f("record", kind="route", id="old")["enabled"])

    def test_loopback_bridge_to_app_preserves_suspension_and_rejects_other_origins(self):
        x = self.fixture(test_github_app.AppBinding)
        c = x.c
        del x.cfg["label"]
        x.authorize()
        route = dict(project="shop", id="prior", provider="github", origin="http://127.0.0.1:38000",
                     actions=["sync"], consent=True, creator="tracker", target="Shop/web")
        prior = c.call("integrations.configure", route)
        with patch.object(signals, "http", return_value=[item(42)]):
            self.assertEqual(c.call("integrations.sync", dict(id="prior"))["count"], 1)
        t, = c.all("ticket")
        t = c.put("ticket", t["id"], dict(t, hold=True, authorized=True, state="suspended", checkpoint="saved"))
        x.response.read.return_value = json.dumps([item(42)]).encode()
        self.assertEqual(c.call("integrations.sync", dict(id="source"))["reason"], "github_handoff_required")
        args = dict(from_route="prior", id="source")
        for change in (dict(origin="https://unrelated.invalid"), dict(target="Shop/api"),
                       dict(project="other"), dict(hosted=True), dict(actions=["sync", "issue"])):
            c.put("route", "prior", dict(prior, **change))
            with self.assertRaisesRegex(Error, "incompatible_handoff"):
                c.call("integrations.handoff", args)
        c.put("route", "prior", prior)
        c.role = "worker"
        with self.assertRaisesRegex(Error, "denied"):
            c.call("integrations.handoff", args)
        c.role = "owner"
        plan = c.call("integrations.handoff", args)
        c.call("integrations.handoff", dict(args, approve=plan["plan_sha256"]))
        self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 1)
        after, = c.all("ticket")
        self.assertEqual(after, dict(t, external="source/42", dedup=digest(["shop", "source/42"]),
                                     rev=t["rev"]+1, updated=after["updated"]))
        self.assertEqual(c.all("attempt"), [])
        with self.assertRaisesRegex(Error, "route_retired"):
            c.call("integrations.configure", dict(route, expected=c.need("route", "prior")["rev"]))

    def test_rules_of_another_version_for_titles_do_not_stop_the_move(self):
        x = self.fixture(test_github_app.AppBinding)
        c = x.c
        del x.cfg["label"]
        x.authorize()
        c.call("integrations.configure", dict(project="shop", id="prior", provider="github", origin="http://127.0.0.1:38000",
                                              actions=["sync"], consent=True, creator="tracker", target="Shop/web"))
        with patch.object(signals, "http", return_value=[item(42)]), patch.object(signals, "clean", side_effect=Error("sensitive")):
            self.assertEqual(c.call("integrations.sync", dict(id="prior"))["count"], 1)
        self.assertTrue(signals.stands_in(c.all("ticket")[0]["title"]))
        args = dict(from_route="prior", id="source")
        x.response.read.return_value = json.dumps([dict(item(42), title="Another title")]).encode()
        with self.assertRaisesRegex(Error, "handoff_mismatch"):
            c.call("integrations.handoff", args)
        x.response.read.return_value = json.dumps([item(42)]).encode()
        c.call("integrations.handoff", dict(args, approve=c.call("integrations.handoff", args)["plan_sha256"]))
        self.assertEqual(c.call("integrations.sync", dict(id="source"))["count"], 1)
        t, = c.all("ticket")
        self.assertEqual((t["external"], t["title"]), ("source/42", item(42)["title"]))

    def test_distinct_github_repositories_can_share_an_issue_number(self):
        x = self.fixture(test_signals.Routes)
        x.route("old", ["sync"], provider="github")
        f = x.f
        x.issues = [item(7)]
        f("integrations.sync", id="old")
        f("credential.grant", ref="other", file=str(x.path), project="east", action="integration:different",
          actors=["owner"], expires=int(time.time() + 600))
        other = dict(project="east", id="different", provider="github", origin=x.origin, target="team/other",
                     actions=["sync"], credential="other", consent=True)
        f("integrations.configure", **other)
        self.assertEqual(f.fail("integrations.handoff", from_route="old", id="different"), "incompatible_handoff")
        self.assertEqual(f("integrations.sync", id="different")["count"], 1)
        self.assertEqual({t["external"] for t in f("list", kind="ticket")}, {"old/7", "different/7"})

    def test_open_only_still_tracks_closure_and_reopening(self):
        x = self.fixture(test_signals.Routes)
        x.route("github", ["sync"])
        x.issues = [item(7), dict(item(8), state="closed"), dict(pull_request={})]
        f = x.f
        self.assertEqual(f.fail("integrations.sync", id="github", open_only="false"), "invalid_open_only")
        issue_id = None
        for day, state in enumerate(("open", "closed", "open"), 1):
            x.issues[0].update(state=state, updated_at=f"2026-12-0{day}")
            result = f("integrations.sync", id="github", open_only=True)
            self.assertEqual((result["count"], result["excluded_closed"]), (1, 1))
            t, = f("list", kind="ticket")
            issue_id = issue_id or t["id"]
            self.assertEqual((t["id"], t["external"], t["external_closed"]), (issue_id, "github/7", state == "closed"))
            self.assertFalse(t["authorized"] or t["dispute"])
        self.assertEqual(f("integrations.sync", id="github")["count"], 2)
