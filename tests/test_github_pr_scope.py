"""Check the token requests at the GitHub App boundary for a private repository."""

import unittest

import test_github_work_item
import github_app
from core import Error


class PullRequestScope(unittest.TestCase):
    def setUp(self):
        self.flow = test_github_work_item.GitHubWorkItem()
        self.addCleanup(self.flow.doCleanups)
        self.flow.setUp()

    def test_private_pull_can_read_heads_without_contents_write(self):
        ticket = self.flow.sync()
        self.flow.publish(ticket, "\n\nWork-Item: Shop/web#42", upstream=True)
        requests = [call.args[1] for call in self.flow.app.grant.call_args_list]
        pulls = [r for r in requests if "pull_requests" in r["permissions"]]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0]["permissions"], {"contents": "read", "pull_requests": "write"})
        self.assertEqual(pulls[0]["github"]["repository_id"], 1234)
        self.assertNotIn("merge", self.flow.c.need("github_app", "source")["actions"])

    def test_missing_branch_access_stops_before_requesting_a_token(self):
        c = self.flow.c
        app = c.need("github_app", "source")
        grants = dict(app["github"]["permissions"])
        del grants["contents"]
        c.put("github_app", "source", dict(app, github=dict(app["github"], permissions=grants)))
        self.flow.app.grant.reset_mock()
        self.flow.app.provider.reset_mock()
        with self.assertRaisesRegex(Error, "github_permissions"):
            github_app.tracker(c, c.need("route", "source"), "/repos/Shop/web/pulls",
                               {"head": "agent/change", "base": "main", "title": "Change"}, "POST")
        self.flow.app.grant.assert_not_called()
        self.flow.app.provider.assert_not_called()
