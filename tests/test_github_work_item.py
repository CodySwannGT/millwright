"""Only the GitHub App's verified issue link may label a commit and its published PR."""

import contextlib
import json
import os
import sqlite3
import subprocess
import unittest
from unittest import mock

import test_github_app
from helper import BIN
from test_control import git, patch

import economy_routes
import github_actions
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
        self.transport = []

    def test_sending_a_change_to_the_pipeline_needs_the_right_for_it(self):
        ticket = self.sync()
        with mock.patch.object(publication, "right", side_effect=Error("pipeline_closed")), self.assertRaisesRegex(Error, "pipeline_closed"):
            self.publish(ticket)
        self.assertEqual((self.c.all("git_effect"), [x for x in self.transport if x[0] == "push"]), ([], []), "Nothing was begun.")

    def test_the_right_for_the_pipeline_goes_along_with_the_push_alone(self):
        with mock.patch.object(publication, "right", return_value=dict(workflows="write")):
            self.publish(self.sync(), "\n\nWork-Item: Shop/web#42")
        self.assertEqual([more for what, more in self.transport if what == "push"], [dict(rights=dict(workflows="write"))])
        self.assertEqual([more for what, more in self.transport if what != "push" and more], [])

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

        def local(context, remote, *args, **more):
            self.assertEqual(remote["url"], self.app.url)
            self.transport.append((args[0], more))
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

    def again(self):
        """The change is published with a pull request, and then checked once more."""
        sent = self.publish(self.sync(), "\n\nWork-Item: Shop/web#42")
        c, cid = self.c, sent["push"]["candidate"]
        self.request = self.app.provider.return_value.request
        posted = json.loads(self.request.call_args.kwargs["body"])
        self.live = dict(number=43, state="open", body=posted["body"],
                         head=dict(ref=posted["head"], sha=sent["push"]["sha"], repo=dict(id=1234)),
                         base=dict(ref="main", sha=c.need("candidate", cid)["bases"]["web"]))
        self.request.reset_mock()
        self.lost = False

        def reply(*_):
            method, body = self.request.call_args.args[0], self.request.call_args.kwargs["body"]
            if method == "PATCH":
                self.live.update(json.loads(body))
                if self.lost:
                    raise OSError("The answer got lost")
            return json.dumps(self.live).encode()

        self.app.response.read.side_effect = reply
        proof = c.call("check.run", dict(candidate=cid, fresh=True))
        self.assertTrue(proof["passed"])
        self.assertNotEqual(proof["run"], sent["push"]["proof"])
        return sent, proof["run"], dict(id="source", expected=1, candidate=cid)

    def asked(self):
        return [call.args[0] + " " + call.args[1].removeprefix("/repos/Shop/web") for call in self.request.call_args_list]

    def mergeable(self):
        """What guards the merge, for this pull request as it is now."""
        return github_actions.published(self.c, self.c.need("github_app", "source"), self.live)

    def refused(self, code, call, *args):
        with self.assertRaises(Error) as e:
            call(*args)
        self.assertEqual(e.exception.code, code)
        return e.exception.next or ""

    def test_a_change_that_is_checked_again_can_still_be_merged(self):
        sent, proof, args = self.again()
        c, first, before = self.c, sent["push"]["proof"], self.live["body"]
        for guard in (self.mergeable, lambda: publication.check_pull_request(c, sent["push"])):
            self.assertIn("git.publish", self.refused("proof_required", guard))
        # Without the route, the text would go on naming the first check.
        self.assertIn("route", self.refused("route_required", c.call, "git.publish", args))
        self.assertEqual((c.need("git_effect", sent["push"]["id"]), self.asked()), (sent["push"], []))

        args["route"] = "source"
        result = c.call("git.publish", args)
        self.assertEqual((result["push"]["proof"], result["push"]["earlier_proofs"]), (proof, [first]))
        self.assertEqual((result["pull_request"]["state"], result["pull_request"]["text"]), ("delivered", "current"))
        self.assertEqual(self.live["body"], before.replace(first, proof))
        self.assertEqual(self.asked(), ["GET /pulls/43", "PATCH /pulls/43"])
        self.assertEqual(self.app.grant.call_args.args[1]["permissions"], {"pull_requests": "write"})
        self.assertEqual(self.mergeable()["proof"], proof)
        publication.check_pull_request(c, c.need("git_effect", sent["push"]["id"]))

        # Once more changes nothing, and there is still one pull request.
        self.assertEqual(c.call("git.publish", args), result)
        self.assertEqual(self.asked()[2:], ["GET /pulls/43"])
        self.assertEqual(len([e for e in c.all("effect") if e["action"] == "pr"]), 1)

        # A third check goes the same way, and the record keeps all three.
        third = c.call("check.run", dict(candidate=args["candidate"], fresh=True))["run"]
        self.refused("proof_required", self.mergeable)
        self.assertEqual(c.call("git.publish", args)["push"]["earlier_proofs"], [first, proof])
        self.assertEqual((self.live["body"], self.mergeable()["proof"]), (before.replace(first, third), third))

    def test_a_second_check_that_fails_blocks_the_merge(self):
        sent, _, args = self.again()
        c, args["route"] = self.c, "source"
        c.call("git.publish", args)
        self.mergeable()
        good = c.need("proof", args["candidate"])
        c.put("proof", good["id"], dict(good, run="e" * 32, passed=False, state="failed"))
        text, calls = self.live["body"], len(self.asked())
        self.refused("proof_required", self.mergeable)
        self.refused("proof_required", c.call, "git.publish", args)
        # Sending it again would not help here, so nobody is told to.
        push = c.need("git_effect", sent["push"]["id"])
        self.assertEqual(self.refused("proof_required", publication.check_pull_request, c, push), "")
        self.assertEqual((self.live["body"], len(self.asked())), (text, calls))
        self.assertEqual(c.need("git_effect", sent["push"]["id"])["proof"], good["run"])

    def test_what_people_wrote_in_a_pull_request_stays(self):
        sent, proof, args = self.again()
        c, first, ours, args["route"] = self.c, sent["push"]["proof"], self.live["body"], "source"
        self.live["body"] = 'Please read {"claims": [1]} first.\r\n\r\n' + ours + "\r\n\r\n- [x] Tried on a phone"
        c.call("git.publish", args)
        self.assertEqual(self.live["body"], 'Please read {"claims": [1]} first.\r\n\r\n' + ours.replace(first, proof)
                         + "\r\n\r\n- [x] Tried on a phone")
        # A part of ours that somebody wrote into, or took out, is theirs now. The merge does not depend on it.
        for theirs in (ours.replace(" mw-", " and my note mw-"), "Only my words", "", None):
            with self.subTest(theirs=theirs):
                self.live["body"] = theirs
                pull = c.call("git.publish", args)["pull_request"]
                self.assertEqual((pull["state"], pull["text"], pull["reason"]), ("delivered", "outdated", "changed_by_hand"))
                self.assertEqual(self.live["body"], theirs)
                self.assertEqual(self.mergeable()["proof"], proof)
        # An older version did not write down the number of every pull request.
        effect = c.need("effect", sent["pull_request"]["id"])
        c.put("effect", effect["id"], {k: v for k, v in effect.items() if k != "number"})
        self.assertEqual(c.call("git.publish", args)["pull_request"]["reason"], "number_unknown")
        c.put("effect", effect["id"], effect)
        self.live["body"] = ours
        pull = c.call("git.publish", args)["pull_request"]
        self.assertEqual((pull["text"], "reason" in pull, self.live["body"]), ("current", False, ours.replace(first, proof)))

    def test_a_text_that_could_not_be_changed_is_tried_again(self):
        sent, proof, args = self.again()
        c, first, ours, args["route"] = self.c, sent["push"]["proof"], self.live["body"], "source"
        self.app.response.status = 502
        seen, grant = [], self.app.grant.return_value

        def token(*_):  # Another process already reads the new push, before anything is asked of GitHub.
            with contextlib.closing(sqlite3.connect(next(r[2] for r in c.db.execute("pragma database_list") if r[1] == "main"))) as db:
                seen.append(json.loads(db.execute("select data from records where kind='git_effect' and id=?",
                                                  (sent["push"]["id"],)).fetchone()[0])["proof"])
            return grant

        self.app.grant.side_effect = token
        pull = c.call("git.publish", args)["pull_request"]
        self.assertEqual(seen, [proof])
        self.app.grant.side_effect = None
        self.assertEqual((pull["state"], pull["text"], pull["reason"], self.live["body"]), ("delivered", "outdated", "http_502", ours))
        self.assertEqual(self.mergeable()["proof"], proof, "The push is settled already.")
        self.app.response.status, self.lost = 200, True
        self.assertEqual(c.call("git.publish", args)["pull_request"]["text"], "outdated")
        self.lost = False
        self.assertEqual(c.call("git.publish", args)["pull_request"]["text"], "current")
        self.assertEqual(self.live["body"], ours.replace(first, proof))
        self.assertEqual(self.asked().count("PATCH /pulls/43"), 1, "The one whose answer got lost had arrived.")

    def test_a_pull_request_that_was_refused_or_not_heard_of(self):
        sent, proof, args = self.again()
        c, pull, args["route"] = self.c, sent["pull_request"], "source"
        # Nobody knows whether it was opened. It is not opened for a second time.
        unheard = c.put("effect", pull["id"], dict(pull, state="uncertain"))
        result = c.call("git.publish", args)
        self.assertEqual((result["push"]["proof"], result["pull_request"], self.asked()), (proof, unheard, []))
        # The provider refused it, so there is none yet. It is opened with the check that counts.
        self.live["id"] = 911
        c.put("effect", pull["id"], dict(pull, state="retry", after=0))
        result = c.call("git.publish", args)
        self.assertEqual((result["pull_request"]["state"], self.asked()), ("delivered", ["POST /pulls"]))
        self.assertIn(proof, json.loads(self.request.call_args.kwargs["body"])["body"])

    def test_what_was_sent_is_not_sent_with_another_text(self):
        sent = self.publish(self.sync(), "\n\nWork-Item: Shop/web#42")
        c, pull = self.c, sent["pull_request"]
        def send(action, key, **body):
            return lambda: c.call("integrations.send", dict(route="source", action=action, key=key, body=body))
        self.refused("effect_conflict", send("pr", sent["push"]["id"], title="Other", body="Other", head="agent/x", base="main"))
        self.assertEqual(c.need("effect", pull["id"]), pull)
        self.app.response.status = 401
        self.assertEqual(send("issue", "one", title="First")()["state"], "retry")
        self.refused("effect_conflict", send("issue", "one", title="Second"))

    def test_only_the_text_of_an_own_pull_request_can_be_changed(self):
        sent, _, _ = self.again()
        c, route = self.c, self.c.need("route", "source")
        text = "x mw-" + sent["pull_request"]["id"]
        for number, body in ((44, dict(body=text)), (43, dict(body="x")), (43, dict(body="x mw-" + "a" * 64)),
                             (43, dict(body=text, state="closed")), (43, dict(state="closed")), (43, dict(body=text, base="other"))):
            with self.subTest(number=number, body=body):
                self.refused("github_denied", github_app.tracker, c, route, f"/repos/Shop/web/pulls/{number}", body, "PATCH")
        # Sent through another route, not known to have arrived, or no pull request at all.
        for other in (dict(route="other"), dict(state="uncertain"), dict(state="retry"), dict(action="issue")):
            with self.subTest(other=other):
                effect = c.need("effect", sent["pull_request"]["id"])
                c.put("effect", effect["id"], dict(effect, **other))
                self.refused("github_denied", github_app.tracker, c, route, "/repos/Shop/web/pulls/43", dict(body=text), "PATCH")
                c.put("effect", effect["id"], effect)
        # Without a body it can only be read.
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.refused("github_denied", github_app.tracker, c, route, "/repos/Shop/web/pulls/43", None, method)
        self.assertEqual(self.asked(), [])
        github_app.tracker(c, route, "/repos/Shop/web/pulls/43", dict(body=text), "PATCH")
        self.assertEqual(self.asked(), ["PATCH /pulls/43"])

    def test_only_the_pull_requests_of_the_factorys_own_branches_can_be_listed(self):
        self.again()
        c, route = self.c, self.c.need("route", "source")
        start, rest = "/repos/Shop/web/pulls?state=all&head=Shop:", "&per_page=100"
        for path, body, method in ((start + "main" + rest, None, None), (start + "agent/MW-1" + rest + "&page=2", None, None),
                                   (start + "agent/MW-1" + rest, None, "DELETE"), (start + "agent/MW-1" + rest, dict(state="closed"), "PATCH"),
                                   ("/repos/Shop/other/pulls?state=all&head=Shop:agent/MW-1" + rest, None, None)):
            with self.subTest(path=path, method=method), self.assertRaises(Error):
                github_app.tracker(c, route, path, body, method)
        self.assertEqual(self.asked(), [])
        github_app.tracker(c, route, start + "agent/MW-1" + rest, None, None)
        self.assertEqual(self.asked(), ["GET /pulls?state=all&head=Shop:agent/MW-1" + rest])
        self.assertEqual(self.app.grant.call_args.args[1]["permissions"], {"pull_requests": "read"})

    def test_the_answer_about_another_pull_request_changes_nothing(self):
        _, _, args = self.again()
        self.live["number"] = 44
        pull = self.c.call("git.publish", dict(args, route="source"))["pull_request"]
        self.assertEqual((pull["text"], pull["reason"], self.asked()), ("outdated", "invalid_response", ["GET /pulls/43"]))

    def test_a_pull_request_sent_through_any_route_is_not_forgotten(self):
        sent, proof, args = self.again()
        c, pull, route = self.c, sent["pull_request"], self.c.need("route", "source")
        c.put("route", "another", {**{k: v for k, v in route.items() if k != "rev"}, "id": "another"})
        c.put("effect", digest([c.instance, "another", "pr", sent["push"]["id"]]), {k: v for k, v in dict(pull, route="another").items() if k != "rev"})
        c.delete("effect", pull["id"])
        self.refused("route_required", c.call, "git.publish", args)
        self.assertEqual(c.need("git_effect", sent["push"]["id"])["proof"], sent["push"]["proof"])

    def test_what_a_person_approved_needs_a_new_approval(self):
        t, args = self.handoff()
        c, old, push = self.c, self.plan, publication.invoke

        def down(context, remote, *command):
            if command[0] == "push":
                raise Error("unavailable")
            return push(context, remote, *command)

        with mock.patch.object(publication, "invoke", down):
            self.refused("unavailable", c.call, "git.publish", args)
        proof = c.call("check.run", dict(candidate=t["candidate"], fresh=True))["run"]
        self.assertIn("approve", self.refused("review_approval", c.call, "git.publish", args))
        plan = c.call("git.publish", {k: v for k, v in args.items() if k != "approve"})
        self.assertEqual((plan["proof"], old["proof"] != proof), (proof, True))
        self.assertEqual(c.need("ticket", t["id"])["review_submission"], old, "Asking changes nothing.")
        approved = self.live["body"].replace(old["proof"], proof)
        # Somebody writes into the text before it is read back. That is not what was approved, and it is not put right by itself.
        self.live["body"] = approved.replace("Clarify the guide", "Anything else")
        for _ in range(2):
            self.refused("review_disclosure", c.call, "git.publish", dict(args, approve=plan["plan_sha256"]))
        self.assertEqual(self.asked().count("POST /pulls"), 1)
        self.assertFalse([call for call in self.asked() if call.startswith("PATCH")])
        self.live["body"] = approved
        sent = c.call("git.publish", dict(args, approve=plan["plan_sha256"]))
        self.assertEqual((sent["push"]["proof"], sent["push"]["earlier_proofs"]), (proof, [old["proof"]]))
        self.assertEqual(sent["review_handoff"], dict(plan, item=911, number=43))

    def test_an_approved_pull_request_that_may_be_out_is_not_approved_again(self):
        t, args = self.handoff()
        self.live["draft"] = True  # So it was sent, and is not confirmed.
        self.refused("review_request", self.c.call, "git.publish", args)
        self.c.call("check.run", dict(candidate=t["candidate"], fresh=True))
        calls = len(self.request.call_args_list)
        effect, = self.c.all("effect")
        for state in ("delivered", "uncertain", "dispatching"):
            effect = self.c.put("effect", effect["id"], dict(effect, state=state))
            for given in (args, {k: v for k, v in args.items() if k != "approve"}):
                with self.subTest(state=state, approve="approve" in given):
                    self.assertIn("by hand", self.refused("review_changed", self.c.call, "git.publish", given))
        self.assertEqual(len(self.request.call_args_list), calls)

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
