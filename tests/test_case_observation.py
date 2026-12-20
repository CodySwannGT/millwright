"""Normal observations, distinct from mutation detection and legacy check coverage."""
import unittest

from helper import Factory
from test_control import repo


class CaseObservation(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)

    def baseline(self, project, files, *commands, **options):
        source = self.f.home / project
        repo(source, files)
        checks = [dict(id=name, cases=[case], cwd="app", argv=["python3", *args], **options)
                  for name, case, args in commands]
        self.f("project.adopt", id=project, repos={"app": str(source)}, policy={"checks": checks})
        return self.f("check.baseline", project=project)["tests"]

    def test_observed_pass_and_failure_are_separate_from_fault_detection(self):
        suite = """import unittest, fee
class Fare(unittest.TestCase):
    def test_total(self):
        with self.subTest(quantity=2):
            self.assertEqual(fee.cost(2), 12)
    def test_positive(self):
        self.assertGreater(fee.cost(2), 0)
"""
        def probe(name, rate, helper):
            files = {"fee.py": f"def cost(n): return {rate} * n\n",
                     "test_fee.py": suite, "test_support.py": helper}
            result, = self.baseline(name, files, ("fare", "test_total", ["-m", "unittest"]),
                                    compare_paths=["app/fee.py"])
            return result

        wrong = probe("wrong", 5, "expected = 12\n")
        fixed = probe("fixed", 6, "expected = 12\n")
        changed = probe("changed", 6, "expected = 11\n")
        total, positive = "test_fee.Fare.test_total", "test_fee.Fare.test_positive"
        self.assertEqual(wrong["state"], "failed")
        self.assertEqual(wrong["case_results"], {total: "failed", positive: "passed"})
        self.assertEqual(wrong["controls"], [])
        self.assertEqual(fixed["state"], "passed")
        self.assertEqual(fixed["case_results"], {total: "passed", positive: "passed"})
        self.assertEqual(fixed["passed_cases"], [total])
        self.assertEqual({c["case"]: c["outcome"] for c in fixed["controls"]},
                         {total: "detected", positive: "survived"})
        self.assertTrue(fixed["test_digest"])
        self.assertEqual(fixed["test_digest"], wrong["test_digest"])
        self.assertNotEqual(changed["test_digest"], fixed["test_digest"])

    def test_ordinary_errors_cannot_establish_regression(self):
        suite = """import unittest, fee
class Fare(unittest.TestCase):
    def setUp(self):
        if self._testMethodName == 'test_setup':
            self.fail('fixture')
    def tearDown(self):
        if self._testMethodName == 'test_teardown':
            self.fail('fixture')
    def test_setup(self): pass
    def test_teardown(self): pass
    def test_runtime(self): raise TypeError()
    def test_application(self): fee.cost()
    @unittest.skip('disabled')
    def test_disabled(self): pass
"""
        files = {"fee.py": "def cost(): raise AssertionError('internal')\n", "test_fee.py": suite}
        command = ("fare", "test_application", ["-m", "unittest"])
        broken, = self.baseline("errors", files, command)
        statuses = {"test_fee.Fare.test_" + k: "error" for k in ("setup", "teardown", "runtime", "application")}
        statuses["test_fee.Fare.test_disabled"] = "skipped"
        self.assertEqual(broken["case_results"], statuses)
        self.assertEqual(broken["state"], "failed")
        files["test_fee.py"] += """
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Fare('test_application'), Fare('test_application')])
"""
        duplicate, = self.baseline("duplicate", files, command)
        self.assertFalse(duplicate["case_results"])
        self.assertFalse(duplicate["passed_cases"])

    def test_inline_observation_requires_an_unambiguous_protected_condition(self):
        programs = {
            "legacy": "assert fee.rate == 6; print('total')",
            "good": "report_case('total', fee.rate * 2 == 12)",
            "bad": "report_case('total', fee.rate * 2 == 13); report_case('positive', fee.rate > 0)",
            "constant": "report_case('total', True)",
            "builtin": "report_case('total', bool(1))",
            "ignored": "report_case('total', True or fee.rate > 0)",
            "nested": ("def label():\n    report_case('inner', fee.rate > 0)\n    return 'total'\n"
                       "report_case(label(), True)"),
            "nonboolean": "report_case('total', fee.rate)",
            "overlap": "report_case('total', fee.rate > 0); print('total')",
            "twice": "for i in range(2): report_case('total', fee.rate > i)",
            "aborted": "report_case('total', fee.rate < 0); raise OSError()",
            "unreached": "if False: report_case('total', fee.rate > 0)",
        }
        rules = [(name, "total", ["-c", "import fee\n" + program]) for name, program in programs.items()]
        report = self.baseline("observations", {"fee.py": "rate = 6\nprint('total')\n"}, *rules)
        legacy, good, bad, *invalid = report
        self.assertEqual(legacy["passed_cases"], ["total"])
        self.assertFalse(legacy["case_results"])
        self.assertEqual(good["state"], "passed")
        self.assertEqual(good["case_results"], {"total": "passed"})
        self.assertEqual(bad["state"], "failed")
        self.assertEqual(bad["case_results"], {"total": "failed", "positive": "passed"})
        for record in invalid:
            with self.subTest(record["rule"]):
                self.assertNotEqual(record["state"], "passed")
                self.assertFalse(record["case_results"])
                self.assertFalse(record["passed_cases"])

    def test_reserved_observer_does_not_override_a_bound_helper(self):
        programs = {
            "defined": "def report_case(name, amount): return amount + 1\nvalue = report_case('old', 5)",
            "imported": "from fee import report_case\nvalue = report_case('old', 5)",
            "argument": "def total(report_case): return report_case(5)\nvalue = total(lambda v: v + 1)",
        }
        rules = [(name, "legacy", ["-c", program + "\nassert value == 6\nprint('legacy')"])
                 for name, program in programs.items()]
        reports = self.baseline("helpers", {"fee.py": "def report_case(name, n): return n + 1\n"}, *rules)
        for result in reports:
            with self.subTest(result["rule"]):
                self.assertEqual(result["state"], "passed")
                self.assertEqual(result["passed_cases"], ["legacy"])
                self.assertFalse(result["case_results"])
        shadow = "input = 6\nreport_case('total', input == 6)"
        result, = self.baseline("shadow", {"fee.py": ""}, ("shadow", "total", ["-c", shadow]))
        self.assertEqual(result["case_results"], {"total": "passed"})

    def test_imported_module_cannot_supply_an_observation(self):
        module = """import __main__
if hasattr(__main__, 'record'):
    __main__.record('injected', True)
if hasattr(__main__, 'reported'):
    __main__.reported.append(('appended', True))
def announce(emit):
    emit('imported')
price = 6
"""
        program = "import fee; fee.announce(print); report_case('price', fee.price == 6)"
        check, = self.baseline("external", {"fee.py": module}, ("price", "price", ["-c", program]))
        self.assertEqual(check["case_results"], {"price": "passed"})
        self.assertEqual(check["passed_cases"], ["price"])
