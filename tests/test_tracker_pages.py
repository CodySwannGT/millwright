"""A tracker may update the effective queue only from a complete snapshot."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import core
import signals


def linear(nodes, more=False, cursor=None):
    info = dict(hasNextPage=more, endCursor=cursor)
    return dict(data=dict(team=dict(issues=dict(nodes=nodes, pageInfo=info))))


class Pages(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.c = core.Context(Path(d) / "home", core.uid(), True)
        self.addCleanup(self.c.close)
        self.c.call("project.create", dict(id="shop"))
        self.issue = dict(id="1", updatedAt="2026-01-01", title="Record a booking",
                          state=dict(type="started"), priority=1)

    def register(self, provider):
        target = "team/project" if provider == "github" else "team"
        self.c.call("integrations.configure", dict(project="shop", id="tracker", provider=provider,
                    origin="https://example.invalid", target=target, consent=True, hosted=True, actions=["sync"]))

    def sync(self, *pages):
        with patch.object(signals, "http", side_effect=pages) as transport:
            result = self.c.call("integrations.sync", dict(id="tracker"))
            self.assertEqual(transport.call_count, len(pages))
            return result

    def test_ambiguous_end_cannot_commit_a_partial_snapshot(self):
        self.register("linear")
        self.assertTrue(self.sync(linear([self.issue]))["complete"])
        prior = self.c.all("ticket")
        new = dict(self.issue, id="2", title="Unconfirmed booking")
        for page in [linear([new], None), linear([new], 0), linear({}), linear(""), linear([None]),
                     linear([dict(new, state=dict(type=None))])]:
            with self.subTest(page=page):
                result = self.sync(page)
                self.assertFalse(result["complete"])
                self.assertEqual(self.c.all("ticket"), prior)
                self.assertEqual(len(self.c.all("source")), 1)
        self.assertEqual(self.sync(linear([self.issue], True, "next"), linear([new]))["count"], 2)
        self.assertEqual(len(self.c.all("ticket")), 2)

    def test_missing_or_repeated_cursor_drops_the_entire_snapshot(self):
        self.register("linear")
        first = linear([self.issue], True, "A")
        for cursor in [None, "", "A", 123, True]:
            with self.subTest(cursor=cursor):
                self.assertFalse(self.sync(first, linear([], True, cursor))["complete"])
                self.assertFalse(self.c.all("ticket"))
        self.assertTrue(self.sync(linear([]))["complete"])

    def test_jira_cannot_declare_an_object_to_be_an_empty_page(self):
        self.register("jira")
        for issues in ({}, "", None):
            with self.subTest(issues=issues):
                self.assertFalse(self.sync(dict(issues=issues, isLast=True))["complete"])
        self.assertTrue(self.sync(dict(issues=[], isLast=True))["complete"])

    def test_github_requires_an_issue_state_before_import(self):
        self.register("github")
        issue = dict(number=1, title="Confirm a booking", state=None, updated_at="2026-01-01")
        self.assertFalse(self.sync([issue])["complete"])
        self.assertFalse(self.c.all("ticket"))
        self.assertTrue(self.sync([dict(issue, state="open")])["complete"])
        self.assertEqual(len(self.c.all("ticket")), 1)
