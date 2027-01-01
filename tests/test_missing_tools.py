"""A test that cannot run says so. Otherwise a run looks complete although a part of it never ran."""
import ast
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import helper

QUIET = {"skipIf", "skipUnless", "skipTest", "SkipTest", "expectedFailure"}


def quiet(source):
    """Where a test takes itself out of the run. Text in quotes does not count, some tests write such tests."""
    found = []
    for node in ast.walk(ast.parse(source)):
        name = getattr(node, "attr", getattr(node, "id", getattr(node, "name", None)))
        if name in QUIET or name == "skip" and isinstance(getattr(node, "value", None), ast.Name) and node.value.id == "unittest":
            found.append(node.lineno)
    return found


class Missing(unittest.TestCase):
    def run_it(self, there, **env):
        ran = []

        class Case(unittest.TestCase):
            @helper.needs("the sample tool", lambda: there)
            def test_one(self):
                """What it says."""
                ran.append("one")

            def test_other(self):
                ran.append("other")

        @helper.needs("the sample tool", lambda: there)
        class Whole(unittest.TestCase):
            def setUp(self):
                ran.append("set up")

            def test_two(self):
                ran.append("two")

        result = unittest.TestResult()
        for case in (Case, Whole):
            unittest.defaultTestLoader.loadTestsFromTestCase(case)(result)
        self.assertEqual(Case.test_one.__name__, "test_one")
        return ran, result

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("MW_WITHOUT_TOOLS", None)

    def test_with_the_tool_everything_runs(self):
        ran, result = self.run_it(True)
        self.assertEqual((ran, result.testsRun, result.wasSuccessful(), result.skipped), (["one", "other", "set up", "two"], 3, True, []))

    def test_without_the_tool_it_fails_and_names_it(self):
        for said in (None, "", "0", "yes"):
            with self.subTest(said):
                os.environ.pop("MW_WITHOUT_TOOLS", None)
                if said is not None:
                    os.environ["MW_WITHOUT_TOOLS"] = said
                ran, result = self.run_it(False)
                self.assertEqual((ran, len(result.failures), result.errors, result.skipped), (["other"], 2, [], []))
                for _, text in result.failures:
                    self.assertIn("Missing: the sample tool.", text)

    def test_only_a_person_can_go_without_it(self):
        os.environ["MW_WITHOUT_TOOLS"] = "1"
        ran, result = self.run_it(False)
        self.assertEqual((ran, result.wasSuccessful(), [why for _, why in result.skipped]), (["other"], True, ["without the sample tool"] * 2))

    def test_programs_are_looked_up_by_name(self):
        with mock.patch("shutil.which", side_effect=lambda name: name != "b" or None):
            self.assertFalse(hasattr(helper.programs("a")(lambda self: None), "__wrapped__"))
            with self.assertRaisesRegex(AssertionError, "Missing: a and b"):
                helper.programs("a", "b")(lambda self: None)(self)

    def test_an_image_has_to_be_there_already(self):
        with mock.patch("shutil.which", return_value="/docker"), mock.patch("subprocess.call", side_effect=[0, 1]) as call:
            self.assertEqual((helper.image("sample"), helper.image("sample")), (True, False))
        self.assertEqual((call.call_args.args[0][1:3], call.call_args.kwargs["timeout"]), (["image", "inspect"], 10))
        with mock.patch("shutil.which", return_value=None):
            self.assertFalse(helper.image("sample"))

    def test_a_tool_that_does_not_answer_is_named_too(self):
        silent = mock.Mock(side_effect=subprocess.TimeoutExpired(["docker", "image", "inspect", "sample"], 10))
        with mock.patch("shutil.which", return_value="/docker"), mock.patch("subprocess.call", silent):
            check = helper.needs("the sample image", lambda: helper.image("sample"))
            with self.assertRaisesRegex(AssertionError, "docker does not answer, so nobody knows about the sample image"):
                check(lambda self: None)(self)
            os.environ["MW_WITHOUT_TOOLS"] = "1"
            self.assertTrue(check(lambda self: None).__unittest_skip__)

    def test_no_test_takes_itself_out_of_the_run(self):
        """Use `needs` of helper.py instead."""
        self.assertEqual(quiet("import unittest\nx = 'self.skipTest()'\nreader.skip(1)\n"), [])
        for line in ("@unittest.skip('later')\ndef f(): pass", "self.skipTest('no')", "raise SkipTest", "from unittest import skipIf",
                     "@unittest.skipUnless(x, 'y')\ndef f(): pass", "@unittest.expectedFailure\ndef f(): pass"):
            self.assertEqual(len(quiet(line)), 1, line)
        found = {path.name: lines for path in sorted(Path(__file__).parent.glob("*.py")) if path.name != "helper.py"
                 and (lines := quiet(path.read_text()))}
        self.assertEqual(found, {})


if __name__ == "__main__":
    unittest.main()
