"""Only the GitHub App's verified issue link may label a commit and its published PR."""

import json
import unittest
from unittest import mock

import test_github_app
from test_control import git, patch

import github_app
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

    def publish(self, ticket, trailer="", *, upstream=False):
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
        t = c.call("ticket.revise", dict(ticket=tid, expected=ticket["rev"], changes=changes))
        result = c.call("run", dict(ticket=tid, until="verify"))
        self.assertEqual(result["state"], "integrating", result.get("cause"))
        candidate = c.need("candidate", result["candidate"])
        proof = c.need("proof", candidate["id"])
        self.assertEqual(proof["plan"].get("review_only", False), upstream)

        self.app.response.read.return_value = b'{"id":911,"number":43}'
        args = dict(id="source", route="source", expected=1, candidate=candidate["id"])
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
        self.assertEqual(detail.get("review_only", False), upstream)
        self.assertNotIn("private issue text", payload["body"])
        calls = request.call_count
        self.assertEqual(c.call("git.publish", args), sent)
        self.assertEqual(request.call_count, calls)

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
