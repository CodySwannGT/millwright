"""Name the tests that checks.yml leaves out. Arguments: a part and how many parts there are.

A module counts as left out unless checks.yml names it as a whole. Run from the installed release, as smoke.py is.
"""
from pathlib import Path
import re
import sys
import unittest

CHECKS = Path(__file__).with_name("workflows") / "checks.yml"
# The slowest first, so that every part gets some of them and starts with them.
SLOW = """test_economy test_delivery test_signals test_delivery_completion test_control test_improvement
test_economy_guardrails test_runtime test_case_evidence test_effectiveness""".split()
# What these need is optional and not on the runner. smoke.py accepts no skipped test.
MISSING = {
    "test_capability_read.BrokerRead.test_vault_unavailable": "Bitwarden CLI",
    "test_ops.Recovery.test_bitwarden_tls": "Bitwarden CLI",
    "test_ebs.EBS.test_ubuntu_filesystem_probes": "offline Ubuntu image",
    "test_ushr_host.UshrHost.test_upstream_release": "offline ushr archive",
}


def cases(suite):
    for x in suite:
        yield from cases(x) if isinstance(x, unittest.TestSuite) else [x.id()]


def left_out(checks, tests):
    """Modules in a steady order. One with a test that cannot run here is replaced by its other tests."""
    command = checks[checks.index(".github/smoke.py"):].partition("\n\n")[0]
    named = re.findall(r"\btest_\w+(?:\.\w+)*", command)
    whole = {name for name in named if "." not in name}
    if len(whole) < 50:
        raise SystemExit("The list in checks.yml was not understood")
    modules = {path.stem for path in tests.glob("test_*.py")} - whole
    result, absent = [], set(MISSING)
    for module in sorted(modules, key=lambda m: (SLOW.index(m) if m in SLOW else len(SLOW), m)):
        if not any(name.startswith(module + ".") for name in MISSING):
            result.append([module])
            continue
        found = list(cases(unittest.defaultTestLoader.loadTestsFromName(module)))
        absent -= set(found)
        result.append([name for name in found if name not in MISSING])
    absent = {name for name in absent if name.partition(".")[0] not in whole}
    if absent:
        raise SystemExit("No longer there, so take it off the list: " + ", ".join(sorted(absent)))
    return result


if __name__ == "__main__":
    part, parts = map(int, sys.argv[1:])
    sys.path.insert(0, "tests")
    chosen = left_out(CHECKS.read_text(), Path("tests"))[part - 1::parts]
    print(*[name for group in chosen for name in group])
