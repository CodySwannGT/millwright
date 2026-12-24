"""Exercise an opt-in incident writer against an independent issue and comment store."""
import copy
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import github_app
import report_writer
from core import Context, Error, canonical


class Incident(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.open("controller", True)
        self.app = self.c.put("github_app", "source", dict(project="shop", repo="web", enabled=True,
            repository="org/web", repository_id=12, github=dict(app_id=55, installation_id=89),
            actions=["sync", "reports"], label="gate"))
        self.c.put("route", "source", dict(github_app="source", project="shop", actions=["sync"], enabled=True))
        self.writer = report_writer.location(self.c, self.app)[0]
        report_writer.register(self.c, self.app, report_writer.registration(self.c, self.app))
        self.args = dict(id="source", key="run-101-1", title="Build stopped", body="Private details", labels=["bug"])
        self.issues, self.comments, self.sent = [], {}, []
        self.base = "https://api.github.com/repos/org/web"
        self.actor = dict(performed_via_github_app=dict(id=55), user=dict(type="Bot"))
        self.loss = self.lag = False
        self.reply = lambda v: v
        self.enterContext(patch.object(github_app, "api", self.receive))
        self.c.commit()

    def open(self, name, init=False):
        self.c = Context(self.root / name, "run", init)
        self.addCleanup(self.c.close)

    def issue(self, **kw):
        number = len(self.issues) + 1
        item = dict(id=800+number, number=number, repository_url=self.base, title=self.args["title"],
                    labels=[dict(name="Gate")], locked=False, state="open", comments=0, body="previous",
                    updated_at="2026-01-01T00:00:00Z")
        item.update(kw)
        self.issues.append(item)
        self.comments[number] = []
        return item

    def receive(self, c, app, method, path, permissions, body=None):
        self.assertEqual(app["repository"], "org/web")
        if method == "GET":
            self.assertEqual(permissions, {"issues": "read"})
            if "?" not in path:
                return copy.deepcopy(self.issues[int(path.split("/")[-1])-1])
            name, query = path.split("?")
            start = (int(query.split("=")[-1])-1)*100
            if name == "/issues":
                self.assertRegex(query, "^state=(open|all)&sort=created&direction=asc")
                rows = [x for x in self.issues if x["state"] == "open" or query.startswith("state=all&")]
            elif name == "/labels":
                rows = [dict(id=2, name="Gate"), dict(id=3, name="bug")]
            else:
                self.assertRegex(name, r"^/issues/\d+/comments$")
                rows = self.comments[int(name.split("/")[2])]
            return [] if self.lag else copy.deepcopy(rows[start:start+100])
        self.assertEqual((method, permissions), ("POST", {"issues": "write"}))
        self.assertEqual(c.all("github_effect")[-1]["state"], "uncertain")
        self.sent.append(path)
        if path == "/issues":
            self.assertEqual(body["labels"], ["bug", "gate"])
            result = self.issue(**self.actor, title=body["title"], body=body["body"],
                                labels=[dict(id={"bug": 3, "gate": 2}[x], name=x) for x in body["labels"]])
        else:
            number = int(path.split("/")[2])
            self.assertEqual((path, set(body)), (f"/issues/{number}/comments", {"body"}))
            rows = self.comments[number]
            result = dict(**self.actor, id=1501+len(rows), issue_url=self.base+f"/issues/{number}", **body)
            rows.append(result)
            self.issues[number-1]["comments"] = len(rows)
        if self.loss:
            raise Error("response_lost")
        return self.reply(copy.deepcopy(result))

    def call(self, **changes):
        result = self.c.call("github.report", dict(self.args, **changes))
        for value in ("Private details", "Build stopped", "run-101-1"):
            self.assertNotIn(value, canonical([result, self.c.all("github_effect")]))
            self.assertNotIn(value, self.writer.read_text())
        return result

    def send(self, **changes):
        return self.call(approve=self.call(**changes)["plan_sha256"], **changes)

    def test_open_append_replay_and_reopen_after_closure(self):
        self.issue(pull_request={})
        preview = self.call()
        self.assertEqual((preview["action"], preview["label_ids"]), ("create", [3, 2]))
        self.assertFalse(self.sent or self.c.all("github_effect"))
        first = self.send()
        self.assertEqual(first["receipt"], dict(issue=802, number=2))
        self.assertEqual(first, self.call())
        second = self.send(key="run-101-2")
        self.assertEqual(second["receipt"], dict(issue=802, number=2, comment=1501))
        self.assertEqual(second, self.call(key="run-101-2"))
        self.issues[1]["state"] = "closed"
        self.assertEqual(self.send(key="run-102")["receipt"]["number"], 3)
        self.assertEqual(self.sent, ["/issues", "/issues/2/comments", "/issues"])

    def test_rollback_before_intent_and_lag_after_acceptance(self):
        self.c.close()
        shutil.copytree(self.root / "controller", self.root / "copy")
        self.open("controller")
        preview = self.call()
        self.loss = True
        with self.assertRaisesRegex(Error, "response_lost"):
            self.call(approve=preview["plan_sha256"])
        self.c.close()
        self.open("copy")
        self.assertFalse(self.c.all("github_effect"))
        pending = self.c.call("github.reports", dict(id="source"))
        self.assertEqual(pending["confirmed"], 0)
        self.assertEqual([x["key"] for x in pending["pending"]], [preview["scope"]["key"]])
        self.lag = True
        self.assertEqual(self.call()["state"], "uncertain")
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.call(approve=preview["plan_sha256"])
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.call(key="late")
        self.lag = False
        self.assertEqual(self.call(approve=preview["plan_sha256"])["state"], "confirmed")
        self.assertEqual(self.sent, ["/issues"])

    def test_missing_receipt_and_edited_append_after_shutdown(self):
        self.issue()
        approval = self.call()["plan_sha256"]
        self.loss = True
        with self.assertRaisesRegex(Error, "response_lost"):
            self.call(approve=approval)
        self.c.close()
        self.open("controller")
        row, = self.comments[1]
        for delta in (dict(user=dict(type="User")), dict(performed_via_github_app=None),
                      dict(performed_via_github_app=dict(id=55.0)), dict(body="edited"+row["body"]),
                      dict(issue_url=self.base+"/issues/80")):
            with patch.dict(row, delta), self.assertRaises(Error):
                self.call(approve=approval)
        self.assertEqual(self.call(approve=approval)["receipt"]["comment"], 1501)
        self.assertEqual(self.sent, ["/issues/1/comments"])

    def test_missing_app_origin_edited_labels_or_duplicate_creation_stays_uncertain(self):
        approval = self.call()["plan_sha256"]
        self.loss = True
        with self.assertRaises(Error):
            self.call(approve=approval)
        item, = self.issues
        for delta in (dict(labels=[dict(name="gate")]), dict(labels=[None]), dict(labels=None),
                      dict(labels=[dict(name="gate", id=2), dict(name="bug", id=4)]),
                      dict(performed_via_github_app=None),
                      dict(performed_via_github_app=dict(id=56)), dict(body="changed"+item["body"]),
                      dict(title="another"), dict(pull_request={}), dict(user=dict(type="User"))):
            with patch.dict(item, delta), self.assertRaises(Error):
                self.call(approve=approval)
        self.issue(**dict(item, id=802, number=2))
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.call(approve=approval)
        self.assertEqual(self.sent, ["/issues"])

    def test_invalid_acknowledgment_never_turns_into_a_lost_response(self):
        self.reply = lambda v: dict(v, id=True)
        approval = self.call()["plan_sha256"]
        for _ in range(2):
            with self.assertRaisesRegex(Error, "github_uncertain"):
                self.call(approve=approval)
            self.c.close()
            self.open("controller")
        self.assertEqual(self.sent, ["/issues"])

    def test_different_receiver_id_prevents_confirmation(self):
        self.issue()
        self.reply = lambda v: dict(v, id=v["id"]+1)
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.send()
        self.assertEqual(self.call()["state"], "uncertain")
        self.assertEqual(len(self.sent), 1)

    def test_exact_item_and_brand_new_preview_required(self):
        new = self.call()["plan_sha256"]
        item = self.issue()
        with self.assertRaisesRegex(Error, "github_approval"):
            self.call(approve=new)
        approval = self.call()["plan_sha256"]
        for delta in (dict(id=902), dict(state="closed"), dict(title="another"), dict(labels=[]),
                      dict(locked=True), dict(body="updated"), dict(comments=1), dict(pull_request={})):
            with patch.dict(item, delta), self.assertRaises(Error):
                self.call(approve=approval)
        self.issue()
        with self.assertRaisesRegex(Error, "github_ambiguous"):
            self.call()
        self.assertFalse(self.sent or self.c.all("github_effect"))

    def test_second_page_and_conflicting_number(self):
        for _ in range(100):
            self.issue(title="Another report")
        item = self.issue()
        self.assertEqual(self.call()["number"], 101)
        for delta in (dict(number=1), dict(id=801), dict(number=True), dict(repository_url="other")):
            with patch.dict(item, delta), self.assertRaisesRegex(Error, "github_incomplete"):
                self.call()
        self.assertFalse(self.sent)

    def test_existing_marker_and_missing_thread_block_submission(self):
        p = self.call()
        self.issue(title="Another report", body="mw-report-"+p["scope"]["key"])
        with self.assertRaisesRegex(Error, "github_existing_report"):
            self.call(approve=p["plan_sha256"])
        self.send(key="second")
        self.issues.pop()
        with self.assertRaisesRegex(Error, "github_uncertain"):
            self.call(key="third")
        self.assertEqual(len(self.sent), 1)

    def test_hidden_or_renamed_thread_and_closed_marker(self):
        key = self.call()["scope"]["key"]
        old = self.issue(state="closed", body="mw-report-" + key)
        with self.assertRaisesRegex(Error, "github_existing_report"):
            self.call()
        self.send(key="next")
        active = self.issues[-1]
        with patch.dict(active, title="another"), self.assertRaisesRegex(Error, "github_uncertain"):
            self.call(key="later")
        active["state"] = "closed"
        replacement = self.issue()
        self.assertEqual(self.call(key="later")["number"], replacement["number"])
        with patch.dict(old, state="open"), self.assertRaisesRegex(Error, "github_ambiguous"):
            self.call(key="later")
        self.assertEqual(len(self.sent), 1)

    def test_scope_public_content_and_authority(self):
        for delta in (dict(title=""), dict(title="a\nb"), dict(labels=["none"]), dict(labels=["bug", "BUG"]),
                      dict(labels="bug"), dict(labels=["bad,labels"]), dict(key=[]), dict(body="Bearer abc"),
                      dict(body="mw-report-abc"), dict(body=""), dict(other="untrusted"), dict(approve="bad")):
            with self.subTest(keys=list(delta)), self.assertRaises(Error):
                self.call(**delta)
        with patch.object(self.c, "actor", "worker"), self.assertRaises(Error):
            self.call()
        for delta in (dict(enabled=False), dict(actions=["sync", "issues"])):
            self.c.put("github_app", "source", dict(self.app, **delta))
            with self.assertRaises(Error):
                self.call()
        self.assertFalse(self.sent or self.c.all("github_effect"))

    def test_changed_authority_after_commit_cannot_post(self):
        original = self.c.commit

        def disable():
            original()
            self.c.put("github_app", "source", dict(self.app, enabled=False))

        with patch.object(self.c, "commit", side_effect=disable), self.assertRaisesRegex(Error, "github_changed"):
            self.send()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.c.all("github_effect")[0]["state"], "uncertain")

    def test_journal_competitor_loss_and_partial_record(self):
        with report_writer.journal(self.c, self.app), self.assertRaisesRegex(Error, "report_writer_offline"):
            self.call()
        with self.writer.open("ab") as f:
            f.write(b'{"broken"')
        with self.assertRaisesRegex(Error, "report_history"):
            self.call()
        self.writer.rename(self.writer.with_suffix(".offline"))
        with self.assertRaisesRegex(Error, "report_writer_offline"):
            report_writer.registration(self.c, self.app)
        with self.assertRaises(Error):
            self.call()
        self.assertFalse(self.sent)

    def test_restored_route_stays_blocked_until_reconnection(self):
        route = self.c.need("route", "source")
        preview = self.call()
        self.c.put("route", "source", dict(route, enabled=False))
        with self.assertRaisesRegex(Error, "github_disabled"):
            self.call(approve=preview["plan_sha256"])
        self.assertFalse(self.sent)

    def test_stale_writer_store_cannot_replace_current_receipts(self):
        before = self.writer.read_bytes()
        self.send()
        self.assertEqual(self.c.call("github.reports", dict(id="source")), dict(pending=[], confirmed=1))
        self.writer.write_bytes(before)
        for key in ("run-101-1", "new"):
            with self.assertRaisesRegex(Error, "report_history"):
                self.call(key=key)
        self.assertEqual(len(self.sent), 1)

    def test_second_independent_instance_cannot_be_the_reporter(self):
        self.c.close()
        self.open("other", True)
        with self.assertRaisesRegex(Error, "report_writer_conflict"):
            report_writer.registration(self.c, self.app)
        self.assertFalse(self.sent)

    def test_reuse_differs_from_changed_receiver_input(self):
        p = self.call()
        self.send()
        for delta in (dict(title="updated"), dict(body="new"), dict(labels=[]), dict(approve="other")):
            with self.assertRaises(Error):
                self.call(**delta)
        self.assertEqual(self.call(approve=p["plan_sha256"])["state"], "confirmed")
        self.assertEqual(self.sent, ["/issues"])
