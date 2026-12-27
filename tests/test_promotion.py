"""Black-box supervisor restarts and independent GitHub evidence checks."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import BIN, ROOT


spec = importlib.util.spec_from_file_location("promotion_github", ROOT / "scripts/promotion_github.py")
github = importlib.util.module_from_spec(spec)
spec.loader.exec_module(github)


DRIVER = """
import json, sys
from pathlib import Path
job = json.load(sys.stdin)
phase = job["phase"]
action = sys.argv[1]
receipt = Path(phase + ".json")
if action == "inspect":
    print(receipt.read_text() if receipt.exists() else json.dumps(dict(request=job["request"],status="unknown")))
    sys.exit()
with Path("calls").open("a") as out:
    print(phase, file=out)
if Path("interrupt-before-" + phase).exists():
    sys.exit(2)
status = "failed" if Path("fail-" + phase).exists() else "passed"
answer = dict(request=job["request"], commit="b"*40, artifact="c"*64, evidence="d"*64, status=status)
if Path("replace-" + phase).exists():
    answer["artifact"] = "e"*64
receipt.write_text(json.dumps(answer))
if Path("interrupt-after-" + phase).exists():
    sys.exit(2)
print(json.dumps(answer))
"""


class Promotion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.root.chmod(0o700)
        (self.root / "driver.py").write_text(DRIVER)
        config = dict(repository="example/demo", version="1.2.3", parent="1"*40, tree="2"*40,
                      inputs=["driver.py"], targets=["demo"], until=int(time.time())+600)
        (self.root / "promotion.json").write_text(json.dumps(config))
        self.plan = self.cli("plan")["digest"]

    def cli(self, op, *args, fail=False):
        proc = subprocess.run([BIN, "cd", op, "--directory", self.root, *args], capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, int(fail), (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def approve(self):
        self.cli("approve", "--digest", self.plan)

    def calls(self):
        return (self.root / "calls").read_text().splitlines()

    def test_resume_publication_without_duplicate(self):
        self.approve()
        (self.root / "interrupt-after-publish").touch()
        self.cli("run", fail=True)
        self.assertTrue(self.cli("status")["pending"])
        done = self.cli("run")
        self.assertEqual(done["state"], "complete")
        self.assertEqual(done["history"][4]["mode"], "inspect")
        self.assertEqual(self.cli("run"), done)
        self.assertEqual(self.calls(), "qualify build verify draft publish readback canary observe deploy health finish".split())

    def test_unknown_effect_stops(self):
        self.approve()
        (self.root / "interrupt-before-publish").touch()
        self.cli("run", fail=True)
        for _ in range(2):
            self.assertEqual(self.cli("run", fail=True)["state"], "uncertain")
        self.assertEqual(self.calls().count("publish"), 1)
        self.assertNotIn("deploy", self.calls())

    def test_recovery(self):
        self.approve()
        (self.root / "fail-health").touch()
        failed = self.cli("run", fail=True)
        self.assertEqual(failed["state"], "recovered")
        self.assertEqual(failed["failed"], "health")
        self.assertEqual(self.cli("run", fail=True), failed)
        self.assertEqual(self.calls()[-2:], ["health", "rollback"])

    def test_failed_canary_stops_expansion(self):
        self.approve()
        (self.root / "fail-observe").touch()
        (self.root / "fail-rollback").touch()
        self.assertEqual(self.cli("run", fail=True)["state"], "failed")
        self.assertNotIn("deploy", self.calls())
        self.assertEqual(self.calls()[-1], "rollback")

    def test_stale_plan_hold_and_driver_change(self):
        self.cli("approve", "--digest", "0"*64, fail=True)
        self.approve()
        self.cli("hold")
        self.assertEqual(self.cli("run")["state"], "held")
        self.assertFalse((self.root / "calls").exists())
        self.cli("resume", "--digest", self.plan)
        self.assertEqual(self.cli("tick")["phase"], "build")
        (self.root / "driver.py").write_text("raise RuntimeError()")
        self.assertEqual(self.cli("run", fail=True)["error"], "plan_changed")
        self.assertEqual(self.calls(), ["qualify"])

    def test_replaced_artifact(self):
        self.approve()
        (self.root / "replace-draft").touch()
        self.assertEqual(self.cli("run", fail=True)["error"], "artifact_mismatch")
        self.assertNotIn("publish", self.calls())

    def test_bad_check_never_reaches_publisher(self):
        self.approve()
        (self.root / "fail-verify").touch()
        self.assertEqual(self.cli("run", fail=True)["state"], "failed")
        self.assertEqual(self.calls(), ["qualify", "build", "verify"])


class GitHubEvidence(unittest.TestCase):
    def test_trusted_run(self):
        step = dict(name="candidate", conclusion="success")
        job = dict(name="verify", conclusion="success", steps=[step])
        run = dict(headSha="a", event="push", headBranch="main", workflowDatabaseId=3,
                   status="completed", conclusion="success", jobs=[job])

        def valid(**overrides):
            return github.qualifies(dict(run, **overrides), "a", 3, "verify", "candidate")

        self.assertTrue(valid())
        for change in [dict(headSha="b"), dict(event="pull_request"), dict(headBranch="patch"),
                       dict(workflowDatabaseId=4), dict(jobs=[job, job]), dict(conclusion="failure")]:
            self.assertFalse(valid(**change))
        self.assertTrue(valid(jobs=[dict(job, steps=[dict(name="other"), step])]))
        self.assertFalse(valid(status="in_progress"))
        self.assertFalse(valid(jobs=[dict(job, conclusion="failure")]))
        for steps in ([], [dict(step, name="other")], [step, step]):
            self.assertFalse(valid(jobs=[dict(job, steps=steps)]))
        step["conclusion"] = "skipped"
        self.assertFalse(valid())
        commit = dict(tree=dict(sha="t"), parents=[dict(sha="p")])
        self.assertTrue(github.matches_commit(dict(tree="t", parent="p"), commit))
        self.assertFalse(github.matches_commit(dict(tree="t", parent="q"), commit))

    def test_merge_identity(self):
        candidate = dict(tree="reviewed", parent="base")

        def matches(tree, *parents):
            commit = dict(tree=dict(sha=tree), parents=[dict(sha=parent) for parent in parents])
            return github.matches_commit(candidate, commit)

        self.assertTrue(matches("reviewed", "base"))
        self.assertFalse(matches("other", "base"))
        self.assertFalse(matches("reviewed", "other"))
        self.assertFalse(matches("reviewed"))
        self.assertFalse(matches("reviewed", "base", "other"))

    def test_remote_digests_and_tag(self):
        github_client = github.GitHub("example/demo")
        asset = dict(name="archive", digest="sha256:abc", state="uploaded")
        release = dict(id=42, tag_name="v1.0.0", target_commitish="c", draft=False,
                       prerelease=False, assets=[asset], body="notes")
        tag = dict(type="commit", sha="c")
        github_client.api = lambda p: {"/releases/42": release, "/git/ref/tags/v1.0.0": dict(object=tag)}[p]
        args = ("1.0.0", "c", {"archive": "abc"}, "notes", 42)
        self.assertEqual(github_client.release(*args), release)
        tag["sha"] = "unreviewed"
        with self.assertRaises(ValueError):
            github_client.release(*args)
        tag["sha"] = "c"
        asset["digest"] = "sha256:changed"
        with self.assertRaises(ValueError):
            github_client.release(*args)


class QualificationReads(unittest.TestCase):
    def setUp(self):
        self.client = github.GitHub("example/demo")
        self.branch = "/git/ref/heads/main"
        self.commit = "/git/commits/" + "a" * 40

    def interrupted(self, path):
        url = "https://api.github.com/repos/example/demo" + path
        reason = f'Get "{url}": net/http: TLS handshake timeout\n'.encode()
        return subprocess.CalledProcessError(1, "gh", stderr=reason)

    def test_one_fresh_git_read_within_the_original_deadline(self):
        for path in [self.branch, self.commit]:
            with self.subTest(path=path), patch.object(subprocess, "check_output", side_effect=[
                    self.interrupted(path), b'{"current":true}']) as read, patch("sys.stderr") as errors:
                self.assertEqual(self.client.api(path), {"current": True})
                self.assertEqual(read.call_count, 2)
                for args, opts in read.call_args_list:
                    self.assertEqual(args, (["gh", "api", "repos/example/demo" + path],))
                    self.assertEqual(opts["stdin"], subprocess.DEVNULL)
                    self.assertTrue(0 < opts["timeout"] <= 90)
                self.assertTrue(errors.write.called)

    def test_repeated_timeout_and_other_failures_stop(self):
        reason = self.interrupted(self.branch)
        for failure, count in [
            (reason, 2), (self.interrupted(self.commit), 1),
            (subprocess.CalledProcessError(1, "gh", stderr=b"HTTP 403"), 1),
            (subprocess.CalledProcessError(1, "gh", stderr=b"HTTP 429"), 1),
            (subprocess.CalledProcessError(1, "gh", stderr=b"certificate verification failed"), 1),
            (subprocess.TimeoutExpired("gh", 90), 1),
        ]:
            with (self.subTest(error=failure), patch("sys.stderr"),
                  patch.object(subprocess, "check_output", side_effect=failure) as read):
                with self.assertRaises(type(failure)) as err:
                    self.client.head()
                self.assertIs(err.exception, failure)
                self.assertEqual(read.call_count, count)
        with patch.object(subprocess, "check_output", return_value=b"{") as read, self.assertRaises(ValueError):
            self.client.head()
        read.assert_called_once()

    def test_does_not_restart_the_timeout_budget(self):
        failure = self.interrupted(self.branch)
        with (patch.object(github, "monotonic", side_effect=[1, 12, 1, 91]),
              patch.object(subprocess, "check_output", side_effect=[
                  failure, b'{"object":{"sha":"tip"}}', failure]) as read, patch("sys.stderr")):
            self.assertEqual(self.client.head(), "tip")
            self.assertEqual(read.call_args.kwargs["timeout"], 79)
            with self.assertRaises(subprocess.CalledProcessError):
                self.client.head()
            self.assertEqual(read.call_count, 3)

    def test_only_main_and_exact_commit_lookups_are_eligible(self):
        for path in ["/releases/42", "/git/ref/tags/v1", "/git/commits/abc", self.branch + "?ref=other"]:
            with self.subTest(path=path), patch.object(subprocess, "check_output", side_effect=self.interrupted(path)) as read:
                with self.assertRaises(subprocess.CalledProcessError):
                    self.client.api(path)
                read.assert_called_once()
        with patch.object(subprocess, "check_output", side_effect=self.interrupted(self.branch)) as read:
            with self.assertRaises(subprocess.CalledProcessError):
                self.client.gh("api", "repos/example/demo" + self.branch, "-X", "PATCH")
            read.assert_called_once()

    def test_fresh_read_does_not_qualify_a_replaced_merge(self):
        sha = "a" * 40
        config = dict(repository=self.client.repo, tree="tree", parent="base")
        step = dict(name="candidate", conclusion="success")
        job = dict(name="verify", conclusion="success", steps=[step])
        run = dict(headSha=sha, event="push", headBranch="main", workflowDatabaseId=3,
                   status="completed", conclusion="success", jobs=[job], databaseId=9)
        responses = [
            json.dumps(dict(object=dict(sha=sha))), self.interrupted(self.commit),
            json.dumps(dict(sha=sha, tree=dict(sha="tree"), parents=[dict(sha="base")])),
            json.dumps([dict(status="completed", databaseId=9)]), json.dumps(run),
            json.dumps(dict(object=dict(sha="b" * 40))),
        ]
        with patch.object(subprocess, "check_output", side_effect=responses) as read, patch("sys.stderr"):
            with self.assertRaisesRegex(ValueError, "superseded"):
                self.client.ready(config, 3, "verify", "candidate")
            self.assertEqual(read.call_count, len(responses))


class Candidate(unittest.TestCase):
    def test_exact_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tmp, text=True).strip()

            git("init", "-q", "-b", "main")
            git("-c", "user.email=test@example.org", "-c", "user.name=Tests", "commit", "-qm", "initial", "--allow-empty")
            cmd = [BIN, "cd", "candidate", "--repository", "example/demo", "--version", "1.2.3", "--commit"]
            data = json.loads(subprocess.check_output([*cmd, git("rev-parse", "HEAD")], cwd=tmp))
            self.assertEqual(data["tree"], git("rev-parse", "HEAD^{tree}"))
            self.assertNotEqual(subprocess.run([*cmd, "0"*40], cwd=tmp, capture_output=True).returncode, 0)
