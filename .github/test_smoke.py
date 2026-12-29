"""Exercise the hosted harness against the installed acceptance runner."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SMOKE = Path(__file__).with_name("smoke.py")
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
        self.check("", "test_first", "test_first.Case.test_one")


if __name__ == "__main__":
    unittest.main()
