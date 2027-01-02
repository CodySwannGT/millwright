"""Exercise the runner of the Linux release tests with small modules."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNNER = Path(__file__).with_name("linux_suite.py")
LIST = Path(__file__).with_name("linux_tests.txt")
GOOD = """import os,unittest
from pathlib import Path
class T(unittest.TestCase):
    def test_keep(self): Path(os.environ["MW_HOME"]).mkdir()
    def test_another(self): pass
"""
MEET = """import os,time,unittest
from pathlib import Path
class T(unittest.TestCase):
    def test_meet(self):
        self.assertNotIn("MW_LANES", os.environ)
        Path("here-" + __name__).touch()
        for _ in range(%d):
            if len(list(Path(".").glob("here-*"))) == 2: return
            time.sleep(.05)
        self.fail("alone")
"""


class LinuxSuite(unittest.TestCase):
    def run_tests(self, modules, *selectors, lanes="2"):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in modules.items():
                (Path(tmp) / (name + ".py")).write_text(body)
            return subprocess.run([sys.executable, "-IB", RUNNER, "run", *selectors], cwd=tmp, capture_output=True, text=True,
                                  timeout=60, env=dict(os.environ, PYTHONPATH=tmp, MW_LANES=lanes))

    def test_every_line_of_every_test_is_kept(self):
        proc = self.run_tests(dict(test_first=GOOD, test_second=GOOD + "    def test_left_out(self): self.fail()\n"),
                              "test_first", "test_second.T.test_another")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for line in ("test_keep (test_first.T.test_keep) ... ok", "test_another (test_first.T.test_another) ... ok",
                     "test_another (test_second.T.test_another) ... ok"):
            self.assertEqual(proc.stdout.count(line), 1)
        records = [json.loads(line[9:]) for line in proc.stdout.splitlines() if line.startswith("MW-SUITE ")]
        self.assertEqual(sorted(r["module"] for r in records), ["test_first", "test_second"])
        self.assertIn('"modules": 2', proc.stdout.splitlines()[-1])

    def test_a_failed_skipped_or_missing_test_is_an_error(self):
        for body in ("self.skipTest('no')", "self.fail()", "raise RuntimeError()"):
            with self.subTest(body):
                bad = GOOD + f"    def test_bad(self): {body}\n"
                proc = self.run_tests(dict(test_first=bad, test_second=GOOD), "test_first", "test_second")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("failed modules: test_first", proc.stderr)
                self.assertNotIn("MW-TIMING", proc.stdout)
        for name in ("test_gone", "test_first.T.test_gone"):
            with self.subTest(name):
                self.assertNotEqual(self.run_tests(dict(test_first=GOOD), name).returncode, 0)
        self.assertNotEqual(self.run_tests(dict(test_first="import unittest\n"), "test_first").returncode, 0)
        self.assertNotEqual(self.run_tests(dict(test_first=GOOD)).returncode, 0)
        self.assertNotEqual(self.run_tests(dict(test_first=GOOD), "test_first", "test_first").returncode, 0)

    def test_the_number_of_lanes_comes_from_outside_and_has_limits(self):
        """Two modules that wait for each other pass only side by side. No test sees the number."""
        for lanes, passed in (("2", True), ("1", False), ("0", False), ("9", False), ("two", False)):
            with self.subTest(lanes):
                body = MEET % (400 if passed else 10)
                proc = self.run_tests(dict(test_first=body, test_second=body), "test_first", "test_second", lanes=lanes)
                self.assertEqual(proc.returncode == 0, passed, proc.stdout + proc.stderr)

    def test_the_list_names_each_test_once(self):
        names = LIST.read_text().split()
        self.assertEqual(len(names), len(set(names)))
        tests = LIST.parents[1] / "tests"
        self.assertEqual([n for n in names if not (tests / (n.split(".")[0] + ".py")).is_file()], [])


if __name__ == "__main__":
    unittest.main()
