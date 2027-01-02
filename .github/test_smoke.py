"""Exercise the hosted harness against the installed acceptance runner."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SMOKE = Path(__file__).with_name("smoke.py")
PARTS = Path(__file__).with_name("smoke_parts.py")
CASES = """import unittest
class Case(unittest.TestCase):
    def test_one(self): pass
"""


class Hosted(unittest.TestCase):
    def check(self, body, *selectors, success=False):
        with tempfile.TemporaryDirectory() as tmp:
            for module in ("test_first", "test_second"):
                (Path(tmp) / (module + ".py")).write_text(CASES + body)
            proc = subprocess.run([sys.executable, "-B", SMOKE, *selectors],
                                  env=dict(os.environ, PYTHONPATH=tmp),
                                  capture_output=True, text=True, timeout=30)
        log = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode == 0, success, log)
        if not success:
            self.assertIn("Failed or incomplete modules", log)
            self.assertNotIn("installed tests across", log)
        return log

    def test_module_class_and_method_counts_ignore_printed_summaries(self):
        body = """    def test_two(self):
        print("\\nRan 999 tests in 0s", flush=True)
"""
        log = self.check(body, "test_first.Case.test_one", "test_second.Case",
                         "test_first.Case.test_two", success=True)
        self.assertIn("Ran 4 installed tests across 2 modules", log)
        self.assertIn("Skipped 0 of 4 selected tests", log)

    def test_repeating_a_pass_cannot_replace_a_failure(self):
        body = """    def test_two(self): self.fail("must run")
class Missing(unittest.TestSuite):
    def run(self, result, debug=False):
        self._tests[0](result)
        self._tests[0](result)
        return result
def load_tests(loader, tests, pattern):
    return Missing([Case("test_one"), Case("test_two")])
