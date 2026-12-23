"""Exercise issue recurrence against an independent receiver and a reopened ledger."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
from core import Context, Error, canonical
import github_app


class IssueComment(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "home"
        self.open(True)
        self.app = self.c.put("github_app", "source", dict(project="shop", repo="web", enabled=True,
            repository="org/web", repository_id=12, github=dict(app_id=55), actions=["sync", "issues"], label="gate"))
        self.item = dict(id=901, number=8, repository_url="https://api.github.com/repos/org/web",
                         labels=[dict(name="Gate")], state="open", updated_at="2026-01-02T00:00:00Z",
                         locked=False, title="Issue", body="private issue", comments=0)
        self.args = dict(id="source", number=8, key="run-518-1", body="private note")
        self.received, self.calls = [], []
        self.loss = self.lag = self.drop = False
        self.enterContext(patch.object(github_app, "api", self.provider))

    def open(self, init):
        self.c = Context(self.root, "example", init)
        self.addCleanup(self.c._writer_lock.close)
        self.addCleanup(self.c.db.close)

    def restart(self):
        self.c.db.rollback()
        self.c.db.close()
        self.c._writer_lock.close()
        self.open(False)

    def provider(self, context, app, method, path, permissions, body=None):
        self.assertEqual(context, self.c)
        self.calls.append((method, path))
        if method == "GET":
            self.assertEqual(permissions, {"issues": "read"})
            if path == "/issues/8":
                return copy.deepcopy(self.item)
            self.assertTrue(path.startswith("/issues/8/comments?per_page=100&page="))
            start = (int(path.split("=")[-1])-1)*100
            return [] if self.lag else copy.deepcopy(self.received[start:start+100])
        self.assertEqual((method, path, permissions), ("POST", "/issues/8/comments", {"issues": "write"}))
        self.assertEqual(self.c.all("github_effect")[-1]["state"], "uncertain")
        row = dict(id=710+len(self.received), issue_url=self.item["repository_url"]+"/issues/8",
                   body=body["body"], user=dict(type="Bot"), performed_via_github_app=dict(id=55))
        if not self.drop:
            self.received.append(row)
            self.item.update(comments=len(self.received), updated_at="2026-01-02T01:00:00Z")
        if self.loss:
            raise Error("lost_response")
        return row

    def invoke(self, **kw):
        v = self.c.call("github.comment", dict(self.args, **kw))
        for text in ("private issue", "private note", "run-518-1"):
            self.assertNotIn(text, canonical(v))
            self.assertNotIn(text, canonical(self.c.all("github_effect")))
        return v

    def test_lost_response_and_index_lag_never_repeat(self):
        plan = self.invoke()
        self.assertFalse(self.c.all("github_effect"))
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.c.commit()
        self.loss = True
        approval = plan["plan_sha256"]
        with self.assertRaisesRegex(Error, "lost_response"):
            self.invoke(approve=approval)
        self.restart()
        self.lag = True
        with self.assertRaises(Error):
            self.invoke(approve=approval)
        self.assertEqual(self.c.all("github_effect")[0]["state"], "uncertain")
        self.lag = False
        count = len(self.calls)
        self.assertEqual(self.invoke()["state"], "uncertain")
        self.assertEqual(len(self.calls), count)
        with self.assertRaisesRegex(Error, "github_approval"):
            self.invoke(approve="a" * 64)
        receipt = self.invoke(approve=approval)
        self.assertEqual((receipt["state"], receipt["receipt"]["comment"]), ("confirmed", 710))
        self.assertEqual(self.invoke(approve=approval), receipt)
        self.assertEqual(self.invoke(), receipt)
        with self.assertRaises(Error):
            self.invoke(body="different", approve=approval)
        with self.assertRaises(Error):
            self.invoke(number=9)
        self.assertEqual(sum(method == "POST" for method, _ in self.calls), 1)

    def test_returned_id_outlives_lag_and_excludes_another_matching_comment(self):
        args = dict(approve=self.invoke()["plan_sha256"])
        self.c.commit()

        def alternate(*a):
            answer = self.provider(*a)
            if a[2] == "POST":
                self.lag = True
                return dict(answer, id=8000)
            return answer

        with patch.object(github_app, "api", alternate), self.assertRaisesRegex(Error, "github_incomplete"):
            self.invoke(**args)
        self.restart()
        self.lag = False
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.invoke(**args)
        self.restart()
        effect = self.invoke()
        self.assertEqual((effect["state"], effect["acknowledged"]), ("uncertain", 8000))
        self.received[0]["id"] = 8000
        self.assertEqual(self.invoke(**args)["receipt"]["comment"], 8000)
        self.c.commit()
        self.restart()
        self.assertEqual(self.invoke(**args)["receipt"]["comment"], 8000)
        self.assertEqual(sum(m == "POST" for m, _ in self.calls), 1)

    def test_malformed_acknowledgement_is_not_a_lost_response(self):
        for i, result in enumerate(([], {}, dict(id=True), dict(id=-1), dict(id=0), dict(id="710"))):
            self.args["key"] = "bad-" + str(i)
            args = dict(approve=self.invoke()["plan_sha256"])
            self.c.commit()

            def bad(*a):
                answer = self.provider(*a)
                return result if a[2] == "POST" else answer

            with patch.object(github_app, "api", bad), self.assertRaisesRegex(Error, "github_uncertain"):
                self.invoke(**args)
            self.restart()
            with self.assertRaisesRegex(Error, "github_uncertain"):
                self.invoke(**args)
            self.assertEqual(self.invoke()["state"], "uncertain")
            self.assertEqual(sum(m == "POST" for m, _ in self.calls), i + 1)

    def test_revocation_after_acknowledgement_stops_readback(self):
        approval = self.invoke()["plan_sha256"]
        commit = self.c.commit
        calls = []

        def revoke():
            commit()
            if self.received:
                self.c.put("github_app", "source", dict(self.app, enabled=False))
                calls.extend(self.calls)

        with patch.object(self.c, "commit", side_effect=revoke), self.assertRaisesRegex(Error, "github_changed"):
            self.invoke(approve=approval)
        self.assertEqual(self.calls, calls)
        self.assertEqual(sum(m == "POST" for m, _ in calls), 1)
        self.c.commit()
        self.restart()
        with self.assertRaises(Error):
            self.invoke(approve=approval)
        self.assertEqual(self.calls, calls)
        effect, = self.c.all("github_effect")
        self.assertEqual((effect["state"], effect["acknowledged"]), ("uncertain", 710))

    def test_distinct_attempts_and_stale_preview(self):
        a = self.invoke()
        b = self.invoke(key="run-518-2")
        self.invoke(approve=a["plan_sha256"])
        with self.assertRaisesRegex(Error, "github_approval"):
            self.invoke(key="run-518-2", approve=b["plan_sha256"])
        approval = self.invoke(key="run-518-2")["plan_sha256"]
        self.invoke(key="run-518-2", approve=approval)
        self.assertEqual(len(self.received), 2)
        self.assertNotEqual(self.received[0]["body"], self.received[1]["body"])

    def test_missing_or_counterfeit_receipt_does_not_settle(self):
        a = self.invoke()["plan_sha256"]
        self.loss = True
        with self.assertRaises(Error):
            self.invoke(approve=a)
        row, = self.received
        missing = {k: v for k, v in row.items() if k != "performed_via_github_app"}
        for data in ([], [missing], [row, dict(id=713, body=None)], [row, dict(id=True, body="elsewhere")],
                     [dict(row, user="Bot")], [dict(row, performed_via_github_app="55")],
                     [dict(row, performed_via_github_app=None)],
                     [dict(row, performed_via_github_app=dict(id=54))],
                     [dict(row, issue_url="https://api.github.com/repos/org/web/issues/9")],
                     [dict(row, body="edited "+row["body"])], [row, dict(row, id=713)], [row, row]):
            self.received = data
            self.item["comments"] = len(data)
            with self.assertRaises(Error):
                self.invoke(approve=a)
            self.assertEqual(self.c.all("github_effect")[0]["state"], "uncertain")
        self.assertEqual(sum(m == "POST" for m, _ in self.calls), 1)

    def test_malformed_issue_or_incomplete_page_never_authorizes_a_comment(self):
        for key, value in (("number", 8.0), ("id", 0), ("id", -1), ("id", True), ("id", 901.0)):
            with patch.dict(self.item, {key: value}), self.assertRaises(Error):
                self.invoke()
        self.item["comments"] = 1
        for row in (None, {}, dict(id=1), dict(id=True, body="x"), dict(id=0, body="x"),
                    dict(id=2.0, body="x"), dict(id=1, body=None), dict(id=1, body=[])):
            self.received = [row]
            with self.assertRaisesRegex(Error, "github_incomplete"):
                self.invoke()
        self.assertFalse(self.c.all("github_effect"))
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    def test_recovery_requires_integer_issue_and_app_identities(self):
        approval = self.invoke()["plan_sha256"]
        self.loss = True
        with self.assertRaisesRegex(Error, "lost_response"):
            self.invoke(approve=approval)
        self.restart()
        row, = self.received
        for obj, field in ((self.item, "number"), (self.item, "id"), (row["performed_via_github_app"], "id")):
            with self.subTest(field=field):
                original = obj[field]
                obj[field] = float(original)
                with self.assertRaises(Error):
                    self.invoke(approve=approval)
                self.restart()
                self.assertEqual(self.invoke()["state"], "uncertain")
                obj[field] = original
        self.assertEqual(self.invoke(approve=approval)["receipt"]["comment"], row["id"])
        self.assertEqual(sum(m == "POST" for m, _ in self.calls), 1)

    def test_missing_commit_and_rebind_cannot_retry(self):
        a = self.invoke()["plan_sha256"]
        self.drop = True
        with self.assertRaises(Error):
            self.invoke(approve=a)
        self.c.put("github_app", "source", self.app)
        with self.assertRaisesRegex(Error, "effect_conflict"):
            self.invoke()
        self.assertFalse(self.received)
        self.assertEqual(sum(m == "POST" for m, _ in self.calls), 1)

    def test_changed_binding_after_intent_cannot_send(self):
        approval = self.invoke()["plan_sha256"]
        commit = self.c.commit

        def revoke():
            commit()
            self.c.put("github_app", "source", dict(self.app, enabled=False))

        with patch.object(self.c, "commit", side_effect=revoke), self.assertRaisesRegex(Error, "github_changed"):
            self.invoke(approve=approval)
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.assertEqual(self.c.all("github_effect")[0]["state"], "uncertain")

    def test_marker_collision_and_missing_page_stop_before_submission(self):
        plan = self.invoke()
        self.received = [dict(id=1, body="mentions mw-comment-" + plan["key"])]
        with self.assertRaisesRegex(Error, "github_incomplete"):
            self.invoke()
        self.item.update(comments=1)
        with self.assertRaisesRegex(Error, "github_existing_comment"):
            self.invoke(approve=plan["plan_sha256"])
        self.assertFalse(self.c.all("github_effect"))
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    def test_denied_or_moved_destination(self):
        for kw in (dict(key=""), dict(number=True), dict(body=""), dict(body="Bearer abc"),
                   dict(body="x"*5500), dict(approve="bad"), dict(untrusted=True)):
            with self.assertRaises(Error):
                self.invoke(**kw)
        for delta in (dict(locked=True), dict(state="closed"), dict(labels=[]), dict(pull_request={}),
                      dict(repository_url="https://api.github.com/repos/elsewhere/web")):
            with patch.dict(self.item, delta), self.assertRaises(Error):
                self.invoke()
        with patch.object(self.c, "actor", "worker"), self.assertRaises(Error):
            self.invoke()
        for delta in (dict(enabled=False), dict(actions=["sync"])):
            self.c.put("github_app", "source", dict(self.app, **delta))
            with self.assertRaises(Error):
                self.invoke()
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.assertFalse(self.c.all("github_effect"))

    def test_second_page_and_existing_marker(self):
        self.received = [dict(id=i, body="prior") for i in range(1, 101)]
        self.item.update(comments=100)
        plan = self.invoke()
        self.invoke(approve=plan["plan_sha256"])
        self.assertEqual(len(self.received), 101)
        self.c.delete("github_effect", self.c.all("github_effect")[0]["id"])
        with self.assertRaises(Error):
            self.invoke()
        self.assertEqual(sum(m == "POST" for m, _ in self.calls), 1)
