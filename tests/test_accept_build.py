"""Release preparation compares outputs without reusing a test verdict."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


script = Path(__file__).resolve().parents[1] / "scripts/accept.py"
spec = importlib.util.spec_from_file_location("installed_accept", script)
accept = importlib.util.module_from_spec(spec)
spec.loader.exec_module(accept)


class AcceptanceBuild(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.repo, "-c", "user.name=Builder", "-c", "user.email=builder@localhost",
             "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args], text=True
        ).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "final"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        (self.repo / "input").write_text("reviewed")
        self.git("add", "input")
        self.git("commit", "-qm", "prepared")
        data = b"independently built archive"
        digest = hashlib.sha256(data).hexdigest()
        self.archive = self.root / "source/dist" / (digest + ".tar.gz")
        self.archive.parent.mkdir(parents=True)
        self.archive.write_bytes(data)
        self.record = dict(state="built", commit=self.git("rev-parse", "HEAD"), ticket="self",
                           base=self.git("rev-parse", "HEAD^"), tree=self.git("rev-parse", "HEAD^{tree}"),
                           platform=digest)
        self.git("commit", "--amend", "-qm", "release")
        self.manifest = dict(revision=self.git("rev-parse", "HEAD"), dirty=False, sha256=digest)

    def compare(self, **updates):
        (self.root / "result.json").write_text(json.dumps(dict(self.record, **updates)))
        return accept.compare_build(self.repo, self.root, self.manifest)

    def test_rebase_and_mismatches(self):
        self.assertNotEqual(self.manifest["revision"], self.record["commit"])
        self.assertEqual(self.compare()["commit"], self.record["commit"])
        for updates in (dict(tree="changed"), dict(base="other"), dict(platform="other"),
                        dict(state="source_verified"), dict(state="verified")):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.compare(**updates)
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "archive changed"):
            self.compare()

    def test_unreviewed_revision(self):
        self.manifest["dirty"] = True
        with self.assertRaises(ValueError):
            self.compare()
        self.manifest["dirty"] = False
        (self.repo / "input").write_text("other")
        with self.assertRaises(ValueError):
            self.compare()
        self.git("commit", "-qam", "different")
        with self.assertRaises(ValueError):
            self.compare()
        self.manifest["revision"] = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "tree or parent"):
            self.compare()


class AcceptanceComparison(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        spec = importlib.util.spec_from_file_location("compare_acceptance", script.with_name("compare_acceptance.py"))
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def run_dir(self, name, rows, **options):
        destination = self.home / name
        destination.mkdir()
        data = b"".join(json.dumps(dict(test=case, op=op, elapsed=duration, ok=reason=="ok", reason=reason,
                                        result="private")).encode()+b"\n" for case, op, reason, duration in rows)
        (destination / "trace.jsonl").write_bytes(data)
        record = dict(mode="accept", arch="arm64", host="Darwin", exit_code=0, package=dict(revision=name),
                      child_cpu=10, elapsed=20, trace_sha256=hashlib.sha256(data).hexdigest())
        (destination / "run.json").write_text(json.dumps(dict(record, **options)))
        return destination

    def test_match_whole_cases_without_exporting_payloads(self):
        a = self.run_dir("before", [("same","read","ok",4), ("same","write","denied",2),
                                    ("less","read","ok",8), ("less","read","ok",12), ("lost","other","ok",10)])
        b = self.run_dir("after", [("same","write","denied",1), ("same","read","ok",3),
                                   ("less","read","ok",1), ("new","other","ok",1)])
        comparison = self.tool.compare(a,b)
        self.assertEqual(comparison["delta_sum_call_seconds"], -2)
        self.assertEqual(comparison["candidate"]["median_seconds"], 2)
        self.assertEqual(comparison["candidate"]["p95_seconds"], 3)
        self.assertEqual(comparison["baseline"]["unmatched_calls"], 3)
        for key in ("matched_cases", "changed_cases", "removed_cases", "added_cases"):
            self.assertEqual(comparison[key], 1)
        self.assertNotIn("private", json.dumps(comparison))

    def test_lost_denial_and_changed_traces(self):
        rows = [("a","grant","denied",3)]
        a = self.run_dir("base",rows)
        b = self.run_dir("other",[("a","grant","ok",1)])
        self.assertIsNone(self.tool.compare(a,b)["delta_sum_call_seconds"])
        for i,settings in enumerate((dict(exit_code=1),dict(arch="other"),dict(mode="demo"),dict(trace_sha256="0"*64))):
            with self.assertRaises(ValueError):
                self.tool.compare(a,self.run_dir(str(i),rows,**settings))
        with self.assertRaises(ValueError):
            self.tool.compare(a,self.run_dir("invalid",[("a","grant","denied",-1)]))


class SelfCheckout(unittest.TestCase):
    def check(self, detached):
        from test_control import git, repo, self_checkout

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source"
            repo(source, {"value": "unchanged\n"})
            main = git(source, "rev-parse", "main")
            if detached:
                git(source, "checkout", "-q", "--detach")
            else:
                git(source, "checkout", "-q", "-b", "review/source")
            (source / "value").write_text("candidate\n")
            git(source, "commit", "-qam", "Change only the candidate")
            tip = git(source, "rev-parse", "HEAD")
            self.assertNotEqual(tip, main)
            (source / "value").write_text("uncommitted\n")
            clone = self_checkout(root, source)
            self.assertEqual(git(clone, "rev-parse", "refs/heads/main"), tip)
            self.assertEqual(git(clone, "rev-parse", "HEAD"), tip)
            self.assertEqual((clone / "value").read_text(), "candidate\n")
            self.assertEqual(git(source, "rev-parse", "HEAD"), tip)
            self.assertEqual(git(source, "rev-parse", "main"), main)
            self.assertEqual(git(source, "branch", "--show-current"), "" if detached else "review/source")
            self.assertEqual((source / "value").read_text(), "uncommitted\n")

    def test_candidate_on_another_branch(self):
        self.check(False)

    def test_detached_candidate(self):
        self.check(True)


class InstalledCases(unittest.TestCase):
    def run_fixture(self, body, *, complete=False, ok=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = root / "cases.json"
            (root / "test_example.py").write_text(
                "import unittest\nclass Case(unittest.TestCase):\n    def test_one(self): pass\n" + body
            )
            command = [sys.executable, "-B", script.with_name("accept_suite.py"),
                       cases, "complete" if complete else "local", "discover", "-v"]
            proc = subprocess.run(command, cwd=root, text=True, capture_output=True)
            self.assertEqual(proc.returncode == 0, ok, proc.stderr)
            return json.loads(cases.read_text()) if cases.exists() else None, proc.stderr

    def test_passes_are_exact_and_subtests_count_once(self):
        data, _ = self.run_fixture("    def test_two(self):\n        for i in range(3):\n"
                                   "            with self.subTest(i=i): self.assertLess(i, 4)\n", complete=True, ok=True)
        self.assertEqual(data["passed"], ["test_example.Case.test_one", "test_example.Case.test_two"])
        self.assertEqual(data["skipped"], [])

    def test_case_may_store_an_attempt_in_id(self):
        data, _ = self.run_fixture("    def setUp(self): self.id = 'attempt'\n"
                                   "    def test_two(self): self.skipTest('local')\n", ok=True)
        self.assertEqual(data, {"passed": ["test_example.Case.test_one"],
                                "skipped": ["test_example.Case.test_two"]})

    def test_green_result_cannot_omit_or_substitute_a_discovered_test(self):
        for action in ("", "        self._tests[0](result)\n"):
            body = ("    def test_two(self): self.fail('must not silently disappear')\n"
                    "class Missing(unittest.TestSuite):\n    def run(self, result, debug=False):\n"
                    "        self._tests[0](result)\n" + action + "        return result\n"
                    "def load_tests(loader, tests, pattern):\n"
                    "    return Missing(loader.loadTestsFromTestCase(Case))\n")
            report, log = self.run_fixture(body)
            self.assertIsNone(report)
            self.assertIn("OK", log)
            self.assertIn("case inventory", log)

    def test_optional_skip_is_partial_and_cannot_pass_prepared_acceptance(self):
        body = "    @unittest.skip('optional tool')\n    def test_optional(self): pass\n"
        report, _ = self.run_fixture(body, ok=True)
        self.assertEqual(report["skipped"], ["test_example.Case.test_optional"])
        self.assertNotIn("optional tool", json.dumps(report))
        self.assertIn("skipped", self.run_fixture(body, complete=True)[1])

    def test_empty_duplicate_and_expected_failure_never_pass(self):
        for body in ("def load_tests(loader, tests, pattern): return unittest.TestSuite()\n",
                     "def load_tests(loader, tests, pattern): return unittest.TestSuite([Case('test_one')]*2)\n",
                     "    @unittest.expectedFailure\n    def test_two(self): self.fail()\n"):
            report, _ = self.run_fixture(body)
            self.assertIsNone(report)
