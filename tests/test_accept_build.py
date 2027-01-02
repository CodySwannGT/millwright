"""Release preparation compares outputs without reusing a test verdict."""
from contextlib import redirect_stdout
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


script = Path(__file__).resolve().parents[1] / "scripts/accept.py"
spec = importlib.util.spec_from_file_location("installed_accept", script)
accept = importlib.util.module_from_spec(spec)
spec.loader.exec_module(accept)
spec = importlib.util.spec_from_file_location("installed_accept_suite", script.with_name("accept_suite.py"))
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)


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


class InstalledScheduling(unittest.TestCase):
    """Run the actual launcher and suite with a two-module stand-in for an installed feed."""

    def launch(self, jobs=None, ceiling=None, *, fail=False, invalid=False, only=None, ran=2, status=None,
               extra=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "stable.json").write_text("{}")
        evidence, prefix = root / "out", root / "install"

        def install(cmd, **kwargs):
            self.assertFalse(invalid, "invalid settings reached installation")
            time.sleep(0.05)
            self.installed_at = time.time()
            self.assertEqual(cmd[2:4], [str(script.with_name("release.py")), "install"])
            tests = prefix / "current" / "tests"
            tests.mkdir(parents=True)
            (prefix / "install.json").write_text(json.dumps(dict(active="v", versions=dict(v={}))))
            for name in ("alpha", "beta"):
                (tests / ("test_" + name + ".py")).write_text(
                    "import os, unittest\n"
                    "class Case(unittest.TestCase):\n"
                    "    def test_seen(self):\n"
                    "        with open(os.environ['MW_TRACE'], 'a') as out:\n"
                    "            print(os.getpid(), file=out)\n"
                    "        self.assertNotIn('MW_PARENT_ONLY', os.environ)\n"
                    "        self.assertNotIn('MW_ACCEPT_EXCLUSIVE_AFTER', os.environ)\n"
                    "        self.assertNotIn('MW_ACCEPT_ANCHOR', os.environ)\n"
                    f"        self.assertFalse({fail and name == 'alpha'})\n")
            # When named: a module that writes no trace, and one that holds no test at all.
            if "test_quiet" in (only or []):
                (tests / "test_quiet.py").write_text(
                    "import unittest\nclass Case(unittest.TestCase):\n    def test_quiet(self):\n        pass\n")
            if "test_empty" in (only or []):
                (tests / "test_empty.py").write_text("import unittest\n")
        env = {k: v for k, v in os.environ.items() if k not in ("MW_ACCEPT_JOBS", "MW_ACCEPT_MAX_LOAD")}
        env.update(MW_ACCEPT_WAIT_SECONDS="0", MW_PARENT_ONLY="absent from installed tests", **(extra or {}))
        if jobs is not None:
            env["MW_ACCEPT_JOBS"] = jobs
        if ceiling is not None:
            env["MW_ACCEPT_MAX_LOAD"] = ceiling
        argv = [str(script), "accept", "--feed", str(root), "--prefix", str(prefix), "--evidence", str(evidence)]
        if only is not None:
            (root / "only.json").write_text(json.dumps(only))
            argv += ["--only", str(root / "only.json")]
        mask = os.umask(0o077)
        self.addCleanup(os.umask, mask)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(accept, "power", return_value=None), \
                mock.patch.object(accept.subprocess, "run", side_effect=install), redirect_stdout(io.StringIO()):
            code = accept.main()
        self.assertEqual(code, int(fail) if status is None else status)
        result = json.loads((evidence / "run.json").read_text())
        self.assertEqual(result["exit_code"], code)
        if status is None:
            self.assertEqual((evidence / "cases.json").exists(), not fail)
        pids = (evidence / "trace.jsonl").read_text().splitlines()
        self.assertEqual(len(pids), ran)
        return result, len(set(pids))

    def test_exclusive_marker_reaches_the_suite_but_not_its_modules(self):
        marker = dict(MW_ACCEPT_EXCLUSIVE_AFTER="/nonexistent/linux-done")
        before = time.time()
        result, _ = self.launch("2", "99", extra=marker)
        self.assertEqual(result["passed"], 2)
        # The launcher hands the suite its own start, the anchor of the exclusive wait (#477); no module sees it.
        self.assertLessEqual(before, result["execution"]["anchor"])
        self.assertLessEqual(result["execution"]["anchor"], time.time())
        self.assertLessEqual(abs(result["execution"]["anchor"] - result["start"]), 1.0)
        # Taken before installation: not the time of the launch, after the install and the preflight wait.
        self.assertLess(result["execution"]["anchor"], self.installed_at)
        # A serial run cannot hold exclusive modules back, so the launcher refuses before installing.
        with self.assertRaisesRegex(ValueError, "MW_ACCEPT_JOBS of at least 2"):
            self.launch("1", "99", extra=marker, invalid=True)
        for patience in ("0", "-1", "nan", "inf", "x", "86401"):
            with self.subTest(patience=patience), \
                    self.assertRaisesRegex(ValueError, "MW_ACCEPT_EXCLUSIVE_PATIENCE must be"):
                self.launch("2", "99", extra=dict(marker, MW_ACCEPT_EXCLUSIVE_PATIENCE=patience), invalid=True)
        with self.assertRaisesRegex(ValueError, "absolute path"):
            self.launch("2", "99", extra=dict(MW_ACCEPT_EXCLUSIVE_AFTER="linux-done"), invalid=True)

    def test_serial_request_reaches_the_installed_suite(self):
        result, processes = self.launch("1", "99")
        self.assertEqual(processes, 1)
        self.assertEqual(result["execution"], dict(jobs=1, ceiling=99, sharded=False, peak=1))
        self.assertEqual(result["passed"], 2)
        self.assertNotIn("module_timing", result)

    def test_zero_load_ceiling_limits_the_child_even_with_six_slots(self):
        result, processes = self.launch("6", "0")
        self.assertEqual(result["preflight"]["ceiling"], 0)
        self.assertEqual(result["execution"], dict(jobs=6, ceiling=0, sharded=True, peak=1))
        self.assertEqual(processes, 2)
        self.assertEqual(result["passed"], 2)
        modules = result["module_timing"]
        self.assertEqual([q["module"] for q in modules], ["test_alpha", "test_beta"])
        for q in modules:
            self.assertLessEqual(0, q["queued_ns"])
            self.assertLessEqual(q["queued_ns"], q["picked_ns"])
            self.assertLessEqual(q["picked_ns"], q["ready_ns"])
            self.assertLessEqual(q["ready_ns"], q["start_ns"])
            self.assertLess(q["start_ns"], q["end_ns"])
            self.assertGreaterEqual(q["waits"], 0)
        first, second = sorted(modules, key=lambda q: q["start_ns"])
        self.assertLessEqual(first["end_ns"], second["start_ns"])
        self.assertEqual(first["waits"], 0)

    def test_defaults_and_failure_keep_the_childs_evidence(self):
        result, _ = self.launch(fail=True)
        actual = result["execution"]
        self.assertEqual(actual["jobs"], min(8, os.cpu_count() or 1))
        self.assertEqual(actual["ceiling"], result["preflight"]["ceiling"])
        self.assertEqual(actual["ceiling"], float(os.cpu_count() or 1))
        self.assertTrue(1 <= actual["peak"] <= min(2, actual["jobs"]))
        if actual["sharded"]:
            self.assertEqual([q["module"] for q in result["module_timing"]], ["test_alpha", "test_beta"])
        self.assertNotIn("complete", result)

    def test_dropped_limit_cannot_claim_a_successful_run(self):
        start = subprocess.Popen

        def lose_setting(*args, **kwargs):
            kwargs["env"]["MW_ACCEPT_JOBS"] = "1"
            return start(*args, **kwargs)

        with mock.patch.object(accept.subprocess, "Popen", side_effect=lose_setting), \
                self.assertRaisesRegex(RuntimeError, "inconsistent scheduling"):
            self.launch("6", "99")

    def test_scoped_run_names_what_it_ran_and_never_claims_the_suite(self):
        full, _ = self.launch("2", "99")
        self.assertEqual((full["scope"], full["selection"]), ("full", None))
        for only, jobs in ((["test_beta"], "2"), (["test_beta.Case.test_seen"], "1")):
            with self.subTest(only=only):
                result, processes = self.launch(jobs, "99", only=only, ran=1)
                self.assertEqual(result["scope"], "selected")
                self.assertEqual(result["selection"]["selectors"], only)
                self.assertEqual(result["selection"]["sha256"], hashlib.sha256(json.dumps(only).encode()).hexdigest())
                self.assertEqual((result["passed"], processes), (1, 1))
                self.assertTrue(result["complete"])

    def test_scoped_run_without_a_trace_is_still_recorded(self):
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                result, _ = self.launch(jobs, "99", only=["test_quiet"], ran=0)
                self.assertEqual((result["scope"], result["passed"], result["unmatched"]), ("selected", 1, []))
                self.assertEqual(result["trace_sha256"], hashlib.sha256(b"").hexdigest())

    def test_every_selected_name_must_run_a_test(self):
        # A module with no tests loads and runs nothing: the run fails and names it.
        result, _ = self.launch("2", "99", only=["test_beta", "test_empty"], ran=1, status=1)
        self.assertEqual((result["scope"], result["unmatched"], result["exit_code"]), ("selected", ["test_empty"], 1))
        self.assertIs(result["complete"], False)
        # A case that does not exist fails to load; the run is still recorded as a failed selection.
        result, _ = self.launch("2", "99", only=["test_beta", "test_beta.Case.test_missing"], ran=1, status=1)
        self.assertEqual((result["scope"], result["exit_code"]), ("selected", 1))
        self.assertNotIn("passed", result)

    def test_scoped_selection_must_be_exact_names(self):
        for only in ([], ["test_beta", "test_beta"], ["beta"], ["test_beta;rm"], ["-v"], "test_beta",
                     ["test_beta.Case.test_seen.extra"], ["test_beta.Case"], ["test_beta.Case.helper"], [1]):
            with self.subTest(only=only), self.assertRaisesRegex(SystemExit, "--only"):
                self.launch(only=only, invalid=True)

    def test_bad_limits_stop_before_install(self):
        for jobs, load in (("0", None), ("1.5", None), (None, "-1"), (None, "nan"), (None, "inf")):
            with self.subTest(jobs=jobs, load=load), self.assertRaisesRegex(ValueError, "MW_ACCEPT_"):
                self.launch(jobs, load, invalid=True)


