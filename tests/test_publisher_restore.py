"""Recovery of published state under freshly authorized read access."""
import copy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git, repo

sys.path.insert(0, str(ROOT / "engine"))
import github_app
from core import Context, Error, canonical, digest


class PublisherRestore(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = self.context("before", True)
        self.source = self.root / "origin"
        repo(self.source, {"guide": "original\n"})
        c.call("project.adopt", dict(id="lab", repos={"web": str(self.source)}))
        self.sha = git(self.source, "rev-parse", "HEAD")
        self.ref = "refs/heads/agent/T"
        git(self.source, "update-ref", self.ref, self.sha)
        self.remote = c.call("git.connect", dict(id="local", project="lab", repo="web",
            url=str(self.source), actions=["fetch", "publish"], zero_charge=True))
        self.push = digest([c.instance, "local", self.remote["rev"], self.ref, self.sha])
        c.put("git_effect", self.push, dict(prior="", remote="local", ref=self.ref, sha=self.sha, state="pending",
              ticket="T", candidate="change", proof="run"))
        self.app = c.put("github_app", "source", dict(project="lab", repo="web", branch="main", enabled=True,
            repository="shop/web", repository_id=12, github=dict(app_id=55, installation_id=61),
            actions=["sync", "issues", "fetch", "publish", "checks", "merge"]))
        c.put("git_remote", "source", dict(github_app="source", project="lab", enabled=True,
              actions=["fetch", "publish"], url="https://github.com/shop/web.git", repo="web"))
        self.item = dict(id=901, number=8, repository_url="https://api.github.com/repos/shop/web", labels=[],
                         state="open", updated_at="2026-01-02T00:00:00Z", locked=False, title="Issue",
                         body="previous", comments=0)
        self.rows, self.writes = [], []
        self.enterContext(patch.object(github_app, "api", self.provider))
        self.args = dict(id="source", number=8, key="run-205", body="report to receiver")
        self.edit = dict(id="source", number=8, changes=dict(body="revised issue"))
        self.comment = self.lose("github.comment", self.args)
        self.issue = self.lose("github.issue", self.edit)
        c.put("github_effect", "complete", dict(state="confirmed"))
        c.put("effect", "ordinary", dict(state="uncertain", action="message"))
        c.commit()

    def context(self, name, init):
        c = Context(self.root/name, "recovery", init)
        self.addCleanup(c.close)
        return c

    def lose(self, operation, args):
        plan = self.c.call(operation, args)
        with self.assertRaisesRegex(Error, "lost_reply"):
            self.c.call(operation, dict(args, approve=plan["plan_sha256"]))
        self.c.commit()
        return plan.get("key", plan["plan_sha256"])

    def provider(self, c, app, method, path, permissions, body=None):
        if method == "GET":
            self.assertEqual(permissions, {"issues": "read"})
            if path == "/issues/8":
                return copy.deepcopy(self.item)
            self.assertTrue(path.startswith("/issues/8/comments?"))
            return copy.deepcopy(self.rows)
        self.writes.append(method)
        if method == "POST":
            self.rows.append(dict(id=903, issue_url=self.item["repository_url"]+"/issues/8", body=body["body"],
                                  performed_via_github_app=dict(id=55), user=dict(type="Bot")))
            self.item["comments"] = 1
        elif method == "PATCH":
            self.item.update(body)
        else:
            self.fail(method)
        raise Error("lost_reply")

    def restore(self):
        key = self.root / "recovery.key"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        output = self.root / "prior.age"
        backup = self.c.call("backup", dict(output=str(output), recipient=recipient))
        self.c.close()
        target = self.context("after", True)
        target.commit()
        receipt = target.call("restore", dict(file=str(output), identity=str(key), sha256=backup["sha256"]))
        target.close()
        self.c = self.context("after", False)
        return receipt

    def read(self, effect, kind="github_effect", **kw):
        return self.c.call("effects.reconcile", dict(kind=kind, effect=effect, **kw))

    def bind(self, **kw):
        self.c.put("github_app", "source", dict(self.app, **kw))

    def test_encrypted_restore_surfaces_all_three_types_and_disables_publishers(self):
        receipt = self.restore()
        c = self.c
        self.assertEqual(receipt["uncertain"], ["ordinary"])
        expected = {("git_effect", self.push), ("github_effect", self.comment), ("github_effect", self.issue)}
        self.assertEqual({(x["kind"], x["id"]) for x in receipt["publications"]}, expected)
        self.assertNotIn("report to receiver", canonical(receipt))
        self.assertNotIn("revised issue", canonical(receipt))
        self.assertFalse(c.need("github_app", "source")["enabled"])
        for remote in c.all("git_remote"):
            self.assertFalse(remote["enabled"])
            self.assertEqual(remote["actions"], [])
        self.assertTrue(c.need("system", "instance")["paused"])
        with self.assertRaisesRegex(Error, "publication_disabled"):
            self.read(self.comment, body=self.args["body"])
        with self.assertRaisesRegex(Error, "publication_disabled"):
            self.read(self.push, "git_effect")
        for kind, key in expected:
            self.assertIn(["publication_reconciliation", kind, key], c.call("health", {})["alerts"])
        self.bind(actions=["sync"])
        self.assertEqual(self.read(self.comment, body=self.args["body"])["receipt"], dict(comment=903))
        self.assertEqual(self.read(self.issue, changes=self.edit["changes"])["receipt"]["issue_state"], "open")
        self.assertEqual(self.writes, ["POST", "PATCH"])
        remote = c.need("git_remote", "local")
        c.call("git.connect", dict(id="local", project="lab", repo="web", url=str(self.source),
               expected=remote["rev"], actions=["fetch"]))
        self.assertEqual(self.read(self.push, "git_effect")["receipt"], self.sha)
        alerts = c.call("health", {})["alerts"]
        self.assertFalse([row for row in alerts if row[0] == "publication_reconciliation"])
        self.assertIn(["effect_reconciliation", "ordinary"], alerts)
        self.assertTrue(c.need("system", "instance")["paused"])

    def test_refused_rebinds_changed_content_and_missing_receipts(self):
        for kw in (dict(enabled=False), dict(repository_id=19), dict(repository="other/web"),
                   dict(actions=["checks"]), dict(github=dict(app_id=55, installation_id=72))):
            self.bind(**kw)
            with self.assertRaisesRegex(Error, "publication_disabled|publication_target"):
                self.read(self.issue, changes=self.edit["changes"])
        self.bind()
        for kw in (dict(changes=dict(body="other")), dict(changes={}), dict(number=8), dict(approve="yes")):
            with self.assertRaisesRegex(Error, "effect_conflict|publication_arguments"):
                self.read(self.issue, **kw)
        with self.assertRaisesRegex(Error, "effect_conflict"):
            self.read(self.comment, body="different comment")
        with patch.dict(self.rows[0], performed_via_github_app=None), self.assertRaisesRegex(Error, "github_uncertain"):
            self.read(self.comment, body=self.args["body"])
        with patch.dict(self.item, body="changed"), self.assertRaisesRegex(Error, "github_uncertain"):
            self.read(self.issue, changes=self.edit["changes"])
        with patch.object(self.c, "actor", "worker"), self.assertRaisesRegex(Error, "denied"):
            self.read(self.issue, changes=self.edit["changes"])
        self.assertEqual(self.c.need("github_effect", self.issue)["state"], "uncertain")
        self.assertEqual(self.c.need("github_effect", self.comment)["state"], "uncertain")
        self.assertEqual(self.writes, ["POST", "PATCH"])

    def test_readback_cannot_push_or_accept_same_hash_at_another_remote(self):
        other = self.root/"copy"
        subprocess.run(["git", "clone", "-q", "--bare", self.source, other], check=True)
        self.assertEqual(git(other, "rev-parse", self.ref), self.sha)
        self.c.put("git_remote", "local", dict(self.remote, url=str(other)))
        with self.assertRaisesRegex(Error, "publication_target"):
            self.read(self.push, "git_effect")
        self.c.put("git_remote", "local", self.remote)
        git(self.source, "update-ref", "-d", self.ref)
        with self.assertRaisesRegex(Error, "remote_reconciliation"):
            self.read(self.push, "git_effect")
        self.assertFalse(git(self.source, "for-each-ref", self.ref))
        git(self.source, "update-ref", self.ref, self.sha)
        observed = self.read(self.push, "git_effect")
        self.assertEqual(self.read(self.push, "git_effect"), observed)
        self.assertEqual(observed["receipt"], self.sha)
