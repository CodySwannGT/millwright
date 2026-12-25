"""Run an installed unittest selection and account for each discovered case."""

import json
from pathlib import Path
import sys
import unittest


def inventory(test):
    if isinstance(test, unittest.TestSuite):
        for child in test:
            yield from inventory(child)
    else:
        yield test.id()


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


class Runner(unittest.TextTestRunner):
    resultclass = Result

    def run(self, test):
        # A suite normally discards each child after use. Capture the exact selection first.
        expected = sorted(inventory(test))
        if not expected or len(expected) != len(set(expected)):
            raise ValueError("Empty or duplicate acceptance case inventory")
        result = super().run(test)
        if result.wasSuccessful():
            skipped = sorted(case.id() for case, _ in result.skipped)
            if (not result.passed or result.testsRun != len(expected)
                    or sorted(result.passed + skipped) != expected or result.expectedFailures):
                raise ValueError("Incomplete acceptance case inventory")
            result.report = dict(passed=sorted(result.passed), skipped=skipped)
        return result


def main(output, policy, selectors):
    if policy not in ("complete", "local"):
        raise ValueError("Unknown acceptance policy")
    program = unittest.main(module=None, argv=["unittest", *selectors], testRunner=Runner, exit=False)
    if not program.result.wasSuccessful():
        return 1
    report = program.result.report
    if policy == "complete" and report["skipped"]:
        raise ValueError("Prepared acceptance skipped required tests")
    with Path(output).open("x") as f:
        json.dump(report, f, sort_keys=True, indent=2)
    return 0


if __name__ == "__main__":
    # Match python -m unittest. Do not import helpers from the build checkout.
    if not sys.flags.safe_path:
        sys.path[0] = str(Path.cwd())
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
