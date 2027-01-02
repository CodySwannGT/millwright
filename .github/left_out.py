"""Name the tests that checks.yml leaves out. Arguments: a part and how many parts there are.

A module counts as left out unless checks.yml names it as a whole. Run from the installed release, as smoke.py is.
"""
from pathlib import Path
import re
import sys

CHECKS = Path(__file__).with_name("workflows") / "checks.yml"
# The slowest first, so that every part gets some of them and starts with them.
SLOW = """test_economy test_delivery test_signals test_delivery_completion test_control test_improvement
test_economy_guardrails test_runtime test_case_evidence test_effectiveness""".split()


def listed(checks):
    """The list of tests in checks.yml."""
    command = checks[checks.index(".github/smoke.py"):].partition("\n\n")[0]
    return re.findall(r"\btest_\w+(?:\.\w+)*", command)


def left_out(checks, tests):
    """Modules in a steady order."""
    whole = {name for name in listed(checks) if "." not in name}
    if len(whole) < 50:
        raise SystemExit("The list in checks.yml was not understood")
    # checks.yml runs whichever engine differentials the release has, as `$engines`.
    command = checks[checks.index(".github/smoke.py"):].partition("\n\n")[0]
    if "$engines" in command:
        whole |= {path.stem for path in tests.glob("test_*_engines.py")}
    modules = {path.stem for path in tests.glob("test_*.py")} - whole
    return sorted(modules, key=lambda m: (SLOW.index(m) if m in SLOW else len(SLOW), m))


if __name__ == "__main__":
    part, parts = map(int, sys.argv[1:])
    print(*left_out(CHECKS.read_text(), Path("tests"))[part - 1::parts])