"""
        self.assertIn("Incomplete acceptance case inventory", self.check(body, "test_first"))

    def test_skips_and_expected_failures_are_incomplete(self):
        self.check("    def test_two(self): self.skipTest('missing')\n", "test_first")
        self.check("    @unittest.expectedFailure\n    def test_two(self): self.fail()\n", "test_first")

    def test_one_valid_selector_cannot_hide_an_empty_or_repeated_one(self):
        self.check("class Empty(unittest.TestCase): pass\n", "test_first.Case", "test_first.Empty")
        self.check("", "test_first.Case", "test_first.Case.test_one")
        self.check("", "test_first", "test_first")
        self.check("", "test_first", "test_first.Case.test_one", "test_first.Case.test_one")


class Parts(unittest.TestCase):
    """Three runners share one list. What the last job accepts has to be the whole list."""
    LIST = ["test_a", "test_b.Case.test_one", "test_c", "test_d.Case", "test_b.Case.test_two"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "reports").mkdir()
        for name in "abcd":
            (self.root / f"test_{name}.py").write_text(CASES + "    def test_two(self): pass\n")

    def part(self, which, *selectors, cwd=None, **more):
        number = which.partition("/")[0]
        env = dict(os.environ, PYTHONPATH=str(self.root), MW_SMOKE_PART=which,
                   MW_SMOKE_REPORT=str(self.root / "reports" / f"{number}.json"), **more)
        return subprocess.run([sys.executable, "-B", SMOKE, *(selectors or self.LIST)],
                              env=env, cwd=cwd, capture_output=True, text=True, timeout=30)

    def together(self, *package):
        proc = subprocess.run([sys.executable, "-IB", PARTS, self.root / "reports", *package],
                              capture_output=True, text=True, timeout=30)
        return proc.returncode, proc.stdout + proc.stderr

    def report(self, number, **changes):
        path = self.root / "reports" / f"{number}.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **changes)))

    def all(self, parts=3, **more):
        for number in range(1, parts + 1):
            proc = self.part(f"{number}/{parts}", **more)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_parts_together_run_the_whole_list(self):
        for parts, shares in ((1, [8]), (2, [4, 4]), (3, [4, 2, 2]), (4, [2, 2, 2, 2])):
            with self.subTest(parts):
                self.all(parts)
                reports = [json.loads((self.root / f"reports/{n}.json").read_text()) for n in range(1, parts + 1)]
                self.assertEqual([len(r["ran"]) for r in reports], shares)
                code, log = self.together()
                self.assertEqual(code, 0, log)
                self.assertIn("Together: 8 tests, all 5 entries in the list, each once", log)
        # Both entries of a module stay together, because they share its setup.
        self.assertEqual(reports[1]["chosen"], ["test_b.Case.test_one", "test_b.Case.test_two"])

    def test_known_times_make_the_parts_equally_long(self):
        times = self.root / "times.json"
        for known, extra, expected in (
            (dict(test_a=1, test_b=2, test_c=9, test_d=6), 0, [["test_c"], ["test_d.Case", "test_b.Case.test_one",
                                                                           "test_b.Case.test_two", "test_a"]]),
            (dict(test_a=1, test_b=2, test_c=9, test_d=6), 3, [["test_d.Case"], ["test_c", "test_b.Case.test_one",
                                                                                 "test_b.Case.test_two", "test_a"]]),
            # Nobody knows test_b and test_d yet. They count like the others do on average.
            (dict(test_a=1, test_c=9), 0, [["test_c", "test_a"], ["test_b.Case.test_one", "test_b.Case.test_two",
                                                                  "test_d.Case"]]),
            # A module that is gone changes nothing.
            (dict(test_a=5, test_b=5, test_c=5, test_d=5, test_gone=5), 0,
             [["test_a", "test_c"], ["test_b.Case.test_one", "test_b.Case.test_two", "test_d.Case"]]),
        ):
            with self.subTest(known, extra=extra):
                times.write_text(json.dumps(known))
                self.all(2, MW_SMOKE_TIMES=str(times), MW_SMOKE_EXTRA=str(extra))
                reports = [json.loads((self.root / f"reports/{n}.json").read_text()) for n in (1, 2)]
                self.assertEqual([r["chosen"] for r in reports], expected)
                code, log = self.together()
                self.assertEqual(code, 0, log)
                self.assertEqual(set(json.loads(log.splitlines()[-1])), {"test_a", "test_b", "test_c", "test_d"})

    def test_a_failed_part_leaves_no_report(self):
        (self.root / "test_c.py").write_text(CASES + "    def test_two(self): self.fail()\n")
        self.assertEqual([self.part(f"{n}/3").returncode for n in (1, 2, 3)], [0, 0, 1])
        code, log = self.together()
        self.assertEqual(code, 1)
        self.assertIn("Expected 3 parts, and these reported: [1, 2]", log)

    def test_no_report_and_no_part_are_refused(self):
        self.assertEqual(self.together(), (1, "No part has reported\n"))
        for which in ("0/3", "4/3", "5/5"):  # There are four modules.
            with self.subTest(which):
                proc = self.part(which)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("There is no part", proc.stderr)
        self.assertEqual(list((self.root / "reports").iterdir()), [])

    def test_a_dropped_or_repeated_test_is_named_even_when_the_number_is_right(self):
        twice = ["test_a.Case.test_one", "test_a.Case.test_two"]
        for what, number, changes, said in (
            ("another list", 3, dict(listed=self.LIST[:-1]), "different lists"),
            ("another number of parts", 3, dict(parts=4), "Expected 3 parts"),
            ("the same part twice", 3, dict(part=2), "these reported: [1, 2, 2]"),
            ("nothing ran for an entry", 3, dict(ran=[]), "Part 3 ran no test for: test_c"),
            ("an entry dropped", 3, dict(chosen=[]), "run by no part: test_c"),
            ("an entry of another part", 3, dict(chosen=["test_a"], ran=twice), "run by no part: test_c"),
            ("the same, other side", 3, dict(chosen=["test_a"], ran=twice), "more than one part: test_a"),
            ("the same tests", 3, dict(ran=twice), "Run more than once: " + ", ".join(twice)),
            ("an entry nobody listed", 3, dict(chosen=["test_c", "test_x"]), "Not in the list"),
        ):
            with self.subTest(what):
                self.all()
                self.assertEqual(self.together()[0], 0)
                self.report(number, **changes)
                code, log = self.together()
                self.assertEqual(code, 1, log)
                self.assertIn(said, log)

    def installation(self, digest, healthy=None):
        """A folder like an installed release, with the runner that these tests use."""
        prefix = self.root / "platform"
        here = prefix / "versions" / digest
        (here / "scripts").mkdir(parents=True)
        (here / "scripts/accept_suite.py").write_bytes(Path("scripts/accept_suite.py").read_bytes())
        (prefix / "install.json").write_text(json.dumps(dict(healthy=healthy or digest)))
        (prefix / "current").symlink_to(here)
        return prefix / "current"

    def test_all_parts_have_to_test_the_expected_package(self):
        one, other = "a" * 64, "b" * 64
        where = self.installation(one)
        for number in (1, 2):
            proc = self.part(f"{number}/2", cwd=where)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        code, log = self.together(one)
        self.assertEqual(code, 0, log)
        self.assertIn("Package: " + one, log)
        for expected in (other, "", None):  # Without the answer of the job that built it, nothing is accepted.
            with self.subTest(expected):
                code, log = self.together(*([] if expected is None else [expected]))
                self.assertEqual(code, 1)
                self.assertIn(f"Part 1 tested another package: {one}", log)
                self.assertIn(f"Part 2 tested another package: {one}", log)
        self.report(2, package=other)
        code, log = self.together(one)
        self.assertEqual(code, 1)
        self.assertIn(f"Part 2 tested another package: {other}", log)
        self.assertNotIn("Part 1 tested", log)

    def test_only_the_healthy_installation_counts_as_the_package(self):
        digest = "a" * 64
        where = self.installation(digest, healthy="b" * 64)
        self.assertEqual(self.part("1/1", cwd=where).returncode, 0)
        self.assertIsNone(json.loads((self.root / "reports/1.json").read_text())["package"])
        code, log = self.together(digest)
        self.assertEqual(code, 1)
        self.assertIn("Part 1 tested another package: None", log)

    def test_a_module_beside_its_own_tests_runs_once_and_whole(self):
        entries = ["test_a.Case.test_one", "test_b", "test_a", "test_c.Case.test_two"]
        for number in (1, 2):
            proc = self.part(f"{number}/2", *entries)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        code, log = self.together()
        self.assertEqual(code, 0, log)
        self.assertIn("Together: 5 tests, all 4 entries in the list, each once", log)


if __name__ == "__main__":
    unittest.main()
