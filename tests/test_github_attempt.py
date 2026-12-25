"""Read a single workflow attempt without sending, granting or storing untrusted text."""
import base64
import copy
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
import github_app
from core import Context, Error, canonical, digest


class Attempt(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = Context(root / "controller", "read", True)
        self.addCleanup(self.c.close)
        self.app = self.c.put("github_app", "web", dict(enabled=True, project="store", repo="site", branch="main",
            repository="org/site", repository_id=43, actions=["attempts"]))
        self.base = "https://api.github.com/repos/org/site"
        self.path = "/actions/runs/12/attempts/2"
        self.latest = "/actions/runs/12/jobs?filter=latest"
        self.sha = "d" * 40
        data = b"name: Internal workflow\n"
        source = ".github/workflows/verify.yml"
        self.file = dict(path=source, type="file", size=len(data), encoding="base64",
                         content=base64.encodebytes(data).decode(),
                         sha=hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest())
        ident = dict(id=43, full_name="org/site")
        self.meta = dict(id=12, workflow_id=4, path=source, event="push", head_branch="main",
            repository=ident, head_repository=dict(ident), head_sha=self.sha, status="completed",
            conclusion="failure", run_attempt=2, url=self.base+"/actions/runs/12", check_suite_id=9,
            jobs_url=self.base+self.path+"/jobs", workflow_url=self.base+"/actions/workflows/4",
            head_commit=dict(id=self.sha, message="Private work"),
            referenced_workflows=[dict(path="tools/job", sha="a"*40)])
        self.args = dict(id="web", run=12, workflow=4, attempt=2, head=self.sha, path=source,
                         caller_sha256=digest(data),
                         groups=dict(build=dict(name="Compile", children=True), publish=dict(name="Publish")))
        self.jobs = [self.job(90, "Compile / test", "failure"), self.job(91, "Publish", "skipped"),
                     self.job(92, "Compile observations")]
        self.requests = []
        self.after = self.meta
        self.selected = []
        self.enterContext(patch.object(github_app, "api", self.receive))

    def job(self, i, name, conclusion="success"):
        return dict(id=i, name=name, run_id=12, run_attempt=2, status="completed", conclusion=conclusion,
                    head_branch="main", head_sha=self.sha, run_url=self.meta["url"],
                    url=self.base+f"/actions/jobs/{i}", check_run_url=self.base+f"/check-runs/{i}",
                    created_at="2026-01-01T00:01:01Z", steps=[dict(name="private customer input")])

    def receive(self, c, app, method, path, permissions, body=None):
        self.assertEqual((method, body, app["repository_id"]), ("GET", None, 43))
        self.requests.append(path)
        if path.startswith("/contents/"):
            self.assertEqual(path, "/contents/"+self.file["path"]+"?ref="+self.sha)
            self.assertEqual(permissions, {"contents": "read"})
            return copy.deepcopy(self.file)
        self.assertEqual(permissions, {"actions": "read"})
        if path == self.path:
            return copy.deepcopy(self.after if len(self.requests) > 1 else self.meta)
        if path.startswith(self.latest+"&"):
            source = self.selected
        else:
            self.assertTrue(path.startswith(self.path+"/jobs?per_page=100&page="))
            source = self.jobs
        start = 100 * (int(path.split("=")[-1]) - 1)
        return dict(total_count=len(source), jobs=copy.deepcopy(source[start:start+100]))

    def read(self, **override):
        self.requests.clear()
        return self.c.call("github.attempt", dict(self.args, **override))

    def test_report_is_separate_and_metadata_is_bounded(self):
        r = self.read()
        self.assertEqual(r["groups"], dict(build=dict(failure=1), publish=dict(skipped=1)))
        self.assertEqual((r["observed"], r["other"], r["missing"]), (3, 1, []))
        self.assertEqual(r["basis"], "attempt")
        self.assertFalse(r["skip_ci"] or r["grants_execution"])
        self.assertEqual((r["attempt"], r["run"], r["workflow"], r["repository_id"]), (2, 12, 4, 43))
        self.assertEqual(self.requests[0::3], [self.path, self.path])
        self.assertEqual(len(self.requests), 4)
        for fragment in ("Private work", "Compile", "Publish", "private customer", "Internal workflow", "tools/job"):
            self.assertNotIn(fragment, canonical(r))
        self.jobs.reverse()
        self.assertEqual(r, self.read())
        self.jobs[0]["name"] = "different"
        self.assertNotEqual(r["evidence_sha256"], self.read()["evidence_sha256"])
        self.meta["head_commit"]["message"] = "Private work [SKIP ci]"
        self.assertTrue(self.read()["skip_ci"])
        self.assertFalse(self.c.all("report_writer") or self.c.all("github_effect") or self.c.all("ticket"))
        with self.assertRaisesRegex(Error, "denied"):
            self.c.call("github.report", dict(id="web"))

    def test_final_page_and_skipped_caller(self):
        self.jobs = [self.job(i, f"Unrelated {i}") for i in range(1, 101)]
        self.jobs.append(self.job(101, "Compile", "skipped"))
        r = self.read()
        self.assertEqual((r["missing"], r["observed"], r["other"]), (["publish"], 101, 100))
        self.assertEqual(r["groups"]["build"], dict(skipped=1))
        self.assertEqual(len(self.requests), 5)
        self.jobs[-1] = self.jobs[0]
        with self.assertRaisesRegex(Error, "github_incomplete"):
            self.read()

    def test_run_conclusion_does_not_answer_the_job_question(self):
        self.meta["conclusion"] = "cancelled"
        self.jobs[0]["conclusion"] = "cancelled"
        self.jobs[1]["conclusion"] = "failure"
        r = self.read()
        self.assertEqual(r["conclusion"], "cancelled")
        self.assertEqual(r["groups"], dict(build=dict(cancelled=1), publish=dict(failure=1)))
        self.jobs[1]["status"] = "in_progress"
        with self.assertRaisesRegex(Error, "github_attempt_incomplete"):
            self.read()
        self.assertEqual(len(self.requests), 3)

    def test_explicit_evidence_on_an_unfinished_job(self):
        self.meta["conclusion"] = "success"
        self.jobs[0]["conclusion"] = "success"
        self.selected = copy.deepcopy(self.jobs)
        old = dict(self.job(89, "Compile / test", None), status="queued", created_at="2026-01-01T00:01:00Z")
        self.jobs.append(old)
        for key in ("conclusion", "completed_at", "created_at"):
            with self.subTest(key), patch.dict(old, completed_at=None):
                del old[key]
                with self.assertRaisesRegex(Error, "github_attempt_incomplete"):
                    self.read()
            self.assertEqual(len(self.requests), 3)
        with patch.dict(old, status="in_progress", completed_at=None):
            with self.assertRaisesRegex(Error, "github_attempt_incomplete"):
                self.read()
        self.assertEqual(len(self.requests), 3)

    def test_partial_ambiguous_or_wrong_job(self):
        for key, wrong in dict(id=True, url="other", run_url="other", check_run_url="other", run_attempt=1,
                               head_sha="b"*40, head_branch="other", run_id=14, name="", status="in_progress",
                               conclusion=None).items():
            with self.subTest(key), patch.dict(self.jobs[0], {key: wrong}), self.assertRaises(Error):
                self.read()
        for extra in ("Compile", "Publish"):
            self.jobs.append(self.job(200, extra))
            with self.assertRaises(Error):
                self.read()
            self.jobs.pop()
        with self.assertRaises(Error):
            self.read(groups=dict(a=dict(name="Compile", children=True), b=dict(name="Compile / test")))
        with self.assertRaises(Error):
            self.read(approve="no")
        self.assertFalse(self.requests)

    def test_refuse_empty_positive_and_leave_absence_visible(self):
        self.jobs = []
        with self.assertRaises(Error):
            self.read()
        self.meta["conclusion"] = "cancelled"
        r = self.read()
        self.assertEqual((r["observed"], r["basis"], r["missing"]), (0, "empty_cancelled", ["build", "publish"]))

    def test_earlier_queued_entry_requires_independent_latest_projection(self):
        self.meta["conclusion"] = "success"
        self.jobs[0]["conclusion"] = "success"
        self.selected = copy.deepcopy(self.jobs)
        self.jobs += [dict(self.job(89, "Compile / test", None), status="queued",
                           created_at="2026-01-01T00:01:00Z", completed_at=None)]
        out = self.read()
        self.assertEqual((out["observed"], out["superseded"], out["basis"]), (3, 1, "latest"))
        self.assertEqual(out["groups"]["build"], {"success": 1})
        for item, key, bad in [(self.jobs[-1], "status", "completed"), (self.selected[0], "run_attempt", 3),
                               (self.jobs[-1], "created_at", self.jobs[0]["created_at"]),
                               (self.jobs[-1], "completed_at", "later"), (self.jobs[0], "conclusion", "failure"),
                               (self.selected[0], "name", "different"), (self.meta, "conclusion", "failure")]:
            with self.subTest(key), patch.dict(item, {key: bad}), self.assertRaises(Error):
                self.read()
        self.selected.pop()
        with self.assertRaises(Error):
            self.read()

    def test_restored_controller_cannot_use_the_source_before_reconnection(self):
        import ops

        self.assertEqual(self.read()["groups"]["build"], {"failure": 1})
        self.c.put("git_remote", "remote", dict(actions=["fetch", "publish"]))
        ops.invalidate(self.c)
        self.assertTrue(self.c.need("system", "instance")["paused"])
        self.assertFalse(self.c.need("github_app", "web")["enabled"])
        remote = self.c.need("git_remote", "remote")
        self.assertFalse(remote["enabled"] or remote["actions"])
        with self.assertRaisesRegex(Error, "denied"):
            self.read()
        self.assertFalse(self.requests)

    def test_wrong_scope_or_changed_provenance(self):
        for key, value in dict(workflow_id=3, run_attempt=True, id=2, event="pull_request", path="elsewhere",
                               status="in_progress", head_sha="e"*40, head_branch="trunk", repository=dict(id=43),
                               head_repository=dict(id=42, full_name="org/site"), jobs_url="other").items():
            with self.subTest(key), patch.dict(self.meta, {key: value}), self.assertRaisesRegex(Error, "github_"):
                self.read()
        for key, value in dict(type="symlink", encoding="text", sha="9"*40, size=0, content="!").items():
            with self.subTest(key), patch.dict(self.file, {key: value}), self.assertRaisesRegex(Error, "github_"):
                self.read()
        for key, value in dict(workflow=False, attempt=0, run=-1, head="bad", path=".github/workflows/../index",
                               caller_sha256="0"*64, groups={}).items():
            with self.subTest(key), self.assertRaisesRegex(Error, "github_"):
                self.read(**{key: value})
        for key, value in dict(conclusion="success", check_suite_id=80, referenced_workflows=[],
                               head_commit=dict(id=self.sha, message="[skip ci]")).items():
            self.after = dict(self.meta, **{key: value})
            with self.subTest(key), self.assertRaisesRegex(Error, "github_attempt_changed"):
                self.read()

    def test_disabled_worker_and_existing_actions(self):
        with patch.object(self.c, "role", "worker"), self.assertRaisesRegex(Error, "denied"):
            self.read()
        self.c.put("github_app", "web", dict(self.app, enabled=False))
        with self.assertRaisesRegex(Error, "denied"):
            self.read()
        self.c.put("github_app", "web", dict(self.app, actions=["sync", "checks", "reports"]))
        with self.assertRaisesRegex(Error, "denied"):
            self.read()
        self.assertFalse(self.requests)
