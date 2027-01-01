"""Only the GitHub App's verified issue link may label a commit and its published PR."""

import json
import os
import subprocess
import unittest
from unittest import mock

import test_github_app
from helper import BIN
from test_control import git, patch

import economy_routes
import github_app
import work
import publication
import signals
from core import Error, canonical, digest


class GitHubWorkItem(unittest.TestCase):
    def setUp(self):
        self.app = app = test_github_app.AppBinding()
        self.addCleanup(app.doCleanups)
        app.setUp()
        self.c = c = app.c
        c.call("project.policy", dict(project="shop", expected=c.need("project", "shop")["rev"],
                                      policy=dict(static_only=True)))
        app.authorize()

    def sync(self):
        self.app.response.read.return_value = json.dumps([
            dict(number=42, title="Document the fix for #99", state="open", labels=[dict(name="agent work")],
                 updated_at="2026-02-01T00:00:00Z", body="private issue text")
        ]).encode()
        self.assertEqual(self.c.call("integrations.sync", dict(id="source"))["count"], 1)
        ticket, = self.c.all("ticket")
        self.assertFalse(ticket["authorized"])
        return ticket

    def publish(self, ticket, trailer="", *, upstream=False, review=False):
        c, root = self.c, self.app.root
        source, bare = root / "source", root / "web.git"
        if upstream:
            (source / "news").write_text("another contributor\n")
            git(source, "add", "news")
            git(source, "commit", "-qm", "Publish news")
        git(root, "clone", "-q", "--bare", "--no-local", str(source), str(bare))

        # Use the enrolled App for intake and disclosure, with file-only Git transport.
        invoke = publication.invoke

        def local(context, remote, *args):
            self.assertEqual(remote["url"], self.app.url)
            return invoke(context, dict(project="shop", repo="web"),
                          *(str(bare) if arg == remote["url"] else arg for arg in args))

        self.enterContext(mock.patch.object(publication, "invoke", local))
        c.call("git.fetch", dict(id="source", expected=1))
        tid = ticket["id"]
        changes = dict(authorized=True, scope=["web/readme"], acceptance=["Clarify the guide"],
                       verification={"Clarify the guide": {"path": "web/readme", "equals": "clarified\n"}},
                       edits=[{"web": patch("readme", "baseline\n", "clarified\n")}])
        if review:
            changes["review_target"] = dict(remote="source", revision=1, route="source", route_revision=1)
        t = c.call("ticket.revise", dict(ticket=tid, expected=ticket["rev"], changes=changes))
        if review:
            c.call("feedback.plan", dict(ticket=tid, revision=t["rev"], profile="offline",
                                         probability=0.8, tokens=dict(input=0, output=0), endpoint="review"))
        result = c.call("run", dict(ticket=tid) if review else dict(ticket=tid, until="verify"))
        self.assertEqual(result["state"], "integrating", result.get("cause"))
        candidate = c.need("candidate", result["candidate"])
        proof = c.need("proof", candidate["id"])
        self.assertEqual(proof["plan"].get("review_only", False), upstream or review)

        self.app.response.read.return_value = b'{"id":911,"number":43}'
        args = dict(id="source", route="source", expected=1, candidate=candidate["id"])
        if review:
            return result, args
        sent = c.call("git.publish", args)
        self.assertEqual(sent["pull_request"]["state"], "delivered")
        request = self.app.provider.return_value.request
        self.assertEqual(request.call_args.args[:2], ("POST", "/repos/Shop/web/pulls"))
        payload = json.loads(request.call_args.kwargs["body"])
        subject = tid + " " + " ".join(t["title"].split())
        self.assertEqual((payload["title"], payload["head"]), (subject, "agent/" + tid))
        self.assertEqual(git(bare, "log", "-1", "--format=%B", payload["head"]), subject + trailer)
        raw, _, suffix = payload["body"].rpartition(" mw-")
        self.assertEqual(suffix, sent["pull_request"]["id"] + trailer)
        detail = json.loads(raw)
        self.assertEqual(raw, canonical(detail))
        self.assertEqual((detail["ticket"], detail["evidence"], detail["pins"]), (tid, proof["run"], candidate["pins"]))
        self.assertEqual(detail.get("review_only", False), upstream or review)
        self.assertNotIn("private issue text", payload["body"])
        calls = request.call_count
        self.assertEqual(c.call("git.publish", args), sent)
        self.assertEqual(request.call_count, calls)
        return sent

    def handoff(self, *, upstream=False):
        t, args = self.publish(self.sync(), upstream=upstream, review=True)
        self.plan = plan = self.c.call("git.publish", args)
        self.assertFalse(self.c.all("git_effect") or self.c.all("effect"))
        self.assertEqual(t, self.c.need("ticket", t["id"]))
        posted = plan["disclosure"]
        repo = dict(id=1234)
        text = posted["body"] + " mw-" + plan["pull_request"] + "\n\nWork-Item: Shop/web#42"
        self.live = dict(id=911, number=43, title=signals.clean(posted["title"]), body=text,
                         state="open", auto_merge=None, draft=False,
                         head=dict(ref=posted["head"], sha=plan["head"], repo=repo),
                         base=dict(ref=posted["base"], sha=plan["base"], repo=repo))
        self.request = self.app.provider.return_value.request
        self.request.reset_mock()

        def reply(*_):
            if self.request.call_args.args[0] == "POST":
                return b'{"id":911,"number":43}'
            return json.dumps(self.live).encode()

        self.app.response.read.side_effect = reply
        return t, dict(args, approve=plan["plan_sha256"])

    def test_review_handoff_is_pending_not_a_failure_or_release(self):
        t, args = self.handoff(upstream=True)
        c = self.c
        plan = self.plan
        self.assertEqual(plan["proof"], c.need("proof", t["candidate"])["run"])
        self.assertEqual(plan["head"], c.need("candidate", t["candidate"])["pins"]["web"])
        sent = c.call("git.publish", args)
        self.assertEqual(sent, c.call("git.publish", args))
        result = c.need("ticket", t["id"])
        self.assertEqual(result["state"], "observing")
        self.assertTrue(result["hold"])
        self.assertFalse(result["attempt"] or result["authorized"] or result.get("external_merge"))
        self.assertEqual(result["review_handoff"], dict(plan, item=911, number=43))
        self.assertEqual(result["review_handoff"], sent["review_handoff"])
        self.assertEqual(c.need("attempt", t["attempt"])["state"], "observing")
        self.assertEqual([call.args[:2] for call in self.request.call_args_list],
                         [("POST", "/repos/Shop/web/pulls"), ("GET", "/repos/Shop/web/pulls/43")])
        self.assertEqual(self.app.grant.call_args.args[1]["permissions"], {"pull_requests": "read"})
        self.assertFalse(c.all("deployment") or c.all("github_effect"))
        report = c.call("feedback.report", dict(project=t["project"], ticket=t["id"]))
        self.assertIsNone(report["execution"]["first_pass"])
        self.assertIs(report["execution"]["review_first_pass"], True)
        summary = c.call("feedback.report", dict(project=t["project"]))
        self.assertEqual(summary["forecasts"], [])
        self.assertEqual(summary["recent"]["sample"], 1)
        self.assertAlmostEqual(summary["review_forecasts"][0]["brier"], 0.04)
        row, = economy_routes.history(c, "shop")
        self.assertTrue(row["pending"])
        self.assertIsNone(row["stratum"])

    def test_review_target_cannot_land_or_change_destination(self):
        t, args = self.handoff()
        c = self.c
        with self.assertRaises(Error) as blocked:
            c.call("git.land", dict(candidate=t["candidate"]))
        self.assertEqual(blocked.exception.code, "git_review_only")
        with self.assertRaises(Error):
            c.call("git.publish", dict(id="source", expected=1, candidate=t["candidate"]))
        self.assertEqual(c.need("ticket", t["id"]), t)
        pending = c.call("feedback.report", dict(project="shop", ticket=t["id"]))["execution"]
        self.assertIsNone(pending["review_first_pass"])
        self.assertIsNone(pending["first_pass"])
        self.assertIsNone(pending["squared_error"])

    def test_observation_cannot_be_revised_into_new_work(self):
        t, args = self.handoff()
        sent = self.c.call("git.publish", args)
        done = self.c.need("ticket", t["id"])
        changes = dict(authorized=True, scope=["web/elsewhere"])
        with self.assertRaisesRegex(Error, "protected"):
            self.c.call("ticket.revise", dict(ticket=t["id"], expected=done["rev"], changes=changes))
        unheld = self.c.call("ticket.hold", dict(ticket=t["id"], expected=done["rev"], hold=False))
        with self.assertRaisesRegex(Error, "protected"):
            self.c.call("ticket.revise", dict(ticket=t["id"], expected=unheld["rev"], changes=changes))
        with self.assertRaises(Error) as denied:
            self.c.call("claim", dict(ticket=t["id"]))
        self.assertEqual(denied.exception.code, "ineligible")
        self.assertEqual(len(self.c.all("reservation")), 1)
        self.c.unlock()
        self.c._writer_lock.close()

        def owner(group, command, args):
            p = subprocess.run([BIN, group, command, json.dumps(args)], capture_output=True, text=True,
                               env=dict(os.environ, MW_HOME=str(self.c.home)), timeout=30)
            return json.loads(p.stdout)

        self.assertEqual(owner("git", "publish", args)["result"], sent)
        denied = owner("ticket", "revise", dict(ticket=t["id"], expected=unheld["rev"], changes=changes))
        self.assertEqual(denied["reason"], "protected")
        result = owner("ticket", "cancel", dict(ticket=t["id"], expected=unheld["rev"], reason="abandoned"))
        self.assertEqual(result["result"]["state"], "cancelled")
        self.assertEqual(result["result"]["review_handoff"], sent["review_handoff"])
        self.assertEqual(len(self.c.all("reservation")), 1)

    def test_rebinding_after_forecast_stops_before_reservation(self):
        # A local item avoids relying on the separate tracker dispute when the App is disabled.
        c = self.c
        t = c.call("ticket.submit", dict(project="shop", title="Proof for review"))
        target = dict(remote="source", revision=1, route="source", route_revision=1)
        changes = dict(authorized=True, scope=["web/readme"], acceptance=["Proof"], review_target=target,
                       verification={"Proof": {"path": "web/readme", "equals": "clarified"}})
        t = c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=changes))
        args = dict(ticket=t["id"], revision=t["rev"], profile="offline", probability=0.7,
                    tokens=dict(input=0, output=0))
        with self.assertRaisesRegex(Error, "invalid_prediction"):
            c.call("feedback.plan", args)
        c.call("feedback.plan", dict(args, endpoint="review"))
        self.assertTrue(c.call("explain", dict(ticket=t["id"]))["eligible"])
        plan = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=plan["plan_sha256"]))
        for rebind in (False, True):
            if rebind:
                self.app.response.read.return_value = json.dumps(dict(
                    id=1234, full_name="Shop/web", default_branch="main", has_issues=True)).encode()
                proposal = c.call("github.setup", self.app.cfg)
                c.call("github.setup", dict(self.app.cfg, approve=proposal["plan_sha256"]))
                self.assertTrue(c.need("github_app", "source")["enabled"])
            self.assertEqual(c.call("explain", dict(ticket=t["id"]))["reasons"], ["review_target"])
            with self.assertRaises(Error) as denied:
                c.call("claim", dict(ticket=t["id"]))
            self.assertEqual(denied.exception.code, "ineligible")
            self.assertEqual(c.all("reservation"), [])
            self.assertEqual(c.all("attempt"), [])

    def test_repin_only_before_publication_and_after_failed_check(self):
        c = self.c
        target = dict(remote="source", revision=1, route="source", route_revision=1)
        t = c.call("ticket.submit", dict(project="shop", title="Verify first"))
        tid = t["id"]
        changes = dict(authorized=True, scope=["web/readme"], acceptance=["Proof"], review_target=target,
                       verification={"Proof": {"path": "web/readme", "equals": "another value"}},
                       edits=[{"web": patch("readme", "baseline\n", "clarified\n")}])
        c.call("ticket.revise", dict(ticket=tid, expected=t["rev"], changes=changes))
        result = c.call("run", dict(ticket=tid))
        self.assertEqual(result["state"], "repair", result["cause"])
        self.assertFalse(c.all("git_effect"))
        plan = c.call("github.disable", dict(id="source"))
        c.call("github.disable", dict(id="source", approve=plan["plan_sha256"]))
        self.app.response.read.return_value = json.dumps(dict(
            id=1234, full_name="Shop/web", default_branch="main", has_issues=True)).encode()
        setup = c.call("github.setup", self.app.cfg)
        c.call("github.setup", dict(self.app.cfg, approve=setup["plan_sha256"]))
        self.assertIn("review_target", c.call("explain", dict(ticket=tid))["reasons"])
        target.update(revision=c.need("git_remote", "source")["rev"], route_revision=c.need("route", "source")["rev"])
        c.call("ticket.revise", dict(ticket=tid, expected=result["rev"], changes=dict(review_target=target)))
        self.assertTrue(c.call("explain", dict(ticket=tid))["eligible"])
        c.call("claim", dict(ticket=tid))
        self.assertEqual(len(c.all("reservation")), 2)

    def test_submit_cannot_silently_drop_review_restrictions(self):
        for field in ("review_target", "review_submission", "review_handoff"):
            with self.assertRaisesRegex(Error, "review_requires_revision"):
                self.c.call("ticket.submit", dict(project="shop", title="A", authorized=True, **{field: {}}))
        self.assertFalse(self.c.all("ticket"))

    def test_no_retroactive_review_boundary(self):
        t = self.sync()
        sent = self.publish(t, "\n\nWork-Item: Shop/web#42")
        with self.assertRaisesRegex(Error, "review_target"):
            self.c.call("git.publish", dict(id="source", route="source", expected=1,
                                            candidate=sent["push"]["candidate"], approve="a" * 64))
        self.assertNotIn("review_submission", self.c.need("ticket", t["id"]))

    def test_scope_must_be_within_one_destination(self):
        t = self.sync()
        target = dict(remote="source", revision=1, route="source", route_revision=1)
        for scope in ([], ["api/x"], ["web/readme", "api/x"], ["readme"], ["*/readme"]):
            with self.assertRaisesRegex(Error, "review_target"):
                self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"],
                            changes=dict(review_target=target, scope=scope)))
        t = self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"],
                        changes=dict(review_target=target, scope=["web/**"])))
        with self.assertRaisesRegex(Error, "review_target"):
            self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(scope=["api/x"])))
        self.c.put("ticket", t["id"], dict(t, scope=["api/x"]))
        self.assertIn("review_target", self.c.call("explain", dict(ticket=t["id"]))["reasons"])
        self.assertFalse(self.c.all("reservation"))

    def test_review_branch_reissued_with_identical_tree(self):
        t, args = self.handoff()
        bare = self.app.root / "web.git"
        ref = "refs/heads/agent/" + t["id"]
        head = self.plan["head"]
        self.live["draft"] = True
        with self.assertRaisesRegex(Error, "review_request"):
            self.c.call("git.publish", args)
        self.live["draft"] = False
        same = git(bare, "commit-tree", head + "^{tree}", "-p", head, "-m", "Reissue unchanged tree")
        git(bare, "update-ref", ref, same, head)
        with self.assertRaisesRegex(Error, "stale_remote"):
            self.c.call("git.publish", args)
        git(bare, "update-ref", ref, git(bare, "rev-parse", "main"), same)
        with self.assertRaisesRegex(Error, "stale_remote"):
            self.c.call("git.publish", args)
        self.assertNotIn("review_handoff", self.c.need("ticket", t["id"]))

    def test_review_handoff_rechecks_live_destination_and_disclosure(self):
        t, args = self.handoff()
        live = self.live
        for change in [dict(id=912), dict(state="closed"), dict(draft=True), dict(auto_merge=dict(enabled=True)),
                       dict(body="replacement"), dict(title="replacement"), dict(number=44),
                       dict(head=dict(live["head"], sha="b" * 40)),
                       dict(head=dict(live["head"], repo=dict(id=5678))),
                       dict(base=dict(live["base"], ref="other")),
                       dict(base=dict(live["base"], sha="b" * 40))]:
            self.live = dict(live, **change)
            with self.subTest(change=list(change)), self.assertRaises(Error):
                self.c.call("git.publish", args)
            self.assertNotIn("review_handoff", self.c.need("ticket", t["id"]))
        self.live = live
        sent = self.c.call("git.publish", args)
        self.assertEqual(sent["review_handoff"]["item"], 911)
        self.assertEqual(sum(call.args[0] == "POST" for call in self.request.call_args_list), 1)

    def test_review_cancellation_before_submission_misses_endpoint(self):
        t, _ = self.handoff()
        self.c.call("ticket.cancel", dict(ticket=t["id"], expected=t["rev"], reason="publication withdrawn"))
        report = self.c.call("feedback.report", dict(project="shop"))
        self.assertEqual(report["forecasts"], [])
        self.assertEqual(report["review_forecasts"][0]["first_pass"], 0)
        self.assertAlmostEqual(report["review_forecasts"][0]["brier"], 0.64)
        row, = economy_routes.history(self.c, "shop")
        self.assertTrue(row["pending"])
        self.assertIsNone(row["stratum"])

    def test_dead_driver_no_churn_and_expiry_after_recipient_accepts(self):
        t, args = self.handoff()
        c = self.c
        slot = c.need("attempt", t["attempt"])
        self.assertTrue(slot["automatic"])
        with mock.patch.object(work, "alive", return_value=False):
            self.assertEqual(work.recover(c), [])
            self.assertEqual(work.recover(c), [])
        self.assertEqual(slot, c.need("attempt", t["attempt"]))

        def expire(*_):
            c.put("attempt", slot["id"], dict(slot, expires=0))
            return self.live

        with mock.patch("github_actions.pull", side_effect=expire), self.assertRaisesRegex(Error, "stale_attempt"):
            c.call("git.publish", args)
        self.assertEqual(c.need("effect", self.plan["pull_request"])["state"], "delivered")
        self.assertEqual(work.recover(c)[0]["state"], "suspended")
        self.assertIn("review_submitted", c.call("explain", dict(ticket=t["id"]))["reasons"])
        with self.assertRaises(Error):
            c.call("git.publish", args)
        with self.assertRaises(Error):
            c.call("claim", dict(ticket=t["id"]))
        self.assertEqual(len(c.all("reservation")), 1)
        ticket = c.need("ticket", t["id"])
        with self.assertRaisesRegex(Error, "protected"):
            c.call("ticket.revise", dict(ticket=t["id"], expected=ticket["rev"], changes=dict(authorized=True)))
        for state in ("suspended", "cancelled"):
            if state == "cancelled":
                c.call("ticket.cancel", dict(ticket=t["id"], expected=ticket["rev"], reason="expired"))
            score = c.call("feedback.report", dict(project="shop", ticket=t["id"]))["execution"]
            self.assertEqual(score["excluded"], "review_unobserved")
            self.assertIsNone(score["review_first_pass"])
            self.assertIsNone(score["squared_error"])

    def test_moving_base_after_delivery_never_confirms_or_duplicates(self):
        t, args = self.handoff()
        bare = self.app.root / "web.git"

        def advance(*_):
            git(bare, "update-ref", "refs/heads/main", self.plan["head"], self.plan["base"])
            return self.live

        with mock.patch("github_actions.pull", side_effect=advance), self.assertRaisesRegex(Error, "stale_base"):
            self.c.call("git.publish", args)
        with self.assertRaises(Error):
            self.c.call("git.publish", args)
        self.assertEqual(sum(call.args[0] == "POST" for call in self.request.call_args_list), 1)
        self.assertNotIn("review_handoff", self.c.need("ticket", t["id"]))

    def test_lease_lost_after_remote_read_but_before_post(self):
        t, args = self.handoff()
        c = self.c
        commit = c.commit

        def expire():
            commit()
            if c.get("effect", self.plan["pull_request"]):
                slot = c.need("attempt", t["attempt"])
                c.put("attempt", slot["id"], dict(slot, expires=0))

        with mock.patch.object(c, "commit", side_effect=expire), self.assertRaisesRegex(Error, "review_evidence"):
            c.call("git.publish", args)
        self.assertFalse(self.request.called)
        self.assertEqual(c.need("effect", self.plan["pull_request"])["reason"], "stale_attempt")
        self.assertNotIn("review_handoff", c.need("ticket", t["id"]))

    def test_uncertain_post_cannot_resubmit_or_become_observed(self):
        t, args = self.handoff()
        c = self.c
        self.app.response.status = 422
        for _ in range(2):
            with self.assertRaisesRegex(Error, "review_evidence"):
                c.call("git.publish", args)
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(c.need("effect", self.plan["pull_request"])["state"], "uncertain")
        self.assertNotIn("review_handoff", c.need("ticket", t["id"]))
        score = c.call("feedback.report", dict(project="shop", ticket=t["id"]))["execution"]
        self.assertEqual(score["excluded"], "review_unobserved")
        self.assertIsNone(score["squared_error"])

    def test_pending_prd_cannot_publish(self):
        t, args = self.handoff()
        proof = self.c.need("proof", t["candidate"])
        self.c.put("proof", proof["id"], dict(proof, pending_prd=True))
        with self.assertRaisesRegex(Error, "review_proof"):
            self.c.call("git.publish", args)
        self.assertFalse(self.c.all("git_effect") or self.request.called)

    def test_review_handoff_refuses_changed_approval_role_and_hold(self):
        t, args = self.handoff()
        c = self.c
        for change in [dict(approve="0" * 64), dict(previous="a" * 40), dict(number=True)]:
            with self.assertRaises(Error):
                c.call("git.publish", dict(args, **change))
        with mock.patch.object(c, "role", "worker"), self.assertRaisesRegex(Error, "authority"):
            c.call("git.publish", args)
        held = c.call("ticket.hold", dict(ticket=t["id"], hold=True, expected=t["rev"]))
        for approval in (args, {k:v for k,v in args.items() if k != "approve"}):
            with self.assertRaisesRegex(Error, "ineligible"):
                c.call("git.publish", approval)
        c.call("ticket.hold", dict(ticket=t["id"], hold=False, expected=held["rev"]))
        with self.assertRaisesRegex(Error, "review_approval"):
            c.call("git.publish", args)
        self.assertFalse(c.all("git_effect") or self.request.called)

    def test_synced_issue_on_commit_and_pull_request(self):
        self.publish(self.sync(), "\n\nWork-Item: Shop/web#42")

    def test_review_only_disclosure_retains_evidence_and_work_item(self):
        self.publish(self.sync(), "\n\nWork-Item: Shop/web#42", upstream=True)

    def test_title_alone_cannot_link_an_issue(self):
        self.publish(self.c.call("ticket.submit", dict(project="shop", title="Document Shop/web#42")))

    def test_multiline_title_cannot_inject_a_trailer(self):
        title = "Update docs\r\n\r\nWork-Item: Shop/web#42"
        self.publish(self.c.call("ticket.submit", dict(project="shop", title=title)))

    def test_claimed_external_identity_without_a_source_record(self):
        proposed = dict(project="shop", title="A local edit", source="github", external="source/42",
                        dedup=digest(["shop", "source/42"]), tracker_revision="2026-02-01T00:00:00Z")
        self.publish(self.c.call("ticket.submit", proposed))

    def test_an_issue_that_the_factory_opened_supplies_one_too(self):
        ticket = dict(self.sync(), source="ticket.notice", dedup="n")
        self.assertEqual(github_app.work_item(self.c, ticket, "web"), "")
        self.assertTrue(github_app.work_item(self.c, dict(ticket, own_issue="e"), "web").endswith("#42"))
        self.assertEqual(github_app.work_item(self.c, dict(ticket, own_issue="e", external="source/43"), "web"), "")

    def test_another_tracker_cannot_supply_a_github_work_item(self):
        c = self.c
        c.call("integrations.configure", dict(project="shop", id="backlog", target="docs",
                                              provider="jira", actions=["sync"], consent=True))
        fields = dict(summary="Document Shop/web#42", updated="3", status=dict(statusCategory=dict(key="new")))
        page = dict(issues=[dict(key="DOC-42", fields=fields)], isLast=True)
        with mock.patch.object(signals, "http", return_value=page):
            self.assertEqual(c.call("integrations.sync", dict(id="backlog"))["count"], 1)
        ticket, = c.all("ticket")
        self.publish(ticket)

    def test_issue_identity_is_scoped_to_the_ticket_and_enrolled_repository(self):
        c, ticket = self.c, self.sync()
        self.assertEqual(github_app.work_item(c, ticket, "api"), "")
        self.assertEqual(github_app.work_item(c, dict(ticket, id="other"), "web"), "")
        self.assertEqual(github_app.work_item(c, dict(ticket, external="source/43"), "web"), "")
        self.assertEqual(github_app.work_item(c, dict(ticket, tracker_revision="old"), "web"), "")
        route = c.need("route", "source")
        c.put("route", "source", dict(route, github_app=None))
        self.assertEqual(github_app.work_item(c, ticket, "web"), "")

    def test_changed_enrollment_blocks_attribution(self):
        c, ticket = self.c, self.sync()
        app = c.need("github_app", "source")
        c.put("github_app", "source", dict(app, repository_id=1235))
        with self.assertRaisesRegex(Error, "github_target_changed"):
            github_app.work_item(c, ticket, "web")