class HostPower(unittest.TestCase):
    """A laptop on battery or nearly empty can sleep mid-run; acceptance waits for power and says so."""

    def reading(self, text, platform="darwin"):
        done = subprocess.CompletedProcess(["pmset"], 0, stdout=text, stderr="")
        with mock.patch.object(accept.sys, "platform", platform), \
                mock.patch.object(accept.subprocess, "run", return_value=done):
            return accept.power()

    def test_power_source_and_charge(self):
        self.assertEqual(self.reading("Now drawing from 'AC Power'\n -InternalBattery-0\t11%; charging;\n"),
                         dict(ac=True, percent=11))
        self.assertEqual(self.reading("Now drawing from 'Battery Power'\n -InternalBattery-0\t64%; discharging;\n"),
                         dict(ac=False, percent=64))
        # A desktop Mac has no battery line: it is on AC at full charge.
        self.assertEqual(self.reading("Now drawing from 'AC Power'\n"), dict(ac=True, percent=100))
        self.assertIsNone(self.reading("unexpected\n"))
        self.assertIsNone(self.reading("Now drawing from 'AC Power'\n", platform="linux"))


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


class ParallelCases(unittest.TestCase):
    """Module shards must produce the same accounting and one standard log as a serial run."""

    MODULES = {
        "test_alpha": "import os, unittest\n"
                      "def trace(name):\n"
                      "    if os.getenv('MW_TRACE'):\n"
                      "        open(os.environ['MW_TRACE'], 'a').write(name + '\\n')\n"
                      "class Alpha(unittest.TestCase):\n"
                      "    @classmethod\n"
                      "    def setUpClass(cls): cls.shared = os.getpid()\n"
                      "    def test_one(self): trace('alpha.one')\n"
                      "    def test_two(self):\n"
                      "        trace('alpha.two'); self.assertEqual(self.shared, os.getpid())\n",
        "test_beta": "import os, unittest\n"
                     "class Beta(unittest.TestCase):\n"
                     "    def test_three(self):\n"
                     "        if os.getenv('MW_TRACE'):\n"
                     "            open(os.environ['MW_TRACE'], 'a').write('beta.three\\n')\n",
    }

    def run_suite(self, jobs, extra=None, selectors=("discover", "-v"), execution=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name, body in {**self.MODULES, **(extra or {})}.items():
            (root / (name + ".py")).write_text(body)
        cases, trace = root / "cases.json", root / "trace.jsonl"
        env = dict(os.environ, MW_ACCEPT_JOBS=str(jobs), MW_TRACE=str(trace))
        # unittest gained --durations in Python 3.12; the Linux guest runs 3.11, like accept.py allows.
        durations = ["--durations", "3"] if sys.version_info >= (3, 12) else []
        timing = root / "execution.json"
        record = ["--execution", timing] if execution is not None else []
        proc = subprocess.run([sys.executable, "-B", script.with_name("accept_suite.py"), cases, "complete",
                               *record, *selectors, *durations],
                              cwd=root, text=True, capture_output=True, env=env)
        if execution is not None:
            execution.update(json.loads(timing.read_text()))
        report = json.loads(cases.read_text()) if cases.exists() else None
        return proc, report, trace.read_text() if trace.exists() else ""

    def test_shards_match_a_serial_run_in_one_standard_log(self):
        serial, expected, serial_trace = self.run_suite(1)
        proc, report, trace = self.run_suite(4)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report, expected)
        self.assertEqual(report["passed"], ["test_alpha.Alpha.test_one", "test_alpha.Alpha.test_two",
                                            "test_beta.Beta.test_three"])
        self.assertEqual(re.findall(r"^Ran (\d+) tests? in ", proc.stderr, re.M), ["3"])
        self.assertEqual(re.findall(r"^OK.*$", proc.stderr, re.M), ["OK"])
        self.assertEqual(sorted(re.findall(r"^(test\w*) \((\w+\.\w+\.\1)\) \.\.\. ok$", proc.stderr, re.M)),
                         sorted(re.findall(r"^(test\w*) \((\w+\.\w+\.\1)\) \.\.\. ok$", serial.stderr, re.M)))
        if sys.version_info >= (3, 12):
            self.assertIn("Slowest test durations", proc.stderr)
        # Shard traces join in module order, largest module first, whatever finished first.
        self.assertEqual(trace, "alpha.one\nalpha.two\nbeta.three\n")
        self.assertEqual(sorted(trace.splitlines()), sorted(serial_trace.splitlines()))

    def test_busy_host_admits_one_module_at_a_time(self):
        # A ceiling of zero means the host always looks busy: modules must still all run, one at a time.
        serial, expected, _ = self.run_suite(1)
        with mock.patch.dict(os.environ, MW_ACCEPT_MAX_LOAD="0"):
            proc, report, trace = self.run_suite(4)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report, expected)
        self.assertEqual(trace, "alpha.one\nalpha.two\nbeta.three\n")

    def test_selected_names_are_grouped_by_module(self):
        proc, report, _ = self.run_suite(4, selectors=("-v", "test_beta", "test_alpha.Alpha.test_two"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["passed"], ["test_alpha.Alpha.test_two", "test_beta.Beta.test_three"])

    def test_exclusive_modules_finish_before_the_pool(self):
        module = ("import unittest\nclass Live(unittest.TestCase):\n"
                  "    requires_exclusive_executor = True\n"
                  "    def test_live(self): pass\n")
        extra = {"test_gamma": module, "test_delta": module}
        for selectors in (("discover", "-v"), ("-v", "test_alpha", "test_gamma.Live.test_live",
                                                "test_beta", "test_delta")):
            with self.subTest(selectors=selectors):
                timing = {}
                proc, report, trace = self.run_suite(4, extra, selectors, timing)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(report["passed"]), 5)
                self.assertEqual(trace, "alpha.one\nalpha.two\nbeta.three\n")
                first, second, *pool = sorted(timing["modules"], key=lambda t: t["start_ns"])
                self.assertEqual({first["module"], second["module"]}, set(extra))
                self.assertEqual({t["module"] for t in pool}, set(self.MODULES))
                self.assertLessEqual(first["end_ns"], second["start_ns"])
                self.assertLessEqual(second["end_ns"], pool[0]["start_ns"])

    def exclusive_run(self, anchor_behind=None):
        """Run a pool module that writes the marker, backdated 7 s, and an exclusive module that records its own start."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marker = Path(tmp.name) / "linux-done"
        started = Path(tmp.name) / "exclusive-started"
        extra = {
            # Other host work finishes while the pool runs; the exclusive module must see its marker.
            # Stands in for host work outside the suite. The release's own variable never reaches a module.
            "test_epsilon": "import os, time, unittest\n"
                            "assert 'MW_ACCEPT_EXCLUSIVE_AFTER' not in os.environ, 'marker visible at import'\n"
                            "assert 'MW_ACCEPT_EXCLUSIVE_PATIENCE' not in os.environ, 'patience visible at import'\n"
                            "assert 'MW_ACCEPT_ANCHOR' not in os.environ, 'anchor visible at import'\n"
                            "class Other(unittest.TestCase):\n"
                            "    def test_other(self):\n"
                            "        self.assertNotIn('MW_ACCEPT_EXCLUSIVE_AFTER', os.environ)\n"
                            "        time.sleep(1)\n"
                            "        path = os.environ['TEST_ONLY_MARKER']\n"
                            "        open(path, 'w').close()\n"
                            "        aged = time.time() - 7\n"
                            "        os.utime(path, (aged, aged))\n",
            "test_gamma": "import os, time, unittest\nclass Live(unittest.TestCase):\n"
                          "    requires_exclusive_executor = True\n"
                          "    def test_live(self):\n"
                          "        now = time.time()\n"
                          "        self.assertNotIn('MW_ACCEPT_EXCLUSIVE_PATIENCE', os.environ)\n"
                          "        self.assertNotIn('MW_ACCEPT_ANCHOR', os.environ)\n"
                          "        self.assertTrue(os.path.exists(os.environ['TEST_ONLY_MARKER']))\n"
                          "        open(os.environ['TEST_ONLY_STARTED'], 'w').write(repr(now))\n",
        }
        timing = {}
        settings = dict(MW_ACCEPT_EXCLUSIVE_AFTER=str(marker), TEST_ONLY_MARKER=str(marker),
                        TEST_ONLY_STARTED=str(started), MW_ACCEPT_EXCLUSIVE_PATIENCE="60")
        if anchor_behind is not None:
            settings["MW_ACCEPT_ANCHOR"] = repr(time.time() - anchor_behind)
        with mock.patch.dict(os.environ, settings):
            proc, report, trace = self.run_suite(4, extra, execution=timing)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(report["passed"]), 5)
        *pool, last = sorted(timing["modules"], key=lambda t: t["start_ns"])
        self.assertEqual(last["module"], "test_gamma")
        self.assertLessEqual(max(t["end_ns"] for t in pool), last["start_ns"])
        self.assertEqual(timing["exclusive"]["arrived"], True)
        self.assertEqual(timing["exclusive"]["after"], str(marker))
        self.assertEqual(timing["exclusive"]["modules"], ["test_gamma"])
        self.assertLessEqual(timing["exclusive"]["marker_mtime"], timing["exclusive"]["started_at"])
        # The exclusive module's own clock, not the runner's record (#435, #477).
        return float(started.read_text()) - marker.stat().st_mtime

    def test_exclusive_modules_wait_for_concurrent_work_and_run_last(self):
        # Without an anchor the runner waits until the marker is SETTLE_S old, also for a marker seen already aged.
        self.assertGreaterEqual(self.exclusive_run(), suite.SETTLE_S)

    def test_exclusive_wait_is_measured_on_the_release_s_terms(self):
        """#477: the release dates a module as the anchor plus the module clock. Setup before that clock starts
        (install, discovery, a load wait) is added to the wait, so the release's figure is still SETTLE_S late."""
        self.assertGreaterEqual(self.exclusive_run(anchor_behind=4.0), suite.SETTLE_S + 4.0 - 0.5)

    def test_exclusive_modules_wait_until_the_marker_is_settled(self):
        """#435: the release proves the order from file times with a few seconds of slack, so the wait is pinned."""
        self.assertEqual(suite.SETTLE_S, 10.0)
        for mtime, start, expected in ((100.0, 100.0, [10.0]), (100.0, 104.0, [6.0]), (100.0, 110.0, []),
                                       (100.0, 250.0, []), (500.0, 100.0, [10.0])):
            with self.subTest(mtime=mtime, start=start):
                clock, slept = [start], []
                def sleep(s):
                    slept.append(s)
                    clock[0] += s
                suite.settle(mtime, now=lambda: clock[0], sleep=sleep)
                self.assertEqual(slept, expected)
        # A sleep that wakes early is continued until the marker is old enough.
        clock, slept = [100.0], []
        def short(s):
            slept.append(s)
            clock[0] += s / 2
        suite.settle(100.0, now=lambda: clock[0], sleep=short)
        self.assertGreaterEqual(clock[0], 110.0 - 1e-9)
        self.assertEqual(slept[:2], [10.0, 5.0])

    def test_the_wait_on_the_release_s_terms(self):
        """settle_on_proof: anchor + module clock must reach the marker + SETTLE_S; only a future date is capped."""
        self.assertEqual(suite.PROOF_WAIT_MAX_S, 60.0)
        origin = 5 * 10**9
        # (anchor, seconds of module clock so far, wall clock now, marker mtime, expected sleeps)
        for anchor, ran, wall, mtime, expected in (
                (1000.0, 20.0, 1020.0, 1020.0, [10.0]),     # marker just now on the proof's terms
                (1000.0, 20.0, 1020.0, 1016.0, [6.0]),      # marker aged 4 s
                (1000.0, 20.0, 1020.0, 1005.0, []),         # old enough
                (985.0, 20.0, 1020.0, 1020.0, [25.0]),      # 15 s of setup the proof does not see
                (1000.0, 20.0, 1090.0, 1090.0, [80.0]),     # a 70 s preflight wait: waited out in full, not capped
                (1000.0, 20.0, 1620.0, 1620.0, [610.0]),    # the longest preflight wait, 600 s
                (1000.0, 20.0, 1020.0, 1500.0, [70.0])):    # dated far ahead: capped 60 s past the settle
            with self.subTest(anchor=anchor, wall=wall, mtime=mtime):
                mono, slept = [origin + int(ran * 1e9)], []
                def sleep(s):
                    slept.append(s)
                    mono[0] += int(s * 1e9)
                suite.settle_on_proof(anchor, origin, mtime, mono_ns=lambda: mono[0], sleep=sleep, now=lambda: wall)
                self.assertEqual([round(s, 6) for s in slept], expected)
        # A sleep that wakes early is continued.
        mono, slept = [origin + 20 * 10**9], []
        def short(s):
            # The first sleep wakes halfway; later ones sleep in full.
            slept.append(s)
            mono[0] += int(s * 1e9 / (2 if len(slept) == 1 else 1))
        suite.settle_on_proof(1000.0, origin, 1020.0, mono_ns=lambda: mono[0], sleep=short, now=lambda: 1020.0)
        self.assertGreaterEqual(1000.0 + (mono[0] - origin) / 1e9, 1030.0 - 1e-6)
        self.assertEqual([round(s, 6) for s in slept], [10.0, 5.0])

    def test_the_anchor_is_checked(self):
        for bad in ("nan", "inf", "-1", "0", "soon"):
            with self.subTest(bad=bad), mock.patch.dict(os.environ, MW_ACCEPT_ANCHOR=bad, MW_ACCEPT_JOBS="2"):
                with self.assertRaisesRegex(ValueError, "MW_ACCEPT_ANCHOR|could not convert"):
                    suite.main(os.devnull, "local", ["--execution", os.devnull])

    def test_only_a_regular_file_seen_before_the_deadline_is_a_marker(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "linux-done"
        # A directory never counts, however long it is there.
        path.mkdir()
        start = time.monotonic()
        self.assertIsNone(suite.marker(str(path), start + 0.3))
        self.assertGreaterEqual(time.monotonic() - start, 0.3)
        path.rmdir()
        # A file written after the deadline does not count, even though it exists when the wait ends.
        late = threading.Timer(0.6, path.write_text, args=("",))
        late.start()
        self.addCleanup(late.cancel)
        self.assertIsNone(suite.marker(str(path), time.monotonic() + 0.2))
        late.join()
        self.assertTrue(path.is_file())
        self.assertIsNone(suite.marker(str(path), time.monotonic()))
        # A file seen before the deadline counts, with the stat that was observed.
        seen = suite.marker(str(path), time.monotonic() + 5)
        self.assertEqual(seen.st_mtime, path.stat().st_mtime)
        # A stat that ends after the deadline does not count, even though it found a regular file.
        deadline = time.monotonic() + 0.05
        real = os.stat

        def slow(*args, **kwargs):
            time.sleep(0.1)
            return real(*args, **kwargs)
        with mock.patch.object(suite.os, "stat", slow):
            self.assertIsNone(suite.marker(str(path), deadline))
        # A symlink to a regular file is not the marker.
        link = Path(tmp.name) / "link-done"
        link.symlink_to(path)
        self.assertIsNone(suite.marker(str(link), time.monotonic() + 0.3))

    def test_marker_settings_are_one_shot(self):
        suite.Runner.after, suite.Runner.patience = "/stale/linux-done", 5.0
        with mock.patch.object(suite.unittest, "main") as run, mock.patch.dict(os.environ, clear=False) as env:
            env.pop("MW_ACCEPT_EXCLUSIVE_AFTER", None)
            env.pop("MW_ACCEPT_EXCLUSIVE_PATIENCE", None)
            run.return_value.result.wasSuccessful.return_value = False
            self.assertEqual(suite.main("unused.json", "local", ["test_alpha"]), 1)
        self.addCleanup(setattr, suite.Runner, "after", None)
        self.assertIsNone(suite.Runner.after)
        self.assertIsNone(suite.Runner.patience)

    def test_exclusive_modules_fail_closed_when_the_marker_never_comes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        extra = {"test_gamma": "import unittest\nclass Live(unittest.TestCase):\n"
                               "    requires_exclusive_executor = True\n    def test_live(self): pass\n"}
        timing = {}
        with mock.patch.dict(os.environ, MW_ACCEPT_EXCLUSIVE_AFTER=str(Path(tmp.name) / "never"),
                             MW_ACCEPT_EXCLUSIVE_PATIENCE="1"):
            proc, report, trace = self.run_suite(4, extra, execution=timing)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("did not appear within 1 s", proc.stderr)
        self.assertNotIn("test_live", proc.stderr.replace("module test_gamma", ""))
        self.assertEqual(trace, "alpha.one\nalpha.two\nbeta.three\n")
        self.assertEqual(timing["exclusive"]["arrived"], False)
        self.assertGreaterEqual(timing["exclusive"]["waited_s"], 1)

    def test_exclusive_marker_settings_are_checked(self):
        extra = {"test_gamma": "import unittest\nclass Live(unittest.TestCase):\n"
                               "    requires_exclusive_executor = True\n    def test_live(self): pass\n"}
        for patience in ("0", "-1", "nan", "inf", "x", "86401"):
            with self.subTest(patience=patience), mock.patch.dict(
                    os.environ, MW_ACCEPT_EXCLUSIVE_AFTER="/nonexistent", MW_ACCEPT_EXCLUSIVE_PATIENCE=patience):
                proc, report, _ = self.run_suite(4, extra)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(report)
                self.assertIn("MW_ACCEPT_EXCLUSIVE_PATIENCE must be", proc.stderr)
        with mock.patch.dict(os.environ, MW_ACCEPT_EXCLUSIVE_AFTER="/nonexistent"):
            proc, report, _ = self.run_suite(1, extra)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("needs a sharded run", proc.stderr)

    def test_exclusive_failure_is_reported_once_and_other_modules_run(self):
        extra = {"test_gamma": "import unittest\nclass Gamma(unittest.TestCase):\n"
                               "    requires_exclusive_executor = True\n"
                               "    def test_bad(self): self.fail('real failure')\n"}
        proc, report, trace = self.run_suite(4, extra)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(report)
        self.assertEqual(proc.stderr.count("test_bad (test_gamma.Gamma.test_bad) ... FAIL"), 1)
        self.assertIn("Ran 4 tests", proc.stderr)
        self.assertIn("FAILED (failures=1)", proc.stderr)
        self.assertEqual(trace, "alpha.one\nalpha.two\nbeta.three\n")

    def test_failure_in_one_shard_fails_the_run(self):
        extra = {"test_gamma": "import unittest\nclass Gamma(unittest.TestCase):\n"
                               "    def test_bad(self): self.fail('must fail the run')\n"}
        proc, report, _ = self.run_suite(4, extra)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("must fail the run", proc.stderr)
        self.assertEqual(re.findall(r"^Ran (\d+) tests? in ", proc.stderr, re.M), ["4"])
        self.assertRegex(proc.stderr, r"(?m)^FAILED \(failures=1\)$")

    def test_lost_or_substituted_cases_never_pass(self):
        for action in ("", "        self._tests[0](result)\n"):
            body = ("import unittest\nclass Gamma(unittest.TestCase):\n"
                    "    def test_one(self): pass\n    def test_two(self): pass\n"
                    "class Missing(unittest.TestSuite):\n    def run(self, result, debug=False):\n"
                    "        self._tests[0](result)\n" + action + "        return result\n"
                    "def load_tests(loader, tests, pattern):\n"
                    "    return Missing(loader.loadTestsFromTestCase(Gamma))\n")
            proc, report, _ = self.run_suite(4, {"test_gamma": body})
            self.assertIsNone(report)
            self.assertIn("case inventory", proc.stderr)

    def test_crashed_shard_fails_the_run(self):
        extra = {"test_gamma": "import os, unittest\nclass Gamma(unittest.TestCase):\n"
                               "    def test_exit(self): os._exit(3)\n"}
        proc, report, _ = self.run_suite(4, extra)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("Shard exited 3 without a report", proc.stderr)

    def test_shard_failing_after_writing_a_passing_report_fails_the_run(self):
        extra = {"test_gamma": "import atexit, os, unittest\nclass Gamma(unittest.TestCase):\n"
                               "    def test_late_failure(self): atexit.register(os._exit, 1)\n"}
        proc, report, _ = self.run_suite(4, extra)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("Shard exited 1 after reporting success", proc.stderr)
        self.assertIn("Ran 4 tests", proc.stderr)

    def test_unsupported_options_run_serially(self):
        proc, report, _ = self.run_suite(4, selectors=("discover", "-v", "-k", "three"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["passed"], ["test_beta.Beta.test_three"])

    def test_job_count_must_be_positive(self):
        for value in ("0", "-1", "two"):
            proc = subprocess.run([sys.executable, "-B", script.with_name("accept_suite.py"), "x", "local",
                                   "discover"], cwd=tempfile.gettempdir(), text=True, capture_output=True,
                                  env=dict(os.environ, MW_ACCEPT_JOBS=value))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("MW_ACCEPT_JOBS", proc.stderr)
